"""Image -> wire payload, with Pillow (no Qt).

Mirrors what the full app does for a single still image at orientation 0:
fit the picture to the panel's canvas, rotate it by the panel's wire angle,
apply the hardware-mount baseline, then encode JPEG or RGB565 per the profile.
"""
from __future__ import annotations

import io
import logging
from pathlib import Path
from typing import Union

from PIL import Image

from .core._frames import pad_rows
from .core.errors import TrccError
from .core.models import oriented_resolution
from .core.protocol import DeviceProfile, wire_angle

log = logging.getLogger(__name__)

ImageSource = Union[str, Path, Image.Image]

_JPEG_ATTEMPTS = (95, 85, 75, 60, 45, 30)


def load(source: ImageSource) -> Image.Image:
    """Open *source* as an opaque RGB image (transparency is flattened onto black)."""
    if isinstance(source, Image.Image):
        img = source
    else:
        try:
            img = Image.open(source)
            img.load()
        except (OSError, ValueError) as e:
            raise TrccError(f"Failed to load image: {source}: {e}") from e
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        flat = Image.new("RGB", rgba.size, (0, 0, 0))
        flat.paste(rgba, mask=rgba.getchannel("A"))
        return flat
    return img.convert("RGB")


def fit(img: Image.Image, size: tuple[int, int]) -> Image.Image:
    """Stretch to *size* (the app's default fit: no aspect preservation)."""
    if img.size == size:
        return img
    return img.resize(size, Image.Resampling.LANCZOS)


def rotate_cw(img: Image.Image, degrees: int) -> Image.Image:
    """Rotate clockwise by a multiple of 90 degrees (Qt's rotate direction)."""
    degrees %= 360
    if degrees == 0:
        return img
    ops = {90: Image.Transpose.ROTATE_270,
           180: Image.Transpose.ROTATE_180,
           270: Image.Transpose.ROTATE_90}
    if degrees not in ops:
        raise TrccError(f"unsupported wire rotation: {degrees} degrees")
    return img.transpose(ops[degrees])


def rgb565(img: Image.Image, byte_order: str = "<") -> bytes:
    """RGB image -> RGB565 bytes, 2 per pixel, in *byte_order* (``<`` or ``>``)."""
    import numpy as np

    px = np.asarray(img.convert("RGB"), dtype=np.uint16)
    packed = ((px[..., 0] & 0xF8) << 8) | ((px[..., 1] & 0xFC) << 3) | (px[..., 2] >> 3)
    data = packed.astype("<u2" if byte_order == "<" else ">u2").tobytes()
    return data


def jpeg(img: Image.Image, max_size: int = 0, quality: int = 95) -> bytes:
    """JPEG bytes, lowering quality until the frame fits *max_size* (0 = no cap)."""
    data = b""
    qualities = [quality] + [q for q in _JPEG_ATTEMPTS if q < quality]
    for q in qualities:
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=q, subsampling=0)
        data = buf.getvalue()
        if not max_size or len(data) <= max_size:
            return data
    log.warning("jpeg: %d bytes exceeds target %d even at the lowest quality",
                len(data), max_size)
    return data


def canvas(profile: DeviceProfile, rotation: int) -> tuple[int, int]:
    """The upright size a picture is fitted to at a user *rotation*.

    Portrait (90/270) swaps width and height; a non-square "rotate" panel uses
    its portrait spelling (short side first), exactly as the original app does.
    """
    w, h = profile.resolution
    if profile.rotate and w != h and rotation in (90, 270):
        return (min(w, h), max(w, h))
    return oriented_resolution((w, h), rotation)


def encode_payload(source: ImageSource, profile: DeviceProfile,
                   rotation: int = 0) -> bytes:
    """The exact payload a ``Device.send`` wants for *source* on *profile*.

    *rotation* (0/90/180/270) turns the picture clockwise as the viewer sees
    it: the picture is fitted upright to :func:`canvas`, then the panel's wire
    angle for that rotation is applied.
    """
    img = fit(load(source), canvas(profile, rotation))
    img = rotate_cw(img, wire_angle(profile, rotation, False))
    if profile.encode_baseline:
        img = rotate_cw(img, profile.encode_baseline)
    if profile.jpeg:
        return jpeg(img, max_size=profile.max_frame_bytes)
    width = img.size[0]
    return pad_rows(rgb565(img, profile.byte_order), width * 2,
                    profile.wire_row_px * 2)


def encode_boot_frame(source: ImageSource, profile: DeviceProfile,
                      rotation: int = 0) -> bytes:
    """One flash-stored frame: always RGB565 at the panel's resolution.

    Rotated like :func:`encode_payload`, but without the JPEG / hardware-mount
    steps (the original skips them for flash frames too).
    """
    img = fit(load(source), canvas(profile, rotation))
    img = rotate_cw(img, wire_angle(profile, rotation, False))
    return rgb565(img, profile.byte_order)
