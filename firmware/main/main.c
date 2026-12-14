#include "esp_log.h"
#include "aec.h"
#include "audio_io.h"
#include "console.h"
#include "display.h"
#include "lan_link.h"
#include "playback.h"
#include "session.h"
#include "telemetry.h"
#include "wake.h"

static const char *TAG = "xiaodou";

void app_main(void)
{
    ESP_LOGI(TAG, "boot");
    session_init();
    ESP_ERROR_CHECK(audio_io_init());
    ESP_ERROR_CHECK(playback_init());
    if (display_init() != ESP_OK) {
        ESP_LOGW(TAG, "no display, continuing without it");
    }
    ESP_ERROR_CHECK(aec_init(session_on_audio_frame));
    ESP_ERROR_CHECK(wake_init(session_on_wake_event));
    ESP_ERROR_CHECK(lan_link_init(session_link_handlers()));
    telemetry_init();
    console_init();
}
