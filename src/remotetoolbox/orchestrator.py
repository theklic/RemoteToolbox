"""The agent loop: chat message -> LLM -> tool calls -> LLM -> reply.

The orchestrator is the heart of RemoteToolbox and is deliberately small. It is
backend- and frontend-agnostic: it speaks :class:`LLMMessage` to the LLM and
:class:`Toolset` to the tools, and exposes one method, :meth:`handle`, that a
chat adapter calls with a user's text.

Conversation history is kept per ``chat_id`` so multiple Telegram users (or
threads) don't bleed into each other.

Pictures ride on the user message they came with and stay attached for
``agent.image_keep_turns`` user turns, so follow-up questions can still see them.
After that the bytes are dropped and the message gets a short text note instead;
the assistant's earlier reply about the picture stays in history as its
description. That keeps later requests small and lets the backend go back to its
normal (text) model.

Tools marked ``confirm`` don't run when the model asks. The turn ends with a
question written here (not by the model) showing the exact call, and the call is
held until the next message in that chat: "yes" runs it, anything else cancels it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import defaultdict
from dataclasses import dataclass, field

from .config import AgentConfig
from .llm.base import Image, LLMBackend, LLMMessage, ToolCall
from .tooling import Toolset

log = logging.getLogger(__name__)

# Put in front of a user message whose picture has been retired from the conversation.
IMAGE_RETIRED_NOTE = "[Picture sent here earlier; no longer attached. Your reply after it describes it.]"

# How long a "Run this?" question can still be answered with yes.
CONFIRM_SECONDS = 600.0

_NOT_APPROVED = "Not run: the user did not approve this call."
_CANNOT_ASK = (
    "Not run: this tool needs the user's approval, which can't be asked for in an "
    "automatic message. Nothing was done. Don't ask them to confirm here; say they can "
    "send the request themselves in chat."
)


@dataclass
class _Pending:
    """Tool calls waiting for the user's yes."""

    calls: list[ToolCall]
    asked_at: float = field(default_factory=time.time)

    def approved_by(self, text: str, sent_at: float | None) -> bool:
        if time.time() - self.asked_at > CONFIRM_SECONDS:
            return False
        if sent_at is not None and sent_at < self.asked_at:
            return False  # typed before the question existed: not an answer to it
        return text.strip().rstrip(".!").casefold() in ("yes", "y")


def _confirm_question(calls: list[ToolCall]) -> str:
    lines = []
    for call in calls:
        # JSON values: exact, and a newline in one can't fake another line.
        args = ", ".join(
            f"{k}={json.dumps(v, ensure_ascii=False, default=str)}" for k, v in call.arguments.items()
        )
        lines.append(f"• {call.name}({args})")
    heading = "Run this?" if len(calls) == 1 else "Run all of these?"
    return "\n".join([heading, *lines, "", "Reply yes to go ahead. Any other reply cancels."])


