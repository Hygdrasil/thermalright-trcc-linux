"""Linux plumbing: find attached panels and open their transports.

SCSI panels are driven through ``/dev/sgN`` (SG_IO ioctl); every other wire is
plain USB bulk through libusb (pyusb), or hidapi for the firmware that needs
HID output reports.
"""
from __future__ import annotations

import ctypes
import errno
import logging
import os
from dataclasses import replace
from pathlib import Path
from typing import cast

import usb.util

from ..core.errors import PermissionError_, TransportError
from ..core.logs import per_frame
from ..core.models import DeviceInfo, Wire
from ..core.ports import ScsiTransport, Transport
from ..core.registry import ALL_DEVICES
from .device._pyusb_find import find as usb_find
from .device._pyusb_find import usb_path
from .device.scsi_transport import BaseScsiTransport, CdbResult
from .device.transport import HidApiTransport, PyUsbBulkTransport

log = logging.getLogger(__name__)
frame_log = per_frame(__name__)


_SG_IO = 0x2285
_SG_DXFER_TO_DEV = -2
_SG_DXFER_FROM_DEV = -3
_SENSE_BUF_LEN = 32


class _SgIoHdr(ctypes.Structure):
    """Kernel sg_io_hdr_t — the ioctl argument for SG_IO."""

    _fields_ = [
        ('interface_id', ctypes.c_int),
        ('dxfer_direction', ctypes.c_int),
        ('cmd_len', ctypes.c_ubyte),
        ('mx_sb_len', ctypes.c_ubyte),
        ('iovec_count', ctypes.c_ushort),
        ('dxfer_len', ctypes.c_uint),
        ('dxferp', ctypes.c_void_p),
        ('cmdp', ctypes.c_void_p),
        ('sbp', ctypes.c_void_p),
        ('timeout', ctypes.c_uint),
        ('flags', ctypes.c_uint),
        ('pack_id', ctypes.c_int),
        ('usr_ptr', ctypes.c_void_p),
        ('status', ctypes.c_ubyte),
        ('masked_status', ctypes.c_ubyte),
        ('msg_status', ctypes.c_ubyte),
        ('sb_len_wr', ctypes.c_ubyte),
        ('host_status', ctypes.c_ushort),
        ('driver_status', ctypes.c_ushort),
        ('resid', ctypes.c_int),
        ('duration', ctypes.c_uint),
        ('info', ctypes.c_uint),
    ]


_SG_HDR_SIZE = ctypes.sizeof(_SgIoHdr)

#: Host byte the kernel completes SG_IO with once the device is being removed
#: or has been offlined (scsi_lib.c, usb-storage scsiglue.c, uas.c).  The
#: ioctl itself returns 0 and ``status`` stays 0.
_DID_NO_CONNECT = 0x01
#: ``info`` bit the kernel sets when status, host or driver byte reports any
#: error (sg.h SG_INFO_OK_MASK).
_SG_INFO_OK_MASK = 0x1


def _sg_result(hdr: _SgIoHdr, data: bytes = b"") -> CdbResult:
    """What a completed SG_IO did, read off its header -- no policy here.

    ``status`` alone was tested once, and a removed or offlined panel
    completes with ``status`` 0 and ``host_status`` DID_NO_CONNECT -- so every
    frame to a dead panel counted as SENT and the panel stayed "connected"
    (#254).  That one is ``gone``.  SCSI status GOOD with any other host error
    is how the panel answers its handshake poll: host=7 (DID_ERROR) every time,
    reply delivered (#301) -- so the delivered *data* rides along, and
    ``BaseScsiTransport`` keeps it.
    """
    if hdr.host_status == _DID_NO_CONNECT:
        frame_log.debug("_sg_result: DID_NO_CONNECT")
        return CdbResult(ok=False, gone=True, detail="DID_NO_CONNECT")
    if not hdr.info & _SG_INFO_OK_MASK:
        return CdbResult(ok=True, data=data)     # the per-frame path: no log
    frame_log.debug("_sg_result: status=%d host=%d driver=%d info=%#x data=%d",
                    hdr.status, hdr.host_status, hdr.driver_status, hdr.info,
                    len(data))
    if hdr.status == 0 and data:
        return CdbResult(ok=False, data=data,
                         detail=f"SCSI status GOOD and host={hdr.host_status}")
    return CdbResult(ok=False, detail=(
        f"status={hdr.status} host={hdr.host_status} "
        f"driver={hdr.driver_status} info={hdr.info:#x}"))


