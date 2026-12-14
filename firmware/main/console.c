#include "console.h"

#include <stdio.h>
#include <string.h>
#include "driver/usb_serial_jtag.h"
#include "esp_console.h"
#include "esp_err.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "lan_link.h"
#include "session.h"

#define CMD_LINE_MAX 200
#define ARGS_MAX 4

static void run(char *line)
{
    char *argv[ARGS_MAX];
    size_t argc = esp_console_split_argv(line, argv, ARGS_MAX);
    if (argc == 1 && !strcmp(argv[0], "wake")) {
        session_on_wake_event(WAKE_EVENT_WORD); /* same as hearing the wake word, for tests */
        printf("wake: ok\n");
        return;
    }
    if (argc < 2 || strcmp(argv[0], "wifi")) {
        if (argc > 0) {
            printf("wifi: usage: wifi add <ssid> [password] | wifi del <ssid> | wifi list\n");
        }
        return;
    }
    esp_err_t err = ESP_OK;
    if (!strcmp(argv[1], "list")) {
        lan_link_wifi_print();
        return;
    } else if (!strcmp(argv[1], "add") && (argc == 3 || argc == 4)) {
        err = lan_link_wifi_add(argv[2], argc == 4 ? argv[3] : "");
    } else if (!strcmp(argv[1], "del") && argc == 3) {
        err = lan_link_wifi_remove(argv[2]);
    } else {
        printf("wifi: usage: wifi add <ssid> [password] | wifi del <ssid> | wifi list\n");
        return;
    }
    printf("wifi: %s %s\n", argv[1], err == ESP_OK ? "ok" : esp_err_to_name(err));
}

static void console_task(void *arg)
{
    static char line[CMD_LINE_MAX];
    size_t n = 0;
    for (;;) {
        uint8_t c;
        if (usb_serial_jtag_read_bytes(&c, 1, portMAX_DELAY) <= 0) {
            continue;
        }
        if (c == '\r' || c == '\n') {
            line[n] = 0;
            if (n) {
                run(line);
            }
            n = 0;
        } else if (n < CMD_LINE_MAX - 1) {
            line[n++] = (char)c;
        }
    }
}

void console_init(void)
{
    usb_serial_jtag_driver_config_t cfg = {.tx_buffer_size = 256, .rx_buffer_size = 256};
    if (usb_serial_jtag_driver_install(&cfg) != ESP_OK) {
        return;
    }
    xTaskCreate(console_task, "console", 3072, NULL, 2, NULL);
}
