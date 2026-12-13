#include "application.h"
#include "button.h"
#include "config.h"
#include "display/lcd_display.h"
#include "esp_lcd_jd9366.h"
#include "esp_lcd_touch_jd9366.h"
#include "esp_video.h"
#include "lcd_init_cmds.h"
#include "power_save_timer.h"
#include "wifi_board.h"

#if CONFIG_OSPTEK_P4C5_AUDIO_PROFILE_ONBOARD
#include "codecs/es8311_audio_codec.h"
#elif CONFIG_OSPTEK_P4C5_AUDIO_PROFILE_RESPEAKER
#include "codecs/dummy_audio_codec.h"
#else
#error "Select an OSPTEK P4C5 audio profile"
#endif

#include <driver/gpio.h>
#include <driver/i2c_master.h>
#include <esp_idf_version.h>
#include <esp_lcd_mipi_dsi.h>
#include <esp_lcd_panel_io.h>
#include <esp_lcd_panel_ops.h>
#include <esp_ldo_regulator.h>
#include <esp_log.h>
#include <esp_lvgl_port.h>
#include <esp_timer.h>
#include <freertos/FreeRTOS.h>
#include <freertos/task.h>

#include <atomic>

#define TAG "OsptekEsp32P4c5Board"

class OsptekLcdDisplay : public MipiLcdDisplay {
public:
    OsptekLcdDisplay(esp_lcd_panel_io_handle_t panel_io, esp_lcd_panel_handle_t panel)
        : MipiLcdDisplay(panel_io, panel, DISPLAY_WIDTH, DISPLAY_HEIGHT, DISPLAY_OFFSET_X,
                         DISPLAY_OFFSET_Y, DISPLAY_MIRROR_X, DISPLAY_MIRROR_Y, DISPLAY_SWAP_XY) {
#if DISPLAY_ROTATION_DEGREES == 90
        if (display_ != nullptr && Lock(0)) {
            lv_display_set_rotation(display_, LV_DISPLAY_ROTATION_90);
            width_ = DISPLAY_HEIGHT;
            height_ = DISPLAY_WIDTH;
            Unlock();
        }
#elif DISPLAY_ROTATION_DEGREES == 180
        if (display_ != nullptr && Lock(0)) {
            lv_display_set_rotation(display_, LV_DISPLAY_ROTATION_180);
            Unlock();
        }
#elif DISPLAY_ROTATION_DEGREES == 270
        if (display_ != nullptr && Lock(0)) {
            lv_display_set_rotation(display_, LV_DISPLAY_ROTATION_270);
            width_ = DISPLAY_HEIGHT;
            height_ = DISPLAY_WIDTH;
            Unlock();
        }
#endif
    }

    void SetupUI() override {
        MipiLcdDisplay::SetupUI();
        DisplayLockGuard lock(this);

        for (lv_obj_t* obj : {lv_screen_active(), container_, content_}) {
            if (obj == nullptr) {
                continue;
            }
            lv_obj_add_flag(obj, LV_OBJ_FLAG_CLICKABLE);
            lv_obj_add_event_cb(obj, OnTap, LV_EVENT_CLICKED, nullptr);
        }

        // Clear CLICKABLE on overlay bars/boxes so taps anywhere on the screen
        // reach container_/content_/screen in both default and wechat styles.
        for (lv_obj_t* overlay :
             {emoji_box_, top_bar_, status_bar_, bottom_bar_, low_battery_popup_}) {
            ClearClickableRecursive(overlay);
        }

        if (content_ != nullptr) {
            lv_obj_add_event_cb(
                content_,
                [](lv_event_t* event) {
                    auto* chat = static_cast<lv_obj_t*>(lv_event_get_user_data(event));
                    uint32_t count = lv_obj_get_child_cnt(chat);
                    if (count > 0) {
                        lv_obj_add_flag(lv_obj_get_child(chat, count - 1),
                                        LV_OBJ_FLAG_EVENT_BUBBLE);
                    }
                },
                LV_EVENT_CHILD_CREATED, content_);
        }
    }

private:
    static void ClearClickableRecursive(lv_obj_t* obj) {
        if (obj == nullptr) {
            return;
        }
        lv_obj_remove_flag(obj, LV_OBJ_FLAG_CLICKABLE);
        uint32_t child_count = lv_obj_get_child_cnt(obj);
        for (uint32_t i = 0; i < child_count; ++i) {
            ClearClickableRecursive(lv_obj_get_child(obj, i));
        }
    }

