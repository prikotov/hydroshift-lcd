# Known issues: flickering, twitching and the 0.7 downgrade

This page documents the display-quality problems we fought on a
HydroShift LCD (pid 7398), what actually helped and what did not.
Everything below was verified on real hardware — photos of the screen,
power cycles, firmware swaps — not guessed from code alone.

Companions: [PROTOCOL](PROTOCOL.en.md), [FIRMWARE_NOTES](FIRMWARE_NOTES.en.md),
[FIRMWARES](../firmware/FIRMWARES.en.md).

## Symptom 1: static image "breathes" — cross-fade wave, ghost text, brightness drift

- **Where:** firmware 1.2 and 1.3.
- **What it looks like:** a static JPEG/H.264 frame slowly changes
  brightness/tint in waves; fragments of an older frame (previous UI,
  old text) bleed through every few seconds; a "cross-fade" between two
  content buffers is visible. Present even on the built-in logo.
- **Verified facts:**
  - appears immediately after upgrading 0.7 → 1.2/1.3 on the same unit,
    disappears immediately after a fresh flash back to 0.7;
  - happens with zero host traffic; happens with any content type
    (JPEG, H.264, device UI);
  - simple idle does NOT fix it; waiting does NOT fix it.
- **Cause (from firmware analysis):** 1.2 introduced a new event scheme
  and reworked the display pipeline state; the two half-buffers are
  managed in a way that produces visible cross-fading. Exact node not
  behaviorally proven, but the version A/B is unambiguous.
Photo example (same unit, same scene, same screen content):

| Firmware 1.2 — flicker / ghosting | Firmware 0.7 — clean |
|---|---|
| ![flicker on fw 1.2](../media/fw12_flicker.jpg) | ![clean on fw 0.7](../media/fw07_clean.jpg) |

- **Fix that works: downgrade to firmware 0.7.**
  `sudo python3 tools/aio_fw.py flash fw7398_v0.7_V300B02C.bin --yes`.
  See [FIRMWARES](../firmware/FIRMWARES.en.md). Downgrade is safe:
  the device does not check version numbers, only the image header magic.
  Validated through multiple 1.3 → 0.7 → 1.2 → 0.7 cycles.

## Symptom 2: small twitching — occasional micro-glitches on a static picture

- **Where:** ALL firmware versions, including 0.7.
- **What it looks like:** rare, brief micro-twitches of the image; they do
  not correlate with host activity or update cadence.
- **Verified facts:**
  - happens with the host tool **fully stopped** (zero USB traffic to the
    panel): we stopped everything for 5 minutes and the twitching
    continued;
  - does not depend on frame rate (24 fps, 5 fps, 1 frame/2 s — the same);
  - was also present on the built-in logo (mode=0).
- **Conclusion:** the panel animates/glitches by itself. Host software
  cannot eliminate it — no cadence, burst, channel or content choice
  helps. The only real mitigation is a dimmer/darker screen or turning
  the screen off.

## Symptom 3: skipped updates — content jumps by 2 update periods

- **What it looks like:** with a monitor updating every 2 s, sometimes a
  clock on the screen jumps 4 s — one update did not land. Host-side
  transmission was verified clean (every frame sent on schedule, zero
  write errors over long runs), so the loss is panel-side.
- **Status:** accepted as-is. An untested mitigation: send every update
  twice (two identical standalone keyframes) so a dropped copy is
  covered by the second one.

## Symptom 4: screen freezes while the stream keeps "sending"

Three distinct causes we identified — check in this order:

1. **Wrong H.264 profile.** The decoder accepts **baseline only**. A
   main-profile stream is transmitted and ACKed, but the picture freezes.
   Fix: `-profile:v baseline` (mandatory for NVENC, too).
2. **Too frequent IDR keyframes.** IDR every ~2 s (short `keyint`) with
   delta frames between them freezes the display engine: AUs keep being
   accepted, the picture stops updating. Fix: keep the default GOP
   (x264 defaults are fine at any frame rate).
3. **Panel stuck in "busy" (0x17 response payload=1).** HID writes still
   return full sizes and LCDControl still echoes, but the screen does not
   update. The protocol silently swallows frames in this state. Fix:
   reset (0x8E on fw ≥ 1.2) and restart the stream; verify recovery by
   the 0x17 response and a photo — "write() returned 1024" proves
   nothing. Note: on firmware 0.7 the reset command does not answer at
   all — recovery there means replugging the USB cable (or full power
   cycle) if the panel is truly stuck.

## Symptom 5: brightness control "broken"

The brightness byte inside the LCD control packet is IGNORED by the
firmware in content modes. Brightness works only via the separate
LcdSetting packet (mode=4): `[4, br, rot, 0,0,0,0, fps]`. The vendor's
brightness slider misbehaves for the same reason. Verified by eye:
br=5 dim, br=100 bright, on demand.

## Recommended configuration (what we ended up with)

- Firmware **0.7** (downgrade from 1.3/1.2 — see FIRMWARES).
- Content: continuous-free scheme — one standalone H.264 keyframe
  (baseline, default GOP) every 2 s, nothing in between; the panel holds
  the last decoded frame. `tools/aio_lcd.py monitor h264 --refresh 2
  --burst 1`.
- Brightness via mode=4 packet when needed (`--brightness`).
- Expect: the cross-fade wave gone; rare micro-twitches remain (panel
  hardware/firmware property); very rare skipped updates remain.

## What we tried and do NOT recommend repeating

- Any host-side pacing/burst/channel combinations to cure the twitching —
  it is panel-side; tested 24/5/2 fps, bursts, B vs C channel, JPEG vs
  H.264, vendor-exact scenario. None affects the micro-twitching.
- The C channel as a "fix" for the wave — same wave on C as on B; and if
  the panel reports "busy", a C stream can drop the device into its
  bootloader and back.
- Waiting/idling out the wave on 1.2/1.3 — it does not settle.
