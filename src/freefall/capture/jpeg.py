"""JPEG metadata stripping, without decoding or re-encoding the image.

Frames go to cloud models as JPEGs. A JPEG can carry EXIF (camera, software,
time, sometimes location), XMP, ICC profiles and comments next to the
pixels; models need none of them. `strip_metadata` drops every APP1-APP15
and COM segment before the image data and keeps APP0 (JFIF) and the
segments that decode the image. A malformed header is returned unchanged
(decoding it fails elsewhere).
"""
from __future__ import annotations

SOI, SOS, EOI = 0xD8, 0xDA, 0xD9
APP0, APP15, COM = 0xE0, 0xEF, 0xFE


def strip_metadata(jpeg: bytes) -> bytes:
    if len(jpeg) < 4 or jpeg[0] != 0xFF or jpeg[1] != SOI:
        return jpeg
    out = bytearray(jpeg[:2])
    i = 2
    n = len(jpeg)
    dropped = False
    while i + 4 <= n:
        if jpeg[i] != 0xFF:
            return jpeg
        marker = jpeg[i + 1]
        if marker == 0xFF:  # fill byte
            i += 1
            continue
        if marker == SOS or marker == EOI:
            if not dropped:
                return jpeg
            out += jpeg[i:]
            return bytes(out)
        length = int.from_bytes(jpeg[i + 2:i + 4], "big")
        end = i + 2 + length
        if length < 2 or end > n:
            return jpeg
        if (APP0 < marker <= APP15) or marker == COM:
            dropped = True
        else:
            out += jpeg[i:end]
        i = end
    return jpeg
