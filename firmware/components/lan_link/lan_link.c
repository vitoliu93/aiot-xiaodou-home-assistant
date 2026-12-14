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
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "lwip/inet.h"
#include "mdns.h"
#include "nvs.h"
#include "nvs_flash.h"
#include "sdkconfig.h"

#define WIFI_UP BIT0
#define LINK_UP BIT1
#define LINK_DOWN BIT2

#define RECONNECT_MS 1000
#define PING_MS 5000
#define DEAD_MS 15000
#define SEND_TIMEOUT pdMS_TO_TICKS(1000)
#define TEXT_MAX 1024

static const char *TAG = "lan_link";
static esp_netif_t *s_sta;

static lan_link_handlers_t s_handlers;
static EventGroupHandle_t s_events;
static esp_websocket_client_handle_t s_client;
/* Senders hold it while they use s_client; link_once takes it to clear s_client before destroying the client. */
static SemaphoreHandle_t s_client_lock;
/* The client's own task. It holds the client's internal lock while it dispatches events, so sends from
 * our event handler must not wait for s_client_lock; the client cannot be destroyed while that task runs. */
static TaskHandle_t s_ws_task;
static volatile int64_t s_last_rx_ms;
static char s_device_id[24];
static char s_text[TEXT_MAX];
static atomic_uint s_reconnects;
static bool s_connected_once;
static volatile int64_t s_first_link_ms = -1;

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

static esp_err_t send_frame(bool binary, const char *data, int len)
{
    if (!lan_link_connected()) {
        return ESP_ERR_INVALID_STATE;
    }
    esp_err_t err = ESP_ERR_INVALID_STATE;
    bool locked = xTaskGetCurrentTaskHandle() != s_ws_task;
    if (locked) {
        xSemaphoreTake(s_client_lock, portMAX_DELAY);
    }
    esp_websocket_client_handle_t client = s_client;
    if (client) {
        int n = binary ? esp_websocket_client_send_bin(client, data, len, SEND_TIMEOUT)
                       : esp_websocket_client_send_text(client, data, len, SEND_TIMEOUT);
        err = n < 0 ? ESP_FAIL : ESP_OK;
    }
    if (locked) {
        xSemaphoreGive(s_client_lock);
    }
    return err;
}

