# OSPTEK ESP32-P4C5 AI Assistant

Custom board implementation for the OSPTEK ESP32-P4C5 development board (`ESP32-P4NRW32X` rev v3.x + internal `ESP32-C5` Wi-Fi 6 co-processor) with the bundled 10.1" `JD9366TC` MIPI-DSI touch display and `SC2336` MIPI-CSI camera.

## Hardware Summary

- **SoC:** `ESP32-P4NRW32X` (rev v3.x, 16 MB external NOR flash, 32 MB PSRAM)
- **Wi-Fi / BT Co-processor:** `ESP32-C5` connected via internal SDIO Slot 1 (`ESP-Hosted`)
  - `SDIO_D0–D3`: `GPIO14, GPIO15, GPIO16, GPIO17`
  - `SDIO_CLK`: `GPIO18`
  - `SDIO_CMD`: `GPIO19`
  - `SLAVE_RESET` (`C5CHIP_PU`): `GPIO54`
- **Button:** `BOOT` (`K2` via `U10` mux when `S1` = UP) on `GPIO35` (active low)
- **Shared I2C Bus (`I2C_NUM_1`):** `SDA = GPIO7`, `SCL = GPIO8`
- **Display & Touch (Stage 1.3 + Stage 2.1):**
  - 10.1" `JD9366TC` MIPI-DSI panel (`800×1280` physical panel rotated via `LV_DISPLAY_ROTATION_90` to `1280×800` logical landscape, RGB565, 2 DSI lanes @ 1500 Mbps, 76 MHz DPI clock, DPHY LDO ch3 @ 2500 mV, IDF 6 DMA2D enabled) via fixed FFC/FPC cables (`LCD 45P → Adapter J1`, `Adapter J2 → P4C5 J6`).
  - Polled `JD9366TC` touch over shared `I2C_NUM_1` (`0x68`, 400 kHz, `TOUCH_INT_PIN = GPIO_NUM_NC`, `TOUCH_RST_PIN = GPIO_NUM_NC`, `DISPLAY_RESET_PIN = GPIO_NUM_NC`).
  - Backlight PWM enabled on `GPIO20` (`Adapter J3-1` `LCD_BL` → `P4C5 J4-31`, `PwmBacklight`, non-inverted, `25 kHz` LEDC PWM driving `SY7200` `EN/PWM`; `0%` = off, `100%` = full brightness, `self.screen.set_brightness` MCP tool + NVS persistence).
  - `PowerSaveTimer` idle lifecycle (`60 s` → dim to `10%` with `"sleepy"` emotion; `300 s` → screen off `0%` without `JD9366TC` panel sleep-in so polled `0x68` touch stays alive; wake via touch, `BOOT` button, or voice/notification `SetPowerSaveLevel`).
  - `J3-2` (`TP_INT` / `GPIO21`), `J3-4` (`TE` / `GPIO4`), `J3-3` (`LCD_RST` / `GPIO5`), `J3-5` (`TP_RST` / `GPIO6`), and Adapter `J4` remain unconnected/unused, and backlight control remains on `GPIO20` (not `GPIO23`).
- **Camera (Stage 1.4):**
  - Bundled SmartSens `SC2336` 2 MP 2-lane MIPI-CSI camera on P4C5 front `J1` (24P 0.5 mm FPC, zero jumper wires; dedicated on-board 24 MHz 1.8 V crystal oscillator `X1`).
  - SCCB shares `I2C_NUM_1` (`GPIO7` SDA / `GPIO8` SCL @ `100 kHz`, 7-bit address `0x30`, PID `0xCB3A`); `CSI_RST` (`GPIO26`) is driven strictly open-drain (`GPIO_MODE_OUTPUT_OD`, no internal pull-up/down) while `esp_video_init_csi_config_t` receives `reset_pin = GPIO_NUM_NC` and `pwdn_pin = GPIO_NUM_NC`.
  - Streams `1280×720` `RAW8` @ 30 fps through the ESP32-P4 ISP pipeline as native `UYVY` via `EspVideo` (`GetCamera()`), keeping `CONFIG_XIAOZHI_ENABLE_CAMERA_ENDIANNESS_SWAP` disabled.
- **SPI Flash, PSRAM & Co-processor Alignment:**
  - `CONFIG_SPI_FLASH_SUPPORT_BOYA_CHIP=y` is enabled in both variants for the carrier's 16 MB Boya NOR flash chip.
  - `CONFIG_SPIRAM_MALLOC_ALWAYSINTERNAL=0` and `CONFIG_ESP_HOSTED_MEMPOOL_PREFER_SPIRAM=y` are enabled in both variants so general small allocations and `ESP-Hosted` SDIO transport buffers prefer DMA-capable PSRAM, preserving internal SRAM for LVGL's 80 KB DSI DMA buffer, I2S DMA, and WakeNet/AFE.
  - The ESP32-C5 runs **ESP-Hosted 2.13.1** (`ESP32-C5_ESP-Hosted_v2.13.1_merged_0x0.bin`), matching the stock `espressif/esp_hosted` `^2.12.11` resolution (`2.13.1`) without a board-specific version pin. Keep the C5 and host `esp_hosted` major/minor lines aligned (2.13.x here).

## Audio Profiles (Build Variants)

Two mutually exclusive build variants isolate the Stage 1 on-board codec from the Stage 3 external reSpeaker Flex XVF3800 path (both the on-board `ES8311` and the Flex `TLV320AIC3104` share I2C address `0x18` on `GPIO7/8`):

