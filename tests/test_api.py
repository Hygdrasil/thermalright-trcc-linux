"""End-to-end through the real ScsiLcd adapter, with a scripted SCSI transport."""
from __future__ import annotations

import struct

import pytest
from PIL import Image

import trcc
from trcc import api
from trcc.adapters import linux
from trcc.adapters.device.scsi_transport import BaseScsiTransport, CdbResult
from trcc.core.models import DeviceInfo

FBL_320x320 = 100


class FakeScsi(BaseScsiTransport):
    """Answers the poll with an FBL byte; records every CDB written."""

    def __init__(self, fbl: int = FBL_320x320) -> None:
        super().__init__("/dev/fake")
        self.fbl = fbl
        self.writes: list[tuple[bytes, bytes]] = []

    def _open_handle(self) -> bool:
        return True

    def _close_handle(self) -> None:
        pass

    def _claim(self) -> bool:
        return True

    def _release(self) -> None:
        pass

    def _send(self, cdb, data, timeout_ms):
        self.writes.append((bytes(cdb), bytes(data)))
        return CdbResult(ok=True)

    def _read(self, cdb, length, timeout_ms):
        return CdbResult(ok=True, data=bytes([self.fbl]) + b"\x00" * (length - 1))


@pytest.fixture
def fake(monkeypatch):
    transport = FakeScsi()
    info = DeviceInfo(vid=0x0402, pid=0x3922, path="1-1")
    monkeypatch.setattr(linux, "scan_devices", lambda: [info])
    monkeypatch.setattr(linux, "open_transport", lambda *a, **k: transport)
    monkeypatch.setattr("time.sleep", lambda s: None)
    return transport


def _png(tmp_path, color=(255, 0, 0)):
    path = tmp_path / "x.png"
    Image.new("RGB", (64, 48), color).save(path)
    return path


def _frame_chunks(fake):
    """Frame-data writes only (cmd 0x101F5 + chunk index), not init/poll/anim."""
    return [d for cdb, d in fake.writes
            if struct.unpack("<I", cdb[:4])[0] & 0xFFFFFF == 0x0101F5]


def test_list_devices(fake):
    assert trcc.list_devices() == ["0402:3922"]


def test_send_image_writes_a_full_rgb565_frame(fake, tmp_path):
    assert trcc.send_image(_png(tmp_path)) is True
    frame_chunks = [d for cdb, d in fake.writes if len(d) > 0x1000 and cdb[:4] != b"\xf5\x01\x00\x00"]
    assert sum(len(d) for d in frame_chunks) == 320 * 320 * 2
    # pure red, 320x320, big-endian RGB565 on this panel => 0xF800
    assert frame_chunks[0][:2] == b"\xf8\x00"


def test_store_default_image_uploads_one_compressed_frame(fake, tmp_path):
    assert trcc.store_default_image(_png(tmp_path)) == 1
    anim = [cdb for cdb, _ in fake.writes
            if struct.unpack("<I", cdb[:4])[0] & 0xFFFFFF in (0x0201F5, 0x0301F5)]
    assert len(anim) == 2          # first-frame header + one carousel frame


def test_unknown_device_is_an_error(fake):
    with pytest.raises(trcc.DeviceNotFoundError):
        trcc.send_image("whatever.png", device="dead:beef")


def test_no_device(monkeypatch):
    monkeypatch.setattr(linux, "scan_devices", lambda: [])
    with pytest.raises(trcc.DeviceNotFoundError):
        api.send_image("x.png")


# ── rotation ──────────────────────────────────────────────────────────────

from trcc import imaging  # noqa: E402
from trcc.core.protocol import DeviceProfile  # noqa: E402


def _marked(size=(240, 320)):
    """Black picture with a red pixel block in the top-left corner."""
    img = Image.new("RGB", size, (0, 0, 0))
    img.paste((255, 0, 0), (0, 0, 8, 8))
    return img


