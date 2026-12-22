"""trcc-min: send images to, and store a default image on, Thermalright LCDs."""
from .api import DeviceDetails, device_info, list_devices, send_image, store_default_image
from .core.errors import (
    DeviceNotFoundError,
    TrccError,
    UnsupportedOperationError,
)

__version__ = "0.1.0"

__all__ = ["DeviceDetails", "DeviceNotFoundError", "TrccError", "UnsupportedOperationError",
           "device_info", "list_devices", "send_image", "store_default_image"]
