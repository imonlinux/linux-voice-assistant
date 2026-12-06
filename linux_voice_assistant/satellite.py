"""Voice satellite protocol."""

import asyncio
import hashlib
import logging
import posixpath
import shutil
import threading
import time
from collections.abc import Iterable
from functools import partial
from typing import Any, Dict, List, Optional, Set, Union
from urllib.parse import urlparse, urlunparse
from urllib.request import urlopen

# pylint: disable=no-name-in-module
from aioesphomeapi.api_pb2 import (  # type: ignore[attr-defined]
    AuthenticationRequest,
    DeviceInfoRequest,
    DeviceInfoResponse,
    LightCommandRequest,
    ListEntitiesDoneResponse,
    ListEntitiesRequest,
    MediaPlayerCommandRequest,
    NumberCommandRequest,
    SelectCommandRequest,
    SubscribeHomeAssistantStatesRequest,
    SubscribeStatesRequest,
    SwitchCommandRequest,
    VoiceAssistantAnnounceFinished,
    VoiceAssistantAnnounceRequest,
    VoiceAssistantAudio,
    VoiceAssistantAudioSettings,
    VoiceAssistantConfigurationRequest,
    VoiceAssistantConfigurationResponse,
    VoiceAssistantEventResponse,
    VoiceAssistantExternalWakeWord,
    VoiceAssistantRequest,
    VoiceAssistantSetConfiguration,
    VoiceAssistantTimerEventResponse,
    VoiceAssistantWakeWord,
)
from aioesphomeapi.core import MESSAGE_TYPE_TO_PROTO
from aioesphomeapi.model import (
    VoiceAssistantEventType,
    VoiceAssistantFeature,
    VoiceAssistantTimerEventType,
)
from google.protobuf import message
from pymicro_wakeword import MicroWakeWord
from pyopen_wakeword import OpenWakeWord

from .api_server import APIServer
from .entity import (
    AlarmDurationNumberEntity,
    ButtonEventSensorEntity,
    ButtonLockEntity,
    EventSoundsSwitchEntity,
    LEDLightEntity,
    MediaPlayerEntity,
    MicSettingEntity,
    MuteSwitchEntity,
    SoundSelectEntity,
    StopWordSensitivityNumberEntity,
    ThinkingSoundEntity,
    ThinkingSoundLoopSwitchEntity,
    WakeArbitrationSwitchEntity,
    WakeVolumeNumberEntity,
    WakeWord1SensitivityNumberEntity,
    WakeWord2SensitivityNumberEntity,
)
from .led_light_entities import LED_STATES as _LED_STATES
from .led_light_entities import LedStateLightEntity
from .models import AvailableWakeWord, ServerState, WakeWordType
from .peripheral_api import LVAEvent
from .wake_arbitration import WakeArbiter, round_energy
from .wake_word import stored_slot_sensitivities

_LOGGER = logging.getLogger(__name__)

# Error code Home Assistant sends to the satellites that lost a wake word to another one
# (homeassistant/components/assist_pipeline, DuplicateWakeUpDetectedError).
_DUPLICATE_WAKE_UP_CODE = "duplicate_wake_up_detected"

PROTO_TO_MESSAGE_TYPE = {v: k for k, v in MESSAGE_TYPE_TO_PROTO.items()}

_HAS_AUDIO_DATA2 = "data2" in {f.name for f in VoiceAssistantAudio.DESCRIPTOR.fields}


