# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this repository is

This is a hand-built **CMSIS-DAP debug probe / standalone (offline) flash programmer** for GD32/STM32/MM32 targets, plus its toolchain. It is a hardware product bundle, not a single software project: it contains multiple Keil MDK-ARM firmware projects, a Python PC host tool, and a flash-algorithm conversion utility. Most subfolders are self-contained, and many exist twice (a working directory plus a same-named `.zip` backup, and often a nested same-named inner folder — e.g. the real files live in `烧录算法转换工具/烧录算法转换工具/` and `GD32-HID/GD32-HID/`).

There are two independent protections. Target-chip **read protection** (optional) is set by the extended algorithm writing Option Bytes (RDP). Separately, NX Writer seals **every target program, algorithm and optional OPT payload** in an authenticated NXS4 container for transfer and storage on the programmer. The programmer verifies and decrypts these assets in RAM; no plaintext image is selectable for offline burning. Display data and filesystem/index metadata are not encrypted.

## Repository layout (the parts that matter)

| Path | Role |
|---|---|
| `GD32-HID/GD32-HID/` | **The offline programmer firmware** (GD32F103), OPT-encryption version. This is the main project. |
| `GD32-HID-标准FLM/GD32-HID/` | Same programmer, standard version **without** OPT encryption. Diff against `GD32-HID/` to see what the encryption feature adds. |
| `Bootloader/Bootloader/` | Bootloader for the programmer's GD32; main app runs at Flash offset `0xC000`. |
| `烧录算法转换工具/烧录算法转换工具/` | `.FLM` → C/`.bin` flash-algorithm converter (`flm2c.py`, `flm2c_opt.py`) + generated algorithms. |
| `_Template-opt/`, `_Template/` | Keil CMSIS FLM source projects (`FlashPrg.c`) that compile *target-side* flash algorithms. `-opt` adds `ProgramOpt`. |
| `G0001-FLM/` | Another FLM project (MM32G0001); `APP/main.c` is an empty stub — real code is `flash_loader.c`. |
| `仿真器根目录/仿真器根目录/` | Image of the programmer's on-device SPI-Flash filesystem (`download/`, `update/`, `system/`). |

## Two distinct meanings of "flash algorithm" — do not confuse them

1. **Target-side algorithm** (`_Template-opt/FlashPrg.c`, `G0001-FLM/flash_loader.c`): C code compiled into a CMSIS `.FLM` (an ELF), whose machine code runs *inside the target chip's RAM* to erase/program it. `ProgramOpt()` here is what writes RDP.
2. **Packaged `.bin` header format** (`flm2c_opt.py` + `USER/ALGO/flash_blob.h`): the offline programmer does not consume `.FLM`. `flm2c_opt.py` parses the FLM ELF and emits a private container = a 14-field header (`program_target_t`) or a 17-field header (`program_target_ext_t`, adds `opt_program`/`opt_addr`/`opt_size`) followed by the raw algorithm blob. The converter's output is the plaintext input to the publisher. The programmer reads an NXS4 asset, verifies and decrypts the packaged algorithm in RAM, then drives it over SWD. The struct layout in `flash_blob.h` must stay byte-compatible with the converter's output.

## Offline programmer firmware architecture (`GD32-HID/GD32-HID/USER/`)

`DAPlink/src/main.c` in the Keil tree is a **leftover USB-keyboard demo stub** — ignore it. The real firmware lives under `USER/`:

