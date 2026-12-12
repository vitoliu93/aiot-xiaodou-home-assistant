#pragma once

#include <stdbool.h>
#include <stdint.h>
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

/* Raw input levels before AEC. Peaks and ref_rms cover the time since the last call;
 * ref_rms counts only chunks where the speaker plays. Clip counts are since boot. */
typedef struct {
    int ref_peak;
    int ref_rms;
    int mic_peak;
    uint32_t ref_clipped;
    uint32_t mic_clipped;
    int sound_ms; /* from the last aec_mark_sound() to the first loud loopback chunk; -1: none since the last call */
} aec_levels_t;

void aec_take_levels(aec_levels_t *out);

/* Starts a timer that stops when the speaker loopback first gets loud: wake ack latency. */
void aec_mark_sound(void);
