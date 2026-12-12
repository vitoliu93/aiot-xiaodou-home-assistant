#include "display.h"

#include <string.h>
#include "bsp/display.h"
#include "bsp/esp-box-3.h"
#include "esp_heap_caps.h"
#include "esp_lcd_panel_io.h"
#include "esp_lcd_panel_ops.h"
#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/idf_additions.h"
#include "freertos/queue.h"
#include "freertos/semphr.h"
#include "freertos/task.h"

#define STRIP_ROWS 4
#define GLYPH 24
#define GLYPH_BYTES (GLYPH * 3)
#define MARGIN 10
#define LINE_H 28
#define TEXT_W (BSP_LCD_H_RES - 2 * MARGIN)
#define LINES ((BSP_LCD_V_RES - 2 * MARGIN) / LINE_H)
#define MAX_CHARS 600
#define MS_PER_CHAR 230 /* about the speed of the cloud voice */
#define BG 0xE007        /* RGB565 green, byte-swapped for the panel */
#define FG 0x0000        /* black */

static const char *TAG = "display";

/* font24.bin from tools/gen_font.py: u32 count | u16 codepoint[] | u8 width[] | 72-byte bitmap[] */
extern const uint8_t font_start[] asm("_binary_font24_bin_start");

typedef enum { MSG_TEXT, MSG_CLEAR } msg_kind_t;
typedef struct {
    msg_kind_t kind;
    char *text; /* PSRAM, freed by the display task */
} msg_t;

static esp_lcd_panel_handle_t s_panel;
static SemaphoreHandle_t s_sent;
static QueueHandle_t s_queue;
static bool s_ready;
static uint32_t s_glyphs;
static const uint16_t *s_cps;
static const uint8_t *s_widths;
static const uint8_t *s_bitmaps;

typedef struct {
    uint16_t cp;
    uint8_t line;
    int16_t x;
} placed_t;

static placed_t *s_placed; /* PSRAM, MAX_CHARS entries */

static int glyph_index(uint32_t cp)
{
    int lo = 0, hi = (int)s_glyphs - 1;
    while (lo <= hi) {
        int mid = (lo + hi) / 2;
        if (s_cps[mid] == cp) {
            return mid;
        }
        if (s_cps[mid] < cp) {
            lo = mid + 1;
        } else {
            hi = mid - 1;
        }
    }
    return -1;
}

static bool IRAM_ATTR on_sent(esp_lcd_panel_io_handle_t io, esp_lcd_panel_io_event_data_t *data, void *ctx)
{
    BaseType_t woken = pdFALSE;
    xSemaphoreGiveFromISR(s_sent, &woken);
    return woken == pdTRUE;
}

/* Lays out UTF-8 text from the start; returns how many glyphs were placed. Missing glyphs become a half-width gap. */
static int layout(const char *text, int *lines)
{
    int n = 0, line = 0, x = 0;
    const uint8_t *p = (const uint8_t *)text;
    while (*p && n < MAX_CHARS) {
        uint32_t cp;
        int len = *p < 0x80 ? 1 : (*p >> 5) == 0x6 ? 2 : (*p >> 4) == 0xE ? 3 : (*p >> 3) == 0x1E ? 4 : 1;
        cp = len == 1 ? *p : *p & (0x7F >> len);
        for (int i = 1; i < len; i++) {
            if ((p[i] & 0xC0) != 0x80) {
                len = i;
                break;
            }
            cp = (cp << 6) | (p[i] & 0x3F);
        }
        p += len;
        if (cp == '\n') {
            line++;
            x = 0;
            continue;
        }
        int g = glyph_index(cp);
        int w = g >= 0 ? s_widths[g] : GLYPH / 2;
        if (x + w > TEXT_W) {
            line++;
            x = 0;
        }
        if (g >= 0) {
            s_placed[n++] = (placed_t){.cp = (uint16_t)g, .line = (uint8_t)line, .x = (int16_t)x};
        }
        x += w;
    }
    *lines = n ? s_placed[n - 1].line + 1 : 0;
    return n;
}