def _resolve_scsi_path(vid: int, pid: int,
                       unit: str = "") -> str | None:
    """Walk sysfs to find /dev/sgN for a given VID:PID.

    *unit* restricts the search to the device in one USB port, so two
    identical coolers do not both resolve to the first one's node (#287).

    Pass 1: /sys/class/scsi_generic/sgN  (kernel `sg` module loaded)
    Pass 2: /sys/block/sdN               (sg not loaded — block fallback)

    Returns the absolute /dev path, or None if no match.
    """
    log.debug("_resolve_scsi_path: %04x:%04x", vid, pid)
    for base, name_prefix in (("/sys/class/scsi_generic", "sg"),
                              ("/sys/block", "sd")):
        base_path = Path(base)
        if not base_path.exists():
            continue
        for entry in base_path.iterdir():
            if not entry.name.startswith(name_prefix):
                continue
            sysfs_device = entry / "device"
            if not sysfs_device.exists():
                continue
            found, usb_dir = _walk_sysfs_for_vid_pid(sysfs_device)
            if found == (vid, pid) and (not unit or usb_dir == unit):
                if name_prefix == "sd":
                    log.info("sg module not loaded — using block device /dev/%s",
                             entry.name)
                return f"/dev/{entry.name}"
    return None


def _walk_sysfs_for_vid_pid(
    start: Path,
) -> tuple[tuple[int, int] | None, str]:
    """``((vid, pid), usb_dir)`` for the USB device this node hangs off.

    The second value is the ancestor directory's NAME, and it is free: the
    kernel names a USB device directory by its topology — ``1-13.4`` — which
    is character-for-character what :func:`usb_path` builds from PyUSB's
    ``bus`` and ``port_numbers``.  That is why the format was chosen there
    rather than invented, and it is what lets SCSI pick a specific unit
    (#287) without a second lookup or a second identity scheme.

    VERIFIED on the dev box: ``/sys/bus/usb/devices/1-13.4`` holds
    ``idVendor=0402``, and ``sg0``'s device link resolves through
    ``…/usb1/1-13/1-13.4/…``.

    ``(None, "")`` when no USB ancestor is found within ten levels.
    """
    log.debug("_walk_sysfs_for_vid_pid: start=%s", start)
    path = Path(start).resolve()
    for _ in range(10):
        path = path.parent
        vid_file = path / "idVendor"
        pid_file = path / "idProduct"
        if vid_file.exists() and pid_file.exists():
            try:
                return ((int(vid_file.read_text().strip(), 16),
                         int(pid_file.read_text().strip(), 16)), path.name)
            except (OSError, ValueError):
                return (None, "")
    return (None, "")


