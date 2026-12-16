# Lian Li HydroShift LCD (0416:7398) — protocol specification

Compiled from two independent reverse-engineered implementations that were
cross-checked byte by byte against each other, then verified against the
firmware disassembly (see [FIRMWARE_NOTES](FIRMWARE_NOTES.en.md)). No vendor
specification exists — L-Connect is closed-source; everything below is the
result of reverse engineering, and it works for owners of the same devices
(lian-li-linux issues #166/#180: H.264 stream on firmware 1.3 "without
flickering").

Reference implementations:
- [lian-li-linux](https://github.com/sgtaziz/lian-li-linux) @09b7ffe,
  `crates/lianli-devices/src/hydroshift_lcd/` (protocol.rs, controller.rs,
  mod.rs, responses.rs)
- [whyLIAN](https://github.com/byrdltd/whyLIAN) 1.x,
  `crates/lianli-devices/src/hydroshift_lcd/`

## Device identification

| USB PID | Variant | Notes |
|---|---|---|
| 0x7398 | HydroShift LCD (360S/N white) | fan control present |
| 0x7399 | HydroShift LCD RGB (360R) | fan PWM remap 10..100 → 12..95 |
| 0x739A | HydroShift LCD TL | no fan control |
| 0x7391 | Galahad II LCD | same protocol |
| 0x7395 | Galahad II Vision | same protocol |

Screen 480×480, up to 24 fps. PIDs 7398/7399/739A differ only in the
config blob at the end of the firmware image (the target PID is written
inside the file, offset 0x980C5) plus minor code tweaks; the version string
is identical for all.

## Channels

### A channel — report 0x01, 64 bytes, 6-byte header
`[0x01, cmd, 0, 0, 0, len, data[len]]`
The reply arrives as an input report of the same shape (report 0x01).

| cmd | Name | Request | Response |
|---|---|---|---|
| 0x81 | Handshake | empty | `fan_rpm u16be, pump_rpm u16be, valid u8, temp_int u8, temp_frac u8 (tenths)` |
| 0x86 | Get firmware | empty | string like `N9,01,HS,SQ,HydroShift,V3.0C.013,1.3`; a SECOND report (build date) follows — keep reading |
| 0x8A | Set pump PWM | `[0x00, pct]` | — |
| 0x8B | Set fan PWM | `[0x00, pct]` (PID 7399 remapped) | — |
| 0x8E | Reset | empty | payload[0]==1 = accepted (sometimes first 2, then 1); the MCU does NOT reboot |

### B channel — report 0x02, 1024 bytes, 11-byte header
`[0x02, cmd, total u32be, num u24be, len u16be, payload[len]]`
Max payload = 1013. Long data is split into chunks, num starting at 0.
Device responses are input reports up to 512 bytes.

| cmd | Name | Request payload | Response |
|---|---|---|---|
| 0x0C | LCD control | 8 bytes: `[mode, brightness, rotation, 0,0,0,0, fps]` | echo-ACK ~512 B after ~1 s |
| 0x0D | Send H.264 AU | one access unit, chunked | usually silence |
| 0x0E | Send JPEG | whole JPEG, chunked | usually silence |
| 0x17 | LCD available | empty | `data_len==1 && payload[0]==0` = available |

**Live caveat (field-tested):** a `payload[0]==1` response ("busy") is not
just an informational flag. In this state, HID writes of H.264/JPEG return
the full size and LCDControl still echoes, but the screen may keep showing
the old frame. After a reset and a stable 0 response, the same stream
updates the image again. Therefore a photo of the screen and checking the
0x17 response are mandatory; "write() returned 1024" does not prove the
frame was shown. Native L-Connect reacts to "busy" by stopping H.264,
sending 0x8E and restarting the stream, but on the unit we tested that
cycle alone does not remove the jitter.

### C channel — report 0x03, 512 bytes
Same header, payload ≤ 501. Only for firmware ≥ 1.2 and only when enabled
explicitly; for HydroShift it is OFF by default ("firmware mishandles
512-byte HID frames", lian-li-linux tracker #137). Live test: while 0x17
reports "busy", a C stream after a few seconds sends the device into its
bootloader (0416:3f0b) and back; with 0x17 = "available" beforehand, the
C stream works and shows a frame. The cross-fade/jitter wave on C is the
same as on B, so this channel is not a fix.

### LCD control (0x0C) — modes

| value | name | meaning |
|---|---|---|
| 0 | LocalUi | built-in logo/splash |
| 1 | Application | host-supplied content (JPEG/H264) |
| 2 | LocalH264 | plays H.264 FROM device memory (host does not send) |
| 3 | LocalAvi | plays AVI from device memory |
| 4 | LcdSetting | apply brightness/rotation; brightness works ONLY from here |
| 5 | LcdTest | test screen (references never send it) |

- brightness: 0–100 (references clamp to min(100)); only applied from mode=4.
- rotation: 0–3 (90° steps). References send rotation both in mode=1 (at
  start) and mode=4 (set_rotation). ON THE UNIT WE TESTED (fw 1.3) the
  rotation byte had NO effect in either packet — verified by camera.
- fps: frame pacing for streamed content (references keep set_stream_fps,
  default 24).

## Canonical initialization sequence

1. Open the device.
2. **Pause 10 s** (let the device settle).
3. Read firmware via 0x86 (timeout 3 s; up to 30 attempts, 2 s apart).
4. One handshake 0x81 (timeout 1 s after init start, otherwise 3 s).
5. **Start the background reader thread**, alive as long as the client is
   open: every 1 s write a handshake request 0x81 + drain input reports
   (timeout 20 ms) + 100 ms pause. Continuous, forever.
6. Pause 2 s.
7. `LCD control mode=1` with brightness/rotation/fps:
   `[1, br, rot, 0,0,0,0, fps]`, then read the ACK for up to 1 s
   (skipping handshake reports).
8. Done. ACK after frames — a short 20 ms drain (≤16 reports).

Timeouts: READ_TIMEOUT_MS=1000, INIT_READ_TIMEOUT_MS=3000, ACK_TIMEOUT_MS=20.

## Showing a static image (JPEG)

- Switch to mode=1 (see above).
- Send the whole JPEG: all chunks **back to back, no pauses between chunks**.
- ACK: 20 ms drain. There may be no response at all — that is NOT a failure.
- Frame ordering: each new JPEG replaces the previous one. Applying an image
  on the device takes seconds (sometimes tens of seconds) — the frame
  appears gradually over several passes (observed on the tested unit).

## Live stream (H.264)

- ffmpeg libx264 ultrafast zerolatency, yuv420p, 480×480.
- Split the stream into access units: boundaries at NAL AUD (type 9) or
  slices (types 1/5); each AU = one chunked 0x0D transfer.
- Pace ≤ 24 fps, evenly (one deadline per frame).
- mode=1 must be enabled before the stream.

## Brightness

- Changed ONLY via a mode=4 packet: `[4, br, rot, 0,0,0,0, fps]`.
- Verified by eye: br=5 dim, br=100 bright.
- In mode=1 the firmware ignores the brightness byte.

## Recovery (reference logic)

- Once per loop: ask 0x17. If "unavailable" 3 times in a row:
  0x8E reset (wait for payload 1) → 0.5 s pause → mode=1 again.
- Writing 0x17/0x8E to a "stuck" device needs care: write only with a
  bounded wait budget.

## Client lifecycle

Reference clients keep the device OPEN permanently; the process lives
forever, handshake at 1 Hz and draining run the whole time. Neither the
vendor nor any reverse-engineered client does "send a frame and close the
hidraw".

## Empirical findings (tested on one unit, verified by photos)

1. Frame replacement works: the last frame fully occupies the screen.
2. The rotation byte is dead in both packets (mode=1 and mode=4) —
   0/1/2/3 are indistinguishable.
3. A static image oscillates (brightness/red background drift, dips ≥8 in
   half of the samples) **even under a canonical client with 1 Hz handshake
   and a permanent reader thread** — 3 minutes of continuous observation.
   The "non-canonical feeding" explanation is ruled out: the lifecycle is
   not the cause. **Note (2026-12-17): this was later traced to the
   firmware version — the oscillation is present on 1.2/1.3 and absent on a
   freshly flashed 0.7; see [FIRMWARE_NOTES](FIRMWARE_NOTES.en.md).**
4. Red flicker was observed on the last red frame with ZERO host traffic
   (no processes had the device open, hidraw was free). The panel animates
   on its own; see FIRMWARE_NOTES for the panel-side analysis.
