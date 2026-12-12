#include "session.h"

#include <stdatomic.h>
#include <string.h>
#include "audio_io.h"
#include "display.h"
#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/task.h"
#include "playback.h"
#include "sdkconfig.h"
#include "telemetry.h"

#define UPLINK_SAMPLES 320
#define START_TIMEOUT_MS 5000

typedef enum {
    EV_WORD,
    EV_CLICK,
    EV_PUSH,
    EV_LONG,
    EV_SPEECH,
    EV_LINK_UP,
    EV_LINK_DOWN,
    EV_STARTED,
    EV_END,
    EV_INTERRUPT,
} event_t;

typedef enum {
    STATE_STANDBY,
    STATE_STARTING,
    STATE_ACTIVE,
} state_t;

static const char *TAG = "session";

static QueueHandle_t s_queue;
static volatile bool s_uplink_on;
static state_t s_state = STATE_STANDBY;
static atomic_uint s_button_count;
static atomic_uint s_uplink_dropped;

static int16_t s_frame[UPLINK_SAMPLES];
static int s_frame_fill;
#ifdef CONFIG_XIAODOU_LOCAL_VAD_BARGE_IN
static int s_speech_ms;
#endif

static void post(event_t ev)
{
    xQueueSend(s_queue, &ev, 0);
}

void session_on_wake_event(wake_event_t event)
{
    post(event == WAKE_EVENT_WORD ? EV_WORD : event == WAKE_EVENT_BUTTON_CLICK ? EV_CLICK : EV_LONG);
}

void session_on_audio_frame(const aec_frame_t *frame)
{
    wake_process(frame);

#ifdef CONFIG_XIAODOU_LOCAL_VAD_BARGE_IN
    /* Echo leaks while the AEC converges at the start of a reply, so ignore speech then,
     * and ask for a short run of speech before cutting the reply. */
    int frame_ms = frame->samples * 1000 / AUDIO_IO_SAMPLE_RATE;
    if (frame->speech && s_uplink_on && playback_playing_ms() >= CONFIG_XIAODOU_BARGE_IN_MASK_MS) {
        s_speech_ms += frame_ms;
        if (s_speech_ms >= CONFIG_XIAODOU_BARGE_IN_SPEECH_MS && s_speech_ms - frame_ms < CONFIG_XIAODOU_BARGE_IN_SPEECH_MS) {
            post(EV_SPEECH);
        }
    } else {
        s_speech_ms = 0;
    }
#endif

    if (!s_uplink_on) {
        s_frame_fill = 0;
        return;
    }
    int offset = 0;
    while (offset < frame->samples) {
        int n = UPLINK_SAMPLES - s_frame_fill;
        if (n > frame->samples - offset) {
            n = frame->samples - offset;
        }
        memcpy(s_frame + s_frame_fill, frame->pcm + offset, n * sizeof(int16_t));
        s_frame_fill += n;
        offset += n;
        if (s_frame_fill == UPLINK_SAMPLES) {
            if (lan_link_send_audio(s_frame, sizeof(s_frame)) != ESP_OK) {
                atomic_fetch_add_explicit(&s_uplink_dropped, 1, memory_order_relaxed);
            }
            s_frame_fill = 0;
        }
    }
}

static void enter_standby(void)
{
    s_state = STATE_STANDBY;
    s_uplink_on = false;
    display_set_listening(false);
}

static void barge_in(void)
{
    playback_flush();
    display_clear_text();
    lan_link_send_interrupt();
}

static void handle(event_t ev)
{
    switch (ev) {
    case EV_WORD:
    case EV_CLICK:
    case EV_PUSH:
        if (s_state == STATE_STANDBY) {
            const char *trigger = ev == EV_WORD ? "wake" : ev == EV_CLICK ? "button" : "push";
            if (lan_link_send_session_start(trigger) == ESP_OK) {
                s_state = STATE_STARTING;
                display_set_listening(true);
                if (ev == EV_CLICK) {
                    atomic_fetch_add_explicit(&s_button_count, 1, memory_order_relaxed);
                }
            }
        } else if (s_state == STATE_ACTIVE && ev != EV_PUSH) {
            barge_in();
        }
        break;
    case EV_SPEECH:
        if (s_state == STATE_ACTIVE && playback_active()) {
            barge_in();
        }
        break;
    case EV_LONG:
        if (s_state != STATE_STANDBY) {
            lan_link_send_session_end("user");
            playback_flush();
            enter_standby();
            telemetry_send();
        }
        break;
    case EV_STARTED:
        s_state = STATE_ACTIVE;
        s_uplink_on = true;
        break;
    case EV_END:
        enter_standby();
        telemetry_send();
        break;
    case EV_INTERRUPT:
        playback_flush();
        lan_link_send_playback_flushed();
        break;
    case EV_LINK_UP:
        break;
    case EV_LINK_DOWN:
        playback_flush();
        enter_standby();
        break;
    }
}

static void session_task(void *arg)
{
    for (;;) {
        event_t ev;
        if (xQueueReceive(s_queue, &ev, pdMS_TO_TICKS(START_TIMEOUT_MS)) == pdTRUE) {
            handle(ev);
        } else if (s_state == STATE_STARTING) {
            ESP_LOGW(TAG, "no session.started from the host");
            enter_standby();
        }
    }
}

static void link_connected(void) { post(EV_LINK_UP); }
static void link_disconnected(void) { post(EV_LINK_DOWN); }
static void link_started(void) { post(EV_STARTED); }
static void link_end(void) { post(EV_END); }
static void link_request(void) { post(EV_PUSH); }
static void link_reply_text(const char *text, const char *role)
{
    if (role && !strcmp(role, "user")) {
        display_show_user(text);
    } else if (role && !strcmp(role, "thinking")) {
        display_set_thinking(text[0] != '\0');
    } else {
        display_show_text(text);
    }
}
static void link_interrupt(void)
{
    playback_flush();
    display_clear_text();
    post(EV_INTERRUPT);
}
static void link_volume(int level) { audio_io_set_volume(level); }
static void link_audio(const uint8_t *pcm, size_t len) { playback_push(pcm, len); }

static const lan_link_handlers_t s_handlers = {
    .on_connected = link_connected,
    .on_disconnected = link_disconnected,
    .on_session_started = link_started,
    .on_session_end = link_end,
    .on_session_request = link_request,
    .on_reply_text = link_reply_text,
    .on_interrupt = link_interrupt,
    .on_volume = link_volume,
    .on_audio = link_audio,
};

const lan_link_handlers_t *session_link_handlers(void)
{
    return &s_handlers;
}

uint32_t session_button_count(void)
{
    return atomic_load_explicit(&s_button_count, memory_order_relaxed);
}

uint32_t session_uplink_dropped(void)
{
    return atomic_load_explicit(&s_uplink_dropped, memory_order_relaxed);
}

void session_init(void)
{
    s_queue = xQueueCreate(16, sizeof(event_t));
    xTaskCreate(session_task, "session", 5120, NULL, 5, NULL);
}
