idf_component_register(SRCS "main.c" "session.c" "telemetry.c" "console.c"
                       INCLUDE_DIRS "."
                       EMBED_FILES "wake_ack.pcm" "offline.pcm"
                       REQUIRES audio_io aec wake playback lan_link display
                       PRIV_REQUIRES esp_timer heap console esp_driver_usb_serial_jtag)