    static void OnTap(lv_event_t* event);
};

using TouchReadDataFn = esp_err_t (*)(esp_lcd_touch_handle_t);
static TouchReadDataFn jd9366_touch_read_data = nullptr;

static esp_err_t ReadJd9366TouchDataForLvgl(esp_lcd_touch_handle_t touch);

class OsptekEsp32P4c5Board : public WifiBoard {
private:
    enum class DisplaySleepState {
        kAwake,
        kDimmed,
        kScreenOff,
    };

    static OsptekEsp32P4c5Board* s_instance_;

    i2c_master_bus_handle_t codec_i2c_bus_ = nullptr;
    esp_ldo_channel_handle_t dsi_phy_power_ = nullptr;
    esp_lcd_dsi_bus_handle_t dsi_bus_ = nullptr;
    esp_lcd_panel_io_handle_t touch_io_ = nullptr;
    esp_lcd_touch_handle_t tp_ = nullptr;
    lv_indev_t* touch_indev_ = nullptr;
    LcdDisplay* display_ = nullptr;
    EspVideo* camera_ = nullptr;
    PowerSaveTimer* power_save_timer_ = nullptr;
    Button boot_button_;
    std::atomic<DisplaySleepState> display_sleep_state_{DisplaySleepState::kAwake};
    std::atomic<int64_t> last_activity_us_{0};
    std::atomic<uint32_t> activity_epoch_{0};
    std::atomic<bool> wake_pending_{false};
    std::atomic<bool> wake_tap_suppressed_{false};

    void InitializeI2cBus() {
        i2c_master_bus_config_t i2c_bus_config = {};
        i2c_bus_config.i2c_port = AUDIO_CODEC_I2C_PORT;
        i2c_bus_config.sda_io_num = AUDIO_CODEC_I2C_SDA_PIN;
        i2c_bus_config.scl_io_num = AUDIO_CODEC_I2C_SCL_PIN;
        i2c_bus_config.clk_source = I2C_CLK_SRC_DEFAULT;
        i2c_bus_config.glitch_ignore_cnt = 7;
        i2c_bus_config.intr_priority = 0;
        i2c_bus_config.trans_queue_depth = 0;
        i2c_bus_config.flags.enable_internal_pullup = 1;
        ESP_ERROR_CHECK(i2c_new_master_bus(&i2c_bus_config, &codec_i2c_bus_));
    }

