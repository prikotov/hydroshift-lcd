# The client software — what the reference implementations do

Companion to [PROTOCOL](PROTOCOL.en.md) and
[FIRMWARE_NOTES](FIRMWARE_NOTES.en.md). Three sources were disassembled /
read line by line and cross-checked against the firmware: **lian-li-linux**
(Rust), **whyLIAN** (Rust) and the native **L-Connect 3 v2.2.1** (Windows,
.NET, decompiled). Everything below is verified byte-for-byte against the
firmware handler map.

## Transport (identical in all clients)

| Channel | Report | Size | Format |
|---|---|---|---|
| A (control) | 0x01 | 64 B | `[0x01, cmd, 0,0,0, len, data...]`, data from byte 6 |
| B (LCD data) | 0x02 | 1024 B | `[0x02, cmd, total u32be, num u24be, len u16be, payload]` — chunks of **1013** B |
| C (LCD, optional) | 0x03 | 512 B | same header, chunks of 501 B |
| Responses | in | 512 B | parsed the same way |

Client constants: READ_TIMEOUT 1000 ms, INIT_READ_TIMEOUT 3000 ms,
ACK_TIMEOUT **20 ms** (a quick drain, not waiting for an echo).

## Initialization sequence (lian-li-linux)

1. **Pause 10 s** after opening ("wait for device to settle").
2. **Read firmware** (A 0x86, up to 30 attempts, 2 s apart). The firmware
   has a switch that turns the *next* 0x86 request into a "build date"
   answer — that is the second report to drain.
3. One handshake 0x81. Response: fan u16be, pump u16be, valid, temp_int,
   temp_frac (the temp sensor reads 0 on the tested unit).
4. **Background thread**: every second a handshake 0x81 + continuous
   draining of input reports with a 20 ms timeout (readings cache).
5. Pause 2 s.
6. **LCD control (B 0x0C)**: `[mode=1 (Application), brightness, rotation,
   0,0,0,0, fps=24]`. The brightness byte here is ignored by the firmware
   (see below); it is purely "enter the mode".
7. Reopen handling: if the HID device re-enumerates — repeat step 6.

whyLIAN does the same minus the 10 s pause and the firmware read:
handshake → 2 s → mode=1. whyLIAN never sends the 0x8E reset.

## Frame output

- **JPEG** (B 0x0E): the whole file in 1013-byte chunks. After the last
  chunk — read_ack (up to 16 reports per 1 s, ignoring handshake reports).
- **H.264** (B 0x0D): the stream is split into access units (NAL
  boundaries: AUD type 9 or slices), each AU = one chunked packet, paced
  at fps (max 24 for 480×480).

## Brightness

- `set_brightness`: B 0x0C with **mode=4 (LcdSetting)** — a separate
  packet, only on brightness/rotation change. mode=1 does not apply
  brightness.
- Confirmed in the firmware: {mode, brightness, rotation} is placed into a
  slot ring and applied by the state machine; the panel keeps the value.

## Recovery

- **0x17 (B, empty)** "LCD available": `data_len==1 && payload==0` =
  available; stale answers are drained and ignored; silence = treat as
  available.
- 3 consecutive "unavailable" (or 3 read errors, 2 s cooldown) →
  **0x8E reset** (A, empty): read until an answer, up to 20 attempts;
  payload==1 = ok. After success: 0.5 s pause → mode=1 again.
- Reset failed → fallback: just resend mode=1.
- HID re-enumeration → repeat LCD control.

## RGB commands (A channel)

- **0x83 (SET pump light)**, 19-byte payload: `[scope(0=inner,1=outer,2=?),
  mode, brightness, speed, 4×RGB colors, [16] direction, [17] disabled,
  [18] source_mcu]`.
- **0x85 (SET fan light)**, 20-byte payload: `[mode, brightness, speed,
  4×RGB colors, [15] direction, [16] disabled, [17] source,
  [18] sync_to_pump, [19] led_count]`.
- Mode bytes: 1 Rainbow, 2 RainbowMorph, 3 Static, 4 Breathing, 5 Runway,
  6 Meteor, 7 TickerTape, 8 Fluctuation, 9 Transmit, 10
  ColorfulStarryNight, 11 StaticStarryNight, 12 Voice, 13 BigBang,
  14 Burst, 15 ColorsMorph, 16 Bounce.
- 0x83/0x85 are SET handlers in the firmware dispatcher;
  0x82/0x84/0x86/0x88 are GET-family.

## C channel

