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
#define MAX_CHARS 600
#define MS_PER_CHAR 230 /* about the speed of the cloud voice */
#define BG 0xE007        /* RGB565 green, byte-swapped for the panel */
#define FG 0x0000        /* black: the reply */
#define USER_LINES 2      /* the user's words keep their last lines */
#define USER_GAP 12       /* between the user's words and the reply; the rule sits in the middle */
#define RULE_H 2
#define DOT_R 5
#define DOT_GAP 22
#define DOT_MS 400
#define BIG 4             /* creature scale while waiting for the first words */
#define SMALL 2           /* creature scale next to the thinking dots */
#define USER_PREFIX "用户："
#define REPLY_PREFIX "小豆："

static const char *TAG = "display";

/* font24.bin from tools/gen_font.py: u32 count | u16 codepoint[] | u8 width[] | 72-byte bitmap[] */
extern const uint8_t font_start[] asm("_binary_font24_bin_start");
/* creature.bin from tools/gen_creature.py: u8 width | u8 height | u8 frames | 1-bit rows */
extern const uint8_t creature_start[] asm("_binary_creature_bin_start");
/* Frame per DOT_MS tick: mostly still, a hop, a blink. */
static const uint8_t ANIM[] = {0, 0, 0, 0, 2, 0, 0, 0, 0, 1, 0, 0};

typedef enum { MSG_TEXT, MSG_USER, MSG_THINKING, MSG_CLEAR, MSG_AWAKE } msg_kind_t;
typedef struct {
    msg_kind_t kind;
    char *text; /* PSRAM, freed by the display task */
    bool on;    /* MSG_THINKING, MSG_AWAKE */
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
    uint8_t line; /* within its own block: the user's words or the reply */
    bool user;
    int16_t x;
} placed_t;

static placed_t *s_placed; /* PSRAM, MAX_CHARS entries: the user's words first, then the reply */

/* What is on screen. Only the display task touches it. */
static int s_n_user, s_user_lines; /* the user's words, at most USER_LINES lines at the top */
static int s_n_reply, s_reply_lines, s_page;
static int s_dots;                  /* > 0: waiting for an answer, this many dots shown */
static bool s_awake;                /* the backlight is on: a session runs */
static int s_tick;                  /* creature animation step */
static int s_shown = -1;            /* creature scale last logged */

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

/* Lays out UTF-8 text into s_placed from index at, lines counted from 0. Stops after max_lines
 * lines when max_lines > 0. Returns how many glyphs were placed. Missing glyphs become a half-width gap. */
static int layout(const char *text, int at, int max_lines, bool user, int *lines)
{
    int n = at, line = 0, x = 0;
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
        if (max_lines > 0 && line >= max_lines) {
            break;
        }
        if (g >= 0) {
            s_placed[n++] = (placed_t){.cp = (uint16_t)g, .line = (uint8_t)line, .user = user, .x = (int16_t)x};
        }
        x += w;
    }
    *lines = n > at ? s_placed[n - 1].line + 1 : 0;
    return n - at;
}

/* Lays out prefix + text. The user's words keep USER_LINES lines: when longer, the start of the
 * text gives way to "…", so the prefix stays on the first line and the end of the words shows. */
static int layout_prefixed(const char *prefix, const char *text, int at, bool user, int *lines)
{
    size_t plen = strlen(prefix), tlen = strlen(text);
    char *buf = heap_caps_malloc(plen + tlen + 4, MALLOC_CAP_SPIRAM);
    if (!buf) {
        return layout(text, at, 0, user, lines);
    }
    memcpy(buf, prefix, plen);
    memcpy(buf + plen, text, tlen + 1);
    int n = layout(buf, at, 0, user, lines);
    const char *tail = text;
    while (user && *lines > USER_LINES && *tail) {
        do {
            tail++;
        } while ((*tail & 0xC0) == 0x80);
        memcpy(buf + plen, "\xE2\x80\xA6", 3); /* … */
        memcpy(buf + plen + 3, tail, strlen(tail) + 1);
        n = layout(buf, at, 0, user, lines);
    }
    heap_caps_free(buf);
    return n;
}

static int reply_top(void)
{
    return MARGIN + s_user_lines * LINE_H + (s_user_lines ? USER_GAP : 0);
}

static int reply_page_lines(void)
{
    int lines = (BSP_LCD_V_RES - MARGIN - reply_top()) / LINE_H;
    return lines > 0 ? lines : 1;
}

/* Paints one glyph whose top row is at y = top. */
static void paint_glyph(uint16_t *strip, int y0, const placed_t *g, int top)
{
    if (top >= y0 + STRIP_ROWS || top + GLYPH <= y0) {
        return;
    }
    const uint8_t *bits = s_bitmaps + (size_t)g->cp * GLYPH_BYTES;
    int w = s_widths[g->cp];
    for (int r = 0; r < STRIP_ROWS; r++) {
        int gy = y0 + r - top;
        uint16_t *row = strip + r * BSP_LCD_H_RES + MARGIN + g->x;
        if (gy < 0 || gy >= GLYPH) {
            continue;
        }
        for (int gx = 0; gx < w; gx++) {
            if (bits[gy * 3 + gx / 8] & (0x80 >> (gx % 8))) {
                row[gx] = FG;
            }
        }
    }
}

