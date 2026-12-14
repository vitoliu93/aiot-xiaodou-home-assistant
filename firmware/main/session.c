#include "session.h"

#include <stdatomic.h>
#include <string.h>
#include "audio_io.h"
#include "display.h"
#include "esp_log.h"
#include "esp_timer.h"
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
static atomic_uint s_offline_wakes;

/* 「诶？」 from host/tools/make_prompts.py: 16 kHz mono int16 */
extern const uint8_t wake_ack_start[] asm("_binary_wake_ack_pcm_start");
extern const uint8_t wake_ack_end[] asm("_binary_wake_ack_pcm_end");
/* 「我还没连上电脑，稍等一下。」 played when the wake word or BOOT comes while the host is not connected */
extern const uint8_t offline_start[] asm("_binary_offline_pcm_start");
extern const uint8_t offline_end[] asm("_binary_offline_pcm_end");
#define ACK_TAIL_US 200000 /* sound starts within 80 ms (telemetry ack_ms), then the speaker's tail */
static volatile int64_t s_ack_until; /* esp_timer time until which the wake ack may still sound */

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

static bool ack_sounding(void)
{
    return esp_timer_get_time() < s_ack_until;
}

/* A prompt longer than the playback buffer is fed in pieces at playback speed. */
#define PROMPT_LEAD_BYTES (AUDIO_IO_SAMPLE_RATE * 2 * 500 / 1000)
#define PROMPT_STEP_MS 100
#define PROMPT_STEP_BYTES (AUDIO_IO_SAMPLE_RATE * 2 * PROMPT_STEP_MS / 1000)
static esp_timer_handle_t s_prompt_timer;
static const uint8_t *s_prompt_pos;
static const uint8_t *s_prompt_end;

static void prompt_step(void *arg)
{
    size_t n = s_prompt_end - s_prompt_pos;
    if (n > PROMPT_STEP_BYTES) {
        n = PROMPT_STEP_BYTES;
    }
    playback_push(s_prompt_pos, n);
    s_prompt_pos += n;
    if (s_prompt_pos >= s_prompt_end) {
        esp_timer_stop(s_prompt_timer);
    }
}

/* Plays a prompt from flash through the normal playback path. Wake detection pauses while it sounds. */
static void play_prompt(const uint8_t *start, const uint8_t *end)
{
    size_t len = end - start;
    s_ack_until = esp_timer_get_time() + (int64_t)len * 1000000 / (AUDIO_IO_SAMPLE_RATE * 2) + ACK_TAIL_US;
    esp_timer_stop(s_prompt_timer);
    size_t first = len < PROMPT_LEAD_BYTES ? len : PROMPT_LEAD_BYTES;
    playback_push(start, first);
    s_prompt_pos = start + first;
    s_prompt_end = end;
    if (s_prompt_pos < s_prompt_end) {
        esp_timer_start_periodic(s_prompt_timer, PROMPT_STEP_MS * 1000);
    }
}

/* Plays the wake ack from flash through the normal playback path, so the AEC gets it as reference. */
static bool play_wake_ack(void)
{
#ifdef CONFIG_XIAODOU_WAKE_ACK
    aec_mark_sound();
    play_prompt(wake_ack_start, wake_ack_end);
    return true;
#else
    return false;
#endif
}

void session_on_audio_frame(const aec_frame_t *frame)
{
    bool ack = ack_sounding();
    if (!ack) {
        wake_process(frame); /* the ack must not wake us again */
    }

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
#ifdef CONFIG_XIAODOU_WAKE_ACK_MUTE_UPLINK
        if (ack) {
            memset(s_frame + s_frame_fill, 0, n * sizeof(int16_t)); /* the cloud must not hear the ack */
        } else
#endif
        {
            memcpy(s_frame + s_frame_fill, frame->pcm + offset, n * sizeof(int16_t));
        }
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
        if (s_state == STATE_STANDBY && ev != EV_PUSH && !lan_link_connected()) {
            ESP_LOGW(TAG, "woken while the host is not connected");
            atomic_fetch_add_explicit(&s_offline_wakes, 1, memory_order_relaxed);
            if (!ack_sounding()) {
                play_prompt(offline_start, offline_end);
            }
        } else if (s_state == STATE_STANDBY) {
            const char *trigger = ev == EV_WORD ? "wake" : ev == EV_CLICK ? "button" : "push";
            bool ack = ev == EV_WORD && lan_link_connected() && play_wake_ack();
            if (lan_link_send_session_start(trigger, ack) == ESP_OK) {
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

uint32_t session_offline_wakes(void)
{
    return atomic_load_explicit(&s_offline_wakes, memory_order_relaxed);
}

uint32_t session_uplink_dropped(void)
{
    return atomic_load_explicit(&s_uplink_dropped, memory_order_relaxed);
}

void session_init(void)
{
    s_queue = xQueueCreate(16, sizeof(event_t));
    const esp_timer_create_args_t timer = {.callback = prompt_step, .name = "prompt"};
    ESP_ERROR_CHECK(esp_timer_create(&timer, &s_prompt_timer));
    xTaskCreate(session_task, "session", 5120, NULL, 5, NULL);
}