class VoiceSatelliteProtocol(APIServer):

    def __init__(self, state: ServerState) -> None:
        super().__init__(state.name)

        self.state = state
        self.state.satellite = self
        self.state.connected = False

        # Report capabilities appropriately
        if state.output_only:
            _LOGGER.debug("Output only features")
            self.supported_features = VoiceAssistantFeature.API_AUDIO | VoiceAssistantFeature.ANNOUNCE
        else:
            _LOGGER.debug("Voice assistant features")
            self.supported_features = (
                VoiceAssistantFeature.VOICE_ASSISTANT | VoiceAssistantFeature.API_AUDIO | VoiceAssistantFeature.ANNOUNCE | VoiceAssistantFeature.START_CONVERSATION | VoiceAssistantFeature.TIMERS
            )
            # Channel 1 carries echo-reference audio; advertise SPEAKER so HA knows to use it for server-side AEC.
            if state.audio_input_channels >= 2:
                self.supported_features |= VoiceAssistantFeature.MULTI_CHANNEL_AUDIO  # pylint: disable=no-member

        existing_mute_switches = [entity for entity in self.state.entities if isinstance(entity, MuteSwitchEntity)]
        existing_media_players = [entity for entity in self.state.entities if isinstance(entity, MediaPlayerEntity)]

        if existing_media_players:
            # Keep the first instance and remove any extras.
            self.state.media_player_entity = existing_media_players[0]
            for extra_player in existing_media_players[1:]:
                self.state.entities.remove(extra_player)

        if existing_mute_switches:
            self.state.mute_switch_entity = existing_mute_switches[0]
            for extra_mute in existing_mute_switches[1:]:
                self.state.entities.remove(extra_mute)

        if self.state.media_player_entity is None:
            self.state.media_player_entity = MediaPlayerEntity(
                server=self,
                key=len(state.entities),
                name="Media Player",
                object_id="linux_voice_assistant_media_player",
                music_player=state.music_player,
                announce_player=state.tts_player,
                initial_volume=state.volume,
            )
            self.state.entities.append(self.state.media_player_entity)
        elif self.state.media_player_entity not in self.state.entities:
            self.state.entities.append(self.state.media_player_entity)

        self.state.media_player_entity.server = self
        self.state.media_player_entity.volume = state.volume
        self.state.media_player_entity.previous_volume = state.volume

        # Add/update mute switch entity (like ESPHome Voice PE)
        mute_switch = self.state.mute_switch_entity
        if mute_switch is None:
            mute_switch = MuteSwitchEntity(
                server=self,
                key=len(state.entities),
                name="Mute",
                object_id="mute",
                get_muted=lambda: self.state.muted,
                set_muted=self._set_muted,
            )
            self.state.entities.append(mute_switch)
            self.state.mute_switch_entity = mute_switch
        elif mute_switch not in self.state.entities:
            self.state.entities.append(mute_switch)

        mute_switch.server = self
        mute_switch.update_get_muted(lambda: self.state.muted)
        mute_switch.update_set_muted(self._set_muted)
        mute_switch.sync_with_state()

        existing_thinking_sound_switches = [entity for entity in self.state.entities if isinstance(entity, ThinkingSoundEntity)]
        if existing_thinking_sound_switches:
            self.state.thinking_sound_entity = existing_thinking_sound_switches[0]
            for extra_thinking in existing_thinking_sound_switches[1:]:
                self.state.entities.remove(extra_thinking)

        # Add/update thinking sound entity
        thinking_sound_switch = self.state.thinking_sound_entity
        if thinking_sound_switch is None:
            thinking_sound_switch = ThinkingSoundEntity(
                server=self,
                key=len(state.entities),
                name="Thinking Sound",
                object_id="thinking_sound",
                get_thinking_sound_enabled=lambda: self.state.thinking_sound_enabled,
                set_thinking_sound_enabled=self._set_thinking_sound_enabled,
            )
            self.state.entities.append(thinking_sound_switch)
            self.state.thinking_sound_entity = thinking_sound_switch
        elif thinking_sound_switch not in self.state.entities:
            self.state.entities.append(thinking_sound_switch)

        # Load thinking sound enabled state from preferences
        if hasattr(self.state.preferences, "thinking_sound") and self.state.preferences.thinking_sound in (0, 1):
            self.state.thinking_sound_enabled = bool(self.state.preferences.thinking_sound)
        else:
            self.state.thinking_sound_enabled = False

        thinking_sound_switch.server = self
        thinking_sound_switch.update_get_thinking_sound_enabled(lambda: self.state.thinking_sound_enabled)
        thinking_sound_switch.update_set_thinking_sound_enabled(self._set_thinking_sound_enabled)
        thinking_sound_switch.sync_with_state()

        # Add/update Wake Word 1 sensitivity number entity
        sensitivity_1_entity = self.state.sensitivity_1_number_entity
        if sensitivity_1_entity is None:
            sensitivity_1_entity = WakeWord1SensitivityNumberEntity(
                server=self,
                key=len(state.entities),
                name="Wake Word 1 Sensitivity",
                object_id="wake_word_1_sensitivity",
                get_sensitivity=lambda: self.state.wake_word_1_threshold,
                set_sensitivity=self._set_sensitivity_1,
                initial_value=self.state.wake_word_1_threshold,
            )
            self.state.entities.append(sensitivity_1_entity)
            self.state.sensitivity_1_number_entity = sensitivity_1_entity
        elif sensitivity_1_entity not in self.state.entities:
            self.state.entities.append(sensitivity_1_entity)

        sensitivity_1_entity.server = self
        sensitivity_1_entity.update_get_sensitivity(lambda: self.state.wake_word_1_threshold)
        sensitivity_1_entity.update_set_sensitivity(self._set_sensitivity_1)

        sensitivity_1_entity.sync_with_state()
        _LOGGER.debug("INIT: Wake Word 1 entity initialized with value %.3f", sensitivity_1_entity.value)

        # Add/update Wake Word 2 sensitivity number entity
        sensitivity_2_entity = self.state.sensitivity_2_number_entity
        if sensitivity_2_entity is None:
            sensitivity_2_entity = WakeWord2SensitivityNumberEntity(
                server=self,
                key=len(state.entities),
                name="Wake Word 2 Sensitivity",
                object_id="wake_word_2_sensitivity",
                get_sensitivity=lambda: self.state.wake_word_2_threshold,
                set_sensitivity=self._set_sensitivity_2,
                initial_value=self.state.wake_word_2_threshold,
            )
            self.state.entities.append(sensitivity_2_entity)
            self.state.sensitivity_2_number_entity = sensitivity_2_entity
        elif sensitivity_2_entity not in self.state.entities:
            self.state.entities.append(sensitivity_2_entity)

        sensitivity_2_entity.server = self
        sensitivity_2_entity.update_get_sensitivity(lambda: self.state.wake_word_2_threshold)
        sensitivity_2_entity.update_set_sensitivity(self._set_sensitivity_2)

        sensitivity_2_entity.sync_with_state()

        # Add/update Stop Word sensitivity number entity
        stop_sensitivity_entity = self.state.stop_sensitivity_number_entity
        if stop_sensitivity_entity is None:
            stop_sensitivity_entity = StopWordSensitivityNumberEntity(
                server=self,
                key=len(state.entities),
                name="Stop Word Sensitivity",
                object_id="stop_word_sensitivity",
                get_sensitivity=lambda: self.state.stop_word_threshold,
                set_sensitivity=self._set_stop_sensitivity,
                initial_value=self.state.stop_word_threshold,
            )
            self.state.entities.append(stop_sensitivity_entity)
            self.state.stop_sensitivity_number_entity = stop_sensitivity_entity
        elif stop_sensitivity_entity not in self.state.entities:
            self.state.entities.append(stop_sensitivity_entity)

        stop_sensitivity_entity.server = self
        stop_sensitivity_entity.update_get_sensitivity(lambda: self.state.stop_word_threshold)
        stop_sensitivity_entity.update_set_sensitivity(self._set_stop_sensitivity)

        stop_sensitivity_entity.sync_with_state()

        # Mic Gain
        if self.state.mic_gain_entity is None:
            self.state.mic_gain_entity = MicSettingEntity(
                server=self,
                key=len(self.state.entities),
                name="Mic Auto Gain",
                object_id="mic_gain",
                min_value=0.0,
                max_value=31.0,
                get_value=lambda: float(self.state.mic_auto_gain),
                set_value=lambda val: self.state.persist_mic_gain(float(val)),
                icon="mdi:microphone-plus",
            )
            self.state.entities.append(self.state.mic_gain_entity)
        elif self.state.mic_gain_entity not in self.state.entities:
            self.state.entities.append(self.state.mic_gain_entity)

        self.state.mic_gain_entity.server = self
        self.state.mic_gain_entity.update_get_value(lambda: float(self.state.mic_auto_gain))
        self.state.mic_gain_entity.update_set_value(lambda val: self.state.persist_mic_gain(float(val)))  # type: ignore[arg-type]
        self.state.mic_gain_entity.sync_with_state()

        # Mic Noise Suppression
        _NOISE_OPTIONS = ["Off", "Low", "Medium", "High", "Max"]
        _NOISE_TO_INT = {label: i for i, label in enumerate(_NOISE_OPTIONS)}

        def _get_noise_label() -> str:
            return _NOISE_OPTIONS[max(0, min(4, self.state.mic_noise_suppression))]

        def _set_noise_label(label: Union[float, str]) -> None:
            self.state.persist_mic_noise(float(_NOISE_TO_INT.get(str(label), 0)))

        if self.state.mic_noise_suppression_entity is None:
            self.state.mic_noise_suppression_entity = MicSettingEntity(
                server=self,
                key=len(self.state.entities),
                name="Mic Noise Suppression",
                object_id="mic_noise",
                options=_NOISE_OPTIONS,
                get_value=_get_noise_label,
                set_value=_set_noise_label,
                icon="mdi:waveform",
            )
            self.state.entities.append(self.state.mic_noise_suppression_entity)
        elif self.state.mic_noise_suppression_entity not in self.state.entities:
            self.state.entities.append(self.state.mic_noise_suppression_entity)

        self.state.mic_noise_suppression_entity.server = self
        self.state.mic_noise_suppression_entity.update_get_value(_get_noise_label)
        self.state.mic_noise_suppression_entity.update_set_value(_set_noise_label)
        self.state.mic_noise_suppression_entity.sync_with_state()

        # Mic Volume
        if self.state.mic_volume_entity is None:
            self.state.mic_volume_entity = MicSettingEntity(
                server=self,
                key=len(self.state.entities),
                name="Mic Volume",
                object_id="mic_volume",
                min_value=1.0,
                max_value=100.0,
                get_value=lambda: float(self.state.mic_volume),
                set_value=lambda val: self.state.persist_mic_volume(float(val)),
                icon="mdi:microphone-settings",
            )
            self.state.entities.append(self.state.mic_volume_entity)
        elif self.state.mic_volume_entity not in self.state.entities:
            self.state.entities.append(self.state.mic_volume_entity)

        self.state.mic_volume_entity.server = self
        self.state.mic_volume_entity.update_get_value(lambda: float(self.state.mic_volume))
        self.state.mic_volume_entity.update_set_value(lambda val: self.state.persist_mic_volume(float(val)))

        # ------------------------------------------------------------------
        # Fork entities (appended after upstream's so upstream key numbering
        # stays stable; these get keys len(entities)+)
        # ------------------------------------------------------------------

        # Event Sounds master toggle — gates wakeup/thinking sounds; the
        # timer alarm always plays (functional alert).
        event_sounds_entity = self.state.event_sounds_entity
        if event_sounds_entity is None:
            event_sounds_entity = EventSoundsSwitchEntity(
                server=self,
                key=len(self.state.entities),
                name="Event Sounds",
                object_id="event_sounds",
                get_enabled=lambda: self.state.event_sounds_enabled,
                set_enabled=self._set_event_sounds_enabled,
            )
            self.state.entities.append(event_sounds_entity)
            self.state.event_sounds_entity = event_sounds_entity
        elif event_sounds_entity not in self.state.entities:
            self.state.entities.append(event_sounds_entity)

        event_sounds_entity.server = self
        event_sounds_entity.update_get_enabled(lambda: self.state.event_sounds_enabled)
        event_sounds_entity.update_set_enabled(self._set_event_sounds_enabled)
        event_sounds_entity.sync_with_state()

        # Thinking sound loop toggle — repeat the thinking sound until the
        # pipeline leaves the thinking phase.
        thinking_loop_entity = self.state.thinking_sound_loop_entity
        if thinking_loop_entity is None:
            thinking_loop_entity = ThinkingSoundLoopSwitchEntity(
                server=self,
                key=len(self.state.entities),
                name="Thinking Sound Loop",
                object_id="thinking_sound_loop",
                get_enabled=lambda: self.state.thinking_sound_loop,
                set_enabled=self._set_thinking_sound_loop,
            )
            self.state.entities.append(thinking_loop_entity)
            self.state.thinking_sound_loop_entity = thinking_loop_entity
        elif thinking_loop_entity not in self.state.entities:
            self.state.entities.append(thinking_loop_entity)

        thinking_loop_entity.server = self
        thinking_loop_entity.update_get_enabled(lambda: self.state.thinking_sound_loop)
        thinking_loop_entity.update_set_enabled(self._set_thinking_sound_loop)
        thinking_loop_entity.sync_with_state()

        # Sound selection selects — options are the filenames scanned from
        # sounds/<category>/ (see __main__._scan_sound_files). A category
        # with no files scanned gets no entity.
        _SOUND_SELECT_META = {
            "wakeup_sound": {"name": "Sound Wakeup", "object_id": "sound_wakeup", "icon": "mdi:bell-ring"},
            "thinking_sound": {"name": "Sound Thinking", "object_id": "sound_thinking", "icon": "mdi:head-cog"},
            "timer_sound": {"name": "Sound Timer", "object_id": "sound_timer", "icon": "mdi:timer-alert"},
        }
        for instance_id, meta in _SOUND_SELECT_META.items():
            options = list(self.state.sound_options.get(instance_id, []))
            if not options:
                continue
            if meta is _SOUND_SELECT_META["timer_sound"]:
                pass  # timer alarm must always be audible: no "None" option
            else:
                options.insert(0, "None")

            entity = self.state.sound_select_entities.get(instance_id)
            if entity is None:
                entity = SoundSelectEntity(
                    server=self,
                    key=len(self.state.entities),
                    name=meta["name"],
                    object_id=meta["object_id"],
                    icon=meta["icon"],
                    instance_id=instance_id,
                    options=options,
                    get_selection=partial(self._get_sound_selection, instance_id),
                    set_selection=partial(self._set_sound_selection, instance_id),
                )
                self.state.entities.append(entity)
                self.state.sound_select_entities[instance_id] = entity
            elif entity not in self.state.entities:
                self.state.entities.append(entity)

            entity.server = self
            entity.update_get_selection(partial(self._get_sound_selection, instance_id))
            entity.update_set_selection(partial(self._set_sound_selection, instance_id))
            entity.options = options
            entity.sync_with_state()

        # Alarm Duration — timer alarm auto-stop (0 = ring until stopped).
        alarm_duration_entity = self.state.alarm_duration_entity
        if alarm_duration_entity is None:
            alarm_duration_entity = AlarmDurationNumberEntity(
                server=self,
                key=len(self.state.entities),
                name="Alarm Duration",
                object_id="alarm_duration",
                get_value=lambda: float(getattr(self.state.preferences, "alarm_duration_seconds", 0) or 0),
                set_value=self._set_alarm_duration,
            )
            self.state.entities.append(alarm_duration_entity)
            self.state.alarm_duration_entity = alarm_duration_entity
        elif alarm_duration_entity not in self.state.entities:
            self.state.entities.append(alarm_duration_entity)

        alarm_duration_entity.server = self
        alarm_duration_entity.update_get_value(lambda: float(getattr(self.state.preferences, "alarm_duration_seconds", 0) or 0))
        alarm_duration_entity.update_set_value(self._set_alarm_duration)
        alarm_duration_entity.sync_with_state()

        # Wake Volume Override — 0 = follow the master volume, 1-100 = fixed.
        wake_volume_entity = self.state.wake_volume_entity
        if wake_volume_entity is None:
            wake_volume_entity = WakeVolumeNumberEntity(
                server=self,
                key=len(self.state.entities),
                name="Wake Volume Override",
                object_id="wake_volume_override",
                get_value=lambda: float(self.state.wake_volume),
                set_value=self._set_wake_volume,
            )
            self.state.entities.append(wake_volume_entity)
            self.state.wake_volume_entity = wake_volume_entity
        elif wake_volume_entity not in self.state.entities:
            self.state.entities.append(wake_volume_entity)

        wake_volume_entity.server = self
        wake_volume_entity.update_get_value(lambda: float(self.state.wake_volume))
        wake_volume_entity.update_set_value(self._set_wake_volume)
        wake_volume_entity.sync_with_state()

        # Wake word arbitration — enable switch plus its window and offset.
        # All three are configuration-category; the switch starts/stops the
        # arbiter at runtime.
        wake_arbitration_entity = self.state.wake_arbitration_entity
        if wake_arbitration_entity is None:
            wake_arbitration_entity = WakeArbitrationSwitchEntity(
                server=self,
                key=len(self.state.entities),
                name="Wake Arbitration",
                object_id="wake_arbitration",
                get_enabled=lambda: self.state.preferences.wake_arbitration_enabled,
                set_enabled=self._set_wake_arbitration_enabled,
            )
            self.state.entities.append(wake_arbitration_entity)
            self.state.wake_arbitration_entity = wake_arbitration_entity
        elif wake_arbitration_entity not in self.state.entities:
            self.state.entities.append(wake_arbitration_entity)

        wake_arbitration_entity.server = self
        wake_arbitration_entity.update_get_enabled(lambda: self.state.preferences.wake_arbitration_enabled)
        wake_arbitration_entity.update_set_enabled(self._set_wake_arbitration_enabled)
        wake_arbitration_entity.sync_with_state()

        wake_arbitration_window_entity = self.state.wake_arbitration_window_entity
        if wake_arbitration_window_entity is None:
            wake_arbitration_window_entity = AlarmDurationNumberEntity(
                server=self,
                key=len(self.state.entities),
                name="Arbitration Window",
                object_id="wake_arbitration_window",
                get_value=lambda: float(self.state.preferences.wake_arbitration_window_ms),
                set_value=self._set_wake_arbitration_window,
                min_value=100.0,
                max_value=500.0,
                step=10.0,
                icon="mdi:timer-outline",
                unit_of_measurement="ms",
            )
            self.state.entities.append(wake_arbitration_window_entity)
            self.state.wake_arbitration_window_entity = wake_arbitration_window_entity
        elif wake_arbitration_window_entity not in self.state.entities:
            self.state.entities.append(wake_arbitration_window_entity)

        wake_arbitration_window_entity.server = self
        wake_arbitration_window_entity.update_get_value(lambda: float(self.state.preferences.wake_arbitration_window_ms))
        wake_arbitration_window_entity.update_set_value(self._set_wake_arbitration_window)
        wake_arbitration_window_entity.sync_with_state()

        wake_arbitration_offset_entity = self.state.wake_arbitration_offset_entity
        if wake_arbitration_offset_entity is None:
            wake_arbitration_offset_entity = AlarmDurationNumberEntity(
                server=self,
                key=len(self.state.entities),
                name="Arbitration Offset",
                object_id="wake_arbitration_offset_db",
                get_value=lambda: float(self.state.preferences.wake_arbitration_offset_db),
                set_value=self._set_wake_arbitration_offset,
                min_value=-30.0,
                max_value=30.0,
                step=1.0,
                icon="mdi:tune",
                unit_of_measurement="dB",
            )
            self.state.entities.append(wake_arbitration_offset_entity)
            self.state.wake_arbitration_offset_entity = wake_arbitration_offset_entity
        elif wake_arbitration_offset_entity not in self.state.entities:
            self.state.entities.append(wake_arbitration_offset_entity)

        wake_arbitration_offset_entity.server = self
        wake_arbitration_offset_entity.update_get_value(lambda: float(self.state.preferences.wake_arbitration_offset_db))
        wake_arbitration_offset_entity.update_set_value(self._set_wake_arbitration_offset)
        wake_arbitration_offset_entity.sync_with_state()

        # NOTE: ButtonEventSensorEntity is NOT created here unconditionally.
        # It is only materialised when a peripheral sends the register_button
        # command (see register_pending_button below), mirroring the same
        # opt-in pattern used by register_light for LEDLightEntity.

        # Fork (retire_mqtt groundwork): native per-state LED lights for
        # the in-daemon LED controller, before peripheral lights so keys
        # stay stable across boots where both exist.
        self.register_native_led_lights()

        # Materialise the Light entities peripherals registered before
        # this satellite was constructed (or reattach existing ones).
        self.register_pending_lights()
        # Materialise ButtonEventSensorEntity if a peripheral already registered
        # button support before this satellite was constructed (e.g. on an HA
        # reconnect while the peripheral container stayed connected to LVA).
        self.register_pending_button()
        # Materialise ButtonLockEntity if a peripheral already registered
        # the button-lock switch before this satellite was constructed.
        self.register_pending_button_lock()

        # ---- Instance variables ----

        self._is_streaming_audio = False
        self._tts_url: Optional[str] = None
        self._tts_played = False
        self._continue_conversation = False
        # Phrase that started the conversation. HA selects the pipeline from it, so a
        # follow-up request without it would run the first pipeline instead of the one
        # the user woke up. Empty after a button press or an HA announcement.
        self._wake_word_phrase = ""
        self._timer_finished = False
        self._timer_ring_start: Optional[float] = None
        # Fork: alarm repeat + auto-stop scheduling handles (end-relative
        # repeat cadence; alarm_duration_seconds auto-stop)
        self._timer_repeat_handle: Optional[asyncio.TimerHandle] = None
        self._timer_auto_stop_handle: Optional[asyncio.TimerHandle] = None
        # Fork: True while the thinking sound should be (re)playing
        self._thinking_sound_active = False
        self._processing = False
        self._pipeline_active = False
        # HA gave this run to another satellite that heard the same wake word.
        self._run_taken_by_other = False
        # Fork: wake word arbitration — True once a late louder claim ended
        # the turn that just started, so pending chime/streaming callbacks
        # stay quiet until the next wake.
        self._arbitration_stand_down = False
        self._external_wake_words: Dict[str, VoiceAssistantExternalWakeWord] = {}
        self._disconnect_event = asyncio.Event()

    # ------------------------------------------------------------------
    # Peripheral API helper
    # ------------------------------------------------------------------

    def _emit(
        self,
        event: LVAEvent,
        data: Optional[Dict[str, Any]] = None,
    ) -> None:
        """
        Emit a peripheral LED/button event.

        Thread-safe: delegates to ``emit_event_sync`` which uses
        ``run_coroutine_threadsafe`` when called from outside the event loop.
        """
        api = self.state.peripheral_api
        if api is not None:
            api.emit_event_sync(event, data)
        self._publish_to_event_bus(event, data)

    # ------------------------------------------------------------------
    # Fork: internal event bus bridge
    #
    # The fork's hardware controllers (LED, buttons, XVF3800, MQTT) and the
    # Sendspin client consume voice-state changes through the EventBus rather
    # than the peripheral WebSocket API. Every peripheral-API emission is
    # mirrored onto the bus with the fork's topic vocabulary, so in-daemon
    # hardware stays wired to the same upstream seams.
    # ------------------------------------------------------------------

    _EVENT_BUS_MAP = {
        LVAEvent.IDLE: "voice_idle",
        LVAEvent.LISTENING: "voice_listen",
        LVAEvent.THINKING: "voice_thinking",
        LVAEvent.TTS_SPEAKING: "voice_responding",
        LVAEvent.PIPELINE_ERROR: "voice_error",
        LVAEvent.WAKE_WORD_DETECTED: "wake_word_detected",
        LVAEvent.MEDIA_PLAYER_PLAYING: "media_player_playing",
        LVAEvent.TIMER_TICKING: "timer_ticking",
        LVAEvent.TIMER_UPDATED: "timer_updated",
        LVAEvent.TIMER_RINGING: "timer_ringing",
        LVAEvent.TTS_FINISHED: "tts_finished",
        LVAEvent.DISCONNECTED: "ha_disconnected",
    }

    def _publish_to_event_bus(
        self,
        event: LVAEvent,
        data: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Mirror a peripheral-API event onto the fork's EventBus."""
        try:
            topic = self._EVENT_BUS_MAP.get(event)
            if topic is not None:
                self.state.event_bus.publish(topic, dict(data or {}))
            elif event == LVAEvent.MUTED:
                muted = bool((data or {}).get("muted"))
                self.state.event_bus.publish("mic_muted" if muted else "mic_unmuted")
        except Exception:  # pylint: disable=broad-except
            _LOGGER.exception("Failed to publish %s to event bus", event)

    def register_native_led_lights(self) -> None:
        """Fork (retire_mqtt groundwork): materialise per-state LED lights.

        One native Light entity per configurable LED state (idle,
        listening, thinking, responding, error), translating HA light
        commands into the EventBus topics LedController consumes. Gated
        by config.led.ha_entities so MQTT-only deployments are untouched.
        Idempotent across HA reconnects, mirroring register_pending_lights.
        """
        if not getattr(self.state, "led_ha_entities_enabled", False):
            return

        led_controller = getattr(self.state, "led_controller", None)
        configs = getattr(led_controller, "configs", None) or {}

        for state_name in _LED_STATES:
            existing = self.state.led_state_light_entities.get(state_name)
            if existing is not None:
                # Reattach to the current satellite (HA reconnect).
                existing.server = self
                if existing not in self.state.entities:
                    self.state.entities.append(existing)
                continue

            entity = LedStateLightEntity(
                server=self,
                key=len(self.state.entities),
                state_name=state_name,
                event_bus=self.state.event_bus,
                initial=configs.get(state_name),
            )
            entity.subscribe_state_sync()
            self.state.entities.append(entity)
            self.state.led_state_light_entities[state_name] = entity
            _LOGGER.debug("Native LED light registered for state '%s'", state_name)

    def register_pending_lights(self) -> None:
        """Materialise LightEntities for peripheral registered lights.

        Called from __init__ so entities exist by the time HA enumerates,
        and again from the peripheral_api dispatcher when a light arrives
        after the satellite is already running. HA only sees a late
        registration after its next reconnect, but LVA stays consistent.
        """
        for spec in self.state.pending_lights:
            if spec.object_id in self.state.led_light_entities:
                # Already materialised. Reattach the server in case the
                # satellite has been reconstructed (HA reconnect).
                self.state.led_light_entities[spec.object_id].server = self
                if self.state.led_light_entities[spec.object_id] not in self.state.entities:
                    self.state.entities.append(self.state.led_light_entities[spec.object_id])
                continue

            object_id = spec.object_id
            entity = LEDLightEntity(
                server=self,
                key=len(self.state.entities),
                name=spec.name,
                object_id=object_id,
                icon=spec.icon,
                effects=spec.effects,
                supports_rgb=spec.supports_rgb,
                supports_brightness=spec.supports_brightness,
                on_changed=partial(self._on_led_light_changed, object_id),
            )
            self.state.entities.append(entity)
            self.state.led_light_entities[object_id] = entity

    def register_pending_button(self) -> None:
        """Materialise ButtonEventSensorEntity once a peripheral has registered button support.

        Called from __init__ (handles HA reconnects where the peripheral container
        stayed connected to LVA and pending_button is already True) and from
        PeripheralAPIServer._register_button() when the command arrives at runtime.

        Safe to call multiple times: idempotent — if the entity already exists
        it is only reattached to the current satellite server instance.
        """
        if not self.state.pending_button:
            return

        if self.state.button_event_sensor_entity is not None:
            # Already materialised — reattach the server in case the satellite
            # has been reconstructed for an HA reconnect.
            self.state.button_event_sensor_entity.server = self
            if self.state.button_event_sensor_entity not in self.state.entities:
                self.state.entities.append(self.state.button_event_sensor_entity)
            return

        entity = ButtonEventSensorEntity(
            server=self,
            key=len(self.state.entities),
            name="Button Press",
            object_id="button_press_event",
        )
        self.state.entities.append(entity)
        self.state.button_event_sensor_entity = entity
        _LOGGER.info("Button event sensor entity materialised")

    def register_pending_button_lock(self) -> None:
        """Materialise the button-lock switch once a peripheral has registered it.

        Called from __init__ (handles HA reconnects where the peripheral
        container stayed connected to LVA and pending_button_lock is already
        True) and from PeripheralAPIServer._register_button_lock() when the
        command arrives at runtime.

        Safe to call multiple times: idempotent — if the entity already
        exists it is only reattached to the current satellite server
        instance, preserving its current lock state.
        """
        if not self.state.pending_button_lock:
            return

        if self.state.button_lock_entity is not None:
            self.state.button_lock_entity.server = self
            if self.state.button_lock_entity not in self.state.entities:
                self.state.entities.append(self.state.button_lock_entity)
            return

        entity = ButtonLockEntity(
            server=self,
            key=len(self.state.entities),
            name="Disable button controls",
            object_id="disable_button_controls",
            get_locked=lambda: self.state.button_controls_locked,
            set_locked=self._set_button_controls_locked,
        )
        self.state.entities.append(entity)
        self.state.button_lock_entity = entity
        entity.sync_with_state()
        _LOGGER.info("Button lock switch entity materialised")

    def _on_led_light_changed(self, object_id: str) -> None:
        """Forward an HA Light entity change to peripherals as light_command.

        The event carries object_id so a peripheral that registered more
        than one light can route it to the correct hardware.
        """
        entity = self.state.led_light_entities.get(object_id)
        if entity is None:
            return
        self._emit(LVAEvent.LIGHT_COMMAND, entity.state_dict())

    def _on_button_lock_changed(self, is_locked: bool) -> None:
        """Forward a button-lock switch change to peripherals as button_lock_changed."""
        self._emit(LVAEvent.BUTTON_LOCK_CHANGED, {"locked": is_locked})

    # ------------------------------------------------------------------
    # Mute / thinking sound
    # ------------------------------------------------------------------

    def _set_thinking_sound_enabled(self, new_state: bool) -> None:
        self.state.thinking_sound_enabled = bool(new_state)
        self.state.preferences.thinking_sound = 1 if self.state.thinking_sound_enabled else 0

        if self.state.thinking_sound_enabled:
            _LOGGER.debug("Thinking sound enabled")
        else:
            _LOGGER.debug("Thinking sound disabled")
            pass
        self.state.save_preferences()

    def _set_button_controls_locked(self, new_state: bool) -> None:
        self.state.button_controls_locked = bool(new_state)
        self.state.preferences.button_controls_locked = 1 if self.state.button_controls_locked else 0
        self.state.save_preferences()

        if self.state.button_controls_locked:
            _LOGGER.debug("On-board button controls locked")
        else:
            _LOGGER.debug("On-board button controls unlocked")

        if self.state.button_lock_entity is not None:
            self.state.button_lock_entity.sync_with_state()

        self._emit(LVAEvent.BUTTON_LOCK_CHANGED, {"locked": self.state.button_controls_locked})

    def _set_sensitivity_1(self, new_value: float) -> None:
        self.state.wake_word_1_threshold = float(new_value)
        self.state.preferences.wake_word_1_sensitivity = float(new_value)
        self.state.save_preferences()
        _LOGGER.debug("Wake Word 1 Sensitivity value set to: %s", new_value)
        # Sync entity state
        if self.state.sensitivity_1_number_entity is not None:
            self.state.sensitivity_1_number_entity.sync_with_state()

    def _set_sensitivity_2(self, new_value: float) -> None:
        self.state.wake_word_2_threshold = float(new_value)
        self.state.preferences.wake_word_2_sensitivity = float(new_value)
        self.state.save_preferences()
        _LOGGER.debug("Wake Word 2 Sensitivity value set to: %s", new_value)
        # Sync entity state
        if self.state.sensitivity_2_number_entity is not None:
            self.state.sensitivity_2_number_entity.sync_with_state()

    def _set_stop_sensitivity(self, new_value: float) -> None:
        self.state.stop_word_threshold = float(new_value)
        self.state.preferences.stop_word_sensitivity = float(new_value)
        self.state.save_preferences()
        _LOGGER.debug("Stop Word Sensitivity value set to: %s", new_value)
        # Sync entity state
        if self.state.stop_sensitivity_number_entity is not None:
            self.state.stop_sensitivity_number_entity.sync_with_state()

    def _set_muted(self, new_state: bool) -> None:
        self.state.muted = bool(new_state)
        self._emit(LVAEvent.MUTED, {"muted": self.state.muted})

        # Reflect the change on the ESPHome mute switch so Home Assistant
        # stays in sync no matter where the request came from (HA itself,
        # hardware buttons, tray client via MQTT, peripheral API clients).
        if self.state.mute_switch_entity is not None:
            self.state.mute_switch_entity.publish_state()

        if self.state.muted:
            # voice_assistant.stop behavior
            _LOGGER.debug("Muting voice assistant (voice_assistant.stop)")
            self._is_streaming_audio = False
            self.state.tts_player.stop()
            # Stop any ongoing voice processing
            self.state.stop_word.is_active = False  # type: ignore[attr-defined]
            self.state.tts_player.play(self.state.mute_sound)
        else:
            # voice_assistant.start_continuous behavior
            _LOGGER.debug("Unmuting voice assistant (voice_assistant.start_continuous)")
            self.state.tts_player.play(self.state.unmute_sound)
            self._emit(LVAEvent.IDLE)

    # ------------------------------------------------------------------
    # Fork entity callbacks
    # ------------------------------------------------------------------

    def _set_event_sounds_enabled(self, enabled: bool) -> None:
        """EventSoundsSwitchEntity callback — update state and persist."""
        self.state.event_sounds_enabled = bool(enabled)
        self.state.preferences.event_sounds_enabled = bool(enabled)
        self.state.save_preferences()
        _LOGGER.info("Event sounds set to: %s", enabled)

    def _set_wake_arbitration_enabled(self, enabled: bool) -> None:
        """WakeArbitrationSwitchEntity callback — persist and (re)start."""
        enabled = bool(enabled)
        self.state.preferences.wake_arbitration_enabled = enabled
        self.state.save_preferences()
        arbiter = self.state.wake_arbiter
        if enabled:
            if arbiter is None:
                arbiter = WakeArbiter()
                self.state.wake_arbiter = arbiter
            if not arbiter.running:
                arbiter.start()
            if not arbiter.running:
                # Transport failed to open (e.g. port in use); report the
                # switch back off so HA does not show a lie.
                self.state.preferences.wake_arbitration_enabled = False
                self.state.save_preferences()
                _LOGGER.warning("Wake arbitration could not start; switch left off")
                return
            _LOGGER.info("Wake arbitration enabled (window %d ms, offset %+.1f dB)", self._arbitration_window_ms(), self.state.preferences.wake_arbitration_offset_db)
        else:
            if arbiter is not None and arbiter.running:
                arbiter.stop()
            _LOGGER.info("Wake arbitration disabled")

    def _arbitration_window_ms(self) -> int:
        """Preference window clamped to the protocol range (100-500 ms)."""
        raw = getattr(self.state.preferences, "wake_arbitration_window_ms", 400)
        try:
            raw = int(raw)
        except (TypeError, ValueError):
            raw = 400
        return max(100, min(500, raw))

    def _set_wake_arbitration_window(self, value: float) -> None:
        """Arbitration window number callback — clamp to 100-500 ms."""
        window = max(100, min(500, int(round(value))))
        self.state.preferences.wake_arbitration_window_ms = window
        self.state.save_preferences()
        _LOGGER.info("Wake arbitration window set to: %d ms", window)

    def _set_wake_arbitration_offset(self, value: float) -> None:
        """Arbitration offset number callback — clamp to -30..+30 dB."""
        offset = max(-30.0, min(30.0, float(value)))
        self.state.preferences.wake_arbitration_offset_db = offset
        self.state.save_preferences()
        _LOGGER.info("Wake arbitration offset set to: %+.1f dB", offset)

    def _set_thinking_sound_loop(self, enabled: bool) -> None:
        """ThinkingSoundLoopSwitchEntity callback — update state and persist."""
        self.state.thinking_sound_loop = bool(enabled)
        self.state.preferences.selected_thinking_sound_loop = "ON" if enabled else "OFF"
        self.state.save_preferences()
        _LOGGER.info("Thinking sound loop set to: %s", enabled)

    # category key -> Preferences field holding the selected filename
    _SOUND_SELECTION_PREF_FIELDS = {
        "wakeup_sound": "selected_wakeup_sound",
        "thinking_sound": "selected_thinking_sound",
        "timer_sound": "selected_timer_sound",
    }

    def _get_sound_selection(self, cat_key: str) -> str:
        """Current sound selection filename for a category ("" = default)."""
        pref_field = self._SOUND_SELECTION_PREF_FIELDS.get(cat_key)
        if pref_field:
            return getattr(self.state.preferences, pref_field, "") or ""
        return ""

    def _set_sound_selection(self, cat_key: str, filename: str) -> None:
        """SoundSelectEntity callback — persist selection and announce it.

        "None" disables the category (wakeup/thinking only). The event bus
        publish lets subsystems (MQTT mirror, LEDs) react immediately.
        """
        pref_field = self._SOUND_SELECTION_PREF_FIELDS.get(cat_key)
        if pref_field is None:
            _LOGGER.warning("Unknown sound category: %s", cat_key)
            return
        setattr(self.state.preferences, pref_field, filename)
        self.state.save_preferences()
        self.state.event_bus.publish(f"set_{cat_key}", {"filename": filename})
        _LOGGER.info("Sound '%s' set to: %s", cat_key, filename)

    def _set_alarm_duration(self, value: float) -> None:
        """AlarmDurationNumberEntity callback — update and persist.

        0 = alarm rings until interrupted by the Stop wake word.
        """
        duration = max(0, int(value))
        self.state.preferences.alarm_duration_seconds = duration
        self.state.save_preferences()
        _LOGGER.info("Alarm duration set to: %d seconds", duration)

    def _set_wake_volume(self, value: float) -> None:
        """WakeVolumeNumberEntity callback — update and persist.

        0 = follow the master (media player) volume.
        """
        volume = max(0, min(100, int(value)))
        self.state.preferences.wake_volume = volume
        self.state.wake_volume = volume
        self.state.save_preferences()
        _LOGGER.info("Wake volume override set to: %d", volume)

    def _wake_volume_override(self) -> Optional[float]:
        """Resolved volume_override for the wake chime.

        0 (or below) = no override (follow the master volume); otherwise a
        fixed level clamped to 1-100.
        """
        volume = self.state.wake_volume
        if volume <= 0:
            return None
        return float(min(volume, 100))

    # ------------------------------------------------------------------
    # Voice pipeline event handler
    # ------------------------------------------------------------------

    def handle_voice_event(self, event_type: VoiceAssistantEventType, data: Dict[str, str]) -> None:
        _LOGGER.info("Voice event: type=%s, data=%s", event_type.name, data)

        if event_type == VoiceAssistantEventType.VOICE_ASSISTANT_RUN_START:
            self._tts_url = data.get("url")
            self._tts_played = False
            self._run_taken_by_other = False
            self._continue_conversation = False
            self._pipeline_active = True

        elif event_type == VoiceAssistantEventType.VOICE_ASSISTANT_INTENT_START:
            self._emit(LVAEvent.THINKING)
            # Play optional audible thinking sound. Fork: additionally gated
            # by the Event Sounds master toggle, and loops while thinking
            # when the Thinking Sound Loop toggle is on.
            if self.state.thinking_sound_enabled and self.state.event_sounds_enabled:
                processing = getattr(self.state, "processing_sound", None)
                if processing:
                    _LOGGER.debug("Playing processing sound: %s", processing)
                    self.state.stop_word.is_active = True  # type: ignore[attr-defined]
                    self._processing = True
                    self._thinking_sound_active = True
                    self.duck()
                    self._play_thinking_sound()

        elif event_type in (
            VoiceAssistantEventType.VOICE_ASSISTANT_STT_VAD_END,
            VoiceAssistantEventType.VOICE_ASSISTANT_STT_END,
        ):
            self._is_streaming_audio = False
            if event_type == VoiceAssistantEventType.VOICE_ASSISTANT_STT_END:
                stt_text = data.get("text", "").strip()
                if stt_text:
                    self._emit(LVAEvent.STT_TEXT, {"text": stt_text})
                    _LOGGER.debug("STT transcript: %s", stt_text)

        elif event_type == VoiceAssistantEventType.VOICE_ASSISTANT_INTENT_PROGRESS:
            if data.get("tts_start_streaming") == "1":
                # Start streaming early
                self.play_tts()

        elif event_type == VoiceAssistantEventType.VOICE_ASSISTANT_INTENT_END:
            if data.get("continue_conversation") == "1":
                self._continue_conversation = True

        elif event_type == VoiceAssistantEventType.VOICE_ASSISTANT_TTS_START:
            tts_text = data.get("text", "").strip()
            if tts_text:
                self._emit(LVAEvent.TTS_TEXT, {"text": tts_text})
                _LOGGER.debug("TTS response text: %s", tts_text)

        elif event_type == VoiceAssistantEventType.VOICE_ASSISTANT_TTS_END:
            self._tts_url = data.get("url")
            self.play_tts()

        elif event_type == VoiceAssistantEventType.VOICE_ASSISTANT_RUN_END:
            self._is_streaming_audio = False
            if not self._tts_played:
                self._pipeline_active = False
                # The pipeline ended sound is for the user's own run, not one another satellite answers.
                self._tts_finished(pipeline_ended=not self._run_taken_by_other)
            # When TTS is playing, keep _pipeline_active = True to block
            # false wake word detections from speaker audio feedback.
            # _tts_finished() callback will clear it when playback ends.

            self._tts_played = False
            self._run_taken_by_other = False

        elif event_type == VoiceAssistantEventType.VOICE_ASSISTANT_ERROR:
            self._emit(LVAEvent.PIPELINE_ERROR)
            if data.get("code") == _DUPLICATE_WAKE_UP_CODE:
                self._run_taken_by_other = True

    # ------------------------------------------------------------------
    # Timer event handler
    # ------------------------------------------------------------------

    def handle_timer_event(
        self,
        event_type: VoiceAssistantTimerEventType,
        msg: VoiceAssistantTimerEventResponse,
    ) -> None:
        _LOGGER.debug("Timer event: type=%s", event_type.name)

        # Build countdown data from the protobuf message fields.
        # total_seconds: the original timer duration.
        # seconds_left:  remaining seconds at the time of this event.
        timer_data = {
            "id": msg.timer_id,
            "name": msg.name,
            "total_seconds": msg.total_seconds,
            "seconds_left": msg.seconds_left,
        }

        if event_type == VoiceAssistantTimerEventType.VOICE_ASSISTANT_TIMER_STARTED:
            self._emit(LVAEvent.TIMER_TICKING, timer_data)

        elif event_type == VoiceAssistantTimerEventType.VOICE_ASSISTANT_TIMER_UPDATED:
            self._emit(LVAEvent.TIMER_UPDATED, timer_data)

        elif event_type == VoiceAssistantTimerEventType.VOICE_ASSISTANT_TIMER_CANCELLED:
            # Report the cancel as a zeroed update before going idle. Every
            # shipped peripheral already reads `seconds_left` from
            # `timer_updated`, and none of them treats zero as "ringing",
            # that is `timer_ringing`, so the countdown clears without any
            # peripheral having to learn a new event.
            self._emit(LVAEvent.TIMER_UPDATED, {**timer_data, "seconds_left": 0})
            self._emit(LVAEvent.IDLE)

        elif event_type == VoiceAssistantTimerEventType.VOICE_ASSISTANT_TIMER_FINISHED:
            if not self._timer_finished:
                self.state.active_wake_words.add(self.state.stop_word.id)
                self._timer_finished = True
                self._timer_ring_start = time.monotonic()
                self.duck()
                self._emit(LVAEvent.TIMER_RINGING, timer_data)
                self._play_timer_finished()

                # Fork: auto-stop after alarm_duration_seconds (0 = ring
                # until interrupted by the Stop wake word).
                duration = getattr(self.state.preferences, "alarm_duration_seconds", 0) or 0
                if duration > 0:
                    self._clear_timer_auto_stop()
                    _LOGGER.debug("Scheduling alarm auto-stop after %s seconds", duration)
                    assert self.state.loop is not None  # the protocol loop is live while handling messages
                    self._timer_auto_stop_handle = self.state.loop.call_later(duration, self._auto_stop_timer_alarm)

    # ------------------------------------------------------------------
    # Message routing
    # ------------------------------------------------------------------

    def handle_message(self, msg: message.Message) -> Iterable[message.Message]:  # noqa: C901  (acceptable complexity for a message router)
        if isinstance(msg, VoiceAssistantEventResponse):
            # Pipeline event
            data: Dict[str, str] = {}
            for arg in msg.data:
                data[arg.name] = arg.value

            self.handle_voice_event(VoiceAssistantEventType(msg.event_type), data)

        elif isinstance(msg, VoiceAssistantAnnounceRequest):
            _LOGGER.debug("Announcing: %s", msg.text)

            assert self.state.media_player_entity is not None

            urls = []
            if msg.preannounce_media_id:
                urls.append(msg.preannounce_media_id)
            urls.append(msg.media_id)

            self.state.active_wake_words.add(self.state.stop_word.id)
            self._continue_conversation = msg.start_conversation
            self._wake_word_phrase = ""

            self.duck()
            self._emit(LVAEvent.TTS_SPEAKING)
            self.state.tts_player.play(urls, done_callback=self._tts_finished)

        elif isinstance(msg, VoiceAssistantTimerEventResponse):
            self.handle_timer_event(VoiceAssistantTimerEventType(msg.event_type), msg)

        elif isinstance(msg, DeviceInfoRequest):
            _LOGGER.debug("Device info request")

            yield DeviceInfoResponse(
                uses_password=False,
                name=self.state.name,
                friendly_name=self.state.friendly_name,
                project_name="Open Home Foundation.Linux Voice Assistant",
                project_version=self.state.version,
                esphome_version=self.state.esphome_version,
                mac_address=self.state.mac_address,
                manufacturer="Open Home Foundation",
                model="Linux Voice Assistant",
                voice_assistant_feature_flags=self.supported_features,
            )
        elif isinstance(msg, SubscribeStatesRequest):
            # Standard ESPHome state subscription. Replay current entity state to
            # the subscribing client. (Entities answer SubscribeHomeAssistantStatesRequest;
            # initial state was previously only sent as a side effect of auth.)
            for entity in self.state.entities:
                yield from entity.handle_message(SubscribeHomeAssistantStatesRequest())
        elif isinstance(
            msg,
            (ListEntitiesRequest, SubscribeHomeAssistantStatesRequest, MediaPlayerCommandRequest, SwitchCommandRequest, NumberCommandRequest, SelectCommandRequest, LightCommandRequest),
        ):
            for entity in self.state.entities:
                yield from entity.handle_message(msg)

            # Emit peripheral event when background music starts playing.
            # Announcements (TTS) are explicitly excluded — those are covered
            # by TTS_SPEAKING.
            if isinstance(msg, MediaPlayerCommandRequest) and msg.has_media_url:
                is_announcement = msg.has_announcement and msg.announcement
                if not is_announcement:
                    self._emit(LVAEvent.MEDIA_PLAYER_PLAYING)

            if isinstance(msg, ListEntitiesRequest):
                yield ListEntitiesDoneResponse()

        elif isinstance(msg, VoiceAssistantConfigurationRequest):
            _LOGGER.debug("✅ Received VoiceAssistantConfigurationRequest from Home Assistant")
            _LOGGER.debug("   -> Request contains %d external wake words", len(msg.external_wake_words))

            available_wake_words = [
                VoiceAssistantWakeWord(
                    id=ww.id,
                    wake_word=ww.wake_word,
                    trained_languages=ww.trained_languages,
                )
                for ww in self.state.available_wake_words.values()
            ]

            # Log available internal wake words first
            internal_ww_count = len(self.state.available_wake_words)
            _LOGGER.debug("   -> Found %d internal available wake words", internal_ww_count)
            for ww in available_wake_words:
                _LOGGER.debug("      - %s: '%s' (langs: %s)", ww.id, ww.wake_word, ww.trained_languages)

            for eww in msg.external_wake_words:
                _LOGGER.debug("   -> Processing external wake word: id=%s, word='%s', type=%s", eww.id, eww.wake_word, eww.model_type)

                if eww.model_type != "micro":
                    _LOGGER.debug("      → Skipping: not micro model type")
                    continue

                _LOGGER.debug("      → Adding to available wake words")
                available_wake_words.append(
                    VoiceAssistantWakeWord(
                        id=eww.id,
                        wake_word=eww.wake_word,
                        trained_languages=eww.trained_languages,
                    )
                )

                self._external_wake_words[eww.id] = eww
                _LOGGER.debug("      → Stored in external wake words cache")

            active_ww_ids = [ww_id for ww_id in self.state.wake_words if ww_id in self.state.active_wake_words]
            _LOGGER.debug("   -> Active wake word IDs: %s", active_ww_ids)

            yield VoiceAssistantConfigurationResponse(
                available_wake_words=available_wake_words,
                active_wake_words=active_ww_ids,
                max_active_wake_words=2,
            )

            _LOGGER.info("✅ Connected to Home Assistant - Configuration handshake completed")
            _LOGGER.debug("✅ VoiceAssistantConfigurationResponse sent successfully")
        elif isinstance(msg, VoiceAssistantSetConfiguration):
            # Change active wake words
            active_wake_words: Set[str] = set()
            new_wake_words: List[Optional[str]] = [None, None]

            # Get old positions before modification
            old_positions: Dict[str, int] = {}
            stored_wake_word_ids = list(self.state.preferences.active_wake_words)
            for idx, ww_id in enumerate(stored_wake_word_ids):
                if ww_id is not None and idx < 2:
                    old_positions[ww_id] = idx

            # Process new active wake words
            for wake_word_id in msg.active_wake_words:
                if wake_word_id in self.state.wake_words:
                    # Already active
                    active_wake_words.add(wake_word_id)
                else:
                    model_info = self.state.available_wake_words.get(wake_word_id)
                    if not model_info:
                        # Check external wake words (may require download)
                        external_wake_word = self._external_wake_words.get(wake_word_id)
                        if not external_wake_word:
                            continue

                        model_info = self._download_external_wake_word(external_wake_word)
                        if not model_info:
                            continue

                        self.state.available_wake_words[wake_word_id] = model_info

                    _LOGGER.debug("Loading wake word: %s", model_info.wake_word_path)
                    self.state.wake_words[wake_word_id] = model_info.load()

                    _LOGGER.info("Wake word set: %s", wake_word_id)
                    active_wake_words.add(wake_word_id)

            # Keep old positions
            remaining_ww = list(active_wake_words)
            placed = set()

            # First, place Wake Words in their old positions.
            for ww_id in remaining_ww:
                if ww_id in old_positions:
                    pos = old_positions[ww_id]
                    if pos < 2:
                        new_wake_words[pos] = ww_id
                        placed.add(ww_id)

            # Add remaining wake words to free slots
            free_slots = [i for i in range(2) if new_wake_words[i] is None]
            for ww_id in remaining_ww:
                if ww_id not in placed and free_slots:
                    pos = free_slots.pop(0)
                    new_wake_words[pos] = ww_id
                    placed.add(ww_id)

            # If only one wake word is left and it was at position 1, position 0 remains None
            # Position 2 automatically stays None if not occupied

            if active_wake_words:
                # Replace the dict instead of deleting keys so the audio thread never iterates a dict that changes size.
                self.state.wake_words = {ww_id: model for ww_id, model in self.state.wake_words.items() if ww_id in active_wake_words}

            self.state.active_wake_words = active_wake_words
            _LOGGER.debug("Active wake words: %s", active_wake_words)
            _LOGGER.debug("Wake word positions: [0]=%s, [1]=%s", new_wake_words[0], new_wake_words[1])

            self.state.preferences.wake_word_1_sensitivity, self.state.preferences.wake_word_2_sensitivity = stored_slot_sensitivities(
                stored_wake_word_ids,
                new_wake_words,
                self.state.available_wake_words,
                first_sensitivity=self.state.preferences.wake_word_1_sensitivity,
                second_sensitivity=self.state.preferences.wake_word_2_sensitivity,
            )
            self.state.preferences.active_wake_words = new_wake_words
            self.state.save_preferences()
            self.state.wake_words_changed = True

    # ------------------------------------------------------------------
    # Audio streaming
    # ------------------------------------------------------------------

    # handle_audio — both channels in ONE message
    def handle_audio(self, audio_chunk: bytes, audio_chunk_2: Optional[bytes] = None) -> None:
        if not self._is_streaming_audio or self.state.muted:
            return
        if _HAS_AUDIO_DATA2 and audio_chunk_2 is not None:
            self.send_messages([VoiceAssistantAudio(data=audio_chunk, data2=audio_chunk_2)])
        else:
            self.send_messages([VoiceAssistantAudio(data=audio_chunk)])

    # ------------------------------------------------------------------
    # Wake word / stop
    # ------------------------------------------------------------------

    def wakeup(self, wake_word: Union[MicroWakeWord, OpenWakeWord]) -> None:

        if self.state.muted:
            # Don't respond to wake words when muted (voice_assistant.stop behavior)
            return

        if self._pipeline_active:
            _LOGGER.debug("Ignoring wake word - pipeline already active")
            return

        # Fork: wake word arbitration — settle with the other satellites that
        # heard the same wake word before answering. A loser goes back to
        # listening silently; a winner proceeds (and watches for a louder
        # late claim). Never runs when muted (muted devices answer nothing,
        # so they must not win for the others either).
        result = self._arbitrate(wake_word)
        if result is not None and not result.won:
            return
        self._arbitration_stand_down = False

        wake_word_phrase = wake_word.wake_word  # type: ignore[union-attr]
        _LOGGER.debug("Detected wake word: %s", wake_word_phrase)
        self._wake_word_phrase = wake_word_phrase

        # Fork: a wake word while the alarm rings stops it and continues
        # into a new conversation.
        if self._timer_finished:
            self._stop_timer_alarm("wakeup")

        self._pipeline_active = True
        self._emit(LVAEvent.WAKE_WORD_DETECTED)
        self.duck()
        if self.state.listen_during_wake_sound:
            _LOGGER.debug("Starting audio streaming immediately (listen_during_wake_sound enabled)")
            # Fork: wakeup sound is gated by the Event Sounds master toggle;
            # its loudness follows the Wake Volume Override (0 = master volume)
            if self.state.event_sounds_enabled and self.state.wakeup_sound:
                self.state.tts_player.play(self.state.wakeup_sound, volume_override=self._wake_volume_override())
            self._start_audio_streaming(wake_word_phrase)
        else:
            if self.state.event_sounds_enabled and self.state.wakeup_sound:
                self.state.tts_player.play(
                    self.state.wakeup_sound,
                    volume_override=self._wake_volume_override(),
                    done_callback=lambda: self._on_wakeup_sound_finished(wake_word_phrase),
                )
            else:
                self._on_wakeup_sound_finished(wake_word_phrase)

    # ------------------------------------------------------------------
    # Fork: wake word arbitration
    # ------------------------------------------------------------------

    def _arbitration_window(self) -> float:
        """Settle window in seconds, clamped to the protocol's 100-500 ms."""
        return min(0.5, max(0.1, self.state.preferences.wake_arbitration_window_ms / 1000.0))

    def _arbitrate(self, wake_word: Union[MicroWakeWord, OpenWakeWord]) -> Optional[Any]:
        """Broadcast a claim for this wake and wait out the window.

        Returns the ArbitrationResult, or None when there is nothing to
        settle (arbitration off, listener down, or no measurable level) —
        in which case the wake is answered, exactly as without arbitration.
        """
        arbiter = getattr(self.state, "wake_arbiter", None)
        if arbiter is None or not arbiter.running:
            return None
        wake_levels = getattr(self.state, "wake_levels", None)
        if wake_levels is None:
            return None
        phrase = getattr(wake_word, "wake_word", None) or getattr(wake_word, "id", "") or ""
        raw = wake_levels.wake_energy()
        if raw is None:
            _LOGGER.debug("Wake arbitration skipped: not enough recent audio")
            return None
        energy = round_energy(raw + self.state.preferences.wake_arbitration_offset_db)
        result = arbiter.contend(phrase=phrase, energy=energy, window_s=self._arbitration_window())
        if result.won:
            window = self._arbitration_window()
            threading.Thread(
                target=self._watch_overtaken,
                args=(arbiter, result, window),
                daemon=True,
                name="wake-arbitration-overtaken",
            ).start()
        return result

    def _watch_overtaken(self, arbiter: Any, result: Any, window: float) -> None:
        """After a win, stand down if a louder claim for the same wake
        arrives after this window closed (a device that detected the wake
        word later). Runs on a worker thread."""
        louder = arbiter.overtaken(result, window)
        if louder is None:
            return
        _LOGGER.info(
            "Wake arbitration: %s claimed it louder (%s dB) after the window, standing down",
            louder.from_addr,
            louder.energy,
        )
        self._arbitration_stand_down = True
        self._stand_down()

    def _stand_down(self) -> None:
        """End the turn that just started — same teardown as muting (which
        is voice_assistant.stop behavior), without the mute sound. Stopping
        the player fires any pending chime done_callback, which the
        stand-down flag keeps from restarting streaming."""
        _LOGGER.info("Wake arbitration: standing down")
        self._is_streaming_audio = False
        self._pipeline_active = False
        self.state.tts_player.stop()
        self.unduck()
        self._emit(LVAEvent.IDLE)

    def _start_audio_streaming(self, wake_word_phrase: str) -> None:
        """Start streaming audio during wake sound detection."""
        if self._arbitration_stand_down:
            _LOGGER.debug("Skipping audio streaming: arbitration stand-down")
            return
        _LOGGER.debug(
            "Starting audio streaming for: %s",
            wake_word_phrase,
        )
        self.send_messages([_pipeline_start_request(wake_word_phrase)])
        self._is_streaming_audio = True
        self._emit(LVAEvent.LISTENING)

    def _on_wakeup_sound_finished(self, wake_word_phrase: str) -> None:
        """Callback invoked when the wakeup chime finishes; begin STT streaming."""
        if self._arbitration_stand_down:
            _LOGGER.debug("Skipping post-chime streaming: arbitration stand-down")
            return
        _LOGGER.debug(
            "Wakeup sound finished, starting audio streaming for: %s",
            wake_word_phrase,
        )
        self.send_messages([_pipeline_start_request(wake_word_phrase)])
        self._is_streaming_audio = True
        self._emit(LVAEvent.LISTENING)

    def start_listening(self) -> None:
        """
        Manually start the voice pipeline from a button press.

        Plays ``start_listening_sound`` first, then sends
        ``VoiceAssistantRequest`` and begins streaming audio — identical flow
        to ``wakeup()`` but without a wake-word phrase and using the dedicated
        button-press sound instead of the wake-word chime. Also stops ringing timer.
        """
        if self.state.muted:
            return

        if self._pipeline_active:
            _LOGGER.debug("Ignoring start_listening - pipeline already active")
            return

        _LOGGER.debug("Button start_listening triggered")

        # Fork: a button press while the alarm rings stops it and starts
        # listening.
        if self._timer_finished:
            self._stop_timer_alarm("button")

        self._wake_word_phrase = ""
        self._timer_finished = False
        self._timer_ring_start = None
        _LOGGER.debug("Stopping timer finished sound")
        self._pipeline_active = True
        self.duck()
        if self.state.event_sounds_enabled and self.state.start_listening_sound:
            self.state.tts_player.play(
                self.state.start_listening_sound,
                done_callback=self._on_start_listening_sound_finished,
            )
        else:
            self._on_start_listening_sound_finished()

    def _on_start_listening_sound_finished(self) -> None:
        """Callback invoked when the start-listening chime finishes; begin STT streaming."""
        _LOGGER.debug("Start-listening sound finished, starting audio streaming")
        self.send_messages([_pipeline_start_request("")])
        self._is_streaming_audio = True
        self._emit(LVAEvent.LISTENING)

    def stop(self) -> None:
        self.state.active_wake_words.discard(self.state.stop_word.id)
        self._pipeline_active = False
        self._stop_thinking_sound()

        if self._timer_finished:
            # Fork: stop the repeating alarm (cancels repeat/auto-stop handles)
            self._stop_timer_alarm("stop_wake_word")
            self._emit(LVAEvent.IDLE)
            _LOGGER.debug("Stopping timer finished sound")
        else:
            # tts_player.stop() invokes the done_callback (_tts_finished),
            # so we don't call _tts_finished() again explicitly.
            self.state.tts_player.stop()
            _LOGGER.debug("TTS response stopped manually")

    # ------------------------------------------------------------------
    # Thinking sound (fork)
    # ------------------------------------------------------------------

    def _play_thinking_sound(self) -> None:
        """Play the thinking sound; repeats via done_callback while active.

        ``_thinking_sound_active`` is cleared when the pipeline leaves the
        thinking phase (TTS starting, run ending, or stop). We deliberately
        do NOT call tts_player.stop() here — the next sound plays through
        the same player and naturally interrupts the loop.
        """
        if not self._thinking_sound_active:
            return
        self.state.tts_player.play(
            self.state.processing_sound,
            done_callback=self._play_thinking_sound if self.state.thinking_sound_loop else None,
        )

    def _stop_thinking_sound(self) -> None:
        """Clear the loop flag so a pending repeat callback stops re-playing."""
        self._thinking_sound_active = False
        self._processing = False

    # ------------------------------------------------------------------
    # TTS
    # ------------------------------------------------------------------

    def play_tts(self) -> None:
        if (not self._tts_url) or self._tts_played:
            return

        self._tts_played = True
        _LOGGER.debug("Playing TTS response: %s", self._tts_url)

        self._stop_thinking_sound()
        self.state.active_wake_words.add(self.state.stop_word.id)
        self._emit(LVAEvent.TTS_SPEAKING)
        self.state.tts_player.play(self._tts_url, done_callback=self._tts_finished)

    def _tts_finished(self, pipeline_ended: bool = False) -> None:
        """
        Clean up after playback ended or the pipeline finished, then continue the conversation or go idle.
        :param pipeline_ended: True if the pipeline ended without a spoken reply, which plays the pipeline ended sound.
        """
        self._stop_thinking_sound()
        self._pipeline_active = False
        self.state.active_wake_words.discard(self.state.stop_word.id)
        self.send_messages([VoiceAssistantAnnounceFinished()])
        self._emit(LVAEvent.TTS_FINISHED)

        if self._continue_conversation:
            self._continue_conversation = False
            # Keep pipeline active during the settle delay so the mic stays closed
            # and does not capture the tail end of the TTS audio from the speaker.
            self._pipeline_active = True
            self._emit(LVAEvent.LISTENING)
            _LOGGER.debug("Continuing conversation after %.2fs settle delay", self.state.continue_conversation_delay)

            def _start_continued_conversation() -> None:
                if self.state.muted:
                    _LOGGER.debug("Skipping continued conversation: muted")
                    self._pipeline_active = False
                    self.unduck()
                    return
                self.send_messages([_pipeline_start_request(self._wake_word_phrase)])
                self._is_streaming_audio = True
                _LOGGER.debug("Continued conversation started")

            threading.Timer(self.state.continue_conversation_delay, _start_continued_conversation).start()
        elif pipeline_ended and self.state.pipeline_ended_sound:
            _LOGGER.debug("Playing pipeline ended sound")
            # Keep the pipeline active so the sound can't trigger the wake word.
            self._pipeline_active = True
            self.state.tts_player.play(self.state.pipeline_ended_sound, done_callback=self._pipeline_ended_sound_finished)
        else:
            self._continue_conversation = False
            self.unduck()
            self._emit(LVAEvent.IDLE)

        _LOGGER.debug("TTS response finished")

    def _pipeline_ended_sound_finished(self) -> None:
        self._pipeline_active = False
        self.unduck()
        self._emit(LVAEvent.IDLE)

    # ------------------------------------------------------------------
    # Ducking
    # ------------------------------------------------------------------

    def duck(self) -> None:
        _LOGGER.debug("Ducking music")
        self.state.music_player.duck()

    def unduck(self) -> None:
        _LOGGER.debug("Unducking music")
        self.state.music_player.unduck()

    # ------------------------------------------------------------------
    # Timer finished loop (fork implementation)
    # ------------------------------------------------------------------

    def _clear_timer_auto_stop(self) -> None:
        """Cancel any pending alarm auto-stop."""
        if self._timer_auto_stop_handle is not None:
            try:
                self._timer_auto_stop_handle.cancel()
            except Exception:
                _LOGGER.exception("Failed to cancel timer auto-stop handle")
            finally:
                self._timer_auto_stop_handle = None

    def _cancel_timer_repeat(self) -> None:
        """Cancel any pending alarm repeat callback."""
        if self._timer_repeat_handle is not None:
            try:
                self._timer_repeat_handle.cancel()
            except Exception:
                _LOGGER.exception("Failed to cancel timer repeat handle")
            finally:
                self._timer_repeat_handle = None

    def _stop_timer_alarm(self, reason: str) -> None:
        """Stop the repeating alarm sound and clean up flags.

        Used for: Stop wake word / explicit stop(), any wake word or button
        press while the alarm rings, and the alarm-duration auto-stop.
        """
        if not self._timer_finished:
            return

        _LOGGER.debug("Stopping timer finished sound (%s)", reason)
        self._timer_finished = False
        self._timer_ring_start = None
        self._clear_timer_auto_stop()
        self._cancel_timer_repeat()
        try:
            self.state.tts_player.stop()
        except Exception:
            _LOGGER.exception("Error stopping timer finished TTS player")
        self.unduck()
        self.state.active_wake_words.discard(self.state.stop_word.id)

    def _auto_stop_timer_alarm(self) -> None:
        """Auto-stop callback fired after alarm_duration_seconds."""
        if not self._timer_finished:
            return
        duration = getattr(self.state.preferences, "alarm_duration_seconds", 0)
        _LOGGER.info("Auto-stopping timer alarm after %s seconds", duration)
        self._stop_timer_alarm("auto_timeout")
        self._emit(LVAEvent.IDLE)

    def _play_timer_finished(self) -> None:
        if not self._timer_finished:
            _LOGGER.debug("Timer finished sound stopped")
            self._timer_ring_start = None
            self._cancel_timer_repeat()
            self.unduck()
            return

        # Auto-stop after timer_max_ring_seconds (hard ceiling)
        if self._timer_ring_start is not None:
            elapsed = time.monotonic() - self._timer_ring_start
            if elapsed >= self.state.timer_max_ring_seconds:
                _LOGGER.info(
                    "Timer auto-stopped after %.0f seconds (max=%.0f)",
                    elapsed,
                    self.state.timer_max_ring_seconds,
                )
                self._stop_timer_alarm("max_ring")
                self._emit(LVAEvent.IDLE)
                return

        self.state.tts_player.play(
            self.state.timer_finished_sound,
            done_callback=self._schedule_timer_repeat,
        )

    def _schedule_timer_repeat(self) -> None:
        """Schedule the next alarm repetition 1s AFTER the sound finishes.

        End-relative cadence (loop.call_later instead of blocking sleep in
        the done-callback) prevents stuttering on alarm sounds >= 1s long
        and keeps the event loop responsive.
        """
        if not self._timer_finished:
            self._timer_ring_start = None
            self._cancel_timer_repeat()
            if not self._pipeline_active:
                self.unduck()
            return
        assert self.state.loop is not None  # the protocol loop is live while handling messages
        self._timer_repeat_handle = self.state.loop.call_later(1.0, self._play_timer_finished)

    def connection_made(self, transport) -> None:
        super().connection_made(transport)
        # Track every live connection so asynchronous entity-state changes can be
        # broadcast to all of them (see ServerState.broadcast).
        if self not in self.state.connections:
            self.state.connections.append(self)

    # ------------------------------------------------------------------
    # Connection lifecycle
    # ------------------------------------------------------------------

    def connection_lost(self, exc: Optional[Exception]) -> None:
        super().connection_lost(exc)

        self._disconnect_event.set()
        self._is_streaming_audio = False
        self._tts_url = None
        self._tts_played = False
        self._continue_conversation = False
        self._timer_finished = False
        self._pipeline_active = False
        # Fork: cancel any pending alarm repeat / auto-stop callbacks so a
        # disconnect can't leave stray alarms scheduled.
        self._cancel_timer_repeat()
        self._clear_timer_auto_stop()
        self._stop_thinking_sound()

        # Deregister this connection.
        if self in self.state.connections:
            self.state.connections.remove(self)

        # Only tear down shared playback/state when the LAST client disconnects.
        # Otherwise a secondary client (a diagnostic tool, a second dashboard, or
        # Home Assistant's own overlapping reconnect) dropping would stop audio
        # that belongs to a client still connected.
        if not self.state.connections:
            # Stop any ongoing audio playback and wake/stop word processing.
            try:
                self.state.music_player.stop()
            except Exception:  # pylint: disable=broad-except
                _LOGGER.exception("Failed to stop music player during disconnect")

            try:
                self.state.tts_player.stop()
            except Exception:  # pylint: disable=broad-except
                _LOGGER.exception("Failed to stop TTS player during disconnect")

            self.state.stop_word.is_active = False  # type: ignore[attr-defined]
            self.state.connected = False

        if self.state.satellite is self:
            self.state.satellite = None

        if self.state.mute_switch_entity is not None:
            self.state.mute_switch_entity.sync_with_state()

        if self.state.mic_gain_entity is not None:
            self.state.mic_gain_entity.sync_with_state()

        if self.state.mic_noise_suppression_entity is not None:
            self.state.mic_noise_suppression_entity.sync_with_state()

        if self.state.mic_volume_entity is not None:
            self.state.mic_volume_entity.sync_with_state()

        # Notify peripheral container that HA is no longer reachable
        self._emit(LVAEvent.DISCONNECTED)

        _LOGGER.info("Disconnected from Home Assistant; waiting for reconnection")

    def process_packet(self, msg_type: int, packet_data: bytes) -> None:
        super().process_packet(msg_type, packet_data)

        if msg_type == PROTO_TO_MESSAGE_TYPE[AuthenticationRequest]:
            self.state.connected = True
            _LOGGER.debug("Authentication successful, connected to Home Assistant")
            self.state.event_bus.publish("ha_connected")

            # Send states after connect
            states: List[message.Message] = []
            _LOGGER.debug("Found %d entities in state", len(self.state.entities))
            for i, entity in enumerate(self.state.entities):
                entity_states = list(entity.handle_message(SubscribeHomeAssistantStatesRequest()))
                states.extend(entity_states)
                _LOGGER.debug("Entity %d (%s) returned %d state messages", i, type(entity).__name__, len(entity_states))

            _LOGGER.debug("Total state messages to send: %d", len(states))
            self.send_messages(states)
            for i, msg in enumerate(states):
                _LOGGER.debug("Sent state message %d: %s", i, type(msg).__name__)
            _LOGGER.debug("All entity states sent after connect")

            # Notify peripherals that Home Assistant is now connected
            self._emit(LVAEvent.ZEROCONF, {"status": "connected"})

    # ------------------------------------------------------------------
    # External wake word download
    # ------------------------------------------------------------------

    def _download_external_wake_word(self, external_wake_word: VoiceAssistantExternalWakeWord) -> Optional[AvailableWakeWord]:
        eww_dir = self.state.download_dir / "external_wake_words"
        eww_dir.mkdir(parents=True, exist_ok=True)

        config_path = eww_dir / f"{external_wake_word.id}.json"
        should_download_config = not config_path.exists()

        # Check if we need to download the model file
        model_path = eww_dir / f"{external_wake_word.id}.tflite"
        should_download_model = True
        if model_path.exists():
            model_size = model_path.stat().st_size
            if model_size == external_wake_word.model_size:
                with open(model_path, "rb") as model_file:
                    model_hash = hashlib.file_digest(model_file, "sha256").hexdigest()

                if model_hash == external_wake_word.model_hash:
                    should_download_model = False
                    _LOGGER.debug(
                        "Model size and hash match for %s. Skipping download.",
                        external_wake_word.id,
                    )

        if should_download_config or should_download_model:
            # Download config
            _LOGGER.debug("Downloading %s to %s", external_wake_word.url, config_path)
            with urlopen(external_wake_word.url) as request:
                if request.status != 200:
                    _LOGGER.warning(
                        "Failed to download: %s, status=%s",
                        external_wake_word.url,
                        request.status,
                    )
                    return None

                with open(config_path, "wb") as model_file:
                    shutil.copyfileobj(request, model_file)

        if should_download_model:
            # Download model file
            parsed_url = urlparse(external_wake_word.url)
            parsed_url = parsed_url._replace(
                path=posixpath.join(posixpath.dirname(parsed_url.path), model_path.name),
            )
            model_url = urlunparse(parsed_url)

            _LOGGER.debug("Downloading %s to %s", model_url, model_path)
            with urlopen(model_url) as request:
                if request.status != 200:
                    _LOGGER.warning("Failed to download: %s, status=%s", model_url, request.status)
                    return None

                with open(model_path, "wb") as model_file:
                    shutil.copyfileobj(request, model_file)

        return AvailableWakeWord(
            id=external_wake_word.id,
            type=WakeWordType.MICRO_WAKE_WORD,
            wake_word=external_wake_word.wake_word,
            trained_languages=external_wake_word.trained_languages,
            wake_word_path=config_path,
        )


def _pipeline_start_request(wake_word_phrase: str) -> VoiceAssistantRequest:
    """
    Build the request that starts a voice pipeline, with audio settings that leave the audio unchanged.
    :param wake_word_phrase: Name of the wake word that started the pipeline, empty if none did (button, peripheral).

    Home Assistant applies these settings to the microphone audio. Without them protobuf sends a volume multiplier
    of 0.0 and Home Assistant mutes the audio. LVA processes the audio itself (Mic Volume, WebRTC), so it asks for no processing.
    """
    audio_settings = VoiceAssistantAudioSettings(noise_suppression_level=0, auto_gain=0, volume_multiplier=1.0)
    return VoiceAssistantRequest(start=True, wake_word_phrase=wake_word_phrase, audio_settings=audio_settings)
