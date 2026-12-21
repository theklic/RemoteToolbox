"""Picture helpers shared by chat adapters (no optional dependencies).

Adapters accept a picture only after checking its first bytes, not its file name
or the sender's claimed type: the model server decodes it, so anything that is
not a common still-image format is refused up front with a readable reason.
"""

from __future__ import annotations

from pathlib import Path

from ..llm.base import Image

# Largest picture an adapter will accept. Telegram's own bot download limit is 20 MB;
# a phone photo is well under 1 MB, so this only stops oversized files.
MAX_IMAGE_BYTES = 10 * 1024 * 1024

# Most pictures one message may carry (a Telegram album can hold 10).
MAX_IMAGES_PER_MESSAGE = 4

SUPPORTED = "JPEG, PNG, GIF or BMP"


def sniff_mime(data: bytes) -> str | None:
    """The picture format from its first bytes, or None if it isn't one we accept."""
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data.startswith(b"BM"):
        return "image/bmp"
    return None


def to_image(data: bytes) -> Image | str:
    """An :class:`Image`, or a short reason it was refused (to show the user)."""
    if len(data) > MAX_IMAGE_BYTES:
        return f"That picture is too large ({len(data) // (1024 * 1024)} MB; limit 10 MB)."
    mime = sniff_mime(data)
    if mime is None:
        return f"I can only read {SUPPORTED} pictures. Try sending it as a photo."
    return Image(data=data, mime_type=mime)


def load_image_file(path: str) -> Image | str:
    """Read a picture from disk (console adapter), or a reason it can't be used."""
    p = Path(path).expanduser()
    try:
        if p.stat().st_size > MAX_IMAGE_BYTES:
            return f"That picture is too large (limit {MAX_IMAGE_BYTES // (1024 * 1024)} MB)."
        data = p.read_bytes()
    except OSError as exc:
        return f"Couldn't read {p}: {exc.strerror or exc}"
    return to_image(data)
