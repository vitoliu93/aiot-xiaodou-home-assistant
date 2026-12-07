#include "esp_log.h"
#include "audio_io.h"
#include "aec.h"
#include "wake.h"
#include "playback.h"
#include "lan_link.h"

static const char *TAG = "xiaodou";

void app_main(void)
{
    ESP_LOGI(TAG, "boot");
    audio_io_init();
    aec_init();
    playback_init();
    lan_link_init();
    wake_init();
}
