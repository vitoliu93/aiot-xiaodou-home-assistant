#pragma once

#include <stdbool.h>
#include "esp_err.h"

/* Paints the screen once and leaves the backlight off. */
esp_err_t display_init(void);

/* Backlight on while a session runs. Off also clears the reply text. */
void display_set_listening(bool on);

/* Shows the words of the reply now playing (UTF-8), replacing the old one.
 * Text longer than a screen turns pages at about speaking speed. Safe to call from any task. */
void display_show_text(const char *text);

/* Removes the reply text, for example when the user barges in. */
void display_clear_text(void);
