"""Frames lose EXIF, XMP, ICC and comments before any model sees them."""
from io import BytesIO

from PIL import Image

from freefall.capture.jpeg import strip_metadata


def jpeg(**save):
    im = Image.new("RGB", (32, 16), "teal")
    buf = BytesIO()
    im.save(buf, "JPEG", **save)
    return buf.getvalue()


def test_exif_icc_and_comments_are_dropped_and_pixels_kept():
    exif = Image.Exif()
    exif[0x0131] = "SecretCamApp 1.0"  # Software
    exif[0x010F] = "Maker"
    raw = jpeg(exif=exif.tobytes(), icc_profile=b"\0" * 200, comment=b"made by someone")
    assert b"SecretCamApp" in raw and b"made by someone" in raw
    clean = strip_metadata(raw)
    assert b"SecretCamApp" not in clean and b"made by someone" not in clean and b"\0" * 200 not in clean
    with Image.open(BytesIO(clean)) as a, Image.open(BytesIO(raw)) as b:
        assert a.size == b.size and a.tobytes() == b.tobytes()
        assert not a.getexif() and "icc_profile" not in a.info


def test_plain_and_malformed_input_pass_through():
    plain = jpeg()
    assert strip_metadata(plain) == plain
    for bad in (b"", b"\xff\xd8", b"not a jpeg", plain[:10]):
        assert strip_metadata(bad) == bad
