idf_component_register(SRCS "wake.c"
                       INCLUDE_DIRS "include"
                       REQUIRES aec
                       PRIV_REQUIRES espressif__button espressif__esp-box-3)
