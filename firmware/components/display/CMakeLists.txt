idf_component_register(SRCS "display.c"
                       INCLUDE_DIRS "include"
                       EMBED_FILES "font24.bin"
                       PRIV_REQUIRES espressif__esp-box-3 esp_lcd esp_driver_spi heap freertos)
