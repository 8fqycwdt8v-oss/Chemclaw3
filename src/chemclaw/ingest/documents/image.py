"""Recognise an uploaded PNG or JPEG by its bytes, reading only its header.

An image upload is kept as bytes for the structure reader rather than parsed, so nothing here
decodes pixels: the signature says which format it is and the header says its size, which is all
the listing shows. The bytes, not the filename, decide what an upload is. Pure standard library,
so it is safe in the chat pod.
"""

import struct
from dataclasses import dataclass

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_JPEG_SIGNATURE = b"\xff\xd8\xff"
# JPEG start-of-frame markers, which carry the pixel size; C4 (Huffman table), C8 (reserved) and
# CC (arithmetic coding conditioning) share the range but are not frames.
_JPEG_FRAMES = frozenset(range(0xC0, 0xD0)) - {0xC4, 0xC8, 0xCC}
# Markers that stand alone, with no length field: TEM and the restart markers.
_JPEG_STANDALONE = frozenset({0x01, *range(0xD0, 0xD8)})
_JPEG_START_OF_SCAN = 0xDA


class ImageHeaderError(ValueError):
    """The bytes start like a PNG or JPEG but no readable header follows."""


@dataclass(frozen=True)
class ImageHeader:
    """What the header of an accepted picture says: its content type and its size in pixels."""

    content_type: str
    width: int
    height: int


def read_image_header(raw: bytes) -> ImageHeader | None:
    """The PNG or JPEG header of `raw`, or `None` when `raw` is neither format.

    Raises:
        ImageHeaderError: `raw` carries a PNG or JPEG signature but a truncated or malformed header,
            or a size of zero pixels.
    """
    if raw.startswith(_PNG_SIGNATURE):
        header = _png_header(raw)
    elif raw.startswith(_JPEG_SIGNATURE):
        header = _jpeg_header(raw)
    else:
        return None
    if header.width <= 0 or header.height <= 0:
        raise ImageHeaderError(f"the image header gives {header.width} x {header.height} pixels")
    return header


def _png_header(raw: bytes) -> ImageHeader:
    """The size from a PNG's first chunk, which the format requires to be `IHDR`."""
    if len(raw) < 24 or raw[12:16] != b"IHDR":
        raise ImageHeaderError("the PNG has no image header (IHDR) where the format requires one")
    width, height = struct.unpack(">II", raw[16:24])
    return ImageHeader(content_type="image/png", width=width, height=height)


def _jpeg_header(raw: bytes) -> ImageHeader:
    """The size from a JPEG's start-of-frame segment, found by walking the segments before it."""
    at = 2
    while at + 4 <= len(raw):
        if raw[at] != 0xFF:
            raise ImageHeaderError("the JPEG's segments do not follow one another")
        marker = raw[at + 1]
        if marker == 0xFF:  # a fill byte before a marker
            at += 1
            continue
        if marker in _JPEG_STANDALONE:
            at += 2
            continue
        if marker == _JPEG_START_OF_SCAN:
            break
        (length,) = struct.unpack(">H", raw[at + 2 : at + 4])
        if length < 2:
            raise ImageHeaderError("the JPEG has a segment of impossible length")
        if marker in _JPEG_FRAMES:
            if at + 9 > len(raw):
                break
            height, width = struct.unpack(">HH", raw[at + 5 : at + 9])
            return ImageHeader(content_type="image/jpeg", width=width, height=height)
        at += 2 + length
    raise ImageHeaderError("the JPEG has no frame header (SOF) giving its size")
