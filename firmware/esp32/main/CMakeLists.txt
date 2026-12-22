idf_component_register(SRCS "main.c" "provisioning_console.c" "usb_wyoming.c" "wifi_station.c"
                            "gateway_socket.c" "gateway_link.c" "gateway_tcp.c" "gateway_tls.c"
                            "gateway_task.c" "audio_bringup.c" "audio_capture.c" "audio_playback.c"
                            "wake_detector.c" "led_status.c"
                            "device_identity.c" "time_sync.c" "tls_credentials.c"
                            "tls_credentials_store.c" INCLUDE_DIRS "."
    REQUIRES wyoming_diagnostic memory_probe provisioning wyoming_session wyoming_audio wifi_report gateway_supervisor
             wyoming_config audio_report report_tail esp_psram heap freertos log
             nvs_flash esp_driver_usb_serial_jtag esp_hw_support esp_timer esp_wifi esp_netif esp_event lwip
             mbedtls esp_partition esp_app_format esp_driver_i2s esp_driver_i2c esp_driver_gpio wy_wake wy_mww
               wy_led)

option(CONTINUOUS_AUDIO "Allow the gateway to lease local wakes on an XVF3800" OFF)
if(CONTINUOUS_AUDIO)
    target_compile_definitions(${COMPONENT_LIB} PRIVATE CONTINUOUS_AUDIO=1)
endif()
