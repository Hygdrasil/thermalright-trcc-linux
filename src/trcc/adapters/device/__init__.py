"""Device adapters — one class per wire, registered in ``DEVICES`` by wire."""
from __future__ import annotations

from ._base import DEVICES
from . import bulk_lcd as _bulk_lcd  # noqa: F401
from . import hid_lcd as _hid_lcd  # noqa: F401
from . import ly_lcd as _ly_lcd  # noqa: F401
from . import scsi_lcd as _scsi_lcd  # noqa: F401

__all__ = ["DEVICES"]