    void InitializeLcd() {
        esp_ldo_channel_config_t ldo_config = {};
        ldo_config.chan_id = MIPI_DSI_PHY_PWR_LDO_CHAN;
        ldo_config.voltage_mv = MIPI_DSI_PHY_PWR_LDO_VOLTAGE_MV;
        ESP_ERROR_CHECK(esp_ldo_acquire_channel(&ldo_config, &dsi_phy_power_));

        esp_lcd_dsi_bus_config_t bus_config = {};
        bus_config.bus_id = 0;
        bus_config.num_data_lanes = LCD_MIPI_DSI_LANE_NUM;
        bus_config.phy_clk_src = MIPI_DSI_PHY_PLLREF_CLK_SRC_DEFAULT;
        bus_config.lane_bit_rate_mbps = LCD_MIPI_DSI_LANE_BITRATE_MBPS;
        ESP_ERROR_CHECK(esp_lcd_new_dsi_bus(&bus_config, &dsi_bus_));

        esp_lcd_panel_io_handle_t panel_io = nullptr;
        esp_lcd_dbi_io_config_t dbi_config = {};
        dbi_config.virtual_channel = 0;
        dbi_config.lcd_cmd_bits = 8;
        dbi_config.lcd_param_bits = 8;
        ESP_ERROR_CHECK(esp_lcd_new_panel_io_dbi(dsi_bus_, &dbi_config, &panel_io));

        esp_lcd_dpi_panel_config_t dpi_config = {};
        dpi_config.dpi_clk_src = MIPI_DSI_DPI_CLK_SRC_DEFAULT;
        dpi_config.dpi_clock_freq_mhz = LCD_DPI_CLOCK_FREQ_MHZ;
        dpi_config.virtual_channel = 0;
#if ESP_IDF_VERSION >= ESP_IDF_VERSION_VAL(6, 0, 0)
        dpi_config.in_color_format = LCD_COLOR_FMT_RGB565;
        dpi_config.out_color_format = LCD_COLOR_FMT_RGB565;
#else
        dpi_config.pixel_format = LCD_COLOR_PIXEL_FORMAT_RGB565;
#endif
        dpi_config.num_fbs = 1;
        dpi_config.video_timing.h_size = DISPLAY_WIDTH;
        dpi_config.video_timing.v_size = DISPLAY_HEIGHT;
        dpi_config.video_timing.hsync_pulse_width = LCD_HSYNC_PULSE_WIDTH;
        dpi_config.video_timing.hsync_back_porch = LCD_HSYNC_BACK_PORCH;
        dpi_config.video_timing.hsync_front_porch = LCD_HSYNC_FRONT_PORCH;
        dpi_config.video_timing.vsync_pulse_width = LCD_VSYNC_PULSE_WIDTH;
        dpi_config.video_timing.vsync_back_porch = LCD_VSYNC_BACK_PORCH;
        dpi_config.video_timing.vsync_front_porch = LCD_VSYNC_FRONT_PORCH;

        jd9366_vendor_config_t vendor_config = {};
        vendor_config.init_cmds = lcd_init_cmds;
        vendor_config.init_cmds_size = lcd_init_cmds_size;
        vendor_config.mipi_config.dsi_bus = dsi_bus_;
        vendor_config.mipi_config.dpi_config = &dpi_config;

        esp_lcd_panel_dev_config_t panel_config = {};
        panel_config.reset_gpio_num = DISPLAY_RESET_PIN;
        panel_config.rgb_ele_order = LCD_RGB_ELEMENT_ORDER_RGB;
        panel_config.bits_per_pixel = 16;
        panel_config.vendor_config = &vendor_config;

        esp_lcd_panel_handle_t panel = nullptr;
        ESP_ERROR_CHECK(esp_lcd_new_panel_jd9366(panel_io, &panel_config, &panel));
#if ESP_IDF_VERSION >= ESP_IDF_VERSION_VAL(6, 0, 0)
        ESP_ERROR_CHECK(esp_lcd_dpi_panel_enable_dma2d(panel));
#endif
        ESP_ERROR_CHECK(esp_lcd_panel_reset(panel));
        ESP_ERROR_CHECK(esp_lcd_panel_init(panel));
        ESP_ERROR_CHECK(esp_lcd_panel_disp_on_off(panel, true));

        display_ = new OsptekLcdDisplay(panel_io, panel);
    }