class Orchestrator:
    def __init__(
        self,
        llm: LLMBackend,
        toolset: Toolset,
        agent_config: AgentConfig,
    ) -> None:
        self.llm = llm
        self.toolset = toolset
        self.agent = agent_config
        self.max_tool_rounds = agent_config.max_tool_rounds
        self._histories: dict[str, list[LLMMessage]] = defaultdict(list)
        self._pending: dict[str, _Pending] = {}
        # One lock per chat: serialises turns for the same conversation so an
        # interactive reply and a proactive notify_agent() (or two notifies)
        # can't interleave appends into the same history. Different chats don't
        # block each other.
        self._locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    def reset(self, chat_id: str) -> None:
        """Forget the conversation for one chat (e.g. a /reset command)."""
        self._histories.pop(chat_id, None)
        self._pending.pop(chat_id, None)

    async def aclose(self) -> None:
        """Release the LLM and tool resources (HTTP clients, MCP sessions)."""
        await self.llm.aclose()
        await self.toolset.aclose()

    async def handle(
        self,
        chat_id: str,
        user_text: str,
        images: list[Image] | None = None,
        *,
        interactive: bool = True,
        sent_at: float | None = None,
    ) -> str:
        """Process one user message and return the agent's text reply.

        ``images`` are pictures sent with the message (for vision models).

        ``interactive=False`` marks a prompt no person typed (``notify_agent``):
        tools that need approval are refused instead of asked about. ``sent_at`` is
        when the user sent the message (epoch seconds), if the frontend knows; a
        "yes" sent before the question was asked doesn't count.

        Operational failures (e.g. the LLM backend being unreachable) are caught
        and returned as a readable message rather than raised, so a chat frontend
        never crashes on a transient backend error.
        """
        async with self._locks[chat_id]:
            history = self._histories[chat_id]
            pending = self._pending.pop(chat_id, None)
            approved: list[ToolCall] = []
            if pending is not None:
                if interactive and not images and pending.approved_by(user_text, sent_at):
                    approved = pending.calls
                else:
                    log.info("chat=%s tool call(s) not approved", chat_id)
                    for call in pending.calls:  # every tool call needs a result in history
                        history.append(self._tool_message(call, _NOT_APPROVED))
            if not approved:
                history.append(
                    LLMMessage(role="user", content=user_text, images=list(images or []))
                )
            self._retire_images(history)
            if images:
                log.info("chat=%s message with %d picture(s)", chat_id, len(images))

            messages = self._build_messages(history)
            tools = self.toolset.ollama_tools() or None

            try:
                for call in approved:
                    await self._call_tool(chat_id, call, history, messages)
                return await self._run(chat_id, history, messages, tools, interactive)
            except Exception as exc:  # noqa: BLE001 - surface backend errors as chat text
                # One clean line by default; full traceback only when debugging.
                log.error("chat=%s agent loop failed: %s", chat_id, exc)
                log.debug("traceback for chat=%s", chat_id, exc_info=True)
                self._trim(history)
                return f"⚠️ {exc}"

    async def _run(
        self,
        chat_id: str,
        history: list[LLMMessage],
        messages: list[LLMMessage],
        tools: list[dict] | None,
        interactive: bool,
    ) -> str:
        for _round in range(self.max_tool_rounds + 1):
            reply = await self.llm.chat(messages, tools=tools)
            messages.append(reply)
            history.append(reply)

            if not reply.tool_calls:
                self._trim(history)
                return reply.content or "(no response)"

            # The model wants to call tools. Run them, feed results back, loop.
            # Calls that need approval are held back and asked about together.
            held: list[ToolCall] = []
            for call in reply.tool_calls:
                if not self.toolset.needs_confirm(call.name):
                    await self._call_tool(chat_id, call, history, messages)
                elif interactive:
                    held.append(call)
                else:
                    log.info("chat=%s refused %s: nobody to approve it", chat_id, call.name)
                    refusal = self._tool_message(call, _CANNOT_ASK)
                    messages.append(refusal)
                    history.append(refusal)
            if held:
                log.info("chat=%s asking to run %s", chat_id, ", ".join(c.name for c in held))
                # No trim here: the held calls' results must still join this reply.
                self._pending[chat_id] = _Pending(held)
                return _confirm_question(held)

        # Ran out of rounds — ask the model for a final answer without tools.
        log.warning("chat=%s hit max_tool_rounds=%d", chat_id, self.max_tool_rounds)
        final = await self.llm.chat(messages, tools=None)
        history.append(final)
        self._trim(history)
        return final.content or "I wasn't able to finish that in time."

    @staticmethod
    def _tool_message(call: ToolCall, result: str) -> LLMMessage:
        return LLMMessage(role="tool", content=result, name=call.name, tool_call_id=call.id)

    async def _call_tool(
        self, chat_id: str, call: ToolCall, history: list[LLMMessage], messages: list[LLMMessage]
    ) -> None:
        """Run one tool call and add its result to the conversation."""
        # Log argument NAMES at INFO; full values only at DEBUG, so a
        # secret passed as a tool argument isn't logged by default.
        log.info("chat=%s calling tool %s(%s)", chat_id, call.name, ", ".join(call.arguments))
        log.debug("chat=%s tool %s args=%r", chat_id, call.name, call.arguments)
        result = await self.toolset.call(call.name, call.arguments)
        tool_msg = self._tool_message(call, result)
        messages.append(tool_msg)
        history.append(tool_msg)

    def _retire_images(self, history: list[LLMMessage]) -> None:
        """Drop pictures older than ``agent.image_keep_turns`` user turns (in place)."""
        user_turns = 0
        for msg in reversed(history):
            if msg.role != "user":
                continue
            user_turns += 1
            if msg.images and user_turns > self.agent.image_keep_turns:
                msg.images = []
                msg.content = f"{IMAGE_RETIRED_NOTE} {msg.content}".rstrip()

    def _build_messages(self, history: list[LLMMessage]) -> list[LLMMessage]:
        prompt = self.agent.system_prompt
        type_instructions = self.toolset.type_instructions()
        if type_instructions:
            prompt = f"{prompt.rstrip()}\n\n{type_instructions}".lstrip()
        system = LLMMessage(role="system", content=prompt)
        return [system, *history]

    def _trim(self, history: list[LLMMessage]) -> None:
        """Cap stored history. Trim from the front but never start on a tool
        message (which would dangle without its assistant call)."""
        limit = self.agent.history_limit
        if len(history) <= limit:
            return
        del history[: len(history) - limit]
        while history and history[0].role == "tool":
            del history[0]