1. **`osptek-p4c5-onboard-audio`** (`CONFIG_OSPTEK_P4C5_AUDIO_PROFILE_ONBOARD=y`)
   - On-board `ES8311` codec (`I2C_NUM_1` `0x18` on `GPIO7`/`GPIO8`) + `NS4150B` mono amp (`GPIO53`)
   - `I2S0` duplex @ 24 kHz: `MCLK=GPIO13`, `BCLK=GPIO12`, `WS=GPIO10`, `DOUT=GPIO9`, `DIN=GPIO11`
2. **`osptek-p4c5-respeaker-audio`** (`CONFIG_OSPTEK_P4C5_AUDIO_PROFILE_RESPEAKER=y`)
   - Completely compiles out `Es8311AudioCodec`, `I2S0` (`GPIO9–13`), `NS4150` (`GPIO53`), and `0x18` I2C traffic.
   - Enables `I2C_NUM_1` (`GPIO7`/`GPIO8`) for `JD9366TC` polled touch (`0x68`) and `SC2336` camera SCCB (`0x30`) alongside the `JD9366TC` MIPI-DSI display.
   - Uses `DummyAudioCodec` at 16 kHz until Stage 3 (`Xvf3800AudioCodec` on `I2S_NUM_1`, `GPIO27–30`).

## Build & Flash

Source ESP-IDF v6.x first, then build from `vendor/xiaozhi-esp32` using `scripts/build.py` (required for WakeNet AFE wake-word configuration and packing `srmodels` + `30_4` fonts / `noto-color-emoji_64` into `generated_assets.bin` on the `assets` partition; bare `idf.py build` leaves `CONFIG_WAKE_WORD_DISABLED=y` by default):

```bash
source /opt/esp-idf/export.sh

# Stage 2.1 (on-board ES8311 + NS4150 + 10.1" JD9366TC display/touch/backlight + SC2336 camera)
python3 scripts/build.py osptek/esp32-p4c5-ai-assistant --name osptek-p4c5-onboard-audio

# Stage 3 isolation scaffold (no ES8311 / NS4150 + 10.1" JD9366TC display/touch/backlight + SC2336 camera)
python3 scripts/build.py osptek/esp32-p4c5-ai-assistant --name osptek-p4c5-respeaker-audio
```

Set carrier switch `S1` to **UP (P4)** and flash over debug USB-C `J7` (`/dev/ttyACM0`):

```bash
idf.py -p /dev/ttyACM0 flash monitor
```

> **Note:** After initial provisioning/activation, always flash with `idf.py -p /dev/ttyACM0 flash` rather than writing `merged-binary.bin` at `0x0`, so the `nvs` partition (Wi-Fi credentials, board UUID, and activation state) is preserved.

## Controls & Bring-Up

- **Touch Interaction (`JD9366TC` @ `0x68`):**
  - Tapping anywhere on the 1280×800 screen toggles the voice chat state (`ToggleChatState()`) in both `default` and `wechat` display styles; tapping while in idle screen-off (`0%`) wakes the backlight to the saved NVS brightness without toggling chat.
- **Wi-Fi Provisioning & Re-Provisioning (`BOOT` / `GPIO35`):**
  - **Single click during startup** (`kDeviceStateStarting`) or **long press** (`OnLongPress` → `EnterWifiConfigMode()`) at any supported runtime state enters Wi-Fi configuration mode (`Xiaozhi-XXXX` SoftAP captive portal at `192.168.4.1`).
- **Offline Audio Loopback (`AudioTesting`):**
  - While in Wi-Fi configuration mode (`kDeviceStateWifiConfiguring`), a **single click** on `BOOT` toggles `kDeviceStateAudioTesting` (`EnableAudioTesting(true/false)`), routing the on-board MEMS mic directly to the `J9` speaker for offline hardware verification.
- **Conversation Toggle:**
  - Once connected and activated, a **single click** on `BOOT`, a screen tap, or the configured WakeNet wake word toggles/triggers the voice chat state.
- **Camera & Vision (`SC2336` @ `0x30`):**
  - `GetCamera()` exposes `EspVideo` so `McpTools` registers `self.camera.take_photo` for XiaoZhi vision queries (`Capture()` preview on the 1280×800 LCD + `Explain()` JPEG upload).
  - `scripts/build.py` exposes `camera_hmirror` and `camera_vflip` build options (both `false` by default).

## Current Stage Scope (Stage 2.1)

This stage enables 25 kHz LEDC PWM backlight dimming and idle screen power management (`Adapter J3-1` `LCD_BL` → `P4C5 J4-31` `GPIO20`, `PwmBacklight` non-inverted, `self.screen.set_brightness` MCP tool with NVS persistence, and `PowerSaveTimer` `60 s` dim to `10%` / `300 s` screen off `0%` with touch, `BOOT` button, and voice/notification wake) on top of the Stage 1.4 `SC2336` camera (`J1` 24P FPC, shared `I2C_NUM_1` `GPIO7`/`GPIO8` @ 100 kHz `0x30`, dedicated 24 MHz oscillator `X1`, open-drain `CSI_RST` on `GPIO26`, `1280×720` `RAW8` → ISP `UYVY`, `EspVideo`), Stage 1.3 `JD9366TC` MIPI-DSI display (`800×1280` physical panel, `LV_DISPLAY_ROTATION_90` → `1280×800` logical landscape, DMA2D) and polled `0x68` touch (`OsptekLcdDisplay` + `lvgl_port_add_touch`), `BOOT` button (`GPIO35`), Wi-Fi (`WifiBoard` via `ESP-Hosted` v2.13.1 on ESP32-C5), WakeNet/AFE voice loop (`ES8311` + `NS4150` on `J9`), and isolated audio profile selection. Adapter `J3-2..5` (`TP_INT` / `TE` / `LCD_RST` / `TP_RST`), Adapter `J4`, and `Xvf3800AudioCodec` (Stage 3) remain deferred.
