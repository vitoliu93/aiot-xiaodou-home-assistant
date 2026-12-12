#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include "esp_err.h"

/* Jitter buffer between the network and the speaker. Input is 16 kHz mono int16 little endian. */

esp_err_t playback_init(void);

/* Queues PCM bytes. A trailing odd byte is kept for the next call. Drops data when the buffer is full. */
void playback_push(const uint8_t *pcm, size_t len);

/* Drops queued audio and silences the speaker at once. */
void playback_flush(void);

typedef struct {
    uint32_t underruns; /* since boot: the buffer ran empty while playing */
    uint32_t overflows; /* since boot: pushes that dropped audio */
    uint32_t buffer_ms; /* audio queued now */
} playback_stats_t;

void playback_get_stats(playback_stats_t *out);

/* How long the speaker has played without running dry; 0 when idle. */
uint32_t playback_playing_ms(void);

/* True while audio is queued or playing. */
bool playback_active(void);
