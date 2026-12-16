# hydroshift-lcd

Linux tools and reverse-engineering documentation for the
**LIAN LI HYDROSHIFT LCD 360SW** AIO cooler screen (USB `0416:7398`;
Galahad II LCD/Vision and HydroShift RGB/TL use the same protocol).

Docs are provided in **English** and **Russian** (`*.en.md` / `*.ru.md`).

![HydroShift LCD on the test rig, running this headless monitor](media/nserv-rig.webp)

## What's here

| Path | Content |
|---|---|
| [`docs/PROTOCOL.*.md`](docs/PROTOCOL.en.md) | Full USB HID protocol: channels, commands, init sequence, brightness, recovery |
| [`docs/FIRMWARE_NOTES.*.md`](docs/FIRMWARE_NOTES.en.md) | Firmware internals: image structure, handler map, display pipeline (0.7 & 1.3), upgrade protocol |
| [`docs/CLIENTS.*.md`](docs/CLIENTS.en.md) | What lian-li-linux / whyLIAN / native L-Connect do, vendor differences, client↔firmware map |
| [`firmware/FIRMWARES.*.md`](firmware/FIRMWARES.en.md) | Official download links + SHA-256 for firmware 0.6/0.7/1.2/1.3 (no binaries) |
| [`tools/aio_lcd.py`](tools/aio_lcd.py) | Single-file tool: status, static JPEG, H.264 stream, headless monitor |
| [`tools/aio_vendor.py`](tools/aio_vendor.py) | Reproduces the native L-Connect streaming scenario (reference) |
| [`tools/aio_fw.py`](tools/aio_fw.py) | Firmware verify / status / flash **from Linux** (incl. downgrade) |

## Headless monitor service

`systemd/aio-lcd-monitor.service` — a ready example unit for the scheme
we run in production: one standalone H.264 keyframe every 2 s, nothing in
between (panel holds the last frame; ~0.7% of one CPU core). See the file
for install instructions and firmware notes.

## Quick start

```bash
pip install hid pillow          # system: hidapi

python3 tools/aio_lcd.py info          # pump rpm, temp, firmware string
python3 tools/aio_lcd.py jpeg img.jpg  # show a static image
python3 tools/aio_lcd.py monitor h264 --refresh 2 --burst 1
                                       # headless monitor: one standalone
                                       # keyframe every 2 s, then silence
sudo python3 tools/aio_fw.py flash fw0.7.bin --yes   # firmware downgrade
```

The tools follow the canonical lian-li-linux init sequence (open → 10 s
pause → firmware → handshake → background reader → mode=1). Requires
`ffmpeg` for H.264 modes.

## Key findings (full details in the docs; symptoms & fixes in
[TROUBLESHOOTING](docs/TROUBLESHOOTING.en.md))

- **No vendor spec exists.** Everything was reverse-engineered from
  firmware disassembly (ARM, unsigned images — only a header magic is
  checked) and cross-checked with three client implementations.
- **Brightness only works via the separate LcdSetting packet (mode=4)**;
  the mode=1 packet ignores it. This is why the brightness slider in
  L-Connect misbehaves for many users.
- **The H.264 decoder accepts baseline profile only**; main profile
  streams are received but the picture freezes.
- **The panel animates by itself.** The screen jitters/oscillates even
  with zero host traffic (verified with the host tool fully stopped) —
  no host software can fix that part.
- **The static-image "cross-fade wave" is firmware-version dependent:**
  present on 1.2/1.3, absent on freshly flashed 0.7. Downgrade works —
  the device does not check version numbers, only the image header magic.
- The reset command (0x8E) only answers on firmware ≥ 1.2.
- The C channel (512-byte reports) breaks on this family ("firmware
  mishandles 512-byte HID frames"); the vendor nevertheless uses it for
  H.264 on fw ≥ 1.2.

## Method

- USB HID traffic analysis of reference clients (whyLIAN, lian-li-linux),
  decompiled native L-Connect 3 v2.2.1 (.NET → C#).
- Firmware images disassembled (Capstone, ARM); 22 key functions aligned
  and diffed across versions 0.7/1.2/1.3.
- Every non-obvious claim above was verified on real hardware (photos of
  the screen, power-cycle tests, firmware up/downgrade cycles).

## Disclaimer

Firmware images are property of Lian Li; this repository redistributes the
official vendor binaries alongside the official CDN links (SHA-256
verified). Flashing third-party or modified firmware can brick your
device — you do this at your own risk.
The protocol documentation is based on reverse engineering, not on
official documentation; errors are possible.

## Language

Every document exists in English (`*.en.md`) and Russian (`*.ru.md`).
The tools' messages are English; code comments are mixed English/Russian.
