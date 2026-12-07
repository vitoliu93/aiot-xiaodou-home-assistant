#pragma once

#include <stdbool.h>
#include "esp_err.h"

/* ESP-SR audio front end. AEC mode AEC_MODE_FD_LOW_COST. Inputs: microphone and the
 * speaker loopback channel of the ES7210. Also runs WakeNet and VAD. */

typedef struct {
    const int16_t *pcm; /* mono int16, 16 kHz, echo cancelled */
    int samples;
    bool wake_word;
    bool speech;
} aec_frame_t;

typedef void (*aec_frame_cb_t)(const aec_frame_t *frame);

/* Starts the feed and fetch tasks. The callback runs in the fetch task. */
esp_err_t aec_init(aec_frame_cb_t cb);
