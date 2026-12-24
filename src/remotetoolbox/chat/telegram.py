"""Telegram adapter — the primary way to use RemoteToolbox remotely.

Requires the ``telegram`` extra::

    pip install -e ".[telegram]"

ACCESS CONTROL: only user IDs in ``chat.telegram.allowed_users`` (from
``RTB_ALLOWED_USERS``) may interact. An empty allowlist means *nobody* — a safe
default so a freshly-started bot isn't open to the world. See docs/SECURITY.md.

PICTURES: photos and image files (with or without a caption) are passed to the
model as :class:`~remotetoolbox.llm.base.Image`. Telegram delivers each picture of
an album as its own update sharing a ``media_group_id``, so album pictures are
collected for a moment and answered together, once.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from .. import messaging
from ..config import TelegramConfig
from ..llm.base import Image
from .base import Assemble, ChatAdapter
from .images import MAX_IMAGE_BYTES, MAX_IMAGES_PER_MESSAGE, to_image
from .transcript import TranscriptLog

log = logging.getLogger(__name__)

# Telegram rejects messages longer than this many characters.
_TELEGRAM_LIMIT = 4096


def _chunks(text: str, limit: int = _TELEGRAM_LIMIT) -> list[str]:
    """Split ``text`` into Telegram-sized pieces, preferring newline boundaries.

    Empty text yields no chunks (Telegram rejects empty messages). When a split
    falls on a newline that newline is consumed; hard splits keep every character.
    """
    if not text:
        return []
    parts: list[str] = []
    rest = text
    while len(rest) > limit:
        cut = rest.rfind("\n", 0, limit)
        if cut <= 0:  # no newline in range — hard split
            parts.append(rest[:limit])
            rest = rest[limit:]
        else:
            parts.append(rest[:cut])
            rest = rest[cut + 1:]  # drop the newline we split on
    if rest:
        parts.append(rest)
    return parts


# What the model is asked when a picture arrives with no caption.
_DEFAULT_PICTURE_PROMPT = "What's in this picture?"


class _AlbumBuffer:
    """Collect the pictures of one Telegram album (same ``media_group_id``).

    The first picture of an album returns True from :meth:`add`; the caller then
    schedules :meth:`collect`, which waits ``delay`` seconds for the rest to
    arrive and returns them all. Later pictures of the album just join the list.
    """

    def __init__(self, delay: float = 1.5) -> None:
        self.delay = delay
        self._groups: dict[str, list[Any]] = {}

    def add(self, group_id: str, item: Any) -> bool:
        first = group_id not in self._groups
        self._groups.setdefault(group_id, []).append(item)
        return first

    async def collect(self, group_id: str) -> list[Any]:
        await asyncio.sleep(self.delay)
        return self._groups.pop(group_id, [])


def _picture_note(count: int, caption: str) -> str:
    """How a picture message is written to the transcript (never the bytes)."""
    label = "1 picture" if count == 1 else f"{count} pictures"
    return f"[{label}] {caption}".rstrip()


class TelegramAdapter(ChatAdapter):
    def __init__(self, config: TelegramConfig, assemble: Assemble) -> None:
        super().__init__(assemble)
        self.config = config
        if not config.token:
            raise RuntimeError(
                "Telegram adapter selected but TELEGRAM_BOT_TOKEN is empty. "
                "Create a bot via @BotFather and set it in .env."
            )
        # Ordered list (config order) for the default recipient; set for membership.
        self.allowed_ordered = config.allowed_user_ids_ordered
        self.allowed = set(self.allowed_ordered)
        if not self.allowed:
            log.warning(
                "RTB_ALLOWED_USERS is empty: the bot will refuse EVERYONE. "
                "Add your Telegram user ID to talk to it."
            )
        # Per-chat transcript logging (gitignored). Disabled when history_dir is "".
        self.transcript = TranscriptLog(config.history_dir)
        self._albums = _AlbumBuffer()
        if self.transcript.enabled:
            log.info("Logging chat history to %s/ (gitignored).", self.transcript.directory)

    def serve(self) -> None:
        from telegram import Update
        from telegram.ext import (
            ApplicationBuilder,
            CommandHandler,
            ContextTypes,
            MessageHandler,
            filters,
        )

        def _authorized(update: Update) -> bool:
            user = update.effective_user
            return bool(user and user.id in self.allowed)

        async def _post_init(app: object) -> None:
            # Build tools + LLM inside PTB's own event loop.
            self.orchestrator = await self._assemble()

            # Wire outbound messaging so tools can notify() proactively. Sends go
            # through the running bot; default target is the first allowed user.
            async def _send(text: str, to: str) -> None:
                self.transcript.record(to, "out", text)
                for part in _chunks(text):
                    await app.bot.send_message(chat_id=int(to), text=part)  # type: ignore[attr-defined]

            messaging.configure(
                send=_send,
                loop=asyncio.get_running_loop(),
                default_to=self.allowed_ordered[0] if self.allowed_ordered else None,
                orchestrator=self.orchestrator,
            )

        async def _post_shutdown(_app: object) -> None:
            messaging.reset()
            if self.orchestrator is not None:
                await self.orchestrator.aclose()

        async def _send_reply(update: Update, text: str) -> None:
            msg = update.effective_message
            if msg is None:
                return
            for part in _chunks(text):
                await msg.reply_text(part)

        async def _answer(
            update: Update,
            ctx: ContextTypes.DEFAULT_TYPE,
            text: str,
            images: list[Image] | None = None,
            logged_as: str | None = None,
        ) -> None:
            chat = update.effective_chat
            if chat is None or self.orchestrator is None:
                return
            chat_id = str(chat.id)
            user = update.effective_user
            self.transcript.record(
                chat_id, "in", logged_as if logged_as is not None else text,
                user_id=user.id if user else None,
            )
            await ctx.bot.send_chat_action(chat_id=chat.id, action="typing")
            msg = update.effective_message
            sent_at = msg.date.timestamp() if msg and msg.date else None
            reply = await self.orchestrator.handle(chat_id, text, images, sent_at=sent_at)
            self.transcript.record(chat_id, "out", reply)
            await _send_reply(update, reply)

        async def on_message(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
            if not _authorized(update):
                log.warning("Rejected message from unauthorized user %s", update.effective_user)
                await _send_reply(update, "⛔ Not authorized.")
                return
            msg = update.effective_message
            await _answer(update, ctx, (msg.text if msg else None) or "")

        async def _download(ctx: ContextTypes.DEFAULT_TYPE, update: Update) -> Image | str:
            """One picture from a photo or image-file message, or why it was refused."""
            msg = update.effective_message
            if msg is None:
                return "That message had no picture."
            if msg.photo:
                file_id, size = msg.photo[-1].file_id, msg.photo[-1].file_size  # largest size
            elif msg.document:
                file_id, size = msg.document.file_id, msg.document.file_size
            else:
                return "That message had no picture."
            if size and size > MAX_IMAGE_BYTES:
                return f"That picture is too large ({size // (1024 * 1024)} MB; limit 10 MB)."
            try:
                tg_file = await ctx.bot.get_file(file_id)
                data = bytes(await tg_file.download_as_bytearray())
            except Exception as exc:  # noqa: BLE001 - tell the user, don't crash the handler
                log.warning("picture download failed: %s", exc)
                return f"I couldn't download that picture from Telegram ({exc})."
            return to_image(data)

        async def _answer_pictures(
            items: list[tuple[Update, ContextTypes.DEFAULT_TYPE]],
        ) -> None:
            update, ctx = items[0]
            images: list[Image] = []
            problems: list[str] = []
            for item_update, item_ctx in items[:MAX_IMAGES_PER_MESSAGE]:
                got = await _download(item_ctx, item_update)
                if isinstance(got, Image):
                    images.append(got)
                else:
                    problems.append(got)
            if len(items) > MAX_IMAGES_PER_MESSAGE:
                problems.append(
                    f"I only look at the first {MAX_IMAGES_PER_MESSAGE} pictures of an album."
                )
            captions = [m.caption for u, _ in items if (m := u.effective_message) and m.caption]
            caption = captions[0] if captions else ""
            if problems:
                await _send_reply(update, "\n".join(dict.fromkeys(problems)))
            if not images:
                return
            await _answer(
                update, ctx, caption or _DEFAULT_PICTURE_PROMPT, images,
                logged_as=_picture_note(len(images), caption),
            )

        async def on_picture(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
            if not _authorized(update):
                log.warning("Rejected picture from unauthorized user %s", update.effective_user)
                await _send_reply(update, "⛔ Not authorized.")
                return
            msg = update.effective_message
            group = msg.media_group_id if msg else None
            if not group:
                await _answer_pictures([(update, ctx)])
                return

            async def _flush_album(group_id: str) -> None:
                await _answer_pictures(await self._albums.collect(group_id))

            # Return at once so Telegram's next updates (the album's other pictures) arrive;
            # the album is answered once, after a short wait, as a tracked background task.
            if self._albums.add(group, (update, ctx)):
                ctx.application.create_task(_flush_album(group), update=update)

        async def on_reset(update: Update, _ctx: ContextTypes.DEFAULT_TYPE) -> None:
            chat = update.effective_chat
            if not _authorized(update) or self.orchestrator is None or chat is None:
                return
            self.orchestrator.reset(str(chat.id))
            await _send_reply(update, "Conversation cleared.")

        app = (
            ApplicationBuilder()
            .token(self.config.token)
            .post_init(_post_init)
            .post_shutdown(_post_shutdown)
            .build()
        )
        app.add_handler(CommandHandler("reset", on_reset))
        app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_message))
        app.add_handler(MessageHandler(filters.PHOTO | filters.Document.IMAGE, on_picture))

        log.info("Telegram bot starting (polling). Authorized users: %s", self.allowed or "NONE")
        app.run_polling()  # blocks; owns its own event loop