Enabled only for firmware ≥ 1.2 AND only when explicitly requested by the
user. In lian-li-linux it is OFF by default for pid 7398 (tracker #137:
"firmware mishandles 512-byte HID frames"). Note: the vendor client DOES
use the C channel on fw ≥ 1.2 (see below).

## Native L-Connect 3 v2.2.1 (decompiled .NET)

Obtained from the official installer (signed, 1.74 GB) and decompiled to
readable C#. Relevant assemblies: `L-Connect-Service.exe` (HID, H.264
pipeline, recovery), `L-Connect.Core.dll` (protocol, packets, devices —
`KnownDevices.cs` maps HydroShiftLCD → USB 0416:7398),
`L-Connect 3.exe` (GUI).

Command enums (hex): B channel — 0x0A ActiveFirmware, 0x0B UploadFirmware,
0x0C LCDControl, 0x0D SendH264Frame, 0x0E SendJpeg, 0x0F UploadJpeg,
0x12 UploadAvi, 0x13 UploadH264, 0x14 SetLEDColors, 0x15 UploadH264Info,
0x16 UploadStartupAviMovie, 0x17 IsLCDAvailable. A channel — 0x81
handshake, 0x84 GetFanLightingInfo, 0x85 SetFanLighting, 0x86 firmware,
0x88 serial, 0x8A pumpPWM, 0x8B fanPWM, 0x8E ResetDevice.

**LCDControl payload is actually
`[mode, brightness, rotation, enableTest, testR, testG, testB, fps]`** —
bytes 3–6 are the test color for mode=5 (LCDTest), undocumented elsewhere.
Default VideoFPS in the struct is 30, but the vendor sets 24 explicitly.

### What the vendor does differently

1. **Never sends mode=1.** The only LCDControl is brightness:
   mode=4 = `[4, br, 0, 0, 0, 0, 0, 24]` (at start and on change). The
   screen enters Application mode by itself when H.264 arrives.
2. On fw ≥ 1.2 H.264 goes over the **C channel** (512-byte chunks,
   `SendH264Frame512`); on fw < 1.2 — over B. (This contradicts lian-li-linux
   issue #137, which claims C is disabled for pid 7398; on firmware 1.3 the
   vendor clearly uses it.)
3. **JPEG is never used.** "Static" content = continuous 24 fps H.264:
   CefSharp browser 480×480 → screenshot every 41.667 ms →
   BGRA→YUV420P → libx264 → C channel.
4. Encoder: **baseline, ultrafast, CRF 25, gop 24 (keyframe per second),
   level 3.0, yuv420p, without zerolatency tune**.
5. Rhythm: handshake 1/s continuously; 0x17 every 2 s; sensors drawn into
   the image every 2 s. No mode=1, no explicit "enable" at startup.
6. Recovery: 0x17 "busy" → stop H.264 → 0x8E (payload==1 = ok) →
   `resetScreenStreaming()` (stop ≤10 s + 1 s, then full restart).
   If 0x8E fails — keep sending frames anyway.
7. Suspend/resume: stop sending on suspend; on resume — 3 s pause and a
   full stream restart.
8. Brightness lives in the service, clamped 0–100, sent ONLY via mode=4.

## Client ↔ firmware map (firmware 1.3 addresses)

| Client action | Bytes | Firmware side |
|---|---|---|
| handshake 1 Hz | A 0x81 | GET loop → 0x7A318 |
| firmware string | A 0x86 | GET → 0x8060C (string/date switch!) |
| LCD control mode=1 | B 0x0C | LCD machine: init chain, slot into ring |
| brightness | B 0x0C mode=4 | {mode,br,rot} slot → applied in state 4 |
| JPEG | B 0x0E | handler (JPEG machine) |
| H.264 AU | B 0x0D | AU handler |
| "available?" | B 0x17 | response payload 0 = ok |
| reset | A 0x8E | response payload 1 = ok; MCU does not reboot |
| pump RGB | A 0x83 | dispatcher SET path |
| fan RGB | A 0x85 | dispatcher SET path |
| PWM | A 0x8A/0x8B | deferred loop 2 of dispatcher |

## Conclusions

1. No client command set disables the panel-side jitter — the clients
   simply have no such commands. The panel animates by itself; see
   FIRMWARE_NOTES for the analysis and the firmware-version finding.
2. No client sends B 0x09/0x0A/0x0B/0x0F "chase" effects or A 0x96/0x98
   pipeline configs; nobody touches the internal machine directly.
3. Minimal working stack for host content: open → firmware → handshake →
   background reader → (mode=1 or vendor-style) → H.264/JPEG. A reference
   implementation in a single Python file is in
   [`tools/aio_lcd.py`](../tools/aio_lcd.py).
