"""Smaller copies of frames for the planner's first turn.

Fewer image pixels mean fewer image tokens for the model to read before it
writes its first line. Only used where the image size cannot change what a
coordinate means: the planner writes on the 0-1000 grid, and it also has the
target app's element table to act on by id.
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import replace
from io import BytesIO

from PIL import Image

from ..capture.gate import downscale, encode_jpeg, fit_size
from ..types import Frame

JPEG_QUALITY = 80
_CACHE: "OrderedDict[tuple[int, int, int], Frame]" = OrderedDict()
_CACHE_SIZE = 4


def for_model(frame: Frame, max_edge: int) -> Frame:
    """`frame` with its long edge capped at `max_edge`, or `frame` itself when
    it is already that small or `max_edge` is 0. The same frame bytes give the
    same smaller bytes, so a warm-up request and the real one match exactly
    (and the second call costs nothing)."""
    if max_edge <= 0 or fit_size(frame.width, frame.height, max_edge) == (frame.width, frame.height):
        return frame
    key = (hash(frame.jpeg), len(frame.jpeg), max_edge)
    hit = _CACHE.get(key)
    if hit is not None:
        _CACHE.move_to_end(key)
        return hit
    with Image.open(BytesIO(frame.jpeg)) as im:
        small = downscale(im.convert("RGB"), max_edge)
        jpeg = encode_jpeg(small, JPEG_QUALITY)
    out = replace(frame, jpeg=jpeg, width=small.width, height=small.height,
                  label=(frame.label + " " if frame.label else "") + "(scaled for the model)")
    _CACHE[key] = out
    while len(_CACHE) > _CACHE_SIZE:
        _CACHE.popitem(last=False)
    return out
