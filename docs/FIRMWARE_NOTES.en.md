# Firmware notes — inside the HydroShift LCD (pid 7398) firmware

Condensed results of disassembling the official firmware images
(0.6 / 0.7 / 1.2 / 1.3, ARM, ~622–625 KB each). Addresses below are
file offsets = code addresses (little-endian). These are static-analysis
results; items explicitly marked "live-tested" were additionally verified
on real hardware.

## Image structure and upgrade protocol

- Image layout: `u32 @0x6000 = 0x80000`; at `0x80000` — magic
  `78 56 34 12 55 AA AA 55` + build date + version string
  (`N9,01,HS,SQ,HydroShift,V3.0C.013,1.3`).
- **There is no cryptographic signature.** The device checks only the
  header magic and a byte-by-byte copy verification. A modified image with
  the same structure is accepted (machine-made patches are possible).
- Upgrade path (all over B channel): command **0x0B UploadFirmware**
  (chunks of 1013 B, read an input report after each, 10 ms pause; the
  device stages the file into a RAM buffer, 8 MB limit) → command
  **0x0A ActiveFirmware** payload `[01]` → the device checks the magic at
  0x80000, writes the file into its internal FAT (`c:\K_DOWNLOAD\
  HydroShift.bin`, then verified copy to `c:\HydroShift.bin`), then
  reboots. The actual flash write happens in the bootloader window
  (USB 0416:3F0B, ~2 s) during reboot.
- Upgrade error codes (0x0A response payload): 1 = no upload, 3 = magic
  mismatch, 0xA = file open/copy failed, 0xB = copy mismatch.
- `tools/aio_fw.py` reproduces this protocol (verified: 1.3 → 0.7 → 1.2 →
  0.7 → 1.3 → 0.7 cycles on real hardware).

## Files on the internal NAND (FAT)

`d:\bg_jpeg.jpeg` (last static JPEG, shown at cold boot until overwritten),
`d:\AnimeAvi1.avi` (demo AVI), `d:\anime264.264` + `d:\anime264.txt`,
`d:\h264.txt`. A-command **0x8D** deletes all user content files at once
(no per-file deletion).

## Command handler map (from disassembly)

A channel: 0x81 handshake, 0x82/0x84/0x86/0x88 GET-family, 0x83 pump
RGB SET, 0x85 fan RGB SET, 0x8A/0x8B PWM, 0x89 serial, 0x8D delete files,
0x8E reset (responds only on firmware ≥ 1.2).

B channel: 0x0A/0x0B firmware, **0x0C LCDControl**, **0x0D SendH264Frame**,
**0x0E SendJpeg**, 0x17 IsLCDAvailable; 0x0F/0x12/0x13/0x15/0x16 upload
formats exist (vendor GUI references them; hosts normally do not send).

## Display pipeline (both 0.7 and 1.3 mapped)

The MCU runs FreeRTOS. Key objects: media object `0x8047DD20`, UI state
`0x8039C840`, GE (graphics engine) register block `0xB100C800`, scanout
register `0xB100C824`. The decoded frame store is 2 × 0xE1000 bytes
(two half-buffers, 480×480 RGBA).

Simplified flow: B-channel parser → media task → FAVC hardware decoder →
post-processor callback → frame ring (3 slots) → display latch copies a
ring slot into the scanout half-buffer via the GE engine → VSYNC toggles
which half is visible.

Notable nodes (0.7 / 1.3):

| Node | 0.7 | 1.3 |
|---|---|---|
| media task | 0x3C178 | 0x3C3A0 |
| VSYNC (IRQ): rotates ring index, toggles parity bit, raises events | 0x82104 | 0x829C0 |
| display latch (GE copy to scanout half) | 0x78F60 | 0x792B4 |
| frame submitter (UI machine) | 0x78C54 | 0x79060 |
| FAVC post-processor callback | 0x54B24 | 0x54E44 |
| decoder init / table fill | 0x790DC / 0x7923C | 0x79430 / 0x79590 |

Key observations:

- The submitter contains an **explicit frame-skip rule** (0.7 @0x78CB0):
  if the currently shown ring slot equals the next one after the submitted
  index, the frame is deferred to the next tick.
- The VSYNC interrupt toggles a "which half is visible" bit **asynchronously**
  to the copy operations; the copies read that bit without locking
  (a plausible race suspect, not behaviorally proven).
- The indices "submitted/shown" are never reconciled in the code we read —
  the latch keeps re-copying the same frame every tick.
- **Live-tested:** the panel twitches/jitters with ZERO host traffic
  (monitor fully stopped). Whatever the exact node, the animation is
  panel-side; no host software can eliminate it.

## Version differences (the jitter carrier)

- A byte-aligned diff of 22 key functions 0.7 ↔ 1.2 ↔ 1.3 shows:
  1.2 inserted a new event-bit scheme, shifted the media-structure fields,
  and added an AU-reply path; 1.3 only added small state hooks on top of
  1.2 (similarity 0.77–1.00, changes are address/flag level).
- **Live A/B on one unit: a freshly flashed 0.7 does NOT show the
  static-image brightness oscillation ("cross-fade wave"); 1.2 and 1.3
  show it immediately.** The defect was introduced between 0.7 and 1.2.
  See [FIRMWARES](../firmware/FIRMWARES.en.md) for downgrade links and
[TROUBLESHOOTING](TROUBLESHOOTING.en.md) for the practical story.

## Display-related live findings (valid for the whole family)

- The H.264 decoder accepts **baseline profile only** (a main-profile
  stream is received but the picture freezes; with `-profile:v baseline`
  it plays).
- Frequent IDR keyframes freeze the display engine (IDR every ~2 s with
  delta frames between them → the picture stops updating while AUs keep
  being accepted). With the default GOP it works at any frame rate.
- The panel displays the LAST decoded frame and holds it statically
  (verified: red frame + blue frame → only the last one is visible, no
  alternating buffers).

## What the vendor client does differently (L-Connect 3 v2.2.1, decompiled)

- **Never sends mode=1.** The only LCDControl it sends is brightness
  (mode=4). The screen enters Application mode on its own when H.264
  arrives.
- On fw ≥ 1.2 it streams H.264 over the **C channel** (512 B chunks);
  on older firmware over B. JPEG is never used — "static" content is a
  continuous 24 fps H.264 stream (browser screenshot → libx264).
- Encoder: baseline, ultrafast, CRF 25, gop 24, level 3.0, yuv420p,
  **no zerolatency tune**.
- Rhythm: handshake 1/s, 0x17 every 2 s; recovery on "busy" = 0x8E +
  stream restart.