/* Draws the glyphs on lines [first, first + LINES) over the green background. */
static void draw_page(int n, int first)
{
    uint16_t *strip = heap_caps_malloc(BSP_LCD_H_RES * STRIP_ROWS * sizeof(uint16_t), MALLOC_CAP_DMA);
    if (!strip) {
        ESP_LOGW(TAG, "no memory for a strip");
        return;
    }
    for (int y0 = 0; y0 < BSP_LCD_V_RES; y0 += STRIP_ROWS) {
        for (int i = 0; i < BSP_LCD_H_RES * STRIP_ROWS; i++) {
            strip[i] = BG;
        }
        for (int k = 0; k < n; k++) {
            int line = s_placed[k].line - first;
            if (line < 0 || line >= LINES) {
                continue;
            }
            int top = MARGIN + line * LINE_H;
            if (top >= y0 + STRIP_ROWS || top + GLYPH <= y0) {
                continue;
            }
            const uint8_t *bits = s_bitmaps + (size_t)s_placed[k].cp * GLYPH_BYTES;
            int w = s_widths[s_placed[k].cp];
            for (int r = 0; r < STRIP_ROWS; r++) {
                int gy = y0 + r - top;
                if (gy < 0 || gy >= GLYPH) {
                    continue;
                }
                uint16_t *row = strip + r * BSP_LCD_H_RES + MARGIN + s_placed[k].x;
                for (int gx = 0; gx < w; gx++) {
                    if (bits[gy * 3 + gx / 8] & (0x80 >> (gx % 8))) {
                        row[gx] = FG;
                    }
                }
            }
        }
        esp_lcd_panel_draw_bitmap(s_panel, 0, y0, BSP_LCD_H_RES, y0 + STRIP_ROWS, strip);
        xSemaphoreTake(s_sent, pdMS_TO_TICKS(100));
    }
    heap_caps_free(strip);
}

static void display_task(void *arg)
{
    msg_t msg;
    for (;;) {
        xQueueReceive(s_queue, &msg, portMAX_DELAY);
    handle:
        if (msg.kind == MSG_CLEAR) {
            draw_page(0, 0);
            continue;
        }
        int lines;
        int n = layout(msg.text, &lines);
        heap_caps_free(msg.text);
        int pages = lines ? (lines + LINES - 1) / LINES : 1;
        ESP_LOGI(TAG, "text: %d glyphs, %d lines, %d pages", n, lines, pages);
        int k = 0;
        for (int page = 0; page < pages; page++) {
            draw_page(n, page * LINES);
            if (page == pages - 1) {
                break;
            }
            int on_page = 0;
            while (k < n && s_placed[k].line < (page + 1) * LINES) {
                k++;
                on_page++;
            }
            if (xQueueReceive(s_queue, &msg, pdMS_TO_TICKS(on_page * MS_PER_CHAR)) == pdTRUE) {
                goto handle; /* a newer reply or a clear wins */
            }
        }
    }
}

static void post(msg_kind_t kind, char *text)
{
    msg_t msg = {.kind = kind, .text = text};
    if (!s_ready || xQueueSend(s_queue, &msg, 0) != pdTRUE) {
        heap_caps_free(text);
    }
}

esp_err_t display_init(void)
{
    esp_lcd_panel_io_handle_t io;
    const bsp_display_config_t cfg = {
        .max_transfer_sz = BSP_LCD_H_RES * STRIP_ROWS * sizeof(uint16_t),
    };
    esp_err_t err = bsp_display_new(&cfg, &s_panel, &io);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "display init failed: %s", esp_err_to_name(err));
        return err;
    }
    bsp_display_backlight_off();
    s_glyphs = *(const uint32_t *)font_start;
    s_cps = (const uint16_t *)(font_start + 4);
    s_widths = font_start + 4 + 2 * s_glyphs;
    s_bitmaps = s_widths + s_glyphs;
    s_sent = xSemaphoreCreateBinary();
    s_queue = xQueueCreate(4, sizeof(msg_t));
    s_placed = heap_caps_malloc(MAX_CHARS * sizeof(placed_t), MALLOC_CAP_SPIRAM);
    if (!s_sent || !s_queue || !s_placed) {
        return ESP_ERR_NO_MEM;
    }
    const esp_lcd_panel_io_callbacks_t cbs = {.on_color_trans_done = on_sent};
    esp_lcd_panel_io_register_event_callbacks(io, &cbs, NULL);
    draw_page(0, 0);
    esp_lcd_panel_disp_on_off(s_panel, true);
    if (xTaskCreatePinnedToCoreWithCaps(display_task, "display", 3072, NULL, 2, NULL, 0, MALLOC_CAP_SPIRAM) != pdPASS) {
        return ESP_ERR_NO_MEM;
    }
    s_ready = true;
    ESP_LOGI(TAG, "font: %u glyphs", (unsigned)s_glyphs);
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
        post(MSG_CLEAR, NULL);
    }
}

void display_show_text(const char *text)
{
    if (!s_ready || !text) {
        return;
    }
    size_t len = strlen(text);
    char *copy = heap_caps_malloc(len + 1, MALLOC_CAP_SPIRAM);
    if (!copy) {
        return;
    }
    memcpy(copy, text, len + 1);
    post(MSG_TEXT, copy);
}

void display_clear_text(void)
{
    post(MSG_CLEAR, NULL);
}
