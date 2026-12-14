#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include "esp_err.h"

/* Wi-Fi station and WebSocket client to the host service. Protocol: docs/protocol.md.
 * Handlers run in the WebSocket task and must return quickly. */

typedef struct {
    void (*on_connected)(void);
    void (*on_disconnected)(void);
    void (*on_session_started)(void);
    void (*on_session_end)(void);
    void (*on_session_request)(void);
    void (*on_reply_text)(const char *text, const char *role); /* role: NULL means assistant */
    void (*on_interrupt)(void);
    void (*on_volume)(int level);
    void (*on_audio)(const uint8_t *pcm, size_t len);
} lan_link_handlers_t;

esp_err_t lan_link_init(const lan_link_handlers_t *handlers);

bool lan_link_connected(void);

esp_err_t lan_link_send_session_start(const char *trigger, bool ack);
esp_err_t lan_link_send_session_end(const char *reason);
esp_err_t lan_link_send_interrupt(void);
esp_err_t lan_link_send_playback_flushed(void);

/* Sends a prebuilt telemetry JSON text message. */
esp_err_t lan_link_send_telemetry(const char *json);

/* Milliseconds from boot to the first host connection. -1 until then. */
int64_t lan_link_first_link_ms(void);

/* Wi-Fi networks saved in NVS, besides the ones in sdkconfig. Adding an SSID again replaces its password. */
esp_err_t lan_link_wifi_add(const char *ssid, const char *password);
esp_err_t lan_link_wifi_remove(const char *ssid);
/* Prints the known networks (no passwords) and the current one to the console. */
void lan_link_wifi_print(void);

/* Reconnects since boot: connections after the first one. */
uint32_t lan_link_reconnects(void);

/* Wi-Fi RSSI of the current access point. False when not associated. */
bool lan_link_rssi(int *dbm);

/* One upstream audio frame: PCM int16 little endian, mono, 16 kHz. */
esp_err_t lan_link_send_audio(const int16_t *pcm, size_t bytes);
