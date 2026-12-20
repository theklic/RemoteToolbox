"""Pictures: wire formats, vision-model routing, retiring old pictures from the
conversation, the adapters' format checks, Telegram album collection and the
console's /image command."""

from __future__ import annotations

import asyncio
import base64

from remotetoolbox.chat.console import parse_image_command
from remotetoolbox.chat.images import (
    MAX_IMAGE_BYTES,
    load_image_file,
    sniff_mime,
    to_image,
)
from remotetoolbox.chat.telegram import _AlbumBuffer, _picture_note
from remotetoolbox.config import AgentConfig, OllamaConfig, OpenAIConfig
from remotetoolbox.llm.base import Image, LLMBackend, LLMMessage, has_images
from remotetoolbox.llm.ollama import OllamaBackend
from remotetoolbox.llm.openai import OpenAIBackend
from remotetoolbox.orchestrator import IMAGE_RETIRED_NOTE, Orchestrator
from remotetoolbox.tooling import Toolset

JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 20
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 20


# --- wire formats -------------------------------------------------------------


def test_openai_wire_puts_pictures_before_text_as_data_urls() -> None:
    msg = LLMMessage(role="user", content="what is it?", images=[Image(JPEG), Image(PNG, "image/png")])
    wire = OpenAIBackend._to_wire(msg)
    parts = wire["content"]
    assert [p["type"] for p in parts] == ["image_url", "image_url", "text"]
    assert parts[0]["image_url"]["url"] == "data:image/jpeg;base64," + base64.b64encode(JPEG).decode()
    assert parts[1]["image_url"]["url"].startswith("data:image/png;base64,")
    assert parts[2] == {"type": "text", "text": "what is it?"}


def test_openai_wire_without_pictures_is_unchanged_plain_string() -> None:
    assert OpenAIBackend._to_wire(LLMMessage(role="user", content="hi"))["content"] == "hi"


def test_openai_wire_picture_without_text_has_no_empty_text_part() -> None:
    parts = OpenAIBackend._to_wire(LLMMessage(role="user", images=[Image(JPEG)]))["content"]
    assert [p["type"] for p in parts] == ["image_url"]


def test_ollama_wire_puts_base64_in_images_list() -> None:
    wire = OllamaBackend._to_wire(LLMMessage(role="user", content="hi", images=[Image(JPEG)]))
    assert wire["content"] == "hi"
    assert wire["images"] == [base64.b64encode(JPEG).decode()]
    assert "images" not in OllamaBackend._to_wire(LLMMessage(role="user", content="hi"))


def test_image_repr_never_dumps_bytes() -> None:
    assert repr(Image(JPEG)) == f"Image(image/jpeg, {len(JPEG)} bytes)"


# --- vision-model routing -----------------------------------------------------


def test_openai_uses_vision_model_only_while_a_picture_is_present() -> None:
    b = OpenAIBackend(OpenAIConfig(model="text", vision_model="vision"))
    plain = [LLMMessage(role="user", content="hi")]
    pic = [LLMMessage(role="user", content="hi", images=[Image(JPEG)])]
    assert b._model_for(plain) == "text"
    assert b._model_for(pic) == "vision"
    assert has_images(pic) and not has_images(plain)


def test_openai_without_vision_model_sends_pictures_to_the_normal_model() -> None:
    b = OpenAIBackend(OpenAIConfig(model="text"))
    assert b._model_for([LLMMessage(role="user", images=[Image(JPEG)])]) == "text"


def test_ollama_uses_vision_model_only_while_a_picture_is_present() -> None:
    b = OllamaBackend(OllamaConfig(model="text", vision_model="vision"))
    assert b._model_for([LLMMessage(role="user", content="hi")]) == "text"
    assert b._model_for([LLMMessage(role="user", images=[Image(JPEG)])]) == "vision"


# --- retiring pictures from the conversation ----------------------------------


class _Recorder(LLMBackend):
    """Remembers, per call, which messages still carried pictures."""

    def __init__(self) -> None:
        self.calls: list[list[LLMMessage]] = []

    async def chat(self, messages, tools=None):
        self.calls.append([LLMMessage(m.role, m.content, images=list(m.images)) for m in messages])
        return LLMMessage(role="assistant", content="ok")