static esp_err_t send_text(const char *text)
{
    return send_frame(false, text, strlen(text));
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

int64_t lan_link_first_link_ms(void)
{
    return s_first_link_ms;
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
    return send_frame(true, (const char *)pcm, (int)bytes);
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
    s_ws_task = xTaskGetCurrentTaskHandle();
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

/* Known networks: up to two from sdkconfig, then the ones added over the serial console (NVS). */
typedef struct {
    char ssid[33];
    char password[65];
} wifi_net_t;

#define ADDED_MAX 8
#define CONNECT_TRIES 3
#define RESCAN_MS 5000

static wifi_net_t s_builtin[2];
static int s_builtin_n;
static wifi_net_t s_added[ADDED_MAX];
static int s_added_n;
static SemaphoreHandle_t s_nets_lock;
static esp_timer_handle_t s_rescan_timer;
static int s_connect_fails;
static bool s_listed_aps;
static char s_ssid[33];

static void load_added(void)
{
    nvs_handle_t h;
    if (nvs_open("wifi", NVS_READONLY, &h) != ESP_OK) {
        return;
    }
    size_t len = sizeof(s_added);
    if (nvs_get_blob(h, "nets", s_added, &len) == ESP_OK) {
        s_added_n = len / sizeof(wifi_net_t);
    }
    nvs_close(h);
}

static esp_err_t save_added(void)
{
    nvs_handle_t h;
    esp_err_t err = nvs_open("wifi", NVS_READWRITE, &h);
    if (err != ESP_OK) {
        return err;
    }
    err = nvs_set_blob(h, "nets", s_added, s_added_n * sizeof(wifi_net_t));
    if (err == ESP_OK) {
        err = nvs_commit(h);
    }
    nvs_close(h);
    return err;
}

static void add_builtin(const char *ssid, const char *password)
{
    if (ssid[0]) {
        strlcpy(s_builtin[s_builtin_n].ssid, ssid, sizeof(s_builtin[0].ssid));
        strlcpy(s_builtin[s_builtin_n].password, password, sizeof(s_builtin[0].password));
        s_builtin_n++;
    }
}

/* Looks up a known network by SSID. Added networks win over built-in ones with the same name. */
static bool find_net(const char *ssid, wifi_net_t *out)
{
    bool found = false;
    xSemaphoreTake(s_nets_lock, portMAX_DELAY);
    for (int i = 0; i < s_added_n && !found; i++) {
        if (!strcmp(s_added[i].ssid, ssid)) {
            *out = s_added[i];
            found = true;
        }
    }
    for (int i = 0; i < s_builtin_n && !found; i++) {
        if (!strcmp(s_builtin[i].ssid, ssid)) {
            *out = s_builtin[i];
            found = true;
        }
    }
    xSemaphoreGive(s_nets_lock);
    return found;
}

static void remember_ssid(void)
{
    char old[33] = "";
    nvs_handle_t h;
    if (nvs_open("wifi", NVS_READWRITE, &h) != ESP_OK) {
        return;
    }
    size_t len = sizeof(old);
    if (nvs_get_str(h, "last", old, &len) != ESP_OK || strcmp(old, s_ssid)) {
        nvs_set_str(h, "last", s_ssid);
        nvs_commit(h);
    }
    nvs_close(h);
}

static void start_scan(void)
{
    if (esp_wifi_scan_start(NULL, false) != ESP_OK) {
        esp_timer_start_once(s_rescan_timer, RESCAN_MS * 1000);
    }
}

static void rescan_cb(void *arg)
{
    if (!(xEventGroupGetBits(s_events) & WIFI_UP)) {
        start_scan();
    }
}

/* ap: the access point picked from our own scan, or NULL to let the driver find the SSID. */
static void connect_to(const wifi_net_t *net, const wifi_ap_record_t *ap)
{
    wifi_config_t cfg = {0};
    strlcpy((char *)cfg.sta.ssid, net->ssid, sizeof(cfg.sta.ssid));
    strlcpy((char *)cfg.sta.password, net->password, sizeof(cfg.sta.password));
    if (ap) {
        memcpy(cfg.sta.bssid, ap->bssid, sizeof(cfg.sta.bssid));
        cfg.sta.bssid_set = true;
        cfg.sta.channel = ap->primary;
    }
    strlcpy(s_ssid, net->ssid, sizeof(s_ssid));
    s_connect_fails = 0;
    ESP_LOGI(TAG, "joining Wi-Fi \"%s\"", net->ssid);
    esp_wifi_set_config(WIFI_IF_STA, &cfg);
    esp_wifi_connect();
}

/* Picks the known network with the strongest visible access point. */
static void scan_done(void)
{
    uint16_t n = 20;
    static wifi_ap_record_t aps[20];
    if (esp_wifi_scan_get_ap_records(&n, aps) != ESP_OK) {
        n = 0;
    }
    wifi_net_t net;
    int best = -1;
    for (int i = 0; i < n; i++) {
        if (find_net((char *)aps[i].ssid, &net) && (best < 0 || aps[i].rssi > aps[best].rssi)) {
            best = i;
        }
    }
    if (best >= 0) {
        find_net((char *)aps[best].ssid, &net);
        connect_to(&net, &aps[best]);
        return;
    }
    if (!s_listed_aps) {
        s_listed_aps = true;
        ESP_LOGW(TAG, "no known Wi-Fi in range. Add one: wifi add <ssid> <password>");
        for (int i = 0; i < n; i++) {
            ESP_LOGW(TAG, "visible AP \"%s\" ch %d rssi %d", (char *)aps[i].ssid, aps[i].primary, aps[i].rssi);
        }
    }
    esp_timer_start_once(s_rescan_timer, RESCAN_MS * 1000);
}

static void wifi_event(void *arg, esp_event_base_t base, int32_t id, void *data)
{
    if (base == WIFI_EVENT && id == WIFI_EVENT_STA_START) {
        /* Try the network that worked last time first; scan only when it is not around. */
        wifi_net_t net;
        char last[33] = "";
        nvs_handle_t h;
        if (nvs_open("wifi", NVS_READONLY, &h) == ESP_OK) {
            size_t len = sizeof(last);
            nvs_get_str(h, "last", last, &len);
            nvs_close(h);
        }
        if (last[0] && find_net(last, &net)) {
            connect_to(&net, NULL);
            s_connect_fails = CONNECT_TRIES - 1; /* one miss and we scan */
        } else {
            start_scan();
        }
    } else if (base == WIFI_EVENT && id == WIFI_EVENT_STA_DISCONNECTED) {
        wifi_event_sta_disconnected_t *ev = data;
        ESP_LOGW(TAG, "Wi-Fi disconnected, reason %d", ev->reason);
        xEventGroupClearBits(s_events, WIFI_UP);
        if (ev->reason != WIFI_REASON_NO_AP_FOUND && ++s_connect_fails < CONNECT_TRIES) {
            esp_wifi_connect();
        } else {
            start_scan();
        }
    } else if (base == WIFI_EVENT && id == WIFI_EVENT_SCAN_DONE) {
        scan_done();
    } else if (base == IP_EVENT && id == IP_EVENT_STA_GOT_IP) {
        ip_event_got_ip_t *ev = data;
        ESP_LOGI(TAG, "Wi-Fi \"%s\" up, IP " IPSTR, s_ssid, IP2STR(&ev->ip_info.ip));
        s_connect_fails = 0;
        s_listed_aps = false;
        xEventGroupSetBits(s_events, WIFI_UP);
        remember_ssid();
    }
}

esp_err_t lan_link_wifi_add(const char *ssid, const char *password)
{
    if (!ssid[0] || strlen(ssid) > 32 || strlen(password) > 64) {
        return ESP_ERR_INVALID_ARG;
    }
    xSemaphoreTake(s_nets_lock, portMAX_DELAY);
    int i = 0;
    while (i < s_added_n && strcmp(s_added[i].ssid, ssid)) {
        i++;
    }
    esp_err_t err = ESP_OK;
    if (i == ADDED_MAX) {
        err = ESP_ERR_NO_MEM;
    } else {
        strlcpy(s_added[i].ssid, ssid, sizeof(s_added[i].ssid));
        strlcpy(s_added[i].password, password, sizeof(s_added[i].password));
        if (i == s_added_n) {
            s_added_n++;
        }
        err = save_added();
    }
    xSemaphoreGive(s_nets_lock);
    if (err == ESP_OK && !(xEventGroupGetBits(s_events) & WIFI_UP)) {
        esp_wifi_disconnect();
        start_scan();
    }
    return err;
}

esp_err_t lan_link_wifi_remove(const char *ssid)
{
    xSemaphoreTake(s_nets_lock, portMAX_DELAY);
    esp_err_t err = ESP_ERR_NOT_FOUND;
    for (int i = 0; i < s_added_n; i++) {
        if (!strcmp(s_added[i].ssid, ssid)) {
            memmove(&s_added[i], &s_added[i + 1], (s_added_n - i - 1) * sizeof(wifi_net_t));
            s_added_n--;
            err = save_added();
            break;
        }
    }
    xSemaphoreGive(s_nets_lock);
    return err;
}

void lan_link_wifi_print(void)
{
    xSemaphoreTake(s_nets_lock, portMAX_DELAY);
    for (int i = 0; i < s_builtin_n; i++) {
        printf("wifi: \"%s\" (sdkconfig)\n", s_builtin[i].ssid);
    }
    for (int i = 0; i < s_added_n; i++) {
        printf("wifi: \"%s\" (added)\n", s_added[i].ssid);
    }
    xSemaphoreGive(s_nets_lock);
    if (xEventGroupGetBits(s_events) & WIFI_UP) {
        printf("wifi: connected to \"%s\"\n", s_ssid);
    } else {
        printf("wifi: not connected\n");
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

    s_nets_lock = xSemaphoreCreateMutex();
    add_builtin(CONFIG_XIAODOU_WIFI_SSID, CONFIG_XIAODOU_WIFI_PASSWORD);
    add_builtin(CONFIG_XIAODOU_WIFI_SSID_2, CONFIG_XIAODOU_WIFI_PASSWORD_2);
    load_added();
    if (s_builtin_n + s_added_n == 0) {
        ESP_LOGE(TAG, "no Wi-Fi configured. Set it in menuconfig (Xiaodou) or run: wifi add <ssid> <password>");
    }
    const esp_timer_create_args_t timer = {.callback = rescan_cb, .name = "wifi_rescan"};
    ESP_ERROR_CHECK(esp_timer_create(&timer, &s_rescan_timer));

    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_STA));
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

static bool host_is_literal(void)
{
    struct in_addr literal;
    return inet_aton(CONFIG_XIAODOU_HOST, &literal) != 0;
}

/* The host address that last worked, if it is on our subnet. Saves the mDNS lookup. */
static bool cached_host(char *ip, size_t ip_len)
{
    if (host_is_literal()) {
        return false;
    }
    nvs_handle_t h;
    if (nvs_open("link", NVS_READONLY, &h) != ESP_OK) {
        return false;
    }
    size_t len = ip_len;
    esp_err_t err = nvs_get_str(h, "host_ip", ip, &len);
    nvs_close(h);
    struct in_addr a;
    if (err != ESP_OK || !inet_aton(ip, &a)) {
        return false;
    }
    esp_netif_ip_info_t me = {0};
    esp_netif_get_ip_info(s_sta, &me);
    return (a.s_addr & me.netmask.addr) == (me.ip.addr & me.netmask.addr);
}

static void remember_host(const char *ip)
{
    if (host_is_literal()) {
        return;
    }
    char old[16] = "";
    nvs_handle_t h;
    if (nvs_open("link", NVS_READWRITE, &h) != ESP_OK) {
        return;
    }
    size_t len = sizeof(old);
    if (nvs_get_str(h, "host_ip", old, &len) != ESP_OK || strcmp(old, ip)) {
        nvs_set_str(h, "host_ip", ip);
        nvs_commit(h);
    }
    nvs_close(h);
}

/* Returns true when the link came up. */
static bool link_once(const char *ip)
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
    esp_websocket_client_handle_t client = esp_websocket_client_init(&cfg);
    if (!client) {
        return false;
    }
    esp_websocket_register_events(client, WEBSOCKET_EVENT_ANY, ws_event, NULL);
    xEventGroupClearBits(s_events, LINK_UP | LINK_DOWN);
    xSemaphoreTake(s_client_lock, portMAX_DELAY);
    s_client = client;
    xSemaphoreGive(s_client_lock);
    esp_websocket_client_start(client);

    EventBits_t bits = xEventGroupWaitBits(s_events, LINK_UP | LINK_DOWN, pdFALSE, pdFALSE, pdMS_TO_TICKS(10000));
    if (bits & LINK_UP) {
        if (s_first_link_ms < 0) {
            s_first_link_ms = now_ms();
        }
        ESP_LOGI(TAG, "connected to %s (%lld ms after boot)", uri, (long long)now_ms());
        remember_host(ip);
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
    xSemaphoreTake(s_client_lock, portMAX_DELAY);
    s_client = NULL; /* no sender is inside the client after this */
    xSemaphoreGive(s_client_lock);
    esp_websocket_client_stop(client);
    esp_websocket_client_destroy(client);
    return (bits & LINK_UP) != 0;
}

static void link_task(void *arg)
{
    for (;;) {
        xEventGroupWaitBits(s_events, WIFI_UP, pdFALSE, pdTRUE, portMAX_DELAY);
        char cached[16] = "";
        bool up = cached_host(cached, sizeof(cached)) && link_once(cached);
        if (!up) {
            char ip[16];
            if (!resolve_host(ip, sizeof(ip))) {
                ESP_LOGW(TAG, "cannot resolve %s", CONFIG_XIAODOU_HOST);
            } else if (strcmp(ip, cached)) {
                link_once(ip);
            }
        }
        vTaskDelay(pdMS_TO_TICKS(RECONNECT_MS));
    }
}

esp_err_t lan_link_init(const lan_link_handlers_t *handlers)
{
    s_handlers = *handlers;
    s_events = xEventGroupCreate();
    s_client_lock = xSemaphoreCreateMutex();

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
