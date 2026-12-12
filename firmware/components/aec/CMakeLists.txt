idf_component_register(SRCS "aec.c"
                       INCLUDE_DIRS "include"
                       PRIV_REQUIRES audio_io espressif__esp-sr freertos esp_timer)
