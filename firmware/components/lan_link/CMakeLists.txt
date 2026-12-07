idf_component_register(SRCS "lan_link.c"
                       INCLUDE_DIRS "include"
                       PRIV_REQUIRES esp_wifi esp_event esp_netif nvs_flash json esp_timer esp_app_format
                                     espressif__mdns espressif__esp_websocket_client)
