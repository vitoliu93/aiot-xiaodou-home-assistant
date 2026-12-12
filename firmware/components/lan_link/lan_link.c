#include "lan_link.h"

#include <stdatomic.h>
#include <stdio.h>
#include <string.h>
#include "cJSON.h"
#include "esp_app_desc.h"
#include "esp_event.h"
#include "esp_log.h"
#include "esp_mac.h"
#include "esp_netif.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "esp_websocket_client.h"
#include "esp_wifi.h"
#include "freertos/FreeRTOS.h"
#include "freertos/event_groups.h"
#include "freertos/task.h"
#include "lwip/inet.h"
#include "mdns.h"
#include "nvs_flash.h"
#include "sdkconfig.h"

#define WIFI_UP BIT0
#define LINK_UP BIT1
#define LINK_DOWN BIT2

#define RECONNECT_MS 2000
#define PING_MS 5000
#define DEAD_MS 15000
#define SEND_TIMEOUT pdMS_TO_TICKS(1000)
#define TEXT_MAX 1024

static const char *TAG = "lan_link";
static esp_netif_t *s_sta;

static lan_link_handlers_t s_handlers;
static EventGroupHandle_t s_events;
static esp_websocket_client_handle_t s_client;
static volatile int64_t s_last_rx_ms;
static char s_device_id[24];
static char s_text[TEXT_MAX];
static atomic_uint s_reconnects;
static bool s_connected_once;

static const char *reset_reason_name(void)
{
    switch (esp_reset_reason()) {
    case ESP_RST_POWERON: return "poweron";
    case ESP_RST_EXT: return "ext";
    case ESP_RST_SW: return "sw";
    case ESP_RST_PANIC: return "panic";
    case ESP_RST_INT_WDT: return "int_wdt";
    case ESP_RST_TASK_WDT: return "task_wdt";
    case ESP_RST_WDT: return "wdt";
    case ESP_RST_DEEPSLEEP: return "deepsleep";
    case ESP_RST_BROWNOUT: return "brownout";
    case ESP_RST_SDIO: return "sdio";
    case ESP_RST_USB: return "usb";
    case ESP_RST_JTAG: return "jtag";
    case ESP_RST_EFUSE: return "efuse";
    case ESP_RST_PWR_GLITCH: return "pwr_glitch";
    case ESP_RST_CPU_LOCKUP: return "cpu_lockup";
    default: return "unknown";
    }
}

static int64_t now_ms(void)
{
    return esp_timer_get_time() / 1000;
}

bool lan_link_connected(void)
{
    return (xEventGroupGetBits(s_events) & LINK_UP) != 0;
}

static esp_err_t send_text(const char *text)
{
    esp_websocket_client_handle_t client = s_client;
    if (!client || !lan_link_connected()) {
        return ESP_ERR_INVALID_STATE;
    }
    int n = esp_websocket_client_send_text(client, text, strlen(text), SEND_TIMEOUT);
    return n < 0 ? ESP_FAIL : ESP_OK;
}

static esp_err_t send_type(const char *type)
{
    char msg[64];
    snprintf(msg, sizeof(msg), "{\"type\":\"%s\"}", type);
    return send_text(msg);
}

esp_err_t lan_link_send_session_start(const char *trigger, bool ack)
{
    char msg[96];
    snprintf(msg, sizeof(msg), "{\"type\":\"session.start\",\"trigger\":\"%s\"%s}", trigger,
             ack ? ",\"ack\":true" : "");
    return send_text(msg);
}

esp_err_t lan_link_send_session_end(const char *reason)
{
    char msg[96];
    snprintf(msg, sizeof(msg), "{\"type\":\"session.end\",\"reason\":\"%s\"}", reason);
    return send_text(msg);
}

esp_err_t lan_link_send_interrupt(void)
{
    return send_type("interrupt");
}

esp_err_t lan_link_send_playback_flushed(void)
{
    return send_type("playback.flushed");
}

esp_err_t lan_link_send_telemetry(const char *json)
{
    return send_text(json);
}

uint32_t lan_link_reconnects(void)
{
    return atomic_load_explicit(&s_reconnects, memory_order_relaxed);
}

bool lan_link_rssi(int *dbm)
{
    wifi_ap_record_t ap;
    if (esp_wifi_sta_get_ap_info(&ap) != ESP_OK) {
        return false;
    }
    *dbm = ap.rssi;
    return true;
}

