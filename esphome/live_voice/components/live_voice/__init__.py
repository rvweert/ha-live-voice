"""Live Voice: stream the microphone to Home Assistant's live_voice endpoint
and play the audio that comes back. One WebSocket per conversation."""

from esphome import automation
from esphome.automation import register_action, register_condition
import esphome.codegen as cg
from esphome.components import microphone, speaker
from esphome.components.esp32 import add_idf_component
import esphome.config_validation as cv
from esphome.const import CONF_ID, CONF_MICROPHONE, CONF_SPEAKER, CONF_URL

AUTO_LOAD = ["audio", "ring_buffer"]
DEPENDENCIES = ["esp32", "microphone", "speaker", "network"]
CODEOWNERS = []

CONF_TOKEN = "token"
CONF_MUTE_WHILE_SPEAKING = "mute_while_speaking"
CONF_JITTER_BUFFER = "jitter_buffer"
CONF_ON_START = "on_start"
CONF_ON_LISTENING = "on_listening"
CONF_ON_SPEAKING = "on_speaking"
CONF_ON_END = "on_end"
CONF_ON_ERROR = "on_error"

live_voice_ns = cg.esphome_ns.namespace("live_voice")
LiveVoice = live_voice_ns.class_("LiveVoice", cg.Component)
StartAction = live_voice_ns.class_(
    "StartAction", automation.Action, cg.Parented.template(LiveVoice)
)
StopAction = live_voice_ns.class_(
    "StopAction", automation.Action, cg.Parented.template(LiveVoice)
)
InterruptAction = live_voice_ns.class_(
    "InterruptAction", automation.Action, cg.Parented.template(LiveVoice)
)
IsRunningCondition = live_voice_ns.class_(
    "IsRunningCondition", automation.Condition, cg.Parented.template(LiveVoice)
)
IsSpeakingCondition = live_voice_ns.class_(
    "IsSpeakingCondition", automation.Condition, cg.Parented.template(LiveVoice)
)


def _validate_url(value):
    value = cv.string(value)
    if not value.startswith(("ws://", "wss://")):
        raise cv.Invalid("url must start with ws:// or wss://")
    return value


_TRIGGERS = (
    CONF_ON_START,
    CONF_ON_LISTENING,
    CONF_ON_SPEAKING,
    CONF_ON_END,
    CONF_ON_ERROR,
)

CONFIG_SCHEMA = cv.Schema(
    {
        cv.GenerateID(): cv.declare_id(LiveVoice),
        cv.Required(CONF_URL): _validate_url,
        cv.Required(CONF_TOKEN): cv.string,
        cv.Required(CONF_MICROPHONE): microphone.microphone_source_schema(),
        cv.Required(CONF_SPEAKER): cv.use_id(speaker.Speaker),
        cv.Optional(CONF_MUTE_WHILE_SPEAKING, default=True): cv.boolean,
        cv.Optional(
            CONF_JITTER_BUFFER, default="150ms"
        ): cv.positive_time_period_milliseconds,
        **{
            cv.Optional(name): automation.validate_automation(single=True)
            for name in _TRIGGERS
        },
    }
).extend(cv.COMPONENT_SCHEMA)

FINAL_VALIDATE_SCHEMA = cv.Schema(
    {
        cv.Required(
            CONF_MICROPHONE
        ): microphone.final_validate_microphone_source_schema(
            "live_voice", sample_rate=16000
        ),
    },
    extra=cv.ALLOW_EXTRA,
)


async def to_code(config):
    var = cg.new_Pvariable(config[CONF_ID])
    await cg.register_component(var, config)

    mic_source = await microphone.microphone_source_to_code(config[CONF_MICROPHONE])
    cg.add(var.set_microphone_source(mic_source))
    cg.add(var.set_speaker(await cg.get_variable(config[CONF_SPEAKER])))
    cg.add(var.set_url(config[CONF_URL]))
    cg.add(var.set_token(config[CONF_TOKEN]))
    cg.add(var.set_mute_while_speaking(config[CONF_MUTE_WHILE_SPEAKING]))
    cg.add(var.set_jitter_buffer_ms(config[CONF_JITTER_BUFFER].total_milliseconds))

    for name, getter in (
        (CONF_ON_START, var.get_start_trigger()),
        (CONF_ON_LISTENING, var.get_listening_trigger()),
        (CONF_ON_SPEAKING, var.get_speaking_trigger()),
        (CONF_ON_END, var.get_end_trigger()),
        (CONF_ON_ERROR, var.get_error_trigger()),
    ):
        if name in config:
            await automation.build_automation(getter, [], config[name])

    # A range, not a version: the stock Voice PE firmware (Sendspin) uses this
    # library too and raises its minimum now and then.
    add_idf_component(name="espressif/esp_websocket_client", ref="^1.6.1")


_ACTION_SCHEMA = automation.maybe_simple_id({cv.GenerateID(): cv.use_id(LiveVoice)})


@register_action("live_voice.start", StartAction, _ACTION_SCHEMA, synchronous=True)
@register_action("live_voice.stop", StopAction, _ACTION_SCHEMA, synchronous=True)
@register_action("live_voice.interrupt", InterruptAction, _ACTION_SCHEMA, synchronous=True)
@register_condition("live_voice.is_running", IsRunningCondition, _ACTION_SCHEMA)
@register_condition("live_voice.is_speaking", IsSpeakingCondition, _ACTION_SCHEMA)
async def live_voice_action_to_code(config, action_id, template_arg, args):
    var = cg.new_Pvariable(action_id, template_arg)
    await cg.register_parented(var, config[CONF_ID])
    return var
