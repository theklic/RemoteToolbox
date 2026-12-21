"""Console adapter — chat with the agent in your terminal.

Zero external dependencies and no tokens required, so it's the default and the
best way to verify your tools work before exposing anything remotely.

Commands: ``/reset`` clears the conversation, ``/quit`` exits, and
``/image PATH [question]`` sends a picture from disk (for testing vision models).
"""

from __future__ import annotations

import asyncio

from .. import messaging
from ..llm.base import Image
from .base import ChatAdapter
from .images import load_image_file

_CHAT_ID = "console"
_DEFAULT_PICTURE_PROMPT = "What's in this picture?"


def parse_image_command(text: str) -> tuple[str, str] | None:
    """``/image PATH [question]`` -> (path, question); None if it isn't that command."""
    if text != "/image" and not text.startswith("/image "):
        return None
    _cmd, _, rest = text.partition(" ")
    path, _, question = rest.strip().partition(" ")
    return path, question.strip()


class ConsoleAdapter(ChatAdapter):
    def serve(self) -> None:
        try:
            asyncio.run(self._serve())
        except KeyboardInterrupt:
            print()

    async def _send(self, text: str, to: str) -> None:
        # Proactive/outbound message (e.g. from a tool's notify()).
        print(f"\n[outbound → {to}] {text}\n")

    async def _serve(self) -> None:
        self.orchestrator = await self._assemble()
        loop = asyncio.get_running_loop()
        messaging.configure(
            send=self._send, loop=loop, default_to=_CHAT_ID, orchestrator=self.orchestrator
        )
        print(
            "RemoteToolbox console. Type a message, /image PATH [question] to send a picture,"
            " /reset to clear, /quit to exit.\n"
        )
        try:
            while True:
                try:
                    user_text = await loop.run_in_executor(None, input, "you › ")
                except (EOFError, KeyboardInterrupt):
                    print()
                    return

                text = user_text.strip()
                if not text:
                    continue
                if text in ("/quit", "/exit"):
                    return
                if text == "/reset":
                    self.orchestrator.reset(_CHAT_ID)
                    print("bot › (conversation cleared)\n")
                    continue

                images: list[Image] = []
                image_cmd = parse_image_command(text)
                if image_cmd is not None:
                    path, question = image_cmd
                    if not path:
                        print("bot › usage: /image PATH [question]\n")
                        continue
                    got = load_image_file(path)
                    if isinstance(got, str):
                        print(f"bot › {got}\n")
                        continue
                    images, text = [got], question or _DEFAULT_PICTURE_PROMPT

                reply = await self.orchestrator.handle(_CHAT_ID, text, images)
                print(f"bot › {reply}\n")
        finally:
            messaging.reset()
            await self.orchestrator.aclose()