def _orch(keep: int = 3) -> tuple[Orchestrator, _Recorder]:
    rec = _Recorder()
    return Orchestrator(rec, Toolset(), AgentConfig(image_keep_turns=keep)), rec


def test_picture_stays_for_follow_ups_then_is_replaced_by_a_note() -> None:
    orch, rec = _orch(keep=3)

    async def run() -> None:
        await orch.handle("c", "what is this?", [Image(JPEG)])
        await orch.handle("c", "and the colour?")
        await orch.handle("c", "how old?")
        await orch.handle("c", "thanks")

    asyncio.run(run())
    with_pics = [has_images(call) for call in rec.calls]
    assert with_pics == [True, True, True, False]  # attached for 3 user turns, then gone
    first_user = [m for m in rec.calls[-1] if m.role == "user"][0]
    assert first_user.content == f"{IMAGE_RETIRED_NOTE} what is this?"
    assert first_user.images == []


def test_keep_one_turn_drops_picture_on_the_next_message() -> None:
    orch, rec = _orch(keep=1)

    async def run() -> None:
        await orch.handle("c", "", [Image(JPEG)])
        await orch.handle("c", "next")

    asyncio.run(run())
    assert [has_images(c) for c in rec.calls] == [True, False]
    assert [m for m in rec.calls[-1] if m.role == "user"][0].content == IMAGE_RETIRED_NOTE


def test_handle_without_images_still_works_positionally() -> None:
    orch, rec = _orch()
    assert asyncio.run(orch.handle("c", "hello")) == "ok"
    assert not has_images(rec.calls[0])


# --- adapter format checks ----------------------------------------------------


def test_sniff_mime_reads_first_bytes_not_names() -> None:
    assert sniff_mime(JPEG) == "image/jpeg"
    assert sniff_mime(PNG) == "image/png"
    assert sniff_mime(b"GIF89a....") == "image/gif"
    assert sniff_mime(b"BM......") == "image/bmp"
    assert sniff_mime(b"RIFF....WEBP") is None
    assert sniff_mime(b"<html>") is None


def test_to_image_refuses_unknown_formats_and_oversize() -> None:
    assert isinstance(to_image(JPEG), Image)
    assert "only read" in to_image(b"not a picture")  # type: ignore[operator]
    assert "too large" in to_image(JPEG + b"\x00" * MAX_IMAGE_BYTES)  # type: ignore[operator]


def test_load_image_file(tmp_path) -> None:
    good = tmp_path / "a.png"
    good.write_bytes(PNG)
    got = load_image_file(str(good))
    assert isinstance(got, Image) and got.mime_type == "image/png"
    assert "Couldn't read" in load_image_file(str(tmp_path / "missing.jpg"))  # type: ignore[operator]


# --- Telegram album collection + transcript note -------------------------------


def test_album_buffer_collects_all_pictures_once() -> None:
    buf = _AlbumBuffer(delay=0.05)

    async def run() -> list:
        assert buf.add("g1", "a") is True  # first picture: caller schedules collect
        task = asyncio.create_task(buf.collect("g1"))
        await asyncio.sleep(0)
        assert buf.add("g1", "b") is False  # later pictures just join
        assert buf.add("g1", "c") is False
        return await task

    assert asyncio.run(run()) == ["a", "b", "c"]
    assert buf.add("g1", "d") is True  # a new album with the same id starts fresh


def test_picture_note_for_transcript() -> None:
    assert _picture_note(1, "what is it?") == "[1 picture] what is it?"
    assert _picture_note(3, "") == "[3 pictures]"


# --- console /image command ---------------------------------------------------


def test_parse_image_command() -> None:
    assert parse_image_command("/image ~/a.jpg what is it?") == ("~/a.jpg", "what is it?")
    assert parse_image_command("/image ~/a.jpg") == ("~/a.jpg", "")
    assert parse_image_command("/image") == ("", "")
    assert parse_image_command("/images foo") is None
    assert parse_image_command("hello") is None
