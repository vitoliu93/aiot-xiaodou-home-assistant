#pragma once

#include <stdbool.h>
#include <stdint.h>
#include "esp_err.h"

#define AUDIO_IO_SAMPLE_RATE 16000
#define AUDIO_IO_MIC_SLOTS 4

esp_err_t audio_io_init(void);

/* Reads frames of AUDIO_IO_MIC_SLOTS interleaved int16 samples (ES7210 TDM slots). */
esp_err_t audio_io_read(int16_t *slots, int frames);

/* Writes mono int16 samples at 16 kHz to the speaker. Blocks while the I2S buffer is full. */
esp_err_t audio_io_write(const int16_t *mono, int samples);

void audio_io_set_volume(int percent);
void audio_io_mute(bool mute);
