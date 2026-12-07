#include "wake.h"

#include <stdatomic.h>
#include "bsp/esp-box-3.h"
#include "button_gpio.h"
#include "iot_button.h"

static wake_cb_t s_cb;
static atomic_uint s_wake_count;

static void on_click(void *button, void *arg)
{
    s_cb(WAKE_EVENT_BUTTON_CLICK);
}

static void on_long_press(void *button, void *arg)
{
    s_cb(WAKE_EVENT_BUTTON_LONG);
}

esp_err_t wake_init(wake_cb_t cb)
{
    s_cb = cb;
    button_config_t btn_cfg = {
        .long_press_time = 1000,
    };
    button_gpio_config_t gpio_cfg = {
        .gpio_num = BSP_BUTTON_CONFIG_IO,
        .active_level = 0,
    };
    button_handle_t btn = NULL;
    esp_err_t err = iot_button_new_gpio_device(&btn_cfg, &gpio_cfg, &btn);
    if (err != ESP_OK) {
        return err;
    }
    iot_button_register_cb(btn, BUTTON_SINGLE_CLICK, NULL, on_click, NULL);
    iot_button_register_cb(btn, BUTTON_LONG_PRESS_START, NULL, on_long_press, NULL);
    return ESP_OK;
}

uint32_t wake_count(void)
{
    return atomic_load_explicit(&s_wake_count, memory_order_relaxed);
}

void wake_process(const aec_frame_t *frame)
{
    if (frame->wake_word) {
        atomic_fetch_add_explicit(&s_wake_count, 1, memory_order_relaxed);
        s_cb(WAKE_EVENT_WORD);
    }
}
