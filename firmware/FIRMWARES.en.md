# Firmware images for Lian Li HydroShift LCD (pid 7398)

The images are **official Lian Li firmware**, redistributed here for
convenience (all hashes below are verified). They are unsigned bin images
(see [FIRMWARE_NOTES](../docs/FIRMWARE_NOTES.en.md) for the structure and
upgrade protocol). The files live in [`bin/`](bin/); the original official
CDN links are kept below for provenance.

| Version | Version string | Build date | SHA-256 | File |
|---|---|---|---|---|
| 0.6 | `N9,01,HS,SQ,HydroShift,V3.0B.026,0.6` | Oct 18 2024 | `053455e9…18a11b8597` | [bin/fw7398_v0.6_V300B026.bin](bin/fw7398_v0.6_V300B026.bin) |
| 0.7 | `N9,01,HS,SQ,HydroShift,V3.0B.02C,0.7` | Oct 22 2024 | `6946a44a…dcb2589e` | [bin/fw7398_v0.7_V300B02C.bin](bin/fw7398_v0.7_V300B02C.bin) |
| 1.2 | `N9,01,HS,SQ,HydroShift,V3.0C.008,1.2` | Aug 6 2025 | `0b264626…36688e372902` | [bin/fw7398_v1.2_V300C008.bin](bin/fw7398_v1.2_V300C008.bin) |
| 1.3 | `N9,01,HS,SQ,HydroShift,V3.0C.013,1.3` | (latest known) | `2eb94655…5ed6895f289f896cc3` | [bin/fw7398_v1.3_V300C013.bin](bin/fw7398_v1.3_V300C013.bin) |

Full SHA-256 values (verify after download):

```
053455e908fc0ee0293fb7d242da86b7c7f706610041414142f7df18a11b8597  fw7398_v0.6_V300B026.bin
6946a44aae236310ca1bd9bcf97be8aea0f7c86b16a670cc94c00b64dcb2589e  fw7398_v0.7_V300B02C.bin
0b26462620ebd79124d0ac534ec3f75d20e13f736d91f26c6ab136688e372902  fw7398_v1.2_V300C008.bin
2eb94655992f73c0faa551318e315b42b2b1e6b68fe6fb5ed6895f289f896cc3  fw7398_v1.3_V300C013.bin
```

## Download links

- 0.6: `https://lianli-update-2025.lianli-cn.com/lianli-l3-update/HH003CHS_N926HSSQ_HydroShift_V300B026_pid7398.bin`
- 0.7: `https://lianli-update-2025.s3.ap-southeast-1.amazonaws.com/FW_0618/HH003CHS_N926HSSQ_HydroShift_V300B02C_pid7398.bin`
- 1.2: `https://lianli-update-2025.lianli-cn.com/lianli-l3-update/HH003CHS_N926HSSQ_HydroShift_V300C008_pid7398.bin`
- 1.3: shipped with L-Connect 3 (file `fw7398.bin` inside the installer;
  also served from the vendor CDN). 1.3 is the latest known firmware for pid 7398.
  The copy in [bin/](bin/) is renamed to `fw7398_v1.3_V300C013.bin` for clarity;
  the SHA-256 matches the vendor file.

## Notes

- **Downgrade works.** The device does not verify version numbers, only the
  image header magic (see FIRMWARE_NOTES). `aio_fw.py flash fw0.7.bin --yes`
  downgrades 1.3 → 0.7 and back; validated 4 times on real hardware.
- **Firmware 0.7 is calmer on the LCD panel.** Observations on one unit:
  static-frame brightness oscillation ("jitter", "cross-fade wave") is
  present on 1.2/1.3 and absent on a freshly flashed 0.7. See
  [FIRMWARE_NOTES](../docs/FIRMWARE_NOTES.en.md), section "Version differences".
- Firmware 0.1–0.3 are not publicly downloadable anymore (dead CDN paths).
- For the sibling PIDs (7399 RGB, 739A TL, 7391 Galahad II LCD,
  7395 Galahad II Vision) the protocol is the same, but images are NOT
  interchangeable — the image contains the target PID (offset 0x980C5).
  **Never flash another PID's image.**
