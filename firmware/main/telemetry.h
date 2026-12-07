#pragma once

/* Sends one telemetry message now. Does nothing while the link is down. */
void telemetry_send(void);

/* Starts the task that sends telemetry every 10 seconds. */
void telemetry_init(void);
