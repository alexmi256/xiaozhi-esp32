# OSPTEK ESP32-P4C5 AI Assistant

Custom board scaffold for the OSPTEK ESP32-P4C5 development board (`ESP32-P4NRW32X` rev v3.x + internal `ESP32-C5` Wi-Fi 6 co-processor).

## Hardware Summary

- **SoC:** `ESP32-P4NRW32X` (rev v3.x, 16 MB external NOR flash, 32 MB PSRAM)
- **Wi-Fi / BT Co-processor:** `ESP32-C5` connected via internal SDIO Slot 1 (`ESP-Hosted`)
  - `SDIO_D0–D3`: `GPIO14, GPIO15, GPIO16, GPIO17`
  - `SDIO_CLK`: `GPIO18`
  - `SDIO_CMD`: `GPIO19`
  - `SLAVE_RESET` (`C5CHIP_PU`): `GPIO54`
- **Button:** `BOOT` (`K2` via `U10` mux when `S1` = UP) on `GPIO35` (active low)
- **Shared I2C Bus (`I2C_NUM_1`):** `SDA = GPIO7`, `SCL = GPIO8`

## Audio Profiles (Build Variants)

Two mutually exclusive build variants isolate the Stage 1 on-board codec from the Stage 3 external reSpeaker Flex XVF3800 path (both the on-board `ES8311` and the Flex `TLV320AIC3104` share I2C address `0x18` on `GPIO7/8`):

1. **`osptek-p4c5-onboard-audio`** (`CONFIG_OSPTEK_P4C5_AUDIO_PROFILE_ONBOARD=y`)
   - On-board `ES8311` codec (`I2C_NUM_1` `0x18` on `GPIO7`/`GPIO8`) + `NS4150B` mono amp (`GPIO53`)
   - `I2S0` duplex @ 24 kHz: `MCLK=GPIO13`, `BCLK=GPIO12`, `WS=GPIO10`, `DOUT=GPIO9`, `DIN=GPIO11`
2. **`osptek-p4c5-respeaker-audio`** (`CONFIG_OSPTEK_P4C5_AUDIO_PROFILE_RESPEAKER=y`)
   - Completely compiles out `Es8311AudioCodec`, `I2S0` (`GPIO9–13`), `NS4150` (`GPIO53`), and `0x18` I2C traffic.
   - Stage 1 scaffold uses `DummyAudioCodec` at 16 kHz until Stage 3 (`Xvf3800AudioCodec` on `I2S_NUM_1`, `GPIO27–30`).

## Build & Flash

Source ESP-IDF v6.x first, then build from `vendor/xiaozhi-esp32`:

```bash
source /opt/esp-idf/export.sh

# Stage 1 (on-board ES8311 + NS4150)
python3 scripts/build.py osptek/esp32-p4c5-ai-assistant --name osptek-p4c5-onboard-audio

# Stage 3 isolation scaffold (no ES8311 / NS4150)
python3 scripts/build.py osptek/esp32-p4c5-ai-assistant --name osptek-p4c5-respeaker-audio
```

Set carrier switch `S1` to **UP (P4)** and flash over debug USB-C `J7` (`/dev/ttyACM0`):

```bash
idf.py -p /dev/ttyACM0 flash monitor
```

## Current Stage Scope

This scaffold provides headless Wi-Fi (`WifiBoard` via `ESP-Hosted` on ESP32-C5), `BOOT` button (`GPIO35`), `NoDisplay`, and isolated audio profile selection. Display/touch, camera, backlight PWM, and `Xvf3800AudioCodec` are deferred to subsequent bring-up stages.
