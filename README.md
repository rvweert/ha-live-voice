# Live Voice for Home Assistant

Talk to your home the way you talk to a person. Live Voice connects a
[Home Assistant Voice PE](https://www.home-assistant.io/voice-pe/) straight to a
realtime speech model, OpenAI GPT Live or Google Gemini Live. The microphone
stays open while the assistant speaks, so you can interrupt it and ask follow-up
questions without the wake word.

What it does:

- Controls your home with the Assist tools, for everything you expose to Assist.
- Uses the tools of any MCP server you add to Home Assistant, such as Music
  Assistant for searching, playing and grouping speakers.
- Knows which room it is in, and remembers recent conversations per room.
- Lets only one device answer when several in the same room hear you.
- Timers, web search, and "stop" to end a conversation.

It replaces speech-to-text, conversation agent and text-to-speech by one
connection. The stock Assist pipeline is not used after the wake word.

> This is a hobby project. An update of Home Assistant or ESPHome can break it.

## What you need

- A Home Assistant Voice PE. Other satellites are not supported.
- Home Assistant 2026.10 or newer, with the ESPHome Device Builder app 2026.12 or
  newer (the stock Voice PE firmware needs it).
- An API key with billing for [OpenAI](https://platform.openai.com/api-keys) or
  [Google Gemini](https://aistudio.google.com/apikey). You pay the provider for
  use: check their pricing page first.

Audio of your conversations, the names of exposed devices and the results of
tools go to the provider you choose.

## Install

### 1. The integration

1. In HACS, open the three-dot menu, **Custom repositories**, and add
   `https://github.com/rvweert/ha-live-voice` as an **Integration**.
2. Download **Live Voice** and restart Home Assistant.
3. **Settings > Devices & services > Add integration > Live Voice**. Choose the
   provider and enter its API key. The other fields have working defaults; set
   **Spoken language** to yours, in English, such as `Dutch`.

Without HACS: copy `custom_components/live_voice` to
`<config>/custom_components/` and restart.

### 2. A token for the device

The Voice PE logs in to Home Assistant with a long-lived access token. Such a
token gives access to everything its user can do, so make a separate user
without administrator rights, log in as that user, and create the token at the
bottom of its **Profile > Security** page.

In the ESPHome Device Builder, open **Secrets** and add:

```yaml
live_voice_token: "the token"
```

### 3. The firmware

1. Add the Voice PE to the ESPHome Device Builder if it is not there yet
   (**Take control**).
2. Find its device ID: open the device under **Settings > Devices & services >
   ESPHome** and copy the last part of the address in your browser.
3. Edit the device in the Device Builder. Add the line under `substitutions`
   and the one under `packages`, and leave the rest as it is:

```yaml
substitutions:
  # ...what is already there...
  live_voice_url: ws://<address of Home Assistant>:8123/api/live_voice/ws?device_id=<device ID>
packages:
  # ...what is already there...
  live_voice: github://rvweert/ha-live-voice/voice-pe.yaml@main
```

Use the IP address if `homeassistant.local` does not work from the device, and
`wss://` if your Home Assistant only accepts HTTPS.

4. Choose **Install**, wirelessly. The first build takes a while.
5. Give the device a room in Home Assistant, and say the wake word.

To go back, remove both lines and install again.

## Settings

In the options of the integration; they apply from the next conversation:

| Option | Meaning |
| --- | --- |
| Provider, model, voice | See [Which model](#which-model) |
| Close after silence | Seconds of silence before a conversation ends. 3 to 5 feels natural |
| Remember conversations | Hours, per room. See [Memory](#memory) |
| Web search | Lets the model search the web; searches cost extra |
| Tools from | Assist and any MCP server in Home Assistant |
| Live prompt | Your own instructions. Empty uses the default |

On the device page; these work at once, also during a conversation:

| Control | Meaning |
| --- | --- |
| Echo gate | Holds back the microphone during a reply until you are clearly louder than the speaker's echo. Keep it on with Gemini. OpenAI works well without it in a quiet room |
| Barge-in ratio | How much louder. Lower when interrupting is hard, higher when the assistant hears itself. Returns to 2.3 when the device restarts |
| Barge-in level | A minimum for the same decision. Rarely needs a change |
| Full duplex | Off mutes the microphone during replies altogether |

### Which model

| Model | Experience so far |
| --- | --- |
| `gpt-live-1` | Follows a conversation best, ignores its own echo and small remarks |
| `gpt-live-1.2` | Works, but was slower to stop when interrupted |
| `gemini-live-1` | Quick and good with tools. Needs the echo gate: it takes any speech for a new turn, its own included |

`gemini-live-duplex-1` uses another API and is not supported.

## Music

Add [Music Assistant](https://www.music-assistant.io/) to Home Assistant,
confirm its MCP server under **Settings > Devices & services**, and tick it at
**Tools from**. Then hide the same speakers from Assist (**Settings > Voice
assistants > Expose**), or the model has two sets of music tools to choose from.
The Music Assistant tools know speakers by name and not by room, so tell the
model in the prompt which speaker is in which room.

To mute the music during a conversation, import this blueprint and choose your
devices and speakers:

`https://github.com/rvweert/ha-live-voice/blob/main/blueprints/automation/live_voice/mute_music.yaml`

## Memory

Conversations are remembered per room and given to the model as background for
the next one, so you can say "turn it off again" later. Everyone in the room
shares this memory. The option sets how many hours, 24 by default. With 0 it is
off, and stored conversations are deleted at the next one. They are stored as
text in `.storage/live_voice.history` and so end up in Home Assistant backups.
Audio is not stored.

## When something is wrong

Turn on detailed logging, until the next restart, with this action under
**Developer tools > Actions**. The log then also holds what is said.

```yaml
action: logger.set_level
data:
  custom_components.live_voice: debug
```

| Symptom | Look at |
| --- | --- |
| The ring turns red after the wake word | `live_voice_url`, the token, and whether the integration is set up |
| It interrupts itself; the log shows its own words as `user:` | Turn on Echo gate, raise Barge-in ratio |
| You cannot interrupt it | Lower Barge-in ratio |
| It does not know a device | Expose it to Assist |
| Conversations stay open | Speech on the television counts. Say "stop" or press the button |

## Events for automations

`live_voice_session_started` and `live_voice_session_ended` are fired with
`device_id` and `area_id`.

## How it works

```
Voice PE  <-- PCM16 over a WebSocket -->  Home Assistant  <-- WebSocket -->  OpenAI / Google
                                               |
                                               +-- tools: Assist, MCP servers
```

`GET /api/live_voice/ws?device_id=<id>&provider=<openai|gemini>&level=<n>` with
`Authorization: Bearer <token>`. All parameters are optional. `level` is how
loud the wake word was; the loudest device in a room gets the conversation.

| Direction | Frame | Meaning |
| --- | --- | --- |
| device -> HA | binary | PCM16 mono 16 kHz, continuous |
| device -> HA | `{"type":"stop"}` | End the session |
| device -> HA | `{"type":"interrupt"}` | Loud input went through during a reply; the model decides. With `"hard": true` the reply is dropped |
| HA -> device | `{"type":"ready","output_sample_rate":n}` | Start streaming |
| HA -> device | binary | PCM16 mono at `output_sample_rate` |
| HA -> device | `{"type":"flush"}` | Interrupted: drop audio not played yet |
| HA -> device | `{"type":"transcript","role":…,"text":…}` | Transcript fragment |
| HA -> device | `{"type":"error","message":…}` | API error |
| HA -> device | `{"type":"end","reason":…}` | Session over |

## Development

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest

# The bridge without Home Assistant, with a clock and a fake lamp:
OPENAI_API_KEY=... GEMINI_API_KEY=... .venv/bin/python tools/standalone.py
# On macOS; any 16 kHz mono 16-bit WAV file will do.
say -o q.aiff "What time is it?" && afconvert -f WAVE -d LEI16@16000 -c 1 q.aiff q.wav
.venv/bin/python tools/test_client.py --url ws://localhost:8765/ws q.wav
```

For firmware work, copy `esphome/live_voice` to `<esphome config>/live_voice`
and use `live: !include live_voice/voice-pe-live.yaml` as the package.

## License

[MIT](LICENSE)
