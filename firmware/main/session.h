#pragma once

#include <stdint.h>
#include "aec.h"
#include "lan_link.h"
#include "wake.h"

uint32_t session_button_count(void);
uint32_t session_uplink_dropped(void);
/* Wake word or BOOT presses while the host was not connected. */
uint32_t session_offline_wakes(void);

void session_init(void);
const lan_link_handlers_t *session_link_handlers(void);
void session_on_wake_event(wake_event_t event);
void session_on_audio_frame(const aec_frame_t *frame);
