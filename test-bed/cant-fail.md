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
Where: satellite_gateway/live_end.py, receive()
Where: satellite_gateway/live_end.py, _finish()
Where: satellite_gateway/live_end.py, closing_phrase()

Check: `test_live_wake.py` verifies that both sides must opt in to continuous audio.
When two devices claim a wake, the stronger second claim wins and the gateway rearms the loser.
A mismatched pong opens no provider connection. The next wake sends fresh audio instead of the buffered sample.

`test_live.py` runs the wake router and a local WebSocket peer. It checks that the gateway
requests no storage, sends the mic during playback, and preserves rate conversion across deltas.
It checks frame order within a single delta and bounds early and late sends during a burst.
Detected input speech extends the call. Noise and nonzero playback do not.
Mute or link loss ends the call. The gateway normally waits for `played` after a farewell.
At idle it requests closure without waiting for `played`, even during dismissal.

Only a fresh client delegation and a matching whole caller phrase can trigger spoken
dismissal. A delayed or split transcript can complete the pair. Gratitude, quoted words,
corrections, new speech, and stale or superseded requests must leave the microphone open.
`test_live_end.py` checks short spoken replies between caller fragments, delayed
delegations, replayed text, and a correction just after the arrival window.

## hooks

Harm: Optional context interrupts an acknowledgment, stalls audio, or outlives its call.

Where: satellite_gateway/live.py, _holding_ack()
Where: satellite_gateway/live.py, _send_context()

Check: `test_live_hooks.py` blocks and rejects appends during microphone delivery,
checks the acknowledgment window, and verifies cleanup even after detachment.
