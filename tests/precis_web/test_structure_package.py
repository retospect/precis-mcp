"""gr504830 — the shareable structure package: ``/se/{slug}/package/{block}.png``
(and ``.svg``) plus ``/structure/{slug}/package.png``. The caption must also
ride in the file's metadata, so a cropped copy still says what it is."""

from __future__ import annotations

import io
import struct
import zlib

import pytest

pytest.importorskip("fastapi")
Image = pytest.importorskip("PIL.Image")


from precis_web.structure_package import with_text_chunks


def _png_chunks(png: bytes) -> list[tuple[bytes, bytes]]:
    out, pos = [], 8
    while pos < len(png):
        (n,) = struct.unpack(">I", png[pos : pos + 4])
        kind, data = png[pos + 4 : pos + 8], png[pos + 8 : pos + 8 + n]
        (crc,) = struct.unpack(">I", png[pos + 8 + n : pos + 12 + n])
        assert crc == zlib.crc32(kind + data)
        out.append((kind, data))
        pos += 12 + n
    return out


def test_text_chunks_land_after_ihdr_and_read_back_as_utf8() -> None:
    buf = io.BytesIO()
    Image.new("RGB", (4, 3), "white").save(buf, format="PNG")
    png = with_text_chunks(buf.getvalue(), {"Title": "Å θ", "Empty": ""})
    kinds = [k for k, _d in _png_chunks(png)]
    assert kinds[:2] == [b"IHDR", b"iTXt"]
    assert kinds.count(b"iTXt") == 1  # empty values are skipped
    img = Image.open(io.BytesIO(png))
    assert img.size == (4, 3)
    assert img.text["Title"] == "Å θ"
    with pytest.raises(ValueError):
        with_text_chunks(b"not a png", {"Title": "x"})
