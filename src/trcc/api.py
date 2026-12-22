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
import threading
import time
from dataclasses import dataclass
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

__all__ = ["DeviceDetails", "Panel", "device_info", "list_devices",
           "open_panel", "send_image", "store_default_image"]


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


def _open(device: str | None) -> Device:
    """Pick, build and connect a device (retrying on HID reports if its firmware needs them)."""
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
    return dev


@contextmanager
def _connected(device: str | None) -> Iterator[Device]:
    dev = _open(device)
    try:
        yield dev
    finally:
        dev.disconnect()


class Panel:
    """A panel held open, which re-sends the current picture so it stays up.

    The panels drop a picture once frames stop arriving, so a one-shot
    :func:`send_image` fades after a few seconds.  Use this for something that
    must stay on screen::

        with trcc.open_panel() as panel:
            panel.send_image("a.png")
            ...
            panel.send_image("b.png")     # the background thread now keeps b up

    Thread-safe: ``send_image`` may be called from any thread.
    """

    def __init__(self, dev: Device, rotation: int = 0) -> None:
        _check_rotation(rotation)
        _check_supported(dev, rotation)
        self._dev = dev
        self._rotation = rotation
        self._lock = threading.Lock()
        self._payload: bytes | None = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._keep_alive, daemon=True,
                                        name=f"trcc-keepalive-{dev.key}")
        self._thread.start()

    @property
    def key(self) -> str:
        return self._dev.key

    def send_image(self, image: ImageSource, rotation: int | None = None) -> bool:
        """Show *image* and keep it showing.  *rotation* overrides the panel's default."""
        rot = self._rotation if rotation is None else rotation
        _check_rotation(rot)
        _check_supported(self._dev, rot)
        payload = imaging.encode_payload(
            image, self._dev.profile or DEFAULT_PROFILE, rot)
        with self._lock:
            ok = self._dev.send(payload)
            if ok:
                self._payload = payload
        return ok

    def _keep_alive(self) -> None:
        while not self._stop.wait(self._dev.keepalive_interval):
            with self._lock:
                if self._payload is None or self._stop.is_set():
                    continue
                try:
                    if not self._dev.send(self._payload):
                        log.warning("%s: keep-alive frame was not delivered",
                                    self._dev.key)
                except TrccError as e:
                    log.warning("%s: keep-alive failed: %s", self._dev.key, e)

    def close(self) -> None:
        """Stop re-sending and release the panel (it shows its last picture for a while, then goes idle)."""
        self._stop.set()
        self._thread.join(timeout=5)
        with self._lock:
            self._dev.disconnect()

    def __enter__(self) -> Panel:
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def open_panel(device: str | None = None, *, rotation: int = 0) -> Panel:
    """Connect to a panel and return a :class:`Panel` (use it as a context manager)."""
    dev = _open(device)
    try:
        return Panel(dev, rotation)
    except Exception:
        dev.disconnect()
        raise


@dataclass(frozen=True)
class DeviceDetails:
    """What a connected panel reports about itself."""
    key: str                         # "vid:pid" (plus "@port" if twins are attached)
    vendor: str
    product: str
    vid: int
    pid: int
    wire: str                        # "scsi" | "hid" | "bulk" | "ly"
    resolution: tuple[int, int]      # pixels the panel reported at handshake
    jpeg: bool                       # frames are sent as JPEG (else RGB565)
    rotations: tuple[int, ...]       # rotations send_image accepts
    stored_image_supported: bool     # store_default_image works on this panel
    serial: str                      # "" if the panel has none
    firmware_bcd: int                # USB bcdDevice, e.g. 0x0407 = firmware 4.07
    pm: int                          # model byte from the handshake (FBL on SCSI)
    sub: int                         # sub-variant byte from the handshake
    port: str | None                 # USB port path, e.g. "1-13.4"


def device_info(device: str | None = None) -> DeviceDetails:
    """Connect to a panel and report what it says about itself.

    Runs the handshake, so this talks to the panel (a second or so on SCSI).
    """
    info = _pick(device)
    with _connected(device) as dev:
        hs = dev.handshake
        profile = dev.profile or DEFAULT_PROFILE
        return DeviceDetails(
            key=dev.key, vendor=dev.info.vendor, product=dev.info.product,
            vid=info.vid, pid=info.pid, wire=dev.info.wire.value,
            resolution=hs.resolution if hs else profile.resolution,
            jpeg=profile.jpeg, rotations=tuple(dev.info.orientations),
            stored_image_supported=dev.can_boot_animate,
            serial=(hs.serial if hs and hs.serial else info.serial) or "",
            firmware_bcd=info.bcd_device,
            pm=hs.pm_byte if hs else 0, sub=hs.sub_byte if hs else 0,
            port=info.path)


def _check_rotation(rotation: int) -> None:
    if isinstance(rotation, bool) or rotation not in (0, 90, 180, 270):
        raise ValueError(f"rotation must be 0, 90, 180 or 270, got {rotation!r}")


def _check_supported(dev: Device, rotation: int) -> None:
    if rotation not in dev.info.orientations:
        raise UnsupportedOperationError(
            f"{dev.key} supports rotations {list(dev.info.orientations)}, "
            f"not {rotation}")


def send_image(image: ImageSource, device: str | None = None, *,
               keep_showing: float = 0.0, rotation: int = 0) -> bool:
    """Show *image* (path or ``PIL.Image``) on the panel.

    The image is stretched to the panel's resolution.  *device* is a key from
    :func:`list_devices`; omit it when exactly one panel is attached.

    Panels drop a picture once the stream stops (SCSI within ~30 s, bulk/LY
    within ~2-3 s, HID 4.07 sooner).  ``keep_showing=N`` keeps re-sending the
    frame for N seconds; use :func:`store_default_image` for something that
    survives power cycles.

    *rotation* turns the picture 0, 90, 180 or 270 degrees clockwise, for a
    panel mounted sideways or upside down (see ``device_info().rotations`` for
    what the panel allows; the picture is rotated in software, the panels have
    no rotate command).  Returns ``True`` if the frame was written.
    """
    _check_rotation(rotation)
    with _connected(device) as dev:
        _check_supported(dev, rotation)
        profile = dev.profile or DEFAULT_PROFILE
        payload = imaging.encode_payload(image, profile, rotation)
        ok = dev.send(payload)
        deadline = time.monotonic() + keep_showing
        while ok and time.monotonic() < deadline:
            time.sleep(min(dev.keepalive_interval, max(0.0, deadline - time.monotonic())))
            ok = dev.send(payload)
        return ok


def store_default_image(image: ImageSource, device: str | None = None, *,
                        rotation: int = 0) -> int:
    """Write *image* to the panel's flash as its power-up (boot) picture.

    Supported by SCSI panels at 240x240, 240x320, 320x240 and 320x320 (the
    only geometries the firmware accepts).  *rotation* (0/90/180/270, clockwise)
    works as in :func:`send_image`.  Returns the number of frames
    stored (1 on success, 0 when the panel rejected it); raises
    :class:`UnsupportedOperationError` for panels with no flash storage.
    """
    _check_rotation(rotation)
    with _connected(device) as dev:
        if not dev.can_boot_animate:
            raise UnsupportedOperationError(
                f"{dev.key}: this panel has no stored-image support "
                "(flash upload exists on SCSI panels only)")
        _check_supported(dev, rotation)
        profile = dev.profile or DEFAULT_PROFILE
        frame = imaging.encode_boot_frame(image, profile, rotation)
        stored = dev.send_boot_animation([frame], [10])
        if stored != 1:
            log.warning("store_default_image: panel stored %d of 1 frame", stored)
        return stored
