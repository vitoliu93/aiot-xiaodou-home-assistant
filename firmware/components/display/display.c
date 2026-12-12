#include "display.h"

#include "bsp/display.h"
#include "bsp/esp-box-3.h"
#include "esp_heap_caps.h"
#include "esp_lcd_panel_ops.h"
#include "esp_log.h"

#define FILL_ROWS 8
#define LISTEN_COLOR 0x07E0 /* RGB565 green */

static const char *TAG = "display";
static bool s_ready;

esp_err_t display_init(void)
{
    esp_lcd_panel_handle_t panel;
    esp_lcd_panel_io_handle_t io;
    const bsp_display_config_t cfg = {
        .max_transfer_sz = BSP_LCD_H_RES * FILL_ROWS * sizeof(uint16_t),
    };
    esp_err_t err = bsp_display_new(&cfg, &panel, &io);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "display init failed: %s", esp_err_to_name(err));
        return err;
    }
    bsp_display_backlight_off();

    uint16_t *rows = heap_caps_malloc(BSP_LCD_H_RES * FILL_ROWS * sizeof(uint16_t), MALLOC_CAP_DMA);
    if (!rows) {
        return ESP_ERR_NO_MEM;
    }
    uint16_t color = (uint16_t)((LISTEN_COLOR >> 8) | ((LISTEN_COLOR & 0xFF) << 8)); /* panel takes big-endian RGB565 */
    for (int i = 0; i < BSP_LCD_H_RES * FILL_ROWS; i++) {
        rows[i] = color;
    }
    for (int y = 0; y < BSP_LCD_V_RES; y += FILL_ROWS) {
        esp_lcd_panel_draw_bitmap(panel, 0, y, BSP_LCD_H_RES, y + FILL_ROWS, rows);
    }
    esp_lcd_panel_disp_on_off(panel, true); /* waits for the queued fills */
    heap_caps_free(rows);
    s_ready = true;
    return ESP_OK;
}

void display_set_listening(bool on)
{
    if (!s_ready) {
        return;
    }
    if (on) {
        bsp_display_backlight_on();
    } else {
        bsp_display_backlight_off();
    }
}
