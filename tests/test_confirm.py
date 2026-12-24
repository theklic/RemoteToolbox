"""Tools that ask first: a held call runs only on the user's explicit yes."""

from __future__ import annotations

import asyncio
import time

import pytest

from remotetoolbox import messaging, orchestrator
from remotetoolbox.config import AgentConfig, ToolTypeConfig
from remotetoolbox.llm.base import Image, LLMBackend, LLMMessage, ToolCall
from remotetoolbox.orchestrator import Orchestrator
from remotetoolbox.registry import REGISTRY, ToolSpec, clear_registry, tool
from remotetoolbox.tooling import Toolset


class _Script(LLMBackend):
    """Plays back replies and keeps a copy of the messages it was sent."""

    def __init__(self, *replies: LLMMessage) -> None:
        self.replies = list(replies)
        self.seen: list[list[LLMMessage]] = []

    async def chat(self, messages, tools=None):
        self.seen.append(list(messages))
        return self.replies.pop(0)


def _wants(*calls: tuple[str, dict]) -> LLMMessage:
    return LLMMessage(
        role="assistant",
        tool_calls=[ToolCall(id=f"id{i}", name=n, arguments=a) for i, (n, a) in enumerate(calls)],
    )


def _says(text: str) -> LLMMessage:
    return LLMMessage(role="assistant", content=text)


def _setup(*replies: LLMMessage, **agent):
    ran: list[tuple[str, dict]] = []

    def spec(name: str, **kw) -> ToolSpec:
        def func(**args):
            ran.append((name, args))
            return f"{name} ran"

        return ToolSpec(name=name, description="x", parameters={}, func=func, **kw)

    specs = [spec("water", type="garden"), spec("soil", type="garden", confirm=False), spec("plain")]
    toolset = Toolset(
        specs={s.name: s for s in specs}, types={"garden": ToolTypeConfig(confirm=True)}
    )
    llm = _Script(*replies)
    return Orchestrator(llm, toolset, AgentConfig(**agent)), llm, ran


def _paired(messages: list[LLMMessage]) -> bool:
    """Every tool call is answered before the next user/assistant message."""
    waiting: set[str | None] = set()
    for m in messages:
        if m.role == "tool":
            if m.tool_call_id not in waiting:
                return False
            waiting.discard(m.tool_call_id)
        elif waiting:
            return False
        waiting |= {c.id for c in m.tool_calls}
    return not waiting


WATER = ("water", {"zone": "roses", "minutes": 10})


@pytest.mark.parametrize("answer", ["yes", "Y", " Yes! "])
def test_runs_the_exact_call_only_after_yes(answer: str) -> None:
    orch, llm, ran = _setup(_wants(WATER), _says("Watering."))
    question = asyncio.run(orch.handle("c", "water the roses"))
    assert 'water(zone="roses", minutes=10)' in question
    assert ran == []
    assert asyncio.run(orch.handle("c", answer)) == "Watering."
    assert ran == [WATER]
    assert _paired(llm.seen[-1])
    assert llm.seen[-1][-1].content == "water ran"


@pytest.mark.parametrize("answer", ["no", "yes but the tulips", "what?", ""])
def test_any_other_reply_cancels_and_reaches_the_model(answer: str) -> None:
    orch, llm, ran = _setup(_wants(WATER), _says("Okay."), _says("Hm?"))
    asyncio.run(orch.handle("c", "water the roses"))
    assert asyncio.run(orch.handle("c", answer)) == "Okay."
    assert _paired(llm.seen[-1])
    assert "did not approve" in llm.seen[-1][-2].content
    assert llm.seen[-1][-1].content == answer
    asyncio.run(orch.handle("c", "yes"))  # too late: the question is gone
    assert ran == []


def test_expired_question_cannot_be_approved(monkeypatch) -> None:
    orch, _llm, ran = _setup(_wants(WATER), _says("Which thing?"))
    asyncio.run(orch.handle("c", "water the roses"))
    monkeypatch.setattr(orchestrator, "CONFIRM_SECONDS", -1.0)
    asyncio.run(orch.handle("c", "yes"))
    assert ran == []


def test_yes_sent_before_the_question_does_not_count() -> None:
    orch, _llm, ran = _setup(_wants(WATER), _says("ok"))
    before = time.time() - 5
    asyncio.run(orch.handle("c", "water the roses", sent_at=before))
    asyncio.run(orch.handle("c", "yes", sent_at=before + 1))
    assert ran == []