static void paint_rule(uint16_t *strip, int y0)
{
    if (!s_user_lines) {
        return;
    }
    int y = MARGIN + s_user_lines * LINE_H + (USER_GAP - RULE_H) / 2;
    for (int r = 0; r < STRIP_ROWS; r++) {
        if (y0 + r >= y && y0 + r < y + RULE_H) {
            for (int x = 0; x < BSP_LCD_H_RES; x++) {
                strip[r * BSP_LCD_H_RES + x] = FG;
            }
        }
    }
}

static int creature_w(void) { return creature_start[0]; }
static int creature_h(void) { return creature_start[1]; }

/* 0: none, else the scale the creature is drawn at now. */
static int creature_scale(void)
{
    if (!s_awake || s_n_reply) {
        return 0;
    }
    if (s_dots) {
        return SMALL;
    }
    return s_n_user ? 0 : BIG;
}

static void creature_origin(int scale, int *x, int *y)
{
    if (scale == BIG) {
        *x = (BSP_LCD_H_RES - creature_w() * BIG) / 2;
        *y = (BSP_LCD_V_RES - creature_h() * BIG) / 2;
    } else {
        *x = MARGIN;
        *y = reply_top();
    }
}

static void paint_creature(uint16_t *strip, int y0)
{
    int scale = creature_scale();
    if (!scale) {
        return;
    }
    int w = creature_w(), h = creature_h(), stride = (w + 7) / 8, ox, oy;
    int frame = ANIM[s_tick % sizeof(ANIM)] % creature_start[2];
    const uint8_t *bits = creature_start + 3 + (size_t)frame * h * stride;
    creature_origin(scale, &ox, &oy);
    for (int r = 0; r < STRIP_ROWS; r++) {
        int py = (y0 + r - oy) / scale;
        if (y0 + r < oy || py >= h) {
            continue;
        }
        uint16_t *row = strip + r * BSP_LCD_H_RES + ox;
        for (int px = 0; px < w; px++) {
            if (bits[py * stride + px / 8] & (0x80 >> (px % 8))) {
                for (int k = 0; k < scale; k++) {
                    row[px * scale + k] = FG;
                }
            }
        }
    }
}

/* The dots sit to the right of the small creature, at its middle. */
static void paint_dots(uint16_t *strip, int y0)
{
    int cy = reply_top() + creature_h() * SMALL / 2;
    for (int d = 0; d < s_dots; d++) {
        int cx = MARGIN + creature_w() * SMALL + DOT_GAP / 2 + DOT_R + d * DOT_GAP;
        for (int r = 0; r < STRIP_ROWS; r++) {
            int dy = y0 + r - cy;
            if (dy < -DOT_R || dy > DOT_R) {
                continue;
            }
            for (int dx = -DOT_R; dx <= DOT_R; dx++) {
                if (dx * dx + dy * dy <= DOT_R * DOT_R) {
                    strip[r * BSP_LCD_H_RES + cx + dx] = FG;
                }
            }
        }
    }
}

/* Draws rows [ya, yb) of the screen: the user's words, then one page of the reply, or the creature. */
static void draw_rows(int ya, int yb)
{
    uint16_t *strip = heap_caps_malloc(BSP_LCD_H_RES * STRIP_ROWS * sizeof(uint16_t), MALLOC_CAP_DMA);
    if (!strip) {
        ESP_LOGW(TAG, "no memory for a strip");
        return;
    }
    int top = reply_top(), per_page = reply_page_lines(), first = s_page * per_page;
    for (int y0 = ya / STRIP_ROWS * STRIP_ROWS; y0 < yb && y0 < BSP_LCD_V_RES; y0 += STRIP_ROWS) {
        for (int i = 0; i < BSP_LCD_H_RES * STRIP_ROWS; i++) {
            strip[i] = BG;
        }
        for (int k = 0; k < s_n_user + s_n_reply; k++) {
            const placed_t *g = &s_placed[k];
            if (g->user) {
                paint_glyph(strip, y0, g, MARGIN + g->line * LINE_H);
            } else if (g->line >= first && g->line < first + per_page) {
                paint_glyph(strip, y0, g, top + (g->line - first) * LINE_H);
            }
        }
        paint_rule(strip, y0);
        paint_creature(strip, y0);
        if (s_dots) {
            paint_dots(strip, y0);
        }
        esp_lcd_panel_draw_bitmap(s_panel, 0, y0, BSP_LCD_H_RES, y0 + STRIP_ROWS, strip);
        xSemaphoreTake(s_sent, pdMS_TO_TICKS(100));
    }
    heap_caps_free(strip);
}

