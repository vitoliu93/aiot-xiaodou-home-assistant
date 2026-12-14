#pragma once

/* Line commands over the USB serial port: wifi add <ssid> [password], wifi del <ssid>, wifi list,
 * and wake (acts as if the wake word was heard, for tests). */
void console_init(void);
