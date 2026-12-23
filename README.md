# Hermes Voice Satellite

> This is a personal, noncommercial fork of
> [Hermes Voice Satellite](https://github.com/omgitsgela/hermes-voice-satellite)
> by [omgitsgela](LICENSE#L3) and contributors. The original work remains under the
> [PolyForm Noncommercial License 1.0.0](LICENSE). [Third-party components](THIRD-PARTY.md)
> keep their own terms.
>
> This fork adds [experimental continuous audio](#continuous-audio) for the ESP32-S3
> and reSpeaker XVF3800. One local wake opens a two-way GPT-Live session through the
> Satellite Gateway. Tests use a local provider and generated audio. The default and
> the Raspberry Pi path remain the classic voice loop described below.

A wake-word voice frontend for [Hermes Agent](https://github.com/NousResearch/hermes-agent): a small
satellite device in the room listens for a wake word, streams audio to a host, and the host does the
speech recognition, the model call and the speech synthesis, then speaks the answer back through the
device's own speaker. The same speaker also carries house announcements from Hermes and from home
automation, queued behind any conversation already in progress.

Written for one installation (a Pi Zero 2 W in the house, with a host running Hermes) and laid out so
the same setup can be deployed elsewhere. Names, addresses and paths in this document are placeholders:
substitute your own.

## Setting it up

The Satellite Gateway and its satellites are set up by **Hermes Voice Satellite**, the installer in this
repository: a graphical interface with a console path for headless machines, which installs the
Gateway beside Hermes, issues the satellites their identities, and writes their cards and boards.

```sh
hermes-voice-satellite --gui     # the interface, or `hermes-voice-satellite` for a console
```

It is documented in `docs/installer.md`, and both the command and the Python distributions carry the
project's name.

## Why a voice frontend

A terminal is the natural interface to an agent, but it assumes you are at a screen with something to
type into. The satellite is for the moments you are not:

- **Your hands are occupied.** Cooking, soldering, working on something on a ladder, holding a child:
  the wake word plus a sentence replaces typing, and the answer comes back without touching a device.
  The voice surface runs at full parity with a normal conversation (see Status), so the same requests
  that work in a terminal — a question, a draft, a lookup, a knowledge-base update, or a home-automation
  action — work here. Its spoken prompt explicitly routes requested Obsidian writes through the storage and
  vault skills rather than treating the whole microphone channel as read-only.
- **The house can talk.** A cron job, a home-automation rule, or any other process can POST an
  announcement to the Satellite Gateway, and the satellite speaks it through its own speaker, queued politely
  behind any conversation in progress. A freezer that crossed a threshold, a door left open, a backup
  that failed: it reaches you in the room instead of as a notification you see days later. The sound
  of that speaker becoming active *is* the signal.
- **You can interrupt a running task.** Wake the satellite while a run is in flight and the device
  steers or stops it: a stop phrase ends the run and acknowledges it, or new information is passed to
  the task so it carries on with the correction. See `docs/interruption.md`.
- **Multi-turn without the wake word.** With follow-up mode on, the microphone reopens after each
  answer, so a short exchange — the answer, a correction, a follow-up question — stays one
  conversation instead of repeating the wake word each time.
- **One satellite per room.** Each satellite is a small device plus a speaker; the heavy lifting stays
  on the host. A kitchen satellite for questions mid-recipe, a workshop one for hands-occupied work,
  a hallway one that doubles as the announcement speaker for the whole house.

What this is not: a better way to read long output. Spoken answers are kept short by design; when you
need the full result you come back to the terminal. The satellite is for the interaction, the
notification, and the moment your hands are full.

## Architecture

```
  Raspberry Pi Zero 2 W  (the satellite: microphone, speaker, LEDs only)
    wyoming-satellite      mic capture, playback, wake-word client
    wyoming-openwakeword   the wake model itself (TFLite, custom model supported)
    wake-shim              proxy in front of the wake service; can inject a synthetic wake
    2mic_leds              LED feedback, single writer, APA102 over SPI
                 |
                 | wyoming protocol, tcp/10700
                 v
  <host>  (everything that needs a CPU)
    hermes-voice-satellite    user service, ~/hermes-voice-satellite
      endpointing -> faster-whisper STT -> Hermes run API -> Piper TTS
      announcements on :8765, token authenticated, queued politely
                 |
                 | HTTP loopback only: POST /v1/runs + SSE events
                 v
  Hermes Agent
      gateway API server bound to 127.0.0.1:8642; the voice surface uses the `voice-fast` route unless
      `VOICE_ROUTE_ALIAS` is set to something else
      plugins: voice_satellite, plus whatever else your install enables
      a small set of core patches, see hermes/patches/
```

The device is inert unless the Satellite Gateway dials in, and the Satellite Gateway is not reachable from the LAN: the API
server is loopback, the wake shim's control port is loopback, and the announcement endpoint requires a
token.

**The device dials the Satellite Gateway.** It listens on 10701, keeps a registry of connected devices, and
runs each conversation over the device's own connection (issue #61). Nothing has to reach the device, so no
port forwarding is needed and the device needs no fixed address. The older shape — the device as a Wyoming
server and the Satellite Gateway dialling it at 10700 — survives only as an explicit rollback
(`VOICE_DIRECT_DIAL_FALLBACK=1`); the event vocabulary is identical either way. A local Gateway stays the most
private option; a Gateway on a public endpoint terminates TLS in the Satellite Gateway itself and authenticates
each device with its own credential.

**The satellite's own Wyoming listener is a different matter.** `wyoming-satellite` binds
`tcp://0.0.0.0:10700`, so any device on the LAN can reach it, and Wyoming has no authentication or
encryption by design: it is meant for a trusted network and must never be exposed to the internet. Treat
port 10700 on the satellite as open to the local network, meaning a peer on that network can speak to the
device and receive its audio. Everything else in the stack is loopback only.

## Repository layout

| Path | What it is |
|---|---|
| `satellite_gateway/` | The Satellite Gateway itself: endpointing, STT, TTS, gateway client, satellite client, announcements |
| `scripts/` | Operational scripts: live checks, tests, chime generation, capture tools |
| `pi/` | The device side: wake shim, LED service, the systemd units, and the device's configuration template (`pi/systemd/satellite.env`) |
| `sounds/` | Chimes and tones the device plays |
| `reference/` | Upstream reference copies of the files the device patches, for diffing |
| `hubitat/` | `HermesAnnouncer.groovy`: an optional Hubitat driver that announces through this system |
| `hermes/plugins/` | The Hermes plugins the voice surface uses, verbatim from a working install |
| `hermes/patches/` | The one remaining core patch, as a diff, plus a checker |
| `hermes/config/` | The voice-surface configuration keys, with placeholders instead of secrets |
| `hermes/systemd/` | The Satellite Gateway's user unit |
| `docs/` | Operating guides: hardware, restart safety, wake-word changes, timers and device support |


## Requirements

Hardware, as built:

- The wake word is whatever model you install. This build uses `hey_hermes`; see `docs/hardware/`
- A Raspberry Pi Zero 2 W with a **Seeed ReSpeaker 2-mic HAT** (`plughw:CARD=<your card id>`), WiFi only
- A host machine that stays on, with enough CPU for `faster-whisper small.en` and Piper. It is reached
  by SSH and runs the Satellite Gateway as a user service.
- A Hermes Agent install on that host, version current within a release or so

Software: Python 3.11 is the tested gateway runtime. Use a dedicated virtual environment
with `requirements.txt` (faster-whisper, piper-tts, wyoming, aiohttp, silero VAD,
webrtcvad fallback). Hermes Agent is installed separately; the Satellite Gateway calls its HTTP API
and does not need the `hermes-agent` Python distribution in its virtual environment.
The Piper voice `en_US-hfc_male-medium` (63 MB, single speaker, not committed
here) is in the Piper catalog and is fetched by `piper.download_voices` — or, for the curated
external voices this host has auditioned, by `scripts/fetch-voice.py` with pinned checksums.
`VOICE_PIPER_SPEAKER` selects a speaker for multi-speaker voices and is left unset here;
`docs/switching-voices.md` covers changing either. To change the voice later, one command handles
both surfaces (gateway and the Hermes gateway), the download, the speaker mapping and the rollback:
`scripts/switch-voice.py --list`, then `scripts/switch-voice.py <voice>`. The custom wake model is a community TFLite file, see
`docs/switching-wake-words.md`.

## Install

The end-to-end guide is [`docs/installation.md`](docs/installation.md): Hermes, then the gateway,
then a satellite (ESP32 or Pi), and where the prebuilt images fit. It is the order this section
follows, and the installers it documents.

### The Satellite Gateway host

On Debian/Ubuntu, install Python 3.11 with venv support, Git, `libsndfile1` and
`libgomp1`. If your Python release lacks wheels for a dependency, compiling it also
needs `build-essential` and that interpreter's development headers. `alsa-utils` is
required on an ALSA satellite and by the device-control offline checks, not for
bridge-only audio synthesis. Newer Python releases are not validated by this guide.

```sh
git clone https://github.com/omgitsgela/hermes-voice-satellite.git ~/hermes-voice-satellite
cd ~/hermes-voice-satellite
python3.11 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m pip check
.venv/bin/python -m piper.download_voices --download-dir voices en_US-hfc_male-medium
cp satellite-gateway.env.example satellite-gateway.env
```

Set your host, device identity, session, registry and announcement bind values in
`satellite-gateway.env`. If using a registry-only deployment, enable it, bind it to a trusted
interface, and set `VOICE_DIRECT_DIAL_FALLBACK=0`. See `docs/outbound-link.md` for
credentials and the explicit trusted-network override. Never expose raw Wyoming
on a public interface. Set `VOICE_ROUTE_ALIAS=` if your Gateway has no named route.
Provide your own Gateway's `API_SERVER_KEY` through its environment file or the
Gateway service environment. Do not copy another installation's keys or state.

Install the unmodified user unit after configuring the separate Hermes Gateway:

```sh
mkdir -p ~/.config/systemd/user
cp hermes/systemd/hermes-voice-satellite-gateway.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now hermes-voice-satellite-gateway.service
```

The supplied unit expects `~/hermes-voice-satellite`; for a different clone directory,
use a systemd drop-in overriding `WorkingDirectory`, `EnvironmentFile` and
`ExecStart`, not source edits. User services need lingering for unattended boot.
Verify listeners, registration and actual audio delivery, not just `active`.
See `docs/portability-acceptance.md` for the fresh-machine proof and its explicit
synthetic-Gateway and hardware-test boundaries.

### The Hermes side

1. Copy the plugin in: `~/.hermes/plugins/voice_satellite`. It is the only plugin this project needs;
   the rest of the voice surface comes from your own Hermes install and its own plugins.
2. Enable them. A plugin that merely sits in the directory is **not loaded**:
   `hermes plugins enable voice_satellite` and so on for each.
3. Apply the configuration keys from `hermes/config/voice-surface.example.yaml` to
   `~/.hermes/config.yaml`. The surface deliberately has **no** `platform_toolsets.api_server` entry:
   it inherits the default toolset list, which is how it runs at full parity.
4. Write `satellite-gateway.env` at the project root from `satellite-gateway.env.example` and set at least
   `VOICE_SATELLITE_HOST` to the address of this installation's satellite. This is the host side's one
   configuration file: `satellite_gateway/config.py` reads it (a real environment variable always wins over the
   file, and the file wins over the default in the code), and the user unit points at it too, so one
   file is the whole host-side configuration.
5. Apply the core patch: see `hermes/patches/README.md`.
6. Restart the gateway and verify the surface resolves as expected (see Verify, below).

### The device side

The device-side installers do all of this: `scripts/install-esp32.sh` (build, bundle, flash, and
provision a board — see [`docs/installation.md`](docs/installation.md)) and `scripts/install-pi.sh`
(the satellite venv, units, `satellite.env`, and the registry link). The manual steps below are what
those scripts do, for reference and for a device you want to wire by hand.

1. Install the satellite per upstream `wyoming-satellite`, with the Seeed 2-mic HAT.
2. Copy `pi/*.py` into the satellite's `examples/` directory, and install the units from `pi/systemd/`
   to `/etc/systemd/system/`.
3. Copy `pi/systemd/satellite.env` to `/etc/voice-satellite/satellite.env` and fill in the `<...>`
   values: the install location, the device's name, the sounds and wake-model directories, and the
   wake word. Every unit reads this one file through `EnvironmentFile=`; none of the unit files carry a
   path or an identity of their own, so changing where the device lives is a change to this file plus a
   `daemon-reload` and a restart, not an edit to any unit.
4. Put the wake model in the directory named by `VS_WAKE_MODELS` in that file, named after the wake
   word you want (`<name>.tflite`). The model's stem must equal `VS_WAKE_WORD`: the satellite and the
   wake shim both take the word from there, and `scripts/test_pi_units_consistent.py` fails if the two
   units ever disagree.
5. Copy `sounds/` onto the device under the path named by `VS_SOUNDS` in the file, e.g. `~/sounds/`.
6. Enable `wake-shim`, `wyoming-openwakeword`, `2mic_leds` and `wyoming-satellite`. Mind the
   `Requires=` relationships: restarting the shim or the LED service bounces the satellite, and the
   satellite does not come back on its own.

## Continuous audio

**Real sessions send room audio to OpenAI and cost money.** For an offline check, use
the [test bed](test-bed/README.md) without a key. No hardware or provider trial has
verified this mode.

Both sides must opt in. Build the ESP32 firmware with `idf.py -D CONTINUOUS_AUDIO=ON build`
in `firmware/esp32`. Provision a compatible [wake model](docs/wake-word-licensing.md)
on the device. Without a working model the detector cannot wake on speech, and
continuous builds ignore forced detections from the provisioning console.
The gateway requires Python 3.11 or newer, an existing trusted registry
connection, `VOICE_CONTINUOUS_AUDIO=1`, and `OPENAI_API_KEY` in the gateway process environment.
Keep the key off the device. To restore classic behavior, unset the gateway flag.

Only a winning local wake can start the call. The device requests a fresh read of the
XVF3800 mute status outside the audio tasks. A muted, invalid, or stale reading stops
continuous capture. The device also stops if the gateway fails to renew its five-second
lease. Neither a reconnect nor a remote wake starts a call.

The gateway streams 16 kHz mono PCM in both directions, including silence and microphone
audio during playback. It converts the output to the device's speaker rate. GPT-Live
handles the conversation instead of the classic transcription, tool, and speech pipeline.
The gateway requests `store: false` and does not save the live audio or transcripts.

After 60 seconds without detected microphone speech, the gateway stops forwarding audio
and requests session closure before it waits for queued playback. Only detected input
speech resets the timer. Speaker output and pending work do not.
Mute or link loss ends the call without waiting for a farewell.

### Optional application callbacks

The gateway installs no callbacks by default. A trusted application can set
`VoiceLoop.live_hooks` on its loop instance to a factory that takes `LiveInfo`
with the device ID and lease generation. Return a fresh object per call. It can
implement `opened(port)`, `mic(pcm)`, `event(event)`, and `closed()`. These run
in the gateway process and can see audio and transcripts. The port is not a
security boundary. Use only nonblocking handoffs, including in the factory and
validity checks. A slow callback can block the event loop before it detaches.
`closed()` runs even after detachment or a failed start. Cancel outstanding work there.

`port.append_context(text, valid)` queues a best-effort `session.thinking.append`
for this call only. A true result means queued, not delivered. The gateway drops
hints under load, on close, during a delegation acknowledgment window, or if the
optional `valid()` check fails. An append can cancel a pending automatic acknowledgment.

### End the call by voice

Wake once and talk without repeating the wake word. To end the call, say "hang up",
"that's all", or a farewell such as "alright, talk to you later", "see ya",
"have a good night", or "I'll let you go". "Thanks, goodbye" qualifies. "Thanks"
alone keeps the call open. Continuous mode needs no second model or extra setup.

Spoken dismissal depends on provider events and supported English phrases.
The gateway asks GPT-Live to [delegate](https://developers.openai.com/api/docs/guides/live-delegation)
only when the caller wants to leave. It requires both a client delegation and a
recent caller transcript that matches a whole closing phrase on the same connection.
Live has no transcript-done event. The gateway normally joins caller fragments
up to one second apart. It can separate a dismissal from a previous sentence
if the sentence ends in punctuation and the assistant speaks entirely in the gap.
It checks the transcript timestamps and keeps trailing negations such as "do not".
Assistant words alone never end a call.

The last caller fragment must end within three seconds before the delegation on
the Live timeline. It can arrive up to three seconds before the delegation or
1.2 seconds after it. The gateway allows at least 0.3 seconds for corrections
after the last fragment. This wait does not count against the age limit.
New speech or a newer delegation cancels the pending decision. If either event
is missing or the phrase does not match, the idle timer still applies.

An accepted decision stops the microphone. The [primary WebSocket](https://developers.openai.com/api/reference/resources/live/primary-websocket)
has no audio-finished event. The gateway allows a one-second quiet gap for final audio,
up to ten seconds, then waits up to four seconds for queued playback and the device's
`played` event. The idle deadline takes priority over both waits.

## Verify

For an offline check, follow the [audio tests](test-bed/README.md).
They use synthetic samples and a host C compiler. The checks below need a running installation.

```bash
# the Satellite Gateway is alive and connected
systemctl --user status hermes-voice-satellite-gateway.service
journalctl --user -u hermes-voice-satellite-gateway.service -n 30

# what the voice surface actually resolves (it runs at parity with a normal conversation,
# so the tool_search Gateway is expected here)
cd ~/.hermes/hermes-agent && ./venv/bin/python - <<'PY'
import sys; sys.path.insert(0, '~/.hermes/hermes-agent')
from hermes_cli.plugins import discover_plugins; discover_plugins(force=True)
import model_tools
from hermes_cli.config import load_config
from hermes_cli.tools_config import _get_platform_tools
from tools.tool_search import is_deferrable_tool_name
ts = _get_platform_tools(load_config(), 'api_server')
names = [d["function"]["name"] for d in model_tools.get_tool_definitions(enabled_toolsets=ts, quiet_mode=True)]
print(sorted(names)); print("deferrable:", [n for n in names if is_deferrable_tool_name(n)])
PY

# the patches are all present
hermes/patches/check-patches.sh

# the live end-to-end checks
.venv/bin/python scripts/check_voice_prompt.py
.venv/bin/python scripts/test_follow_up.py
python3 ~/.hermes/plugins/voice_satellite/test_voice_control_live.py
```

Speaking to the device is the only real test of the wake word. A synthesised voice cannot do it:
Piper saying the wake word scores around 0.001 against any wake model.

## Secrets

This repository deliberately contains **no secrets**. `SECRETS.md` lists every credential the system
needs, where it lives, and what it is for. Read it before deploying.

## Licensing

Two separate things, and only one of them has restrictions:

- **Wake word models.** The ESP32 firmware ships a default model trained through the
  microwakeword.com hosted trainer's community library, which licenses such models for **personal and
  non-commercial use only**. That is consistent with this repository's own licence, and it means a
  **commercial deployment must switch models**: an Apache-2.0 model ships in the tree for exactly
  that, and a model swap is a provisioning step, not a firmware rebuild. The pre-trained models that
  ship with the openWakeWord software are Apache-2.0 and carry no such restriction. Read
  [`docs/wake-word-licensing.md`](docs/wake-word-licensing.md) before deploying commercially, or
  before compiling a model into a published firmware image.
- **This repository's own code.** Licensed under the **PolyForm Noncommercial License 1.0.0**: see
  [`LICENSE`](LICENSE). Personal, hobby, research and non-profit use, which also means this project as
  shipped is a non-commercial one. [`THIRD-PARTY.md`](THIRD-PARTY.md) sets out what is redistributed here
  under other licences (the GPL-3.0 audio driver, the MIT vendored satellite) and what is fetched at
  install time instead.

## Surviving Hermes updates

`hermes update` does not preserve local source changes, and our remaining patch is an uncommitted
working-tree edit, so an update stashes it and the check reports it missing. It is **one** patch,
`cron/jobs.py`, which keeps a scheduled job from drifting to the bare-`custom` provider fallback when it
snapshots its model. It is tracked upstream as #109765 with a fix proposed in #109773, so it can be retired
once a release carries that.

Run `hermes/patches/check-patches.sh` after every update; it is read-only and reports what is missing. See
`docs/restart-safety-and-portability.md` for the planned hardening. This project's own checkout is
updated with `scripts/update-gateway.sh --base ~/hermes-voice-satellite` (code and dependencies, then a
restart, leaving your env and TLS material alone); `docs/installation.md` has the upgrade section.

## Keeping the repository and your installation in step

A change is not finished when it works on your machine. Four things move together, in one pass:

1. **The code**, committed and pushed here. This repository is authoritative for content: the Satellite Gateway,
   the device files, the document that covers the job, and one issue per work item.
2. **The running system**, meaning your device and your host, deployed and restarted as the change
   needs, then verified as running code rather than as a file on disk. A fix that is committed but
   never deployed leaves the room on old code; a value changed on the device or in your host's config
   but never committed is drift that the next rebuild or restore loses silently.
3. **The documentation**, in the guide that covers the job, with the roadmap's issue index updated
   when a work item is added. Written generally, as the rest of this repository is.
4. **Your own private notes**, wherever you keep them: the real addresses, ids, model names and build
   details belong there, not here.

If one of the four cannot happen in the same session, say so and do it first next time. A running
system that no longer matches this repository looks healthy right up until something is rebuilt from
it.

## Documentation

- [`docs/quick-reference.md`](docs/quick-reference.md) one page: everything a person can say to the satellite, and what answers it
- [`docs/voice-instructions.md`](docs/voice-instructions.md) the recommended context frame sent with every request: why each clause exists, and a starting frame to adapt
- [`docs/windows-native/`](docs/windows-native/README.md) community-contributed Windows runbook: native build, deployment, startup design, and reference snapshots (sanitized 2026-11-02)
- [`docs/voice-commands.md`](docs/voice-commands.md) the bridge-local commands in full, and the phrases deliberately not matched
- [`docs/timers-and-alarms.md`](docs/timers-and-alarms.md) timers and alarms: what a person says, the tool calls, and where the state lives
- [`docs/satellite-http-config.md`](docs/satellite-http-config.md) configuration server for the satellite: feasibility research, not built
- [`docs/owning-the-satellite-stack.md`](docs/owning-the-satellite-stack.md) what is pinned and vendored, our divergence from upstream, and how to rebuild the device
- [`docs/feature-roadmap.md`](docs/feature-roadmap.md) features worth building ourselves, diffed against the successor project, with the reasoning for staying on Wyoming
- [`docs/supported-devices.md`](docs/supported-devices.md) microphone devices worth buying and testing, with the compatibility reasoning and a test checklist
- [`docs/hardware/`](docs/hardware/README.md) per-model hardware: identity, enclosure, wiring, service arguments and bring-up tests
- [`docs/interruption.md`](docs/interruption.md) talking to a task that is already running: steer it, stop it, or ignore noise
- [`docs/endpointing-profiles.md`](docs/endpointing-profiles.md) opt-in pause-tolerant listening for hesitant or slower speech
- [`docs/agent-and-model-routing.md`](docs/agent-and-model-routing.md) choose either a model route alias or a complete named Hermes Bot/profile for every satellite conversation
- [`docs/wake-word-licensing.md`](docs/wake-word-licensing.md) which wake word models may be used commercially, and the terms attached to each source
- [`firmware/stock/README.md`](firmware/stock/README.md) the device's undo and the pairing rule: verified stock images for both chips (ESP32 full-flash, XMOS v1.0.4 stock DFU) plus the 48 kHz master image the current firmware needs, with restore and stock→project procedures
- [`docs/outbound-link.md`](docs/outbound-link.md) the device dials the Satellite Gateway: the bootstrap file it carries, installing the service so it dials on boot, and what it does not do yet

## Status and known gaps

- **Connection direction is inverted (issue #61).** Satellites dial the Satellite Gateway, which runs a Wyoming
  server and keeps a device registry, so a device needs no reachable address and no port forwarding anywhere.
  Decided 2026-09-24 and built: a device dials in, registers, and is leased — the conversation runs over the
  device's own connection (`satellite_gateway/lease.py`), every registered device is armed and supervised, and
  the installer's network flow manages the enrolled fleet (settings, per-device voice). The older direct-dial
  shape remains as an explicit rollback (`VOICE_DIRECT_DIAL_FALLBACK=1`), not as the working path. What is
  **not** built: the `usb://` and `bt://` transports — the endpoint vocabulary and the installers understand
  them, and an installer asked for one says so plainly rather than producing a satellite that cannot connect.

- Verified working as of 2026-09-22/23: wake word, follow-up mode, announcements, LED states.
- Behaviour worth knowing: **follow-up mode** keeps listening for about **fifteen seconds** after an answer,
  so a conversation continues without repeating the wake word. **Announcements** queue behind any
  conversation in progress, open with a distinct wake tone, and are spoken only when the room is quiet.
- **The voice surface runs at full parity with a normal Hermes conversation.** Measured 2026-09-24 with this
  repository's own Verify block: **21 toolsets, 19 tools, about 8.4k tokens of tool schema**. It is no longer
  narrowed. It does **not** follow the Gateway's default model, though: the Gateway sends a route alias on every
  run, `VOICE_ROUTE_ALIAS`, which defaults to `voice-fast` (`gateway.api_server.model_routes` in
  `~/.hermes/config.yaml`, `deepseek` / `deepseek-flash` here). Set `VOICE_ROUTE_ALIAS=` to run on the Gateway's
  default model and its fallback chain instead.
- **Registry mode runs one conversation per device.** Every registered satellite is armed, leased and
  supervised, so several can live under one Gateway and the one that wins a wake carries that turn. A
  deployment still on the dial-out shape has the single configured address instead; `usb://` and `bt://`
  remain vocabulary only.
- The host side's configuration is `satellite-gateway.env` (template `satellite-gateway.env.example`); the device side's is
  `/etc/voice-satellite/satellite.env` (template `pi/systemd/satellite.env`). The repository itself
  carries no installation-specific value: `scripts/check-no-personal-data.sh` fails if one gets back in.
- `voices/`, `logs/`, `audio/` and `state/` are intentionally not committed.