static void draw(void)
{
    int scale = creature_scale();
    if (scale != s_shown) {
        ESP_LOGI(TAG, "creature: %s", scale == BIG ? "big" : scale == SMALL ? "small, with dots" : "off");
        s_shown = scale;
    }
    draw_rows(0, BSP_LCD_V_RES);
}

/* An animation tick only repaints the creature's rows. */
static void draw_tick(void)
{
    int scale = creature_scale(), x, y;
    if (!scale) {
        return;
    }
    creature_origin(scale, &x, &y);
    draw_rows(y, y + creature_h() * scale);
}

/* How long the current reply page stays up, or portMAX_DELAY on the last page. */
static TickType_t page_wait(void)
{
    int per_page = reply_page_lines();
    int pages = (s_reply_lines + per_page - 1) / per_page;
    if (s_page >= pages - 1) {
        return portMAX_DELAY;
    }
    int on_page = 0;
    for (int k = s_n_user; k < s_n_user + s_n_reply; k++) {
        on_page += s_placed[k].line / per_page == s_page;
    }
    return pdMS_TO_TICKS(on_page * MS_PER_CHAR);
}

static void display_task(void *arg)
{
    msg_t msg;
    for (;;) {
        TickType_t wait = s_dots || creature_scale() ? pdMS_TO_TICKS(DOT_MS) : page_wait();
        if (xQueueReceive(s_queue, &msg, wait) != pdTRUE) {
            s_tick++;
            if (s_dots) {
                s_dots = s_dots % 3 + 1;
                draw_rows(reply_top(), reply_top() + creature_h() * SMALL);
            } else if (creature_scale()) {
                draw_tick();
            } else {
                s_page++;
                draw();
            }
            continue;
        }
        switch (msg.kind) {
        case MSG_CLEAR:
            s_n_user = s_user_lines = s_n_reply = s_reply_lines = s_page = s_dots = 0;
            break;
        case MSG_AWAKE:
            s_awake = msg.on;
            s_n_user = s_user_lines = s_n_reply = s_reply_lines = s_page = s_dots = s_tick = 0;
            draw();
            if (s_awake) {
                bsp_display_backlight_on(); /* after the first frame, so the creature is there at once */
            } else {
                bsp_display_backlight_off();
            }
            continue;
        case MSG_USER: /* a new utterance: the old reply goes */
            s_n_user = layout_prefixed(USER_PREFIX, msg.text, 0, true, &s_user_lines);
            s_n_reply = s_reply_lines = s_page = s_dots = 0;
            ESP_LOGI(TAG, "user: %d glyphs, %d lines", s_n_user, s_user_lines);
            break;
        case MSG_TEXT:
            s_n_reply = layout_prefixed(REPLY_PREFIX, msg.text, s_n_user, false, &s_reply_lines);
            s_page = s_dots = 0;
            ESP_LOGI(TAG, "text: %d glyphs, %d lines, %d per page", s_n_reply, s_reply_lines, reply_page_lines());
            break;
        case MSG_THINKING:
            if (msg.on == (s_dots > 0)) {
                continue;
            }
            s_dots = msg.on ? 1 : 0;
            if (msg.on) {
                s_n_reply = s_reply_lines = s_page = 0;
            }
            break;
        }
        heap_caps_free(msg.text);
        draw();
    }
}

static void post(msg_kind_t kind, char *text, bool on)
{
    msg_t msg = {.kind = kind, .text = text, .on = on};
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
    s_queue = xQueueCreate(8, sizeof(msg_t));
    s_placed = heap_caps_malloc(MAX_CHARS * sizeof(placed_t), MALLOC_CAP_SPIRAM);
    if (!s_sent || !s_queue || !s_placed) {
        return ESP_ERR_NO_MEM;
    }
    const esp_lcd_panel_io_callbacks_t cbs = {.on_color_trans_done = on_sent};
    esp_lcd_panel_io_register_event_callbacks(io, &cbs, NULL);
    draw();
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
    post(MSG_AWAKE, NULL, on);
}

static char *copy_text(const char *text)
{
    if (!s_ready || !text) {
        return NULL;
    }
    size_t len = strlen(text);
    char *copy = heap_caps_malloc(len + 1, MALLOC_CAP_SPIRAM);
    if (copy) {
        memcpy(copy, text, len + 1);
    }
    return copy;
}

void display_show_text(const char *text)
{
    char *copy = copy_text(text);
    if (copy) {
        post(MSG_TEXT, copy, false);
    }
}

void display_show_user(const char *text)
{
    char *copy = copy_text(text);
    if (copy) {
        post(MSG_USER, copy, false);
    }
}

void display_set_thinking(bool on)
{
    post(MSG_THINKING, NULL, on);
}

void display_clear_text(void)
{
    post(MSG_CLEAR, NULL, false);
}
