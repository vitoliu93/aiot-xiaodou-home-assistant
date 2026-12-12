#include "playback.h"

#include <string.h>
#include "audio_io.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "sdkconfig.h"

#define BYTES_PER_MS (AUDIO_IO_SAMPLE_RATE * 2 / 1000)
#define CAPACITY (CONFIG_XIAODOU_PLAYBACK_BUFFER_MS * BYTES_PER_MS)
#define PREBUFFER (CONFIG_XIAODOU_PLAYBACK_PREBUFFER_MS * BYTES_PER_MS)
#define CHUNK_BYTES (20 * BYTES_PER_MS)
#define UNDERRUN_GAP_MS 500

static const char *TAG = "playback";

static uint8_t *s_ring;
static size_t s_head;
static size_t s_count;
static bool s_primed;
static bool s_muted;
static bool s_has_carry;
static uint8_t s_carry;
static SemaphoreHandle_t s_lock;
static uint32_t s_underruns;
static uint32_t s_overflows;
static bool s_drained;
static TickType_t s_drained_at;
static TickType_t s_primed_at;

static void ring_write(const uint8_t *data, size_t len)
{
    size_t tail = (s_head + s_count) % CAPACITY;
    size_t first = CAPACITY - tail < len ? CAPACITY - tail : len;
    memcpy(s_ring + tail, data, first);
    memcpy(s_ring, data + first, len - first);
    s_count += len;
}

static size_t ring_read(uint8_t *out, size_t max)
{
    size_t len = s_count < max ? s_count : max;
    size_t first = CAPACITY - s_head < len ? CAPACITY - s_head : len;
    memcpy(out, s_ring + s_head, first);
    memcpy(out + first, s_ring, len - first);
    s_head = (s_head + len) % CAPACITY;
    s_count -= len;
    return len;
}

void playback_push(const uint8_t *pcm, size_t len)
{
    xSemaphoreTake(s_lock, portMAX_DELAY);
    if (s_drained) {
        if (xTaskGetTickCount() - s_drained_at < pdMS_TO_TICKS(UNDERRUN_GAP_MS)) {
            s_underruns++;
        }
        s_drained = false;
    }
    if (s_has_carry && len > 0) {
        uint8_t pair[2] = {s_carry, pcm[0]};
        if (CAPACITY - s_count >= 2) {
            ring_write(pair, 2);
        }
        pcm++;
        len--;
        s_has_carry = false;
    }
    if (len & 1) {
        s_carry = pcm[len - 1];
        s_has_carry = true;
        len--;
    }
    size_t room = CAPACITY - s_count;
    if (len > room) {
        s_overflows++;
        ESP_LOGW(TAG, "buffer full, dropping %u bytes", (unsigned)(len - room));
        len = room & ~(size_t)1;
    }
    ring_write(pcm, len);
    xSemaphoreGive(s_lock);
}

void playback_flush(void)
{
    xSemaphoreTake(s_lock, portMAX_DELAY);
    s_head = 0;
    s_count = 0;
    s_has_carry = false;
    s_primed = false;
    s_drained = false;
    s_muted = true;
    xSemaphoreGive(s_lock);
    audio_io_mute(true);
}

void playback_get_stats(playback_stats_t *out)
{
    xSemaphoreTake(s_lock, portMAX_DELAY);
    out->underruns = s_underruns;
    out->overflows = s_overflows;
    out->buffer_ms = (uint32_t)(s_count / BYTES_PER_MS);
    xSemaphoreGive(s_lock);
}

uint32_t playback_playing_ms(void)
{
    xSemaphoreTake(s_lock, portMAX_DELAY);
    uint32_t ms = s_primed ? pdTICKS_TO_MS(xTaskGetTickCount() - s_primed_at) : 0;
    xSemaphoreGive(s_lock);
    return ms;
}

bool playback_active(void)
{
    xSemaphoreTake(s_lock, portMAX_DELAY);
    bool active = s_primed || s_count > 0;
    xSemaphoreGive(s_lock);
    return active;
}

static void playback_task(void *arg)
{
    static uint8_t chunk[CHUNK_BYTES];
    for (;;) {
        xSemaphoreTake(s_lock, portMAX_DELAY);
        if (!s_primed && s_count >= PREBUFFER) {
            s_primed = true;
            s_primed_at = xTaskGetTickCount();
        }
        bool unmute = s_primed && s_muted;
        if (unmute) {
            s_muted = false;
        }
        size_t n = s_primed ? ring_read(chunk, CHUNK_BYTES) : 0;
        if (s_primed && n == 0) {
            s_primed = false;
            s_drained = true;
            s_drained_at = xTaskGetTickCount();
        }
        xSemaphoreGive(s_lock);

        if (unmute) {
            audio_io_mute(false);
        }
        if (n == 0) {
            vTaskDelay(pdMS_TO_TICKS(5));
            continue;
        }
        audio_io_write((const int16_t *)chunk, (int)(n / 2));
    }
}

esp_err_t playback_init(void)
{
    s_ring = heap_caps_malloc(CAPACITY, MALLOC_CAP_8BIT);
    s_lock = xSemaphoreCreateMutex();
    if (!s_ring || !s_lock) {
        return ESP_ERR_NO_MEM;
    }
    s_muted = true;
    audio_io_mute(true);
    xTaskCreatePinnedToCore(playback_task, "playback", 4096, NULL, 6, NULL, 1);
    return ESP_OK;
}
