"""The public surface: send an image to a panel, store a default image on it.

>>> import trcc
>>> trcc.list_devices()
['0402:3922']
>>> trcc.send_image("cat.png")                 # shown until the next frame / power-off
True
>>> trcc.store_default_image("logo.png")       # written to the panel's flash (SCSI)
1

A panel forgets a sent image after a few seconds without a stream (see
``keep_showing`` on :func:`send_image`); the stored default image is what it
shows by itself after power-up.
"""
from __future__ import annotations

import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager

from . import imaging
from .adapters import linux
from .adapters.device import DEVICES
from .core.errors import DeviceNotFoundError, TrccError, UnsupportedOperationError
from .core.models import DeviceInfo, quirks_for
from .core.ports import Device
from .core.protocol import DEFAULT_PROFILE
from .core.registry import find_product
from .imaging import ImageSource

log = logging.getLogger(__name__)

__all__ = ["list_devices", "send_image", "store_default_image"]


def _lcd_devices() -> list[DeviceInfo]:
    """Scanned panels this package can drive (LCD wires only)."""
    out = []
    for info in linux.scan_devices():
        product = find_product(info.vid, info.pid)
        if product is not None and product.wire in DEVICES:
            out.append(info)
    return out


def list_devices() -> list[str]:
    """Keys (``vid:pid``, plus ``@port`` when twins are attached) of every panel."""
    return [info.key for info in _lcd_devices()]


def _pick(device: str | None) -> DeviceInfo:
    infos = _lcd_devices()
    if not infos:
        raise DeviceNotFoundError("no supported Thermalright LCD found on USB")
    if device is None:
        if len(infos) > 1:
            raise TrccError("several panels attached, pass device=<key> "
                            f"(one of {[i.key for i in infos]})")
        return infos[0]
    for info in infos:
        if device in (info.key, info.key.split("@")[0]):
            return info
    raise DeviceNotFoundError(f"{device!r} not found; attached: {[i.key for i in infos]}")


def _build(info: DeviceInfo, *, hid_reports: bool) -> Device:
    product = find_product(info.vid, info.pid)
    assert product is not None
    transport = linux.open_transport(product.wire, info.vid, info.pid, info.serial,
                                     info.unit, hid_reports=hid_reports)
    dev = DEVICES[product.wire](product, transport)
    dev.set_permission_hint(linux.PERMISSION_HINT)
    dev.set_quirks(quirks_for(info.vid, info.pid, info.bcd_device))
    dev.set_unit(info.unit)
    return dev


@contextmanager
def _connected(device: str | None) -> Iterator[Device]:
    info = _pick(device)
    quirks_hid = quirks_for(info.vid, info.pid, info.bcd_device).hid_reports
    dev = _build(info, hid_reports=False)
    try:
        dev.connect()
    except TrccError:
        dev.disconnect()
        if not quirks_hid:
            raise
        # A firmware that only answers HID output reports: retry on those.
        log.info("connect on the ordinary transport failed; retrying on HID reports")
        dev = _build(info, hid_reports=True)
        dev.connect()
    try:
        yield dev
    finally:
        dev.disconnect()


def send_image(image: ImageSource, device: str | None = None, *,
               keep_showing: float = 0.0) -> bool:
    """Show *image* (path or ``PIL.Image``) on the panel.

    The image is stretched to the panel's resolution.  *device* is a key from
    :func:`list_devices`; omit it when exactly one panel is attached.

    Panels drop a picture once the stream stops (SCSI within ~30 s, bulk/LY
    within ~2-3 s, HID 4.07 sooner).  ``keep_showing=N`` keeps re-sending the
    frame for N seconds; use :func:`store_default_image` for something that
    survives power cycles.  Returns ``True`` if the frame was written.
    """
    with _connected(device) as dev:
        profile = dev.profile or DEFAULT_PROFILE
        payload = imaging.encode_payload(image, profile)
        ok = dev.send(payload)
        deadline = time.monotonic() + keep_showing
        while ok and time.monotonic() < deadline:
            time.sleep(min(dev.keepalive_interval, max(0.0, deadline - time.monotonic())))
            ok = dev.send(payload)
        return ok


def store_default_image(image: ImageSource, device: str | None = None) -> int:
    """Write *image* to the panel's flash as its power-up (boot) picture.

    Supported by SCSI panels at 240x240, 240x320, 320x240 and 320x320 (the
    only geometries the firmware accepts).  Returns the number of frames
    stored (1 on success, 0 when the panel rejected it); raises
    :class:`UnsupportedOperationError` for panels with no flash storage.
    """
    with _connected(device) as dev:
        if not dev.can_boot_animate:
            raise UnsupportedOperationError(
                f"{dev.key}: this panel has no stored-image support "
                "(flash upload exists on SCSI panels only)")
        profile = dev.profile or DEFAULT_PROFILE
        resolution = profile.resolution
        frame = imaging.encode_boot_frame(image, resolution, profile.byte_order)
        stored = dev.send_boot_animation([frame], [10])
        if stored != 1:
            log.warning("store_default_image: panel stored %d of 1 frame", stored)
        return stored