    void InitializeTouch() {
        esp_lcd_panel_io_i2c_config_t tp_io_config = {};
        tp_io_config.dev_addr = TOUCH_I2C_ADDR;
        tp_io_config.scl_speed_hz = TOUCH_I2C_CLK_HZ;
        tp_io_config.control_phase_bytes = 1;
        tp_io_config.lcd_cmd_bits = 32;
        tp_io_config.flags.disable_control_phase = 1;

        esp_err_t err = esp_lcd_new_panel_io_i2c(codec_i2c_bus_, &tp_io_config, &touch_io_);
        if (err != ESP_OK) {
            ESP_LOGE(TAG, "Failed to create JD9366 touch I2C IO at 0x%02X: %s", TOUCH_I2C_ADDR,
                     esp_err_to_name(err));
            return;
        }

        esp_lcd_touch_config_t tp_cfg = {};
        tp_cfg.x_max = DISPLAY_WIDTH;
        tp_cfg.y_max = DISPLAY_HEIGHT;
        tp_cfg.rst_gpio_num = TOUCH_RST_PIN;
        tp_cfg.int_gpio_num = TOUCH_INT_PIN;

        err = esp_lcd_touch_new_i2c_jd9366(touch_io_, &tp_cfg, &tp_);
        if (err != ESP_OK) {
            ESP_LOGE(TAG, "Failed to initialize JD9366 touch at 0x%02X: %s", TOUCH_I2C_ADDR,
                     esp_err_to_name(err));
            esp_lcd_panel_io_del(touch_io_);
            touch_io_ = nullptr;
            return;
        }

        jd9366_touch_read_data = tp_->read_data;
        tp_->read_data = ReadJd9366TouchDataForLvgl;

        lv_display_t* lv_disp = lv_display_get_default();
        if (lv_disp == nullptr) {
            ESP_LOGE(TAG, "Cannot register touch input without an LVGL display");
            esp_lcd_touch_del(tp_);
            tp_ = nullptr;
            esp_lcd_panel_io_del(touch_io_);
            touch_io_ = nullptr;
            return;
        }

        lvgl_port_touch_cfg_t lv_touch_config = {};
        lv_touch_config.disp = lv_disp;
        lv_touch_config.handle = tp_;
        touch_indev_ = lvgl_port_add_touch(&lv_touch_config);
        if (touch_indev_ == nullptr) {
            ESP_LOGE(TAG, "Failed to register JD9366 touch input with LVGL");
            esp_lcd_touch_del(tp_);
            tp_ = nullptr;
            esp_lcd_panel_io_del(touch_io_);
            touch_io_ = nullptr;
            return;
        }

        ESP_LOGI(TAG, "JD9366 polled touch initialized at 0x%02X", TOUCH_I2C_ADDR);
    }

    void InitializeCamera() {
        // CSI_RST (GPIO26) is level-shifted to 1.8 V via D16 (1N4148WT) + R20 (10 kOhm pull-up to
        // 1V8). Drive it open-drain only and pass GPIO_NUM_NC to esp_video so sc2336_power_on()
        // never reconfigures GPIO26 as push-pull 3.3 V.
        gpio_config_t rst_cfg = {};
        rst_cfg.pin_bit_mask = 1ULL << CAMERA_RESET_PIN;
        rst_cfg.mode = GPIO_MODE_OUTPUT_OD;
        rst_cfg.pull_up_en = GPIO_PULLUP_DISABLE;
        rst_cfg.pull_down_en = GPIO_PULLDOWN_DISABLE;
        rst_cfg.intr_type = GPIO_INTR_DISABLE;
        ESP_ERROR_CHECK(gpio_config(&rst_cfg));
        ESP_ERROR_CHECK(gpio_set_level(CAMERA_RESET_PIN, 0));
        vTaskDelay(pdMS_TO_TICKS(10));
        ESP_ERROR_CHECK(gpio_set_level(CAMERA_RESET_PIN, 1));
        vTaskDelay(pdMS_TO_TICKS(10));

        esp_video_init_csi_config_t csi_config = {
            .sccb_config =
                {
                    .init_sccb = false,
                    .i2c_handle = codec_i2c_bus_,
                    .freq = CAMERA_SCCB_CLK_HZ,
                },
            .reset_pin = GPIO_NUM_NC,
            .pwdn_pin = CAMERA_PWDN_PIN,
        };
        esp_video_init_config_t cam_config = {};
        cam_config.csi = &csi_config;
        camera_ = new EspVideo(cam_config);
    }

    void InitializeButtons() {
        boot_button_.OnClick([this]() {
            NotifyActivityFromBackground();
            auto& app = Application::GetInstance();
            if (app.GetDeviceState() == kDeviceStateStarting) {
                EnterWifiConfigMode();
                return;
            }
            app.ToggleChatState();
        });
        boot_button_.OnLongPress([this]() {
            NotifyActivityFromBackground();
            EnterWifiConfigMode();
        });
    }