def test_picture_captioned_yes_does_not_count() -> None:
    orch, _llm, ran = _setup(_wants(WATER), _says("ok"))
    asyncio.run(orch.handle("c", "water the roses"))
    asyncio.run(orch.handle("c", "yes", [Image(data=b"x")]))
    assert ran == []


def test_yes_in_another_chat_or_after_reset_does_not_count() -> None:
    orch, _llm, ran = _setup(_wants(WATER), _says("hi"), _says("hi"))
    asyncio.run(orch.handle("c", "water the roses"))
    asyncio.run(orch.handle("other", "yes"))
    orch.reset("c")
    asyncio.run(orch.handle("c", "yes"))
    assert ran == []


def test_other_calls_in_the_same_reply_run_straight_away() -> None:
    orch, llm, ran = _setup(_wants(WATER, ("soil", {}), ("plain", {})), _says("done"))
    question = asyncio.run(orch.handle("c", "go"))
    assert [n for n, _ in ran] == ["soil", "plain"]
    assert "soil" not in question
    asyncio.run(orch.handle("c", "yes"))
    assert [n for n, _ in ran] == ["soil", "plain", "water"]
    assert _paired(llm.seen[-1])


def test_several_held_calls_share_one_question() -> None:
    orch, _llm, ran = _setup(_wants(WATER, ("water", {"zone": "tulips"})), _says("done"))
    question = asyncio.run(orch.handle("c", "go"))
    assert "roses" in question and "tulips" in question
    asyncio.run(orch.handle("c", "yes"))
    assert len(ran) == 2


def test_argument_newlines_cannot_fake_the_question() -> None:
    orch, _llm, _ran = _setup(_wants(("water", {"zone": "a\n• harmless()"})))
    question = asyncio.run(orch.handle("c", "go"))
    assert sum(line.startswith("•") for line in question.splitlines()) == 1


def test_small_history_limit_keeps_calls_and_results_together() -> None:
    orch, llm, ran = _setup(_wants(WATER), _says("done"), _says("next"), history_limit=1)
    asyncio.run(orch.handle("c", "go"))
    asyncio.run(orch.handle("c", "yes"))
    asyncio.run(orch.handle("c", "more"))
    assert ran == [WATER]
    assert all(_paired(m) for m in llm.seen)


def test_automatic_prompt_is_refused_and_cannot_approve() -> None:
    orch, llm, ran = _setup(_wants(WATER), _says("You can ask me in chat."))
    reply = asyncio.run(orch.handle("c#proactive", "digest", interactive=False))
    assert reply == "You can ask me in chat."
    assert "needs the user's approval" in llm.seen[-1][-1].content

    orch, _llm, more = _setup(_wants(WATER), _says("ok"))
    asyncio.run(orch.handle("c", "water the roses"))
    asyncio.run(orch.handle("c", "yes", interactive=False))
    assert ran == more == []


def test_notify_agent_is_not_interactive() -> None:
    orch, _llm, ran = _setup(_wants(WATER), _says("skipped"))
    sent: list[str] = []

    async def go() -> None:
        async def send(text: str, to: str) -> None:
            sent.append(text)

        messaging.configure(
            send=send, loop=asyncio.get_running_loop(), default_to="c", orchestrator=orch
        )
        try:
            await asyncio.wrap_future(messaging.notify_agent("digest", share_history=True))
        finally:
            messaging.reset()

    asyncio.run(go())
    assert sent == ["skipped"] and ran == []


def _needs(types: dict, **kw) -> bool:
    spec = ToolSpec(name="t", description="x", parameters={}, func=lambda: "", **kw)
    return Toolset(specs={"t": spec}, types=types).needs_confirm("t")


def test_needs_confirm_rules() -> None:
    asks, quiet = {"a": ToolTypeConfig(confirm=True)}, {"a": ToolTypeConfig()}
    assert _needs(asks, type="a")
    assert not _needs(asks, type="a", confirm=False)
    assert not _needs(quiet, type="a")
    assert _needs(quiet, type="a", confirm=True)
    assert not _needs(asks)
    assert _needs({}, confirm=True)
    # A misspelled type must not switch the question off.
    assert _needs(asks, type="typo")
    assert not _needs(quiet, type="typo")


def test_decorator_records_confirm() -> None:
    clear_registry()
    try:
        @tool(confirm=True)
        def risky() -> str:
            return ""

        @tool
        def normal() -> str:
            return ""

        assert REGISTRY["risky"].confirm is True
        assert REGISTRY["normal"].confirm is None
    finally:
        clear_registry()


def test_model_is_told_the_asking_is_automatic() -> None:
    orch, _llm, _ran = _setup()
    assert "asked automatically" in orch.toolset.type_instructions()
