idf_component_register(SRCS "main.c" "session.c"
                       INCLUDE_DIRS "."
                       REQUIRES audio_io aec wake playback lan_link)
