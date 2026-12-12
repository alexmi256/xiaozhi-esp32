#include "application.h"
#include "button.h"
#include "wifi_board.h"

#if CONFIG_OSPTEK_P4C5_AUDIO_PROFILE_ONBOARD
#include "codecs/es8311_audio_codec.h"
#elif CONFIG_OSPTEK_P4C5_AUDIO_PROFILE_RESPEAKER
#include "codecs/dummy_audio_codec.h"
#else
#error "Select an OSPTEK P4C5 audio profile"
#endif

#include "config.h"

#if CONFIG_OSPTEK_P4C5_AUDIO_PROFILE_ONBOARD
#include <driver/i2c_master.h>
#endif

#include <esp_log.h>

#define TAG "OsptekEsp32P4c5Board"

class OsptekEsp32P4c5Board : public WifiBoard {
private:
#if CONFIG_OSPTEK_P4C5_AUDIO_PROFILE_ONBOARD
    i2c_master_bus_handle_t codec_i2c_bus_ = nullptr;
#endif
    Button boot_button_;

#if CONFIG_OSPTEK_P4C5_AUDIO_PROFILE_ONBOARD
    void InitializeI2cBus() {
        i2c_master_bus_config_t i2c_bus_config = {
            .i2c_port = AUDIO_CODEC_I2C_PORT,
            .sda_io_num = AUDIO_CODEC_I2C_SDA_PIN,
            .scl_io_num = AUDIO_CODEC_I2C_SCL_PIN,
            .clk_source = I2C_CLK_SRC_DEFAULT,
            .glitch_ignore_cnt = 7,
            .intr_priority = 0,
            .trans_queue_depth = 0,
            .flags =
                {
                    .enable_internal_pullup = 1,
                },
        };
        ESP_ERROR_CHECK(i2c_new_master_bus(&i2c_bus_config, &codec_i2c_bus_));
    }
#endif

    void InitializeButtons() {
        boot_button_.OnClick([this]() {
            auto& app = Application::GetInstance();
            if (app.GetDeviceState() == kDeviceStateStarting) {
                EnterWifiConfigMode();
                return;
            }
            app.ToggleChatState();
        });
        boot_button_.OnLongPress([this]() { EnterWifiConfigMode(); });
    }

public:
    OsptekEsp32P4c5Board() : boot_button_(BOOT_BUTTON_GPIO) {
#if CONFIG_OSPTEK_P4C5_AUDIO_PROFILE_ONBOARD
        InitializeI2cBus();
#endif
        InitializeButtons();
        ESP_LOGI(TAG, "Initialized OSPTEK ESP32-P4C5 board (SKU=%s)", BOARD_NAME);
    }

    virtual AudioCodec* GetAudioCodec() override {
#if CONFIG_OSPTEK_P4C5_AUDIO_PROFILE_ONBOARD
        static Es8311AudioCodec audio_codec(
            codec_i2c_bus_, AUDIO_CODEC_I2C_PORT, AUDIO_INPUT_SAMPLE_RATE, AUDIO_OUTPUT_SAMPLE_RATE,
            AUDIO_I2S_GPIO_MCLK, AUDIO_I2S_GPIO_BCLK, AUDIO_I2S_GPIO_WS, AUDIO_I2S_GPIO_DOUT,
            AUDIO_I2S_GPIO_DIN, AUDIO_CODEC_PA_PIN, AUDIO_CODEC_ES8311_ADDR, true, false);
        return &audio_codec;
#elif CONFIG_OSPTEK_P4C5_AUDIO_PROFILE_RESPEAKER
        static DummyAudioCodec audio_codec(AUDIO_INPUT_SAMPLE_RATE, AUDIO_OUTPUT_SAMPLE_RATE);
        return &audio_codec;
#endif
    }
};

DECLARE_BOARD(OsptekEsp32P4c5Board);
