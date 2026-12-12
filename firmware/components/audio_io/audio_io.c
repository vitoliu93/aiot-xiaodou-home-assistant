#include "audio_io.h"

#include "bsp/esp-box-3.h"
#include "driver/gpio.h"
#include "driver/i2s_std.h"
#include "esp_codec_dev.h"
#include "esp_codec_dev_defaults.h"
#include "esp_log.h"
#include "sdkconfig.h"

#define WRITE_CHUNK 320

static const char *TAG = "audio_io";

static esp_codec_dev_handle_t s_spk;
static esp_codec_dev_handle_t s_mic;

/* The ES7210 runs in TDM mode: four 16-bit slots per frame. The I2S port reads them as
 * two 32-bit slots, and the speaker codec uses the same 32-bit stereo format. */
static esp_codec_dev_sample_info_t i2s_format(void)
{
    esp_codec_dev_sample_info_t fs = {
        .bits_per_sample = 32,
        .channel = 2,
        .sample_rate = AUDIO_IO_SAMPLE_RATE,
    };
    return fs;
}

static esp_codec_dev_handle_t mic_codec_new(void)
{
    audio_codec_i2c_cfg_t i2c_cfg = {
        .port = BSP_I2C_NUM,
        .addr = ES7210_CODEC_DEFAULT_ADDR,
        .bus_handle = bsp_i2c_get_handle(),
    };
    const audio_codec_ctrl_if_t *ctrl_if = audio_codec_new_i2c_ctrl(&i2c_cfg);
    if (!ctrl_if) {
        return NULL;
    }
    es7210_codec_cfg_t es7210_cfg = {
        .ctrl_if = ctrl_if,
        .mic_selected = ES7210_SEL_MIC1 | ES7210_SEL_MIC2 | ES7210_SEL_MIC3,
    };
    const audio_codec_if_t *codec_if = es7210_codec_new(&es7210_cfg);
    if (!codec_if) {
        return NULL;
    }
    esp_codec_dev_cfg_t dev_cfg = {
        .dev_type = ESP_CODEC_DEV_TYPE_IN,
        .codec_if = codec_if,
        .data_if = bsp_audio_get_codec_itf(),
    };
    return esp_codec_dev_new(&dev_cfg);
}

esp_err_t audio_io_init(void)
{
    ESP_ERROR_CHECK(bsp_i2c_init());

    i2s_std_config_t i2s_cfg = {
        .clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(AUDIO_IO_SAMPLE_RATE),
        .slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_32BIT, I2S_SLOT_MODE_STEREO),
        .gpio_cfg = {
            .mclk = BSP_I2S_MCLK,
            .bclk = BSP_I2S_SCLK,
            .ws = BSP_I2S_LCLK,
            .dout = BSP_I2S_DOUT,
            .din = BSP_I2S_DSIN,
        },
    };
    ESP_ERROR_CHECK(bsp_audio_init(&i2s_cfg));

    s_spk = bsp_audio_codec_speaker_init();
    s_mic = mic_codec_new();
    if (!s_spk || !s_mic) {
        ESP_LOGE(TAG, "codec init failed");
        return ESP_FAIL;
    }

    esp_codec_dev_sample_info_t fs = i2s_format();
    if (esp_codec_dev_open(s_mic, &fs) != ESP_CODEC_DEV_OK ||
        esp_codec_dev_open(s_spk, &fs) != ESP_CODEC_DEV_OK) {
        ESP_LOGE(TAG, "codec open failed");
        return ESP_FAIL;
    }
    esp_codec_dev_set_in_gain(s_mic, (float)CONFIG_XIAODOU_MIC_GAIN_DB);
    esp_codec_dev_set_in_channel_gain(s_mic, ESP_CODEC_DEV_MAKE_CHANNEL_MASK(2), 0.0f);
    audio_io_set_volume(CONFIG_XIAODOU_DEFAULT_VOLUME);
    return ESP_OK;
}

/* The mute key cuts power to the ES7210 through logic gates (GPIO1 high = mic on).
 * The codec loses its registers, so open it again when the mic comes back. */
static void reopen_mic_after_unmute(void)
{
    static int s_last = -1;
    int level = gpio_get_level(BSP_MUTE_STATUS);
    if (level == 1 && s_last == 0) {
        ESP_LOGI(TAG, "mic unmuted, reopening codec");
        esp_codec_dev_sample_info_t fs = i2s_format();
        esp_codec_dev_close(s_mic);
        if (esp_codec_dev_open(s_mic, &fs) == ESP_CODEC_DEV_OK) {
            esp_codec_dev_set_in_gain(s_mic, (float)CONFIG_XIAODOU_MIC_GAIN_DB);
            esp_codec_dev_set_in_channel_gain(s_mic, ESP_CODEC_DEV_MAKE_CHANNEL_MASK(2), 0.0f);
        }
    } else if (level == 0 && s_last != 0) {
        ESP_LOGW(TAG, "mic muted by the mute key");
    }
    s_last = level;
}

esp_err_t audio_io_read(int16_t *slots, int frames)
{
    reopen_mic_after_unmute();
    int bytes = frames * AUDIO_IO_MIC_SLOTS * (int)sizeof(int16_t);
    return esp_codec_dev_read(s_mic, slots, bytes) == ESP_CODEC_DEV_OK ? ESP_OK : ESP_FAIL;
}

esp_err_t audio_io_write(const int16_t *mono, int samples)
{
    static int32_t stereo[WRITE_CHUNK * 2];
    while (samples > 0) {
        int n = samples < WRITE_CHUNK ? samples : WRITE_CHUNK;
        for (int i = 0; i < n; i++) {
            int32_t v = (int32_t)((uint32_t)(uint16_t)mono[i] << 16);
            stereo[2 * i] = v;
            stereo[2 * i + 1] = v;
        }
        if (esp_codec_dev_write(s_spk, stereo, n * 8) != ESP_CODEC_DEV_OK) {
            return ESP_FAIL;
        }
        mono += n;
        samples -= n;
    }
    return ESP_OK;
}

void audio_io_set_volume(int percent)
{
    esp_codec_dev_set_out_vol(s_spk, percent);
}

void audio_io_mute(bool mute)
{
    esp_codec_dev_set_out_mute(s_spk, mute);
}
