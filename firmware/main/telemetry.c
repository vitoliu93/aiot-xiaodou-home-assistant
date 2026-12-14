#include "telemetry.h"

#include <stdio.h>
#include "aec.h"
#include "esp_heap_caps.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "lan_link.h"
#include "playback.h"
#include "session.h"
#include "wake.h"

#define PERIOD_MS 10000

void telemetry_send(void)
{
    if (!lan_link_connected()) {
        return;
    }
    char msg[704];
    size_t n = 0;
    n += snprintf(msg + n, sizeof(msg) - n, "{\"type\":\"telemetry\",\"uptime_s\":%lld",
                  (long long)(esp_timer_get_time() / 1000000));
    int rssi;
    if (lan_link_rssi(&rssi)) {
        n += snprintf(msg + n, sizeof(msg) - n, ",\"rssi_dbm\":%d", rssi);
    }
    n += snprintf(msg + n, sizeof(msg) - n, ",\"free_heap\":%u,\"min_free_heap\":%u",
                  (unsigned)heap_caps_get_free_size(MALLOC_CAP_INTERNAL),
                  (unsigned)heap_caps_get_minimum_free_size(MALLOC_CAP_INTERNAL));
    if (heap_caps_get_total_size(MALLOC_CAP_SPIRAM) > 0) {
        n += snprintf(msg + n, sizeof(msg) - n, ",\"free_psram\":%u",
                      (unsigned)heap_caps_get_free_size(MALLOC_CAP_SPIRAM));
    }
    playback_stats_t pb;
    playback_get_stats(&pb);
    n += snprintf(msg + n, sizeof(msg) - n,
                  ",\"wake_count\":%u,\"button_count\":%u,\"playback_underruns\":%u,"
                  "\"playback_overflows\":%u,\"playback_buffer_ms\":%u,"
                  "\"uplink_dropped_frames\":%u,\"ws_reconnects\":%u,\"offline_wakes\":%u,\"link_ms\":%lld}",
                  (unsigned)wake_count(), (unsigned)session_button_count(), (unsigned)pb.underruns,
                  (unsigned)pb.overflows, (unsigned)pb.buffer_ms, (unsigned)session_uplink_dropped(),
                  (unsigned)lan_link_reconnects(), (unsigned)session_offline_wakes(),
                  (long long)lan_link_first_link_ms());
    aec_levels_t lv;
    aec_take_levels(&lv);
    n -= 1;
    n += snprintf(msg + n, sizeof(msg) - n,
                  ",\"ref_peak\":%d,\"ref_rms\":%d,\"mic_peak\":%d,\"ref_clipped\":%u,\"mic_clipped\":%u}",
                  lv.ref_peak, lv.ref_rms, lv.mic_peak, (unsigned)lv.ref_clipped, (unsigned)lv.mic_clipped);
    if (lv.sound_ms >= 0 && n < sizeof(msg)) {
        n -= 1;
        n += snprintf(msg + n, sizeof(msg) - n, ",\"ack_ms\":%d}", lv.sound_ms);
    }
    if (n < sizeof(msg)) {
        lan_link_send_telemetry(msg);
    }
}

static void telemetry_task(void *arg)
{
    for (;;) {
        vTaskDelay(pdMS_TO_TICKS(PERIOD_MS));
        telemetry_send();
    }
}

void telemetry_init(void)
{
    xTaskCreate(telemetry_task, "telemetry", 4096, NULL, 3, NULL);
}
