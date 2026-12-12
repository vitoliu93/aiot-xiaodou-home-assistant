#include "aec.h"

#include <math.h>
#include <stdlib.h>
#include <string.h>
#include "audio_io.h"
#include "esp_timer.h"
#include "esp_afe_config.h"
#include "esp_afe_sr_models.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "model_path.h"
#include "sdkconfig.h"

static const char *TAG = "aec";

static const esp_afe_sr_iface_t *s_afe;
static esp_afe_sr_data_t *s_data;
static aec_frame_cb_t s_cb;
static int s_feed_frames;
static int s_feed_slots;

#define CLIP_LEVEL 32000
#define PLAYING_RMS 100
#define SOUND_PEAK 2000

static portMUX_TYPE s_lock = portMUX_INITIALIZER_UNLOCKED;
static int s_ref_slot = -1;
static int s_mic_slot = -1;
static int s_ref_peak, s_mic_peak;
static double s_ref_sq;
static uint32_t s_ref_n, s_ref_clipped, s_mic_clipped;
static int64_t s_mark_us;
static int s_sound_ms = -1;

static void measure(const int16_t *buf, int frames)
{
    int ref_peak = 0, mic_peak = 0;
    uint32_t ref_clip = 0, mic_clip = 0;
    double sq = 0;
    for (int i = 0; i < frames; i++) {
        const int16_t *f = buf + i * s_feed_slots;
        if (s_ref_slot >= 0) {
            int v = abs(f[s_ref_slot]);
            ref_peak = v > ref_peak ? v : ref_peak;
            ref_clip += v >= CLIP_LEVEL;
            sq += (double)v * v;
        }
        if (s_mic_slot >= 0) {
            int v = abs(f[s_mic_slot]);
            mic_peak = v > mic_peak ? v : mic_peak;
            mic_clip += v >= CLIP_LEVEL;
        }
    }
    bool playing = sq >= (double)PLAYING_RMS * PLAYING_RMS * frames;
    portENTER_CRITICAL(&s_lock);
    s_ref_peak = ref_peak > s_ref_peak ? ref_peak : s_ref_peak;
    s_mic_peak = mic_peak > s_mic_peak ? mic_peak : s_mic_peak;
    s_ref_clipped += ref_clip;
    s_mic_clipped += mic_clip;
    if (s_mark_us && ref_peak >= SOUND_PEAK) {
        s_sound_ms = (int)((esp_timer_get_time() - s_mark_us) / 1000);
        s_mark_us = 0;
    }
    if (playing) {
        s_ref_sq += sq;
        s_ref_n += frames;
    }
    portEXIT_CRITICAL(&s_lock);
}

void aec_mark_sound(void)
{
    portENTER_CRITICAL(&s_lock);
    s_mark_us = esp_timer_get_time();
    portEXIT_CRITICAL(&s_lock);
}

void aec_take_levels(aec_levels_t *out)
{
    portENTER_CRITICAL(&s_lock);
    out->ref_peak = s_ref_peak;
    out->mic_peak = s_mic_peak;
    out->ref_rms = s_ref_n ? (int)sqrt(s_ref_sq / s_ref_n) : 0;
    out->ref_clipped = s_ref_clipped;
    out->mic_clipped = s_mic_clipped;
    out->sound_ms = s_sound_ms;
    s_sound_ms = -1;
    s_ref_peak = s_mic_peak = 0;
    s_ref_sq = 0;
    s_ref_n = 0;
    portEXIT_CRITICAL(&s_lock);
}

static void feed_task(void *arg)
{
    int16_t *buf = heap_caps_malloc(s_feed_frames * s_feed_slots * sizeof(int16_t), MALLOC_CAP_8BIT);
    configASSERT(buf);
    for (;;) {
        if (audio_io_read(buf, s_feed_frames) == ESP_OK) {
            measure(buf, s_feed_frames);
            s_afe->feed(s_data, buf);
        } else {
            vTaskDelay(pdMS_TO_TICKS(10));
        }
    }
}

static void fetch_task(void *arg)
{
    for (;;) {
        afe_fetch_result_t *res = s_afe->fetch(s_data);
        if (!res || res->ret_value == ESP_FAIL) {
            continue;
        }
        aec_frame_t frame = {
            .pcm = res->data,
            .samples = res->data_size / (int)sizeof(int16_t),
            .wake_word = res->wakeup_state == WAKENET_DETECTED,
            .speech = res->vad_state == VAD_SPEECH,
        };
        s_cb(&frame);
    }
}

esp_err_t aec_init(aec_frame_cb_t cb)
{
    s_cb = cb;
    srmodel_list_t *models = esp_srmodel_init("model");
    if (!models) {
        ESP_LOGE(TAG, "model partition not found");
        return ESP_FAIL;
    }
    afe_config_t *cfg = afe_config_init(CONFIG_XIAODOU_AFE_INPUT_FORMAT, models, AFE_TYPE_FD, AFE_MODE_LOW_COST);
    if (!cfg) {
        return ESP_FAIL;
    }
    cfg->aec_init = true;
    cfg->aec_mode = AEC_MODE_FD_LOW_COST;
    cfg->se_init = false;
    cfg->ns_init = false;
    cfg->agc_init = true;
    cfg->vad_init = true;
    cfg->wakenet_init = true;
    cfg->wakenet_model_name = esp_srmodel_filter(models, ESP_WN_PREFIX, NULL);
    cfg->memory_alloc_mode = AFE_MEMORY_ALLOC_MORE_PSRAM;
    cfg = afe_config_check(cfg);
    if (!cfg->wakenet_model_name) {
        ESP_LOGE(TAG, "no WakeNet model in the model partition");
        return ESP_FAIL;
    }

    s_afe = esp_afe_handle_from_config(cfg);
    s_data = s_afe->create_from_config(cfg);
    afe_config_free(cfg);
    if (!s_data) {
        return ESP_FAIL;
    }
    s_feed_frames = s_afe->get_feed_chunksize(s_data);
    s_feed_slots = s_afe->get_feed_channel_num(s_data);
    ESP_LOGI(TAG, "feed %d frames x %d slots, fetch %d samples",
             s_feed_frames, s_feed_slots, s_afe->get_fetch_chunksize(s_data));
    if (s_feed_slots != AUDIO_IO_MIC_SLOTS) {
        ESP_LOGE(TAG, "AFE input format must have %d slots", AUDIO_IO_MIC_SLOTS);
        return ESP_ERR_INVALID_STATE;
    }

    const char *fmt = CONFIG_XIAODOU_AFE_INPUT_FORMAT;
    const char *r = strchr(fmt, 'R'), *m = strchr(fmt, 'M');
    s_ref_slot = r ? (int)(r - fmt) : -1;
    s_mic_slot = m ? (int)(m - fmt) : -1;

    xTaskCreatePinnedToCore(feed_task, "afe_feed", 4096, NULL, 7, NULL, 0);
    xTaskCreatePinnedToCore(fetch_task, "afe_fetch", 6144, NULL, 6, NULL, 1);
    return ESP_OK;
}