esp_err_t lan_link_send_audio(const int16_t *pcm, size_t bytes)
{
    esp_websocket_client_handle_t client = s_client;
    if (!client || !lan_link_connected()) {
        return ESP_ERR_INVALID_STATE;
    }
    int n = esp_websocket_client_send_bin(client, (const char *)pcm, (int)bytes, SEND_TIMEOUT);
    return n < 0 ? ESP_FAIL : ESP_OK;
}

static void send_hello(void)
{
    char msg[192];
    snprintf(msg, sizeof(msg),
             "{\"type\":\"hello\",\"device_id\":\"%s\",\"fw_version\":\"%s\",\"reset_reason\":\"%s\"}",
             s_device_id, esp_app_get_description()->version, reset_reason_name());
    send_text(msg);
}

static void send_ping(void)
{
    char msg[64];
    snprintf(msg, sizeof(msg), "{\"type\":\"ping\",\"ts\":%lld}", (long long)now_ms());
    send_text(msg);
}

static void handle_control(const char *json, int len)
{
    cJSON *root = cJSON_ParseWithLength(json, len);
    if (!root) {
        ESP_LOGW(TAG, "bad control message");
        return;
    }
    const cJSON *type = cJSON_GetObjectItemCaseSensitive(root, "type");
    const char *t = cJSON_IsString(type) ? type->valuestring : "";

    if (!strcmp(t, "session.started")) {
        if (s_handlers.on_session_started) s_handlers.on_session_started();
    } else if (!strcmp(t, "session.end")) {
        if (s_handlers.on_session_end) s_handlers.on_session_end();
    } else if (!strcmp(t, "reply.text")) {
        const cJSON *text = cJSON_GetObjectItemCaseSensitive(root, "text");
        const cJSON *role = cJSON_GetObjectItemCaseSensitive(root, "role");
        if (cJSON_IsString(text) && s_handlers.on_reply_text) {
            s_handlers.on_reply_text(text->valuestring, cJSON_IsString(role) ? role->valuestring : NULL);
        }
    } else if (!strcmp(t, "session.request")) {
        if (s_handlers.on_session_request) s_handlers.on_session_request();
    } else if (!strcmp(t, "interrupt")) {
        if (s_handlers.on_interrupt) s_handlers.on_interrupt();
    } else if (!strcmp(t, "volume")) {
        const cJSON *level = cJSON_GetObjectItemCaseSensitive(root, "level");
        if (cJSON_IsNumber(level) && s_handlers.on_volume) s_handlers.on_volume(level->valueint);
    } else if (!strcmp(t, "ping")) {
        const cJSON *ts = cJSON_GetObjectItemCaseSensitive(root, "ts");
        char msg[64];
        snprintf(msg, sizeof(msg), "{\"type\":\"pong\",\"ts\":%lld}",
                 cJSON_IsNumber(ts) ? (long long)ts->valuedouble : 0LL);
        send_text(msg);
    } else if (!strcmp(t, "error")) {
        const cJSON *code = cJSON_GetObjectItemCaseSensitive(root, "code");
        const cJSON *message = cJSON_GetObjectItemCaseSensitive(root, "message");
        ESP_LOGW(TAG, "host error %s: %s", cJSON_IsString(code) ? code->valuestring : "?",
                 cJSON_IsString(message) ? message->valuestring : "");
    }
    cJSON_Delete(root);
}

static void handle_data(const esp_websocket_event_data_t *d)
{
    if (d->op_code == 0x2) {
        if (s_handlers.on_audio && d->data_len > 0) s_handlers.on_audio((const uint8_t *)d->data_ptr, d->data_len);
        return;
    }
    if (d->op_code != 0x1 && d->op_code != 0x0) {
        return;
    }
    if (d->payload_len > TEXT_MAX) {
        return;
    }
    memcpy(s_text + d->payload_offset, d->data_ptr, d->data_len);
    if (d->payload_offset + d->data_len == d->payload_len) {
        handle_control(s_text, d->payload_len);
    }
}