- `APP/run.c` — FreeRTOS task orchestration and the whole UI/flashing state machine. `mode2()` is the flashing flow; `run_task()` sets up tasks. This is the first file to read.
- `DAPlink/SWD_flash.c` / `SWD_opt.c` / `SWD_host.c` — SWD-driven target flashing. `SWD_opt.c:target_opt_program_ext()` is the OPT-encryption step (writes OPT data into target RAM, then runs the target's `ProgramOpt` via `swd_flash_syscall_exec`).
- `ALGO/flash_blob.h` — the `program_target_t` / `program_target_ext_t` structs + `PROG_TARGET_EXT_HDR_SIZE = 68`. Foundation for all of the above.
- `BSP/` — `bsp_key.c` (3 keys, short/long press), `bsp_oled.c`, `font.h`, `bsp_pwr.c`, `bsp_gd25qxx.c` (SPI Flash).
- `FATFS/` — FatFs on the 16 MiB GD25Q128 (`0:`); the top 64 KiB is reserved for the raw image index.

### On-device files and selection
- `0:/download/firmware/rimg-a-<hash>.bin` — sealed algorithm (role 2). A record references this file, so do **not** delete the `firmware` directory. Both OPT settings for a chip use the same source algorithm; each installed image gets revision-bound ciphertext.
- `0:/download/bin/<physical>.bin` — sealed target program (role 1); `<physical>_opt.bin` — sealed optional Option Bytes (role 3), also used for non-RDP options. Each asset is bound to the slot, revision, role and OPT policy.
- Local injection and cloud pulls share `tools/remote_image_device.py:install_image`. A numbered slot stores the physical names, display metadata and channel flags; only a verified sealed record can be applied. Plaintext files left on a development board are **not** migrated or retroactively encrypted; clear the storage and inject from the original source.
- Public metadata: `download/<physical>.bin.nam` (ASCII display name), `download/name/<physical>.bin` (optional NXFN), `download/note/<slot>.bin` (optional NXNF), and `system/boot_logo.bin` remain readable. This is authenticated asset encryption, not whole-volume encryption.

Extended (encrypting) algorithms are detected at runtime by `fw_size == algo_size + 68`; the blob is then `memmove`'d back 12 bytes so the same code path can treat it as a plain 14-field `program_target_t`.

### USB
The device enumerates as a composite **HID + WinUSB + CDC** device (`hidmsccdc/usbd_composite.c`), VID `0x28E9` PID `0x128A`. Despite the folder name it does **not** expose a USB mass-storage drive, so files cannot be drag-dropped — they go over the WinUSB bulk protocol via the PC tool.

## Common commands

### Firmware (Keil MDK-ARM — no CLI build in this repo)
Open the `.uvprojx` in Keil µVision and build there. Key projects:
- Programmer (encrypting): `GD32-HID/GD32-HID/DAPlink/MDK-ARM/DAPlink.uvprojx` → output `DAPlink.bin`
- Programmer (standard): `GD32-HID-标准FLM/GD32-HID/DAPlink/MDK-ARM/DAPlink.uvprojx`
- Bootloader: `Bootloader/Bootloader/DAPlink/MDK-ARM/DAPlink.uvprojx`
- Target FLM algorithm: `_Template-opt/NewDevice.uvprojx`

Production programmers use the sealed remote upgrade described below. Do not copy a raw application BIN onto the USB disk; that path is disabled in production. For first-time provisioning, use the paired bootloader and application as described in `GD32-HID/GD32-HID/tools/烧录器出厂配置.md`.

### Flash-algorithm conversion (`烧录算法转换工具/烧录算法转换工具/`)
```bash
python flm2c_opt.py MM32G001-OPT.FLM            # → .c + .bin (17-field, Flash+OPT)
python flm2c_opt.py MM32G001-OPT.FLM --no-opt   # standard 14-field
python flm2c_opt.py MM32G001-OPT.FLM --dry-run  # preview only
python flm2c.py <file>.FLM                       # standard converter (14-field only)
```
Source: `.FLM` files come from Keil chip DFP packs (`C:\Users\<user>\AppData\Local\Arm\Packs\...\Flash`). `readme.txt` in this folder documents the header format and the required manual `sizeof(...)` edits when using the older `flash_algo.exe` GUI path.

### PC host tool (`GD32-HID/GD32-HID/tools/`)
Requires Python **3.12** (3.14 alpha segfaults PyQt5) in a local `.venv`:
```bash
py -3.12 -m venv .venv
.venv/Scripts/python -m pip install intelhex pyusb PyQt5 libusb-package
```
Run the full publisher GUI: `run.bat` (Windows) or `run.sh` (Git Bash) launches `full_writer.py`. For source runs, set `NX_PUBLISHER_BOOTLOADER` to the private paired bootloader; never put this file in customer deliveries. The packaged full EXE loads its embedded key. Customer clients do not contain that key.

`file_transfer.py` is a low-level development file tool. For example, `python file_transfer.py list /download/bin/` lists ciphertext assets. A raw file push is not an image install; use the writer's sealed slot download for any burnable data.
On Windows, first connection needs the WinUSB driver (BOS descriptor, auto on Win8.1+). `enable_bos.py` / `fix_bos.py` / `restore_bos.py` manage that. `opt_config.py` + `chip_config.json` provide per-chip OPT byte definitions to the GUI.

Python USB/GUI tests use simulated devices. ARM code can be tested against the Keil build with Unicorn. Still verify actual SPI erasure, power-cycle behaviour, display and A/B burning on a development board before release.

## Editing the device OLED display (frequent request)

- English/digits/status strings: string literals in `USER/APP/run.c` via `OLED_ShowString(...)`. ASCII only.
- Chinese text: NOT literals — 16×16 dot-matrix arrays `string_1..string_4` in `USER/BSP/font.h`, selected by the `index` arg of `OLED_ShowChinese(x, y, index, len, mode)` (`bsp_oled.c`). Regenerate glyphs with a font-extraction tool (16×16, column-major) and replace the array; add a new `case` in `bsp_oled.c`'s `switch(index)` to add entries.
- Boot logo: read at runtime from `0:/system/boot_logo.bin` (NXN1 header, RLE image and caption); `tools/boot_logo.bin` is bundled into the full writer for storage initialization.

## Gotchas

- Several Chinese-comment source files are **GBK-encoded** (e.g. `usbd_custombulk.c/.h`, Bootloader `USER/APP/run.c`, `font.h`) — saving them as UTF-8 corrupts existing comments. `tools/gbk_edit.py` does safe GBK find/replace on such files. The app's `USER/APP/run.c` and `USER/BSP/ui_chinese_font.h` are UTF-8; Chinese strings shown on the LCD are written as GBK `\x..` escapes.
- Target channel A SWD pin mapping (GD32F103RCT6 board) is `SWCLK=PA15 SWDIO=PC10 nRESET=PC12`; channel B uses `PB15/PC6/PC8`. The two burn workers share bus/FS locks and can burn simultaneously.
- The flashing flow races to grab SWD before the target firmware can disable the debug port (retry loop in `run.c` `mode2()`), and `EraseChip` writes RDP key `0x5AA5` to *un*-protect before mass-erasing a previously encrypted chip.


## Programmer firmware remote upgrade

- NX Writer 「上传升级文件」 (`tools/firmware_upload_dialog.py`) seals `DAPlink.bin`
  as one NXS4 asset with slot `0xFE`, role 4 (`firmware_package.py`,
  `publisher_seal.seal_firmware`) and posts it to `/v5/firmware-publish`, keyed
  only by the 提取码. 烧录码 = byte-sum SUM32 of the plain BIN.
- Customer 「固件升级」 (`firmware_upgrade.py`): main page → WinUSB commands
  `0x1B` STATE / `0x1C` BEGIN / `0x1D` COMMIT write `0:/update/DAPlink.nxu`
  (not OPEN_WRITE, which clears the burn selection), then the app resets.
  The client reads the result after the same device returns over WinUSB; it never uses MSC.
- Production (`DAPlink`, `NX_USB_DISK=0` by default) has no MSC code or maintenance marker: the full writer's 「U盘」 action is rejected. The private `DAPlink-USBDISK` target (`NX_USB_DISK=1`) alone accepts authenticated one-shot maintenance (`0x1E`/`0x1F`, `NXBL-PRIVATE-MSC1`); safe eject returns to normal boot. SW2, reset, a missing app or failed recovery do not authorize a disk. Both targets reuse the same fleet key and use the same application binary.
- Provision / clean a development unit using full NX Writer → 「清空烧录器存储」 on the idle main screen, not by formatting an MSC volume. Confirmation plus `0x20`/`0x21` with a distinct wipe HMAC domain authorize a full GD25Q128 wipe, FAT rebuild and reset of selection and quota. This does not erase the bootloader, app, pairing record or maintenance anti-replay counter. The host reconnects to the same device and verifies the default logo after writing it.
- The Bootloader (`USER/APP/sealed_update.c`) authenticates every block with
  the fleet key at `0x0800BF80` (RDP required), installs, and writes
  `0:/update/result.txt`. Pending marker word: `0x0803D800`. Hosts detect it via
  the `NXBL-SEALED-UPD1` marker (app scan) or MSC bcdDevice `0x0200`.
- The full writer checks a fresh `0:/system/wipe.ok` receipt (the accepted 32-byte public challenge nonce) after the wipe. Its presence by itself, an empty FAT directory, or a USB reconnect is not proof that this particular wipe succeeded.
- The plain `update/DAPlink.bin` USB path exists only with `NX_RAW_BIN_UPDATE`.
  Existing units need one SWD flash of the new Bootloader.

## Chinese 烧录说明 (per-image note glyphs)

- The main-screen description line shows a per-slot Chinese note from
  `0:/download/note/<slot>.bin` (594 bytes: `NXNF` header, GBK text up to 33
  bytes, up to 16 unique 16x16 glyphs, CRC32). Without a valid file the line
  falls back to the record's ASCII `desc`.
- Glyphs use the same method as `USER/BSP/ui_chinese_font.h`: SimSun
  (`C:/Windows/Fonts/simsun.ttc`) 16 px, Pillow 1-bit mode, drawn at (0,0);
  `im.tobytes()` is row-major, 2 bytes per row, MSB left. Generate with
  `tools/note_font.py` (requires `pillow`).
- Device: `run.c` `note_load_current()` loads the current slot's note into RAM
  and registers it through `UI_SetDynamicGlyphs()`; `bsp_oled.c`
  `find_chinese()` checks the built-in table first, then the dynamic one.
- Host: `LocalImageWorker` includes the generated note with the sealed install; `install_image` writes the plaintext note before the image-table commit. Cloud publishing also puts the base64 note into the optional `note` summary field. The image record's `desc` stays ASCII (`CN NOTE` when the note has no ASCII).

## Target firmware filename on the main screen

- Local slot injection retains the source stem for display;
  HEX payloads are converted to BIN and show the `.bin` extension. The real
  SPI-Flash basename stays ASCII and is still used for OPT and quota lookups.
- When the display name differs, NX Writer sends a display-only `NXFN` bank to
  `0:/download/name/<physical-bin-name>` before the index commit. It uses the same
  glyph generator as the note. The 884-byte bank contains a 16-byte header
  including the program's SUM32, a 48-byte NUL-terminated GBK text field,
  spots for 24 GBK codes and their bitmaps, and CRC32.
- The first row starts at x=80 after `烧录固件:`; the reserved continuation
  starts at x=8 like the labels. Wrap on full GBK characters. Firmware
  ignores missing or mismatched banks and uses its existing ASCII name.
