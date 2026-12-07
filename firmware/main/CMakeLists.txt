idf_component_register(SRCS "main.c" "session.c" "telemetry.c"
                       INCLUDE_DIRS "."
                       REQUIRES audio_io aec wake playback lan_link
                       PRIV_REQUIRES esp_timer heap)