static void ws_event(void *arg, esp_event_base_t base, int32_t id, void *data)
{
    const esp_websocket_event_data_t *d = data;
    switch (id) {
    case WEBSOCKET_EVENT_CONNECTED:
        s_last_rx_ms = now_ms();
        if (s_connected_once) {
            atomic_fetch_add_explicit(&s_reconnects, 1, memory_order_relaxed);
        }
        s_connected_once = true;
        xEventGroupClearBits(s_events, LINK_DOWN);
        xEventGroupSetBits(s_events, LINK_UP);
        send_hello();
        break;
    case WEBSOCKET_EVENT_DATA:
        s_last_rx_ms = now_ms();
        handle_data(d);
        break;
    case WEBSOCKET_EVENT_ERROR:
    case WEBSOCKET_EVENT_DISCONNECTED:
    case WEBSOCKET_EVENT_CLOSED:
        xEventGroupSetBits(s_events, LINK_DOWN);
        break;
    default:
        break;
    }
}

static void wifi_event(void *arg, esp_event_base_t base, int32_t id, void *data)
{
    if (base == WIFI_EVENT && id == WIFI_EVENT_STA_START) {
        esp_wifi_connect();
    } else if (base == WIFI_EVENT && id == WIFI_EVENT_STA_DISCONNECTED) {
        wifi_event_sta_disconnected_t *ev = data;
        ESP_LOGW(TAG, "Wi-Fi disconnected, reason %d", ev->reason);
        xEventGroupClearBits(s_events, WIFI_UP);
        static bool scanned;
        if (ev->reason == WIFI_REASON_NO_AP_FOUND && !scanned) {
            scanned = true;
            esp_wifi_scan_start(NULL, false);
        } else {
            esp_wifi_connect();
        }
    } else if (base == WIFI_EVENT && id == WIFI_EVENT_SCAN_DONE) {
        uint16_t n = 20;
        static wifi_ap_record_t aps[20];
        esp_wifi_scan_get_ap_records(&n, aps);
        for (int i = 0; i < n; i++) {
            ESP_LOGW(TAG, "visible AP \"%s\" ch %d rssi %d", (char *)aps[i].ssid, aps[i].primary, aps[i].rssi);
        }
        esp_wifi_connect();
    } else if (base == IP_EVENT && id == IP_EVENT_STA_GOT_IP) {
        ip_event_got_ip_t *ev = data;
        ESP_LOGI(TAG, "Wi-Fi up, IP " IPSTR, IP2STR(&ev->ip_info.ip));
        xEventGroupSetBits(s_events, WIFI_UP);
    }
}

static esp_err_t wifi_start(void)
{
    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(esp_event_loop_create_default());
    s_sta = esp_netif_create_default_wifi_sta();
    wifi_init_config_t init = WIFI_INIT_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(esp_wifi_init(&init));
    ESP_ERROR_CHECK(esp_event_handler_register(WIFI_EVENT, ESP_EVENT_ANY_ID, wifi_event, NULL));
    ESP_ERROR_CHECK(esp_event_handler_register(IP_EVENT, IP_EVENT_STA_GOT_IP, wifi_event, NULL));

    wifi_config_t cfg = {0};
    strlcpy((char *)cfg.sta.ssid, CONFIG_XIAODOU_WIFI_SSID, sizeof(cfg.sta.ssid));
    strlcpy((char *)cfg.sta.password, CONFIG_XIAODOU_WIFI_PASSWORD, sizeof(cfg.sta.password));
    if (cfg.sta.ssid[0] == 0) {
        ESP_LOGE(TAG, "Wi-Fi SSID is empty. Set it in menuconfig: Xiaodou");
    }
    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_STA));
    ESP_ERROR_CHECK(esp_wifi_set_config(WIFI_IF_STA, &cfg));
    ESP_ERROR_CHECK(esp_wifi_set_ps(WIFI_PS_NONE));
    return esp_wifi_start();
}

