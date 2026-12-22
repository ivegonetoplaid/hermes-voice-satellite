# Audio contracts

## wake

Harm: Arming the satellite starts sending microphone audio before a wake, or a wake sends no audio.

Where: firmware/esp32/components/wyoming_session/wyoming_session.c, wy_session_wake()
Where: firmware/esp32/components/wyoming_session/wyoming_session.c, wy_session_send_audio()

Check: `test_classic.py` checks for zero bytes before wake and exact mono PCM after wake.
`scripts/test_esp32_wake_integration.py` feeds scores below and above the detection threshold.

## stop

Harm: The microphone keeps sending after a transcript, a pause, or a missing response.

Where: firmware/esp32/components/wyoming_session/wyoming_session.c, wy_session_step()
Where: firmware/esp32/components/wyoming_session/wyoming_session.c, stop_streaming()
Where: firmware/esp32/components/wyoming_session/wyoming_session.c, wy_session_send_audio()

Check: `test_classic.py` expects `streaming-stopped` and no further samples.
Without a transcript, the device forwards 2,999 chunks and refuses chunk 3,000.

## disconnect

Harm: Capture keeps writing to a discarded connection.

Where: firmware/esp32/components/gateway_supervisor/gateway_supervisor.c, link_down()

Check: `test_classic.py` ends the link during capture with EOF or a read error.
A subsequent microphone write must fail without sending bytes.

## gateway

Harm: The gateway sends the wrong control frame or an incompatible playback format.

Where: satellite_gateway/satellite.py, SatelliteClient.run()
Where: satellite_gateway/satellite.py, SatelliteClient.pause()
Where: satellite_gateway/satellite.py, SatelliteClient.out_format()

Check: `test_gateway.py` verifies the control frames and the default and device-specific formats.
`test_classic.py` sends a captured sample back through the gateway and drains the C playback buffer before acknowledging playback.

## live

Harm: A remote trigger opens continuous capture, or the device keeps sending after mute or loss of control.

Where: firmware/esp32/components/wyoming_session/wyoming_session.c, wy_session_check_mute()
Where: firmware/esp32/components/wyoming_session/wyoming_session.c, answer_ping()

Check: `test_continuous.py` exercises the local wake, stale and invalid mute samples, numbered renewals,
expiry without any capture callbacks, and the loopback registry handshake.

## call

Harm: The gateway records a private conversation, drops audio, or keeps a session open on silence.

Where: satellite_gateway/live.py, _provider()
Where: satellite_gateway/live.py, _device()
Where: satellite_gateway/live.py, _play()
Where: satellite_gateway/live_end.py, decide()
Where: satellite_gateway/live_end.py, _decision()
Where: satellite_gateway/live_end.py, _evidence()

Check: `test_live.py` runs the wake router and a local WebSocket peer. It checks that the gateway
requests no storage, sends the mic during playback, preserves rate conversion across deltas,
drains the farewell, and stops on idle, mute, or link loss. It checks that detected
input speech extends the call but noise and nonzero playback do not. At idle, the
gateway requests closure without waiting for the speaker.

The loopback completion server must receive only a delegated closing candidate, never a key
or audio. It must not receive a storage request or tools. Only a matching structured reply
for the current call, delegation, and caller quote can end the call. A late reply after a
correction must leave the microphone open.