    void InitializePowerSaveTimer() {
        power_save_timer_ =
            new PowerSaveTimer(-1, DISPLAY_IDLE_DIM_SECONDS, DISPLAY_IDLE_OFF_SECONDS);
        power_save_timer_->OnEnterSleepMode([this]() {
            const uint32_t epoch = activity_epoch_.load(std::memory_order_acquire);
            Application::GetInstance().Schedule([this, epoch]() {
                if (epoch != activity_epoch_.load(std::memory_order_acquire)) {
                    return;
                }
                if (!Application::GetInstance().CanEnterSleepMode()) {
                    return;
                }
                if (display_sleep_state_.load(std::memory_order_relaxed) !=
                    DisplaySleepState::kAwake) {
                    return;
                }
                if (esp_timer_get_time() - last_activity_us_.load(std::memory_order_relaxed) <
                    1000000) {
                    return;
                }
                display_sleep_state_.store(DisplaySleepState::kDimmed, std::memory_order_release);
                if (display_ != nullptr) {
                    display_->SetPowerSaveMode(true);
                }
                auto* bl = GetBacklight();
                if (bl->brightness() > DISPLAY_IDLE_DIM_BRIGHTNESS) {
                    bl->SetBrightness(DISPLAY_IDLE_DIM_BRIGHTNESS);
                }
            });
        });
        power_save_timer_->OnShutdownRequest([this]() {
            const uint32_t epoch = activity_epoch_.load(std::memory_order_acquire);
            Application::GetInstance().Schedule([this, epoch]() {
                if (epoch != activity_epoch_.load(std::memory_order_acquire)) {
                    return;
                }
                if (!Application::GetInstance().CanEnterSleepMode()) {
                    return;
                }
                if (display_sleep_state_.load(std::memory_order_relaxed) ==
                    DisplaySleepState::kScreenOff) {
                    return;
                }
                if (esp_timer_get_time() - last_activity_us_.load(std::memory_order_relaxed) <
                    1000000) {
                    return;
                }
                display_sleep_state_.store(DisplaySleepState::kScreenOff,
                                           std::memory_order_release);
                GetBacklight()->SetBrightness(0);
            });
        });
        power_save_timer_->OnExitSleepMode([this]() {
            Application::GetInstance().Schedule([this]() { RestoreFromIdleSleep(); });
        });
        power_save_timer_->SetEnabled(true);
    }

    void RestoreFromIdleSleep() {
        if (display_sleep_state_.load(std::memory_order_relaxed) == DisplaySleepState::kAwake) {
            return;
        }
        display_sleep_state_.store(DisplaySleepState::kAwake, std::memory_order_release);
        if (display_ != nullptr) {
            display_->SetPowerSaveMode(false);
        }
        GetBacklight()->RestoreBrightness();
    }

public:
    OsptekEsp32P4c5Board() : boot_button_(BOOT_BUTTON_GPIO) {
        s_instance_ = this;
        last_activity_us_.store(esp_timer_get_time(), std::memory_order_relaxed);
        InitializeI2cBus();
        InitializeLcd();
        GetBacklight()->RestoreBrightness();
        InitializeTouch();
        InitializeCamera();
        InitializeButtons();
        InitializePowerSaveTimer();
        ESP_LOGI(TAG, "Initialized OSPTEK ESP32-P4C5 board (SKU=%s)", BOARD_NAME);
    }

    ~OsptekEsp32P4c5Board() override {
        if (power_save_timer_ != nullptr) {
            delete power_save_timer_;
            power_save_timer_ = nullptr;
        }
        if (s_instance_ == this) {
            s_instance_ = nullptr;
        }
    }

    bool IsScreenAsleep() const {
        return display_sleep_state_.load(std::memory_order_acquire) ==
               DisplaySleepState::kScreenOff;
    }

