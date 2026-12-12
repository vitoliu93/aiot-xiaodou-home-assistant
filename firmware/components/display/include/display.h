#pragma once

#include <stdbool.h>
#include "esp_err.h"

/* Paints the screen once and leaves the backlight off. */
esp_err_t display_init(void);

/* Backlight on while a session runs, off in standby. */
void display_set_listening(bool on);