def _px(payload: bytes, width: int, x: int, y: int) -> int:
    i = (y * width + x) * 2
    return payload[i] | payload[i + 1] << 8


@pytest.mark.parametrize("profile", [
    DeviceProfile(320, 320), DeviceProfile(320, 240),
    DeviceProfile(640, 480, rotate=True, encode_base=90),
    DeviceProfile(854, 480, rotate=True, widescreen=True, encode_base=270),
])
@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_every_rotation_fills_the_same_buffer(profile, rotation):
    out = imaging.encode_payload(Image.new("RGB", (50, 70), (9, 9, 9)), profile, rotation)
    assert len(out) == profile.width * profile.height * 2


def test_rotation_moves_the_marker_clockwise_on_a_plain_panel():
    p = DeviceProfile(320, 240)             # 320 wide, 240 tall buffer
    red = 0xF800
    # upright: marker stays top-left of the buffer
    up = imaging.encode_payload(_marked((320, 240)), p, 0)
    assert _px(up, 320, 0, 0) == red
    # 180: marker lands bottom-right
    r180 = imaging.encode_payload(_marked((320, 240)), p, 180)
    assert _px(r180, 320, 319, 239) == red and _px(r180, 320, 0, 0) == 0
    # 90: picture is fitted upright to 240x320 (portrait), the wire turns it onto the buffer
    r90 = imaging.encode_payload(_marked((240, 320)), p, 90)
    assert _px(r90, 320, 0, 239) == red and _px(r90, 320, 0, 0) == 0
    r270 = imaging.encode_payload(_marked((240, 320)), p, 270)
    assert _px(r270, 320, 319, 0) == red and _px(r270, 320, 0, 0) == 0


def test_send_image_rotation_is_validated(fake, tmp_path):
    with pytest.raises(ValueError):
        trcc.send_image(_png(tmp_path), rotation=45)
    with pytest.raises(ValueError):
        trcc.send_image(_png(tmp_path), rotation=True)


def test_send_image_with_rotation(fake, tmp_path):
    assert trcc.send_image(_png(tmp_path), rotation=90) is True
    assert sum(len(d) for d in _frame_chunks(fake)) == 320 * 320 * 2


def test_device_info(fake):
    d = trcc.device_info()
    assert (d.key, d.wire, d.resolution, d.pm, d.sub) == ("0402:3922", "scsi", (320, 320), 100, 0)
    assert d.stored_image_supported is True and d.jpeg is False
    assert d.rotations == (0, 90, 180, 270)
    assert d.port == "1-1" and d.vendor and d.product


def test_store_default_image_rotation(fake, tmp_path):
    img = tmp_path / "m.png"
    _marked((320, 320)).save(img)
    assert trcc.store_default_image(img, rotation=180) == 1
    with pytest.raises(ValueError):
        trcc.store_default_image(img, rotation=45)


def test_boot_frame_rotation_matches_send_rotation():
    p = DeviceProfile(320, 240)
    for r in (0, 90, 180, 270):
        src = _marked((240, 320) if r in (90, 270) else (320, 240))
        assert imaging.encode_boot_frame(src, p, r) == imaging.encode_payload(src, p, r)


def test_panel_keeps_resending(fake, tmp_path, monkeypatch):
    import time as _t
    # un-stub sleep for the keep-alive wait (Event.wait is unaffected) but make it quick
    monkeypatch.setattr("trcc.core.ports.device.Device.keepalive_interval", property(lambda self: 0.02))
    with trcc.open_panel(rotation=0) as panel:
        assert panel.key == "0402:3922"
        assert panel.send_image(_png(tmp_path)) is True
        fake.writes.clear()
        deadline = _t.monotonic() + 3
        while len(_frame_chunks(fake)) < 3 and _t.monotonic() < deadline:
            _t.sleep(0.02)
    assert len(_frame_chunks(fake)) >= 3          # the same picture re-sent without a call
    with pytest.raises(ValueError):
        trcc.open_panel(rotation=7)
