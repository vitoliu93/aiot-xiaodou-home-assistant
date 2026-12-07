#pragma once

#include <stdint.h>
#include "aec.h"
#include "esp_err.h"

/* Ways to start or steer a session: the wake word and the BOX-3 boot button (GPIO0). */

typedef enum {
    WAKE_EVENT_WORD,
    WAKE_EVENT_BUTTON_CLICK,
    WAKE_EVENT_BUTTON_LONG,
} wake_event_t;

typedef void (*wake_cb_t)(wake_event_t event);

esp_err_t wake_init(wake_cb_t cb);

/* Wake word triggers since boot. */
uint32_t wake_count(void);

/* Feed every AEC frame here. Reports the wake word through the callback. */
void wake_process(const aec_frame_t *frame);
