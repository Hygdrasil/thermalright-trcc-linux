# trcc-min

A stripped-down fork of [thermalright-trcc-linux](https://github.com/Lexonight1/thermalright-trcc-linux)
that does two things for Thermalright LCD coolers on Linux:

```python
import trcc

trcc.list_devices()                      # ['0402:3922']
trcc.send_image("cat.png")               # show an image (path or PIL.Image)
trcc.send_image("cat.png", keep_showing=30)   # keep re-sending for 30 s
trcc.store_default_image("logo.png")     # write the power-up image to the panel's flash
```

Pass `device="0402:3922"` to either function when more than one panel is attached.

* `send_image` stretches the picture to the panel's resolution and writes it over the
  panel's own wire (SCSI, HID, bulk, LY). A panel drops a sent picture once the stream
  stops; use `keep_showing` for a while, or the stored image for good.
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

Upstream is GPL-3.0; so is this.