class LinuxScsiTransport(BaseScsiTransport):
    """SCSI over /dev/sgN: one SG_IO ioctl per CDB.

    The kernel bundles CDB, data phase and status in that one call.  Write
    buffers are cached by data length, so the per-frame path is memmoves and
    one ioctl -- no Python-side allocation.  Everything else (logging, the
    failure policy, open/close) is ``BaseScsiTransport``'s.
    """

    def __init__(self, device_path: str) -> None:
        self._fd: int | None = None
        # /dev/sd* is the root-only block fallback used when the sg module
        # isn't loaded; it takes neither the advisory claim nor the sg hint.
        self._is_block = device_path.startswith("/dev/sd")
        # Cache for _send: {data_len: (cdb_buf, data_buf, sense_buf, hdr, ioctl_buf)}
        self._write_bufs: dict[int, tuple] = {}
        log.debug("LinuxScsiTransport.__init__: %s block=%s", device_path,
                  self._is_block)
        super().__init__(device_path)

    def _open_handle(self) -> bool:
        log.debug("LinuxScsiTransport._open_handle: %s", self._path)
        try:
            self._fd = os.open(self._path, os.O_RDWR | os.O_NONBLOCK)
        except OSError as e:
            log.error("LinuxScsiTransport: open failed for %s: %s", self._path, e)
            if e.errno == errno.EACCES:
                # A resolved-but-unreadable node almost always means setup was
                # never run: the /dev/sd* block fallback is root-only (the udev
                # 0666 rule only covers scsi_generic), and even /dev/sg* is
                # root-only until the setup rule lands.  Name the remediation
                # instead of a bare EACCES.  (#217)
                detail = ("this is a root-only block node (the sg kernel module "
                          "isn't loaded) — " if self._is_block else "")
                hint = (f"permission denied on {self._path} — {detail}install "
                        "the udev rule (packaging/udev/70-trcc-lcd.rules) and "
                        "load the sg module (packaging/modprobe/trcc-sg.conf), "
                        "or run as root")
                log.warning("LinuxScsiTransport: %s", hint)
                # Raised, like the bulk and HID transports: a plain False read
                # as "not answering yet", so a panel nobody may open was retried
                # for as long as TRCC ran, and the connect lost the hint.
                raise PermissionError_(hint) from e
            return False
        return True

    def _close_handle(self) -> None:
        log.debug("LinuxScsiTransport._close_handle: fd=%s", self._fd)
        fd, self._fd = self._fd, None
        self._write_bufs.clear()
        if fd is not None:
            os.close(fd)

    def _claim(self) -> bool:
        """Take the advisory whole-device lock, or refuse the open.

        SCSI generic has NO kernel-level exclusion: two processes can each
        ``os.open`` /dev/sgN and both write frames, which interleave with no
        error and nothing logged (measured on real hardware).  ``flock`` is
        advisory, so only other TRCC processes are excluded -- smartctl,
        lsblk, udisks and automounters open the node exactly as before -- and
        the kernel releases it when the fd closes OR the process dies, so a
        crash leaves nothing to clean up.

        Block nodes are skipped: the /dev/sd* fallback is root-only and its
        locking interacts with the kernel's mount claiming, which is not
        verified.  A lock error that isn't "busy" degrades to today's
        behaviour rather than failing a device we could otherwise drive.
        """
        log.debug("_claim: fd=%s path=%s is_block=%s",
                  self._fd, self._path, self._is_block)
        if self._is_block:
            log.info("_claim: %s is a block node — advisory claim skipped",
                     self._path)
            return True
        import fcntl  # Linux-only stdlib -- lazy so linux.py imports on Windows (#166)
        try:
            fcntl.flock(cast(int, self._fd), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            if e.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                log.warning(
                    "LinuxScsiTransport: %s is already claimed by another TRCC "
                    "process (GUI, daemon or CLI) — refusing to open it.  Two "
                    "owners interleave frames on this wire, so close the other "
                    "one, or run `trcc kill` if a daemon holds it.", self._path,
                )
                return False
            log.warning(
                "LinuxScsiTransport: flock unavailable on %s (%s) — continuing "
                "WITHOUT the single-owner guard", self._path, e,
            )
            return True
        log.info("LinuxScsiTransport: claimed %s (advisory flock)", self._path)
        return True

    def _release(self) -> None:
        """Nothing to do: the kernel drops the flock when the fd closes."""
        log.debug("LinuxScsiTransport._release: the fd close releases the flock")

    def _send(self, cdb: bytes, data: bytes, timeout_ms: int) -> CdbResult:
        """CDB + data-out through the cached buffers and one SG_IO.  Logs only
        on the first CDB of a size: it runs four times per frame."""
        bufs = self._write_bufs.get(len(data))
        if bufs is None:
            frame_log.debug("LinuxScsiTransport._send: new size %d", len(data))
            bufs = self._alloc_write_bufs(len(cdb), len(data))
            self._write_bufs[len(data)] = bufs
        cdb_buf, data_buf, _sense, hdr, ioctl_buf = bufs

        ctypes.memmove(cdb_buf, cdb, len(cdb))
        if data:
            ctypes.memmove(data_buf, data, len(data))
        hdr.timeout = timeout_ms
        ctypes.memmove(ioctl_buf, ctypes.addressof(hdr), _SG_HDR_SIZE)
        import fcntl  # Linux-only stdlib — lazy so linux.py imports on Windows (#166)
        fcntl.ioctl(cast(int, self._fd), _SG_IO, ioctl_buf)  # open: the base checked
        ctypes.memmove(ctypes.addressof(hdr), ioctl_buf, _SG_HDR_SIZE)
        return _sg_result(hdr)

    def _read(self, cdb: bytes, length: int, timeout_ms: int) -> CdbResult:
        """CDB + data-in, one SG_IO.  Not cached: reads happen only at
        handshake/poll, not per frame."""
        log.debug("LinuxScsiTransport._read: length=%d", length)
        cdb_buf = (ctypes.c_ubyte * len(cdb)).from_buffer_copy(cdb)
        data_buf = (ctypes.c_ubyte * length)()
        sense_buf = (ctypes.c_ubyte * _SENSE_BUF_LEN)()

        hdr = _SgIoHdr()
        hdr.interface_id = ord('S')
        hdr.dxfer_direction = _SG_DXFER_FROM_DEV
        hdr.cmd_len = len(cdb)
        hdr.mx_sb_len = _SENSE_BUF_LEN
        hdr.dxfer_len = length
        hdr.dxferp = ctypes.addressof(data_buf)
        hdr.cmdp = ctypes.addressof(cdb_buf)
        hdr.sbp = ctypes.addressof(sense_buf)
        hdr.timeout = timeout_ms

        ioctl_buf = ctypes.create_string_buffer(_SG_HDR_SIZE)
        ctypes.memmove(ioctl_buf, ctypes.addressof(hdr), _SG_HDR_SIZE)
        import fcntl  # Linux-only stdlib — lazy so linux.py imports on Windows (#166)
        fcntl.ioctl(cast(int, self._fd), _SG_IO, ioctl_buf)  # open: the base checked
        ctypes.memmove(ctypes.addressof(hdr), ioctl_buf, _SG_HDR_SIZE)

        actual = length - hdr.resid
        delivered = bytes(data_buf[:actual]) if 0 < actual <= length else b""
        return _sg_result(hdr, delivered)

    def _alloc_write_bufs(self, cdb_len: int, data_len: int) -> tuple:
        """Build a (cdb, data, sense, hdr, ioctl) buffer set for one size class."""
        log.debug("_alloc_write_bufs: cdb_len=%s data_len=%s", cdb_len, data_len)
        cdb_buf = (ctypes.c_ubyte * cdb_len)()
        data_buf = (ctypes.c_ubyte * data_len)()
        sense_buf = (ctypes.c_ubyte * _SENSE_BUF_LEN)()
        hdr = _SgIoHdr()
        hdr.interface_id = ord('S')
        hdr.dxfer_direction = _SG_DXFER_TO_DEV
        hdr.cmd_len = cdb_len
        hdr.mx_sb_len = _SENSE_BUF_LEN
        hdr.dxfer_len = data_len
        hdr.dxferp = ctypes.addressof(data_buf)
        hdr.cmdp = ctypes.addressof(cdb_buf)
        hdr.sbp = ctypes.addressof(sense_buf)
        ioctl_buf = ctypes.create_string_buffer(_SG_HDR_SIZE)
        return (cdb_buf, data_buf, sense_buf, hdr, ioctl_buf)


# =========================================================================
# Open + scan
# =========================================================================


def _read_serial(dev) -> str:
    """The device's serial string, or '' when it has none / will not say."""
    index = getattr(dev, "iSerialNumber", 0)
    if not index:
        return ""
    try:
        return usb.util.get_string(dev, index) or ""
    except Exception:      # pyusb raises USBError, ValueError, NotImplementedError
        return ""


def _disambiguate(infos: list[DeviceInfo]) -> list[DeviceInfo]:
    """Give each of several identical units its USB port as ``unit``."""
    groups: dict[tuple[int, int], list[DeviceInfo]] = {}
    for info in infos:
        groups.setdefault((info.vid, info.pid), []).append(info)
    out: list[DeviceInfo] = []
    for (vid, pid), units in groups.items():
        if len(units) == 1 or any(u.path is None for u in units):
            if len(units) > 1:
                log.warning("%d units of %04x:%04x and no USB port to tell "
                            "them apart; only one is usable", len(units), vid, pid)
            out.extend(units)
        else:
            out.extend(replace(u, unit=u.path or "") for u in units)
    return out


def scan_devices() -> list[DeviceInfo]:
    """Every supported panel currently on the USB bus."""
    found: list[DeviceInfo] = []
    for (vid, pid) in ALL_DEVICES:
        for dev in (usb_find(find_all=True, idVendor=vid, idProduct=pid) or []):
            found.append(DeviceInfo(
                vid=vid, pid=pid, serial=_read_serial(dev) or None,
                bcd_device=int(getattr(dev, "bcdDevice", 0) or 0),
                path=usb_path(dev)))
    log.info("scan_devices: %d device(s)", len(found))
    return _disambiguate(found)


def open_transport(wire: Wire, vid: int, pid: int, serial: str | None = None,
                   unit: str = "", *, hid_reports: bool = False,
                   report_id: int = 0x00) -> Transport:
    """An unopened transport for *wire*."""
    if hid_reports:
        return HidApiTransport(vid, pid, serial, unit, report_id=report_id)
    if wire is Wire.SCSI:
        path = _resolve_scsi_path(vid, pid, unit)
        if path is None:
            raise TransportError(
                f"No SCSI device node found for {vid:04x}:{pid:04x} - check "
                "that the device is attached and the sg kernel module is loaded")
        return LinuxScsiTransport(path)
    return PyUsbBulkTransport(vid, pid, serial, unit)


PERMISSION_HINT = ("permission denied - install packaging/udev/70-trcc-lcd.rules "
                   "(then replug the device) or run as root")