    void SetWakeTapSuppressed(bool suppressed) {
        wake_tap_suppressed_.store(suppressed, std::memory_order_relaxed);
    }

    void RecordTouchHoldActivity() {
        last_activity_us_.store(esp_timer_get_time(), std::memory_order_relaxed);
    }

    void NotifyActivityFromBackground() {
        last_activity_us_.store(esp_timer_get_time(), std::memory_order_relaxed);
        activity_epoch_.fetch_add(1, std::memory_order_acq_rel);
        if (!wake_pending_.exchange(true, std::memory_order_acq_rel)) {
            Application::GetInstance().Schedule([this]() {
                wake_pending_.store(false, std::memory_order_release);
                if (power_save_timer_ != nullptr) {
                    power_save_timer_->WakeUp();
                }
                RestoreFromIdleSleep();
            });
        }
    }

    static OsptekEsp32P4c5Board* GetInstanceIfCreated() { return s_instance_; }

    static bool ConsumeWakeTapSuppression() {
        return s_instance_ != nullptr &&
               s_instance_->wake_tap_suppressed_.exchange(false, std::memory_order_relaxed);
    }

    virtual Backlight* GetBacklight() override {
        static PwmBacklight backlight(DISPLAY_BACKLIGHT_PIN, DISPLAY_BACKLIGHT_OUTPUT_INVERT,
                                      DISPLAY_BACKLIGHT_PWM_FREQ_HZ);
        return &backlight;
    }

    virtual void SetPowerSaveLevel(PowerSaveLevel level) override {
        if (level != PowerSaveLevel::LOW_POWER) {
            NotifyActivityFromBackground();
        }
        WifiBoard::SetPowerSaveLevel(level);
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

    virtual Display* GetDisplay() override { return display_; }

    virtual Camera* GetCamera() override { return camera_; }
};

OsptekEsp32P4c5Board* OsptekEsp32P4c5Board::s_instance_ = nullptr;

void OsptekLcdDisplay::OnTap(lv_event_t*) {
    if (OsptekEsp32P4c5Board::ConsumeWakeTapSuppression()) {
        ESP_LOGI(TAG, "Touch wake from screen-off: ignoring chat toggle");
        return;
    }
    ESP_LOGI(TAG, "Touch tap: toggling chat state");
    Application::GetInstance().ToggleChatState();
}

static esp_err_t ReadJd9366TouchDataForLvgl(esp_lcd_touch_handle_t touch) {
    if (jd9366_touch_read_data == nullptr) {
        return ESP_ERR_INVALID_STATE;
    }

    esp_err_t err = jd9366_touch_read_data(touch);
    if (err != ESP_OK) {
        portENTER_CRITICAL(&touch->data.lock);
        touch->data.points = 0;
        portEXIT_CRITICAL(&touch->data.lock);

        static int64_t last_warn_us = 0;
        int64_t now_us = esp_timer_get_time();
        if (now_us - last_warn_us >= 5000000) {
            last_warn_us = now_us;
            ESP_LOGW(TAG, "JD9366 touch read error (%s), discarding frame", esp_err_to_name(err));
        }
        return ESP_OK;
    }

    static bool was_pressed = false;
    uint8_t points = 0;
    portENTER_CRITICAL(&touch->data.lock);
    points = touch->data.points;
    portEXIT_CRITICAL(&touch->data.lock);

    const bool pressed = (points > 0);
    if (pressed && !was_pressed) {
        if (auto* board = OsptekEsp32P4c5Board::GetInstanceIfCreated()) {
            const bool asleep = board->IsScreenAsleep();
            board->SetWakeTapSuppressed(asleep);
            board->NotifyActivityFromBackground();
        }
    } else if (pressed && was_pressed) {
        if (auto* board = OsptekEsp32P4c5Board::GetInstanceIfCreated()) {
            board->RecordTouchHoldActivity();
        }
    }
    was_pressed = pressed;
    return ESP_OK;
}

DECLARE_BOARD(OsptekEsp32P4c5Board);
