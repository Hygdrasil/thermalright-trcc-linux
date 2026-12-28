# trcc-min

A stripped-down fork of [thermalright-trcc-linux](https://github.com/Lexonight1/thermalright-trcc-linux)
that does two things for Thermalright LCD coolers on Linux:

```python
import trcc

trcc.list_devices()                      # ['0402:3922']
trcc.send_image("cat.png")               # show an image (path or PIL.Image)
trcc.send_image("cat.png", keep_showing=30)   # keep re-sending for 30 s
trcc.send_image("cat.png", rotation=90)  # 0/90/180/270 clockwise, for sideways-mounted panels
with trcc.open_panel() as panel:         # stays open and re-sends, so the picture stays up
    panel.send_image("a.png")
    panel.send_image("b.png", rotation=90)
trcc.device_info()                       # DeviceDetails(key=..., resolution=(320, 320), wire='scsi', ...)
trcc.store_default_image("logo.png", rotation=90)     # write the power-up image to the panel's flash
```

Pass `device="0402:3922"` to either function when more than one panel is attached.

* `send_image` stretches the picture to the panel's resolution and writes it over the
  panel's own wire (SCSI, HID, bulk, LY). A panel drops a sent picture once the stream
  stops; use `keep_showing` for a while, or the stored image for good.
* `open_panel()` holds the panel open and re-sends the current picture in a background
  thread, so it stays on screen for as long as the `Panel` is open (a one-shot
  `send_image` fades after a few seconds). Thread-safe. Closing it lets the panel go idle.
* `rotation` rotates the picture in software (the panels have no rotate command) and only
  accepts what `device_info().rotations` lists. Untested on real hardware: which way a
  given cooler's screen is mounted decides whether 90 or 270 looks right to you.
* `device_info()` runs the handshake and returns a `DeviceDetails`: key, vendor, product,
  wire, resolution, JPEG or RGB565, allowed rotations, whether a stored image is supported,
  serial, firmware (USB bcdDevice), the PM/SUB bytes and the USB port.
* `store_default_image` uploads one frame to flash. This is the SCSI panels'
  boot-animation upload (240x240, 240x320, 320x240, 320x320 only). Other wires raise
  `UnsupportedOperationError`.

Everything else (GUI, CLI, API, themes, sensors, LED control, packaging for other OSes)
was removed. LED devices are not supported. Linux only.

## Install

```
pip install .
sudo cp packaging/udev/70-trcc-lcd.rules /etc/udev/rules.d/
sudo cp packaging/modprobe/trcc-sg.conf /etc/modprobe.d/   # SCSI panels need the sg module
sudo udevadm control --reload && sudo udevadm trigger
```

## Tests

`pytest` (drives the real SCSI adapter through a scripted transport; no hardware needed).
Not verified on real hardware in this fork.

Upstream is GPL-3.0-or-later; so is this. Modified by Kai Winzker, December 2026.
