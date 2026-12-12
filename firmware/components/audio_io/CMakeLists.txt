idf_component_register(SRCS "audio_io.c"
                       INCLUDE_DIRS "include"
                       PRIV_REQUIRES espressif__esp-box-3 espressif__esp_codec_dev esp_driver_i2s esp_driver_gpio)