static bool resolve_host(char *ip, size_t ip_len)
{
    const char *host = CONFIG_XIAODOU_HOST;
    struct in_addr literal;
    if (inet_aton(host, &literal)) {
        strlcpy(ip, host, ip_len);
        return true;
    }
    char name[64];
    strlcpy(name, host, sizeof(name));
    size_t n = strlen(name);
    if (n > 6 && !strcmp(name + n - 6, ".local")) {
        name[n - 6] = 0;
    }
    /* A Mac answers with every interface address, bridges included. Prefer one on our subnet. */
    mdns_result_t *results = NULL;
    if (mdns_query(name, NULL, NULL, MDNS_TYPE_A, 3000, 8, &results) != ESP_OK || !results) {
        return false;
    }
    esp_netif_ip_info_t me = {0};
    esp_netif_get_ip_info(s_sta, &me);
    esp_ip4_addr_t pick = {0};
    for (mdns_result_t *r = results; r; r = r->next) {
        for (mdns_ip_addr_t *a = r->addr; a; a = a->next) {
            if (a->addr.type != ESP_IPADDR_TYPE_V4) {
                continue;
            }
            esp_ip4_addr_t v4 = a->addr.u_addr.ip4;
            if (!pick.addr || (v4.addr & me.netmask.addr) == (me.ip.addr & me.netmask.addr)) {
                pick = v4;
            }
        }
    }
    mdns_query_results_free(results);
    if (!pick.addr) {
        return false;
    }
    snprintf(ip, ip_len, IPSTR, IP2STR(&pick));
    return true;
}

static void link_once(const char *ip)
{
    char uri[96];
    snprintf(uri, sizeof(uri), "ws://%s:%d/device", ip, CONFIG_XIAODOU_PORT);
    esp_websocket_client_config_t cfg = {
        .uri = uri,
        .disable_auto_reconnect = true,
        .buffer_size = 2048,
        .task_stack = 6144,
        .network_timeout_ms = 5000,
    };
    s_client = esp_websocket_client_init(&cfg);
    if (!s_client) {
        return;
    }
    esp_websocket_register_events(s_client, WEBSOCKET_EVENT_ANY, ws_event, NULL);
    xEventGroupClearBits(s_events, LINK_UP | LINK_DOWN);
    esp_websocket_client_start(s_client);

    EventBits_t bits = xEventGroupWaitBits(s_events, LINK_UP | LINK_DOWN, pdFALSE, pdFALSE, pdMS_TO_TICKS(10000));
    if (bits & LINK_UP) {
        ESP_LOGI(TAG, "connected to %s", uri);
        if (s_handlers.on_connected) s_handlers.on_connected();
        int64_t last_ping = now_ms();
        while (!(xEventGroupGetBits(s_events) & LINK_DOWN)) {
            vTaskDelay(pdMS_TO_TICKS(250));
            int64_t t = now_ms();
            if (t - last_ping >= PING_MS) {
                send_ping();
                last_ping = t;
            }
            if (t - s_last_rx_ms > DEAD_MS) {
                ESP_LOGW(TAG, "host silent for %d ms", DEAD_MS);
                break;
            }
        }
        xEventGroupClearBits(s_events, LINK_UP);
        if (s_handlers.on_disconnected) s_handlers.on_disconnected();
    }
    esp_websocket_client_handle_t client = s_client;
    s_client = NULL;
    esp_websocket_client_stop(client);
    esp_websocket_client_destroy(client);
}

static void link_task(void *arg)
{
    for (;;) {
        xEventGroupWaitBits(s_events, WIFI_UP, pdFALSE, pdTRUE, portMAX_DELAY);
        char ip[16];
        if (resolve_host(ip, sizeof(ip))) {
            link_once(ip);
        } else {
            ESP_LOGW(TAG, "cannot resolve %s", CONFIG_XIAODOU_HOST);
        }
        vTaskDelay(pdMS_TO_TICKS(RECONNECT_MS));
    }
}

esp_err_t lan_link_init(const lan_link_handlers_t *handlers)
{
    s_handlers = *handlers;
    s_events = xEventGroupCreate();

    esp_err_t err = nvs_flash_init();
    if (err == ESP_ERR_NVS_NO_FREE_PAGES || err == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_ERROR_CHECK(nvs_flash_erase());
        err = nvs_flash_init();
    }
    ESP_ERROR_CHECK(err);

    uint8_t mac[6];
    esp_read_mac(mac, ESP_MAC_WIFI_STA);
    snprintf(s_device_id, sizeof(s_device_id), "xiaodou-%02x%02x%02x", mac[3], mac[4], mac[5]);

    ESP_ERROR_CHECK(wifi_start());
    ESP_ERROR_CHECK(mdns_init());
    xTaskCreate(link_task, "lan_link", 4096, NULL, 5, NULL);
    return ESP_OK;
}
