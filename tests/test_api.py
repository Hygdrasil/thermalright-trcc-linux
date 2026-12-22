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
