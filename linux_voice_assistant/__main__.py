#!/usr/bin/env python3
import argparse
import asyncio
import errno
import json
import logging
import os
import sys
import threading
import time
from dataclasses import fields as dataclass_fields
from pathlib import Path
from typing import Any, Dict, List, NoReturn, Optional, Sequence, Union

import numpy as np
import soundcard as sc
from aioesphomeapi.api_pb2 import NumberStateResponse  # type: ignore  # pylint: disable=no-name-in-module
from getmac import get_mac_address  # type: ignore
from pymicro_wakeword import MicroWakeWord, MicroWakeWordFeatures
from pyopen_wakeword import OpenWakeWord, OpenWakeWordFeatures

# Fork: hardware controllers and subsystems (all optional, config-gated)
from .audio_volume import ensure_output_volume
from .button_controller import ButtonController
from .config import Config, apply_config_defaults, load_config_from_json
from .event_bus import EventBus, EventHandler, subscribe
from .led_controller import LedController
from .microphone import (
    MicrophoneActivity,
    ReconnectingRecorder,
    find_input_device,
    input_device_lines,
    select_default_microphone,
    split_input_devices,
    watch_microphone,
)
from .models import Preferences, ServerState, WakeWordType, initial_stop_word_threshold
from .mpv_player import MpvMediaPlayer
from .mqtt_controller import MqttController
from .peripheral_api import LVAEvent, PeripheralAPIServer
from .satellite import VoiceSatelliteProtocol
from .util import (
    format_mac,
    get_default_interface,
    get_default_ipv4,
    get_esphome_version,
    get_version,
)
from .wake_arbitration import WakeArbiter, WakeLevelRing
from .wake_word import find_available_wake_words, load_stop_model, load_wake_models, stored_slot_sensitivities
from .webrtc import WebRTCProcessor
from .xvf3800_button_controller import XVF3800ButtonController
from .zeroconf import HomeAssistantZeroconf

# Fork: Sendspin (optional — needs the sendspin extra)
try:
    from .sendspin.client import LVASendspinClient  # type: ignore
except ImportError:
    LVASendspinClient = None  # type: ignore[assignment,misc]

_LOGGER = logging.getLogger(__name__)

_LOG_FORMAT = "%(asctime)s.%(msecs)03d %(levelname)s:%(name)s:%(message)s"
_LOG_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"
_MODULE_DIR = Path(__file__).parent
_REPO_DIR = _MODULE_DIR.parent
_WAKEWORDS_DIR = _REPO_DIR / "wakewords"
_SOUNDS_DIR = _REPO_DIR / "sounds"

# Legacy preference keys written by earlier fork releases, mapped to the
# current field names so existing preferences.json files keep working.
_PREFERENCE_ALIASES = {
    "volume_level": "volume",
}


# -----------------------------------------------------------------------------
# Fork: sound file scanning / selection resolution
# -----------------------------------------------------------------------------

SOUND_EXTENSIONS = {".flac", ".wav", ".mp3"}

# category key -> (scan_subdir, pref_field, allow_none)
SOUND_CATEGORIES: Dict[str, Dict[str, Any]] = {
    "wakeup_sound": {
        "scan_dir": "sounds/wakeup",
        "pref_field": "selected_wakeup_sound",
        "allow_none": True,
    },
    "thinking_sound": {
        "scan_dir": "sounds/thinking",
        "pref_field": "selected_thinking_sound",
        "allow_none": True,
    },
    "timer_sound": {
        "scan_dir": "sounds/timer",
        "pref_field": "selected_timer_sound",
        "allow_none": False,
    },
}


def _scan_sound_files(repo_dir: Path) -> Dict[str, List[str]]:
    """Scan sound subdirectories and return available filenames per category.

    Auto-creates subdirectories if missing so users can drop files in.
    """
    result: Dict[str, List[str]] = {}
    for cat_key, cat_info in SOUND_CATEGORIES.items():
        scan_dir = repo_dir / cat_info["scan_dir"]
        if not scan_dir.is_dir():
            scan_dir.mkdir(parents=True, exist_ok=True)
            _LOGGER.info("Created sound directory: %s — add .flac/.wav/.mp3 files here", scan_dir)
        files = sorted(f.name for f in scan_dir.iterdir() if f.is_file() and f.suffix.lower() in SOUND_EXTENSIONS)
        result[cat_key] = files
    return result


def _resolve_sound_path(repo_dir: Path, cat_key: str, pref_value: str, cli_value: str) -> str:
    """Resolve which sound file a category uses.

    Precedence: persisted selection (ESPHome entity) > CLI/config default.
    Returns an absolute path string, or "" if disabled ("None").
    """
    cat_info = SOUND_CATEGORIES[cat_key]
    subdir = cat_info["scan_dir"]

    if pref_value == "None":
        _LOGGER.debug("Sound '%s' disabled via selection (None)", cat_key)
        return ""
    if pref_value:
        pref_path = repo_dir / subdir / pref_value
        if pref_path.is_file():
            return str(pref_path)
        _LOGGER.warning(
            "Persisted sound '%s' not found in %s, falling back to default",
            pref_value,
            subdir,
        )

    if not cli_value:
        return ""
    cli_path = Path(cli_value)
    if not cli_path.is_absolute():
        cli_path = repo_dir / cli_path
    if cli_path.is_file():
        return str(cli_path)

    _LOGGER.warning("Sound file not found: %s", cli_path)
    return ""


def _resolve_event_sounds_enabled(preferences: Preferences, config_value: Optional[bool]) -> bool:
    """Event sounds toggle precedence: preference > config.json > default (True)."""
    if preferences.event_sounds_enabled is not None:
        return bool(preferences.event_sounds_enabled)
    if config_value is not None:
        return bool(config_value)
    return True


def _resolve_thinking_sound_loop(preferences: Preferences, config_value: Optional[bool]) -> bool:
    """Thinking loop precedence: preference > config.json > default (False)."""
    pref = preferences.selected_thinking_sound_loop
    if pref == "ON":
        return True
    if pref == "OFF":
        return False
    if config_value is not None:
        return bool(config_value)
    return False


def _resolve_wake_volume(preferences: Preferences, config_value: Optional[int]) -> int:
    """Wake volume precedence: preference > config.json > default (100).

    0 = follow the master volume; 1-100 = fixed level (clamped).
    """
    value = preferences.wake_volume if preferences.wake_volume is not None else config_value
    if value is None:
        return 100
    return max(0, min(100, int(value)))


# -----------------------------------------------------------------------------
# Fork: hardware controller wiring
# -----------------------------------------------------------------------------


class MicMuteBridge(EventHandler):
    """Routes hardware mute requests into the upstream mute pipeline.

    Button controllers (GPIO, XVF3800) publish ``set_mic_mute`` on the event
    bus from their own threads; this bridge marshals the request onto the
    asyncio loop and drives ``VoiceSatelliteProtocol._set_muted`` so the HA
    mute switch, event-bus mirroring and mute sound all stay in sync.
    """

    def __init__(self, event_bus: EventBus, state: ServerState) -> None:
        super().__init__(event_bus)
        self.state = state
        self._subscribe_all_methods()

    @subscribe
    def set_mic_mute(self, data: dict) -> None:
        target = bool(data.get("state", False))
        satellite = self.state.satellite
        loop = self.state.loop
        if satellite is None or loop is None:
            _LOGGER.debug("MicMuteBridge: satellite/loop not ready; dropping mute request")
            return
        if loop.is_running():
            loop.call_soon_threadsafe(satellite._set_muted, target)  # pylint: disable=protected-access
        else:
            satellite._set_muted(target)  # pylint: disable=protected-access


class SendspinPreferencesHandler(EventHandler):
    """Persists Sendspin player volume (0-100) into preferences.json.

    Expects SendspinClient to publish:
        event_bus.publish("sendspin_volume_changed", {"volume": <0-100>})
    """

    def __init__(self, event_bus: EventBus, state: ServerState) -> None:
        super().__init__(event_bus)
        self.state = state
        self._subscribe_all_methods()

    @subscribe
    def sendspin_volume_changed(self, data: dict) -> None:
        try:
            v = int(data.get("volume", 100))
        except (TypeError, ValueError):
            _LOGGER.warning("Invalid sendspin volume received: %r", data)
            return
        v = max(0, min(100, v))
        current = int(getattr(self.state.preferences, "sendspin_volume", 100))
        if v != current:
            self.state.preferences.sendspin_volume = v
            self.state.save_preferences()
            _LOGGER.debug("Saved sendspin_volume=%s to preferences.json", v)


def _start_sendspin(
    loop: asyncio.AbstractEventLoop,
    state: ServerState,
    config: Optional[Config],
) -> tuple:
    """Start the Sendspin (Music Assistant multiroom) subsystem if enabled.

    Returns (client, task); either may be None when disabled.
    """
    client = None
    task = None
    try:
        if config is None or not config.sendspin.enabled:
            _LOGGER.debug("Sendspin subsystem disabled (sendspin.enabled=false or no config)")
            return None, None

        if LVASendspinClient is None:
            _LOGGER.warning("Sendspin enabled in config but the sendspin extra is not installed. Run 'pip install -e .[sendspin]' to enable Sendspin support.")
            return None, None

        prefs_dir = state.preferences_path.parent

        client = LVASendspinClient(
            loop=loop,
            event_bus=state.event_bus,
            config=config.sendspin,
            identity_path=prefs_dir / "sendspin_identity.json",
            pairing_path=prefs_dir / "sendspin_pairing.json",
            client_name=config.app.name,
            initial_volume=int(getattr(state.preferences, "sendspin_volume", 100)),
            mac_address=state.mac_address,
            software_version=state.version,
        )
        state.sendspin_client = client  # type: ignore[attr-defined]
        SendspinPreferencesHandler(event_bus=state.event_bus, state=state)
        task = loop.create_task(client.run())
        _LOGGER.info("Sendspin subsystem started (enabled=true)")
    except Exception:  # pylint: disable=broad-except
        _LOGGER.exception("Failed to start Sendspin subsystem")
        client, task = None, None
    return client, task


def _xvf3800_startup_preflight(config: Optional[Config]) -> None:
    """Best-effort XVF3800 USB preflight (reboot + audio routing fixups)."""
    try:
        led_cfg = getattr(config, "led", None) if config else None
        btn_cfg = getattr(config, "button", None) if config else None
        aud_cfg = getattr(config, "audio", None) if config else None

        uses_xvf = False
        if led_cfg and getattr(led_cfg, "led_type", "").lower() == "xvf3800":
            uses_xvf = True
        if btn_cfg and getattr(btn_cfg, "enabled", False) and getattr(btn_cfg, "mode", "").lower() == "xvf3800":
            uses_xvf = True
        if aud_cfg and isinstance(getattr(aud_cfg, "input_device", None), str) and "xvf3800" in aud_cfg.input_device.lower():
            uses_xvf = True

        if not uses_xvf:
            return

        do_reboot = os.environ.get("LVA_XVF3800_STARTUP_REBOOT", "1").strip().lower() not in ("0", "false", "no", "off")
        do_route = os.environ.get("LVA_XVF3800_STARTUP_SET_ASR3", "1").strip().lower() not in ("0", "false", "no", "off")
        do_save = os.environ.get("LVA_XVF3800_STARTUP_SAVE_CONFIG", "0").strip().lower() in ("1", "true", "yes", "on")

        if not (do_reboot or do_route):
            return

        from .xvf3800_led_backend import XVF3800USBDevice

        _LOGGER.info("XVF3800 startup preflight: begin (reboot=%s, set_asr3=%s, save=%s)", do_reboot, do_route, do_save)

        if do_reboot:
            dev = None
            try:
                dev = XVF3800USBDevice()
                _LOGGER.info("XVF3800 startup preflight: issuing REBOOT to USB device")
                dev.reboot()
            finally:
                try:
                    if dev is not None:
                        dev.close()
                except Exception:
                    pass
            XVF3800USBDevice.wait_for_reenumeration(timeout_s=12.0, settle_s=1.0)

        if do_route:
            dev2 = XVF3800USBDevice()
            try:
                _LOGGER.info("XVF3800 startup preflight: setting AUDIO_MGR_OP_L and AUDIO_MGR_OP_R to (7, 3)")
                dev2.set_audio_mgr_op_l(7, 3)
                dev2.set_audio_mgr_op_r(7, 3)
                if do_save:
                    _LOGGER.info("XVF3800 startup preflight: saving configuration to flash")
                    dev2.save_configuration()
            finally:
                dev2.close()

        _LOGGER.info("XVF3800 startup preflight: done")

    except Exception as e:  # pylint: disable=broad-except
        _LOGGER.warning("XVF3800 startup preflight failed (continuing): %s", e)


def _init_fork_controllers(
    loop: asyncio.AbstractEventLoop,
    state: ServerState,
    config: Optional[Config],
) -> None:
    """Initialize the fork's config-gated hardware controllers."""
    if config is None:
        _LOGGER.debug("No config.json — fork controllers disabled")
        return

    preferences = state.preferences

    # LED controller (DotStar/NeoPixel SPI/GPIO or XVF3800 USB backend)
    # Fork (retire_mqtt groundwork): gate the native per-state HA lights
    # on config.led.ha_entities, independent of whether the controller
    # itself initialized (entity states fall back to defaults when it
    # did not, and HA commands still flow into the EventBus).
    state.led_ha_entities_enabled = bool(getattr(config.led, "ha_entities", True))  # type: ignore[attr-defined]
    try:
        led_controller = LedController(
            loop=loop,
            event_bus=state.event_bus,
            config=config.led,
            preferences=preferences,
            persist=state.save_preferences,
        )
        state.led_controller = led_controller  # type: ignore[attr-defined]
    except Exception:  # pylint: disable=broad-except
        _LOGGER.exception("Failed to initialize LED controller")

    # MQTT (LED controls + tray transport)
    mqtt_controller: Optional[MqttController] = None
    if config.mqtt.enabled:
        try:
            mqtt_controller = MqttController(
                loop=loop,
                event_bus=state.event_bus,
                config=config.mqtt,
                app_name=config.app.name,
                mac_address=state.mac_address,
                preferences=preferences,
            )
            state.mqtt_controller = mqtt_controller  # type: ignore[attr-defined]
            mqtt_controller.start()
        except Exception:  # pylint: disable=broad-except
            _LOGGER.exception("Failed to initialize MQTT controller")

    # Hardware mute bridge (button events -> satellite mute pipeline)
    try:
        MicMuteBridge(event_bus=state.event_bus, state=state)
    except Exception:  # pylint: disable=broad-except
        _LOGGER.exception("Failed to initialize mic mute bridge")

    # Hardware buttons
    try:
        button_cfg = config.button
        if button_cfg.enabled:
            mode = getattr(button_cfg, "mode", "gpio").lower()
            if mode == "xvf3800":
                _LOGGER.info("Initializing XVF3800ButtonController (mode=xvf3800)")
                xvf_btn = XVF3800ButtonController(
                    loop=loop,
                    event_bus=state.event_bus,
                    state=state,
                    button_config=button_cfg,
                )
                state.xvf3800_button_controller = xvf_btn  # type: ignore[attr-defined]
            else:
                _LOGGER.info("Initializing GPIO ButtonController (mode=gpio)")
                button_controller = ButtonController(
                    loop=loop,
                    event_bus=state.event_bus,
                    state=state,
                    config=button_cfg,
                )
                state.button_controller = button_controller  # type: ignore[attr-defined]
        else:
            _LOGGER.debug("Button controller not enabled in config; skipping")
    except Exception:  # pylint: disable=broad-except
        _LOGGER.exception("Failed to initialize button controller(s)")


def _load_preferences(path: Path) -> Preferences:
    """Load preferences.json defensively.

    Unknown keys (from newer/older releases) are ignored with a warning
    instead of crashing startup, and legacy key names are migrated.
    """
    with open(path, "r", encoding="utf-8") as preferences_file:
        preferences_dict = json.load(preferences_file)

    known = {f.name for f in dataclass_fields(Preferences)}
    filtered: dict = {}
    for key, value in preferences_dict.items():
        mapped = _PREFERENCE_ALIASES.get(key, key)
        if mapped in known:
            filtered[mapped] = value
        else:
            _LOGGER.warning("Ignoring unknown preference key: %s", key)
    return Preferences(**filtered)


# -----------------------------------------------------------------------------


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--config",
        default=str(_MODULE_DIR / "config.json"),
        help="JSON(C) configuration file providing CLI defaults and fork-subsystem settings (absent file = pure CLI mode)",
    )
    parser.add_argument(
        "--name",
        help="Real name for the device",
    )
    parser.add_argument(
        "--audio-input-device",
        help="Name (or a part of it) of the audio input device, see --list-input-devices. Microphones are searched first, then monitor sources. "
        "Without it, the default input of the audio server is used, or the first microphone if the default input is a monitor source",
    )
    parser.add_argument(
        "--list-input-devices",
        action="store_true",
        help="List audio input devices (microphones and monitor sources separately) and exit",
    )
    parser.add_argument(
        "--audio-input-block-size",
        type=int,
        default=1024,
    )
    parser.add_argument(
        "--audio-output-device",
        help="Name for the audio output device (see --list-output-devices)",
    )
    parser.add_argument(
        "--music-output-device",
        help="mpv name for the music/media output device (defaults to --audio-output-device)",
    )
    parser.add_argument(
        "--list-output-devices",
        action="store_true",
        help="List audio output devices and exit",
    )
    parser.add_argument("--mic-volume", type=int, default=100, choices=list(range(1, 101)), help="Microphone volume level (1 to 100)")
    parser.add_argument("--mic-auto-gain", type=int, default=0, choices=list(range(32)))
    parser.add_argument("--mic-noise-suppression", type=int, default=0, choices=(0, 1, 2, 3, 4))
    parser.add_argument(
        "--audio-input-channels",
        type=int,
        default=1,
        choices=(1, 2),
        help="Number of mic channels to capture and stream (1=mono, 2=dual-channel voice)",
    )
    parser.add_argument(
        "--wake-word-dir",
        default=[_WAKEWORDS_DIR],
        action="append",
        help="Directory with wake word models (.tflite) and configuration (.json)",
    )
    parser.add_argument(
        "--wake-model",
        default="okay_nabu",
        help="File name of the first active wake model",
    )
    parser.add_argument(
        "--stop-model",
        default="stop",
        help="File name of the stop model",
    )
    parser.add_argument(
        "--download-dir",
        default=_REPO_DIR / "local",
        help="Directory to download custom wake word models to",
    )
    parser.add_argument(
        "--refractory-seconds",
        default=2.0,
        type=float,
        help="Seconds before wake word can be activated again",
    )
    parser.add_argument(
        "--wake-word-threshold",
        type=float,
        default=None,
        help="Global OpenWakeWord activation threshold override (0.0-1.0); per-model JSON thresholds take precedence",
    )
    parser.add_argument(
        "--continue-conversation-delay",
        type=float,
        default=0.5,
        help="Seconds to wait after TTS finishes before opening the mic for continued conversation (default: 0.5)",
    )
    parser.add_argument(
        "--wakeup-sound",
        default=str(_SOUNDS_DIR / "wake_word_triggered.flac"),
        help="Directory and file name for wake sound (when you say the wake word)",
    )
    parser.add_argument(
        "--start-listening-sound",
        default=str(_SOUNDS_DIR / "start_listening_button.flac"),
        help="Directory and file name and sound for start listening button (when you press button to talk)",
    )
    parser.add_argument(
        "--timer-finished-sound",
        default=str(_SOUNDS_DIR / "timer_finished.flac"),
        help="Directory and file name for timer finished sound",
    )
    parser.add_argument(
        "--processing-sound",
        default=str(_SOUNDS_DIR / "processing.wav"),
        help="Short sound to play while assistant is processing (thinking)",
    )
    parser.add_argument(
        "--mute-sound",
        default=str(_SOUNDS_DIR / "mute_switch_on.flac"),
        help="Sound to play when muting the assistant",
    )
    parser.add_argument(
        "--unmute-sound",
        default=str(_SOUNDS_DIR / "mute_switch_off.flac"),
        help="Sound to play when unmuting the assistant",
    )
    parser.add_argument(
        "--pipeline-ended-sound",
        default=str(_SOUNDS_DIR / "pipeline_ended_low.flac"),
        help="Sound to play when the voice pipeline ends without a response (e.g. no speech detected)",
    )
    parser.add_argument(
        "--button-double-press-sound",
        default=str(_SOUNDS_DIR / "button_double_press.flac"),
        help="Sound to play for button double press",
    )
    parser.add_argument(
        "--button-triple-press-sound",
        default=str(_SOUNDS_DIR / "button_triple_press.flac"),
        help="Sound to play for button triple press",
    )
    parser.add_argument(
        "--button-long-press-sound",
        default=str(_SOUNDS_DIR / "button_long_press.flac"),
        help="Sound to play for button long press",
    )
    parser.add_argument(
        "--preferences-file",
        default=_REPO_DIR / "preferences.json",
        help="Directory and file name for the preferences JSON file",
    )
    parser.add_argument(
        "--host",
        help="Optional host IP address to bind to (default: auto-detected by network interface)",
    )
    parser.add_argument(
        "--network-interface",
        help="Network interface the application listens on (default: auto-detected by gateway)",
    )
    # Note that default port is also set in docker-entrypoint.sh
    parser.add_argument(
        "--port",
        type=int,
        default=6053,
        help="Port the application is listening on (default: 6053)",
    )
    parser.add_argument(
        "--enable-thinking-sound",
        action="store_true",
        help="Enable thinking sound on startup",
    )
    # ------------------------------------------------------------------
    # Peripheral API (LEDs, buttons, HAT boards)
    # ------------------------------------------------------------------
    parser.add_argument(
        "--peripheral-host",
        default="0.0.0.0",
        help="Bind address for the peripheral WebSocket API (default: 0.0.0.0)",
    )
    parser.add_argument(
        "--peripheral-port",
        type=int,
        default=6055,
        help="Port for the peripheral WebSocket API (default: 6055)",
    )
    parser.add_argument(
        "--peripheral-volume-step",
        type=float,
        default=PeripheralAPIServer.DEFAULT_VOLUME_STEP,
        metavar="STEP",
        help="Volume change per button press, 0.0–1.0 (default: %(default)s)",
    )
    parser.add_argument(
        "--disable-peripheral-api",
        action="store_true",
        help="Disable the peripheral WebSocket API entirely",
    )
    parser.add_argument(
        "--peripheral-startup-wait",
        type=float,
        default=2.0,
        metavar="SECONDS",
        help="Seconds to wait for peripherals to connect and register their entities before HA enumerates the ESPHome API (default: %(default)s; set 0 to skip).",
    )
    # ------------------------------------------------------------------
    parser.add_argument(
        "--timer-max-ring-seconds",
        type=float,
        default=900.0,  # 15 minutes
        help="Seconds before a ringing timer auto-stops (default: 900)",
    )
    parser.add_argument(
        "--listen-during-wake-sound",
        action="store_true",
        help="Start listening immediately after wake word detection, without waiting for the wake sound to finish",
    )
    parser.add_argument(
        "--wake-volume",
        type=int,
        default=100,
        help="Wake chime volume override: 0 follows the master volume, 1-100 is a fixed level (default: 100)",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Add this to enable debug logging",
    )
    parser.add_argument(
        "--colored-debug",
        action="store_true",
        help="Add this to enable colored debug logging",
    )
    parser.add_argument(
        "--output-only",
        action="store_true",
        help="Enable output only mode. The microphone is optional: without one, LVA runs without recording (no wake word, no stop word)",
    )

    # ------------------------------------------------------------------
    # Fork: load config.json (if present) and inject its values as CLI
    # defaults, so explicit flags still win. Absent file = pure CLI mode.
    # ------------------------------------------------------------------
    pre_args, _ = parser.parse_known_args()
    config: Optional[Config] = None
    config_path = Path(pre_args.config) if pre_args.config else None
    if config_path is not None and config_path.exists():
        config = load_config_from_json(config_path)
        apply_config_defaults(parser, config)
        _LOGGER.debug("Loaded configuration from %s", config_path)

    args = parser.parse_args()

    if args.colored_debug:
        args.debug = True
        _setup_logging(args)
    elif args.debug:
        logging.basicConfig(level=logging.DEBUG, format=_LOG_FORMAT, datefmt=_LOG_DATE_FORMAT)
    else:
        logging.basicConfig(level=logging.INFO, format=_LOG_FORMAT, datefmt=_LOG_DATE_FORMAT)

    _LOGGER.debug(args)

    # Fork: XVF3800 USB preflight (reboot + audio routing) before opening
    # the microphone so the re-enumerated device is the one we capture.
    _xvf3800_startup_preflight(config)

    if args.list_input_devices:
        print("Audio Input devices:")
        print("=" * 13)
        for line in input_device_lines(split_input_devices(sc.all_microphones(include_loopback=True))):
            print(line)
        return

    if args.list_output_devices:
        from mpv import MPV

        player = MPV()
        print("Audio output devices:")
        print("=" * 14)

        for speaker in player.audio_device_list:  # type: ignore
            print(speaker["name"] + ":", speaker["description"])
        return

    # Resolve network interface for mac-address detection
    if not args.network_interface:
        print("No network interface specified, try to detect default interface")
        network_interface = get_default_interface()
        print(f"Default interface detected: {network_interface}")
    else:
        print("Network interface specified")
        network_interface = args.network_interface
        print(f"Using network interface: {network_interface}")

    # Resolve ip_address where the application will be listening
    if not args.host:
        print("No host (ip-address) specified, try to detect IP-Address")
        host_ip_address = get_default_ipv4(network_interface)
        print(f"IP-Address detected: {host_ip_address}")
    else:
        print("Host specified")
        print(f"Using host: {args.host}")
        host_ip_address = args.host

    # Fork: load preferences before MAC resolution so the persisted MAC can
    # provide a stable device identity across NIC changes.
    preferences_path = Path(args.preferences_file)
    if preferences_path.exists():
        _LOGGER.debug("Loading preferences: %s", preferences_path)
        preferences = _load_preferences(preferences_path)
    else:
        preferences = Preferences()

    # Resolve mac
    if not (mac_address := get_mac_address(interface=network_interface)):
        print("No Mac address was found, app stopped.")
        sys.exit(1)

    # Fork: stable device identity — persist the MAC on first boot and
    # prefer it afterwards so the HA device survives NIC changes, VM
    # re-provisioning, or NetworkManager MAC randomization. Reset by
    # removing the mac_address field from preferences.json.
    if not preferences.mac_address:
        preferences.mac_address = mac_address
    else:
        # Compare format-insensitively: older releases persisted the MAC
        # without colon separators.
        same_mac = preferences.mac_address.replace(":", "").lower() == mac_address.replace(":", "").lower()
        if not same_mac:
            _LOGGER.info(
                "Using persisted MAC %s (interface MAC %s differs)",
                format_mac(preferences.mac_address),
                mac_address,
            )
        mac_address = preferences.mac_address
    mac_address_clean = mac_address.replace(":", "").lower()

    # Resolve name
    if not args.name:
        print("No friendly name specified, try to autogenerate name")
        friendly_name = f"LVA - {mac_address_clean}"
        print(f"Friendly name autogenerated: {friendly_name}")
    else:
        print("Friendly name specified")
        print(f"Using friendly name: {args.name}")
        friendly_name = args.name

    device_name = f"lva-{mac_address_clean}"

    print(f"Device name: {device_name}")

    # Resolve version
    version = get_version()
    print(f"Version: {version}")

    # Resolve esphome version
    esphome_version = get_esphome_version()
    print(f"ESPHome api version: {esphome_version}")

    # Resolve download dir
    args.download_dir = Path(args.download_dir)
    args.download_dir.mkdir(parents=True, exist_ok=True)

    # Resolve microphone
    if args.audio_input_device is not None:
        try:
            args.audio_input_device = int(args.audio_input_device)
        except ValueError:
            pass

        mic = find_input_device(args.audio_input_device, sc.get_microphone, required=not args.output_only)
    else:
        mic = select_default_microphone(_default_input(), split_input_devices(sc.all_microphones(include_loopback=True)), required=not args.output_only)
    if mic is None and not args.output_only:
        _exit_with_input_devices()

    # Load available wake words
    wake_word_dirs = [Path(ww_dir) for ww_dir in args.wake_word_dir]

    # If the operator explicitly pointed --wake-word-dir (or the WAKE_WORD_DIR
    # env var) at the openWakeWord subdirectory, prefer resolving --wake-model
    # to an openWakeWord model of the same name instead of a same-named
    # microWakeWord one. Checked before the automatic dirs below are appended,
    # since those always include the openWakeWord path and would otherwise
    # make every configuration look like an openWakeWord preference.
    preferred_wake_word_type = WakeWordType.OPEN_WAKE_WORD if any("openwakeword" in str(ww_dir).lower() for ww_dir in wake_word_dirs) else None

    # openWakeWord models ship in their own subdirectory under the default
    # wakewords dir. find_available_wake_words() only globs the top level of
    # each directory it's given, so this must be added explicitly or the OWW
    # models never get discovered (and never show up in the HA dropdown).
    # Appended after the user-specified dirs so OWW entries are inserted
    # (and therefore displayed) after the microWakeWord ones.
    oww_dir = _WAKEWORDS_DIR / "openWakeWord"
    if oww_dir not in wake_word_dirs:
        wake_word_dirs.append(oww_dir)

    wake_word_dirs.append(args.download_dir / "external_wake_words")
    available_wake_words = find_available_wake_words(wake_word_dirs, args.stop_model)

    # Load volume from preferences on startup, and ensure it's between 0.0 and 1.0
    initial_volume = preferences.volume if preferences.volume is not None else 1.0
    initial_volume = max(0.0, min(1.0, float(initial_volume)))
    preferences.volume = initial_volume

    # Load button-lock state from preferences on startup. This must happen
    # before ServerState is constructed (and therefore before the peripheral
    # WebSocket server can accept any connection), because the very first
    # snapshot sent to a (re)connecting peripheral must already reflect the
    # persisted value — peripherals only learn the lock state from that
    # snapshot or a later button_lock_changed event, and nothing re-sends
    # a corrected snapshot after the fact.
    initial_button_controls_locked = bool(preferences.button_controls_locked)

    if args.enable_thinking_sound:
        preferences.thinking_sound = 1

    if args.mic_auto_gain or args.mic_noise_suppression:
        try:
            import webrtc_noise_gain  # type: ignore[import-untyped] # noqa: F401
        except ImportError:
            _LOGGER.exception("Extras for webrtc are not installed")
            sys.exit(1)

    if args.mic_volume > 0.0:
        preferences.mic_volume = args.mic_volume
    if args.mic_auto_gain > 0:
        preferences.mic_auto_gain = args.mic_auto_gain

    if args.mic_noise_suppression > 0:
        preferences.mic_noise_suppression = args.mic_noise_suppression

    # Fork: global OpenWakeWord threshold tier — applies to models without an
    # explicit per-model threshold. Precedence: --wake-word-threshold CLI >
    # config.json wake_word.openwakeword_threshold > upstream default (0.7).
    oww_global_threshold = config.wake_word.openwakeword_threshold if config is not None else 0.7
    if args.wake_word_threshold is not None:
        oww_global_threshold = max(0.0, min(1.0, float(args.wake_word_threshold)))

    # Load wake/stop models
    wake_models, active_wake_words, fallback_used = load_wake_models(
        available_wake_words,
        [word for word in preferences.active_wake_words if word is not None],
        args.wake_model,
        preferred_type=preferred_wake_word_type,
    )

    # TODO: allow openWakeWord for "stop"
    stop_model = load_stop_model(wake_word_dirs, args.stop_model)
    assert stop_model is not None

    # Sensitivities come from the preferences; missing ones are taken from the model files and stored
    stored_wake_word_ids = list(preferences.active_wake_words)
    initial_threshold = initial_stop_word_threshold(preferences.stop_word_sensitivity, stop_model.probability_cutoff)
    wake_word_layout: Sequence[Optional[str]] = sorted(active_wake_words) if fallback_used else stored_wake_word_ids
    first_sensitivity, second_sensitivity = stored_slot_sensitivities(
        stored_wake_word_ids,
        wake_word_layout,
        available_wake_words,
        first_sensitivity=preferences.wake_word_1_sensitivity,
        second_sensitivity=preferences.wake_word_2_sensitivity,
    )
    sensitivities_changed = (initial_threshold, first_sensitivity, second_sensitivity) != (
        preferences.stop_word_sensitivity,
        preferences.wake_word_1_sensitivity,
        preferences.wake_word_2_sensitivity,
    )
    preferences.stop_word_sensitivity = initial_threshold
    preferences.wake_word_1_sensitivity = first_sensitivity
    preferences.wake_word_2_sensitivity = second_sensitivity

    state = ServerState(
        name=device_name,
        friendly_name=friendly_name,
        network_interface=network_interface,
        mac_address=mac_address,
        ip_address=host_ip_address,
        version=version,
        esphome_version=esphome_version,
        entities=[],
        available_wake_words=available_wake_words,
        wake_words=wake_models,
        active_wake_words=active_wake_words,
        stop_word=stop_model,
        music_player=MpvMediaPlayer(device=args.music_output_device or args.audio_output_device),
        tts_player=MpvMediaPlayer(device=args.audio_output_device),
        wakeup_sound=_resolve_sound_path(_REPO_DIR, "wakeup_sound", preferences.selected_wakeup_sound, args.wakeup_sound),
        start_listening_sound=args.start_listening_sound,
        timer_finished_sound=_resolve_sound_path(_REPO_DIR, "timer_sound", preferences.selected_timer_sound, args.timer_finished_sound),
        processing_sound=_resolve_sound_path(_REPO_DIR, "thinking_sound", preferences.selected_thinking_sound, args.processing_sound),
        mute_sound=args.mute_sound,
        unmute_sound=args.unmute_sound,
        pipeline_ended_sound=args.pipeline_ended_sound,
        button_double_press_sound=args.button_double_press_sound,
        button_triple_press_sound=args.button_triple_press_sound,
        button_long_press_sound=args.button_long_press_sound,
        preferences=preferences,
        preferences_path=preferences_path,
        refractory_seconds=args.refractory_seconds,
        continue_conversation_delay=args.continue_conversation_delay,
        output_only=args.output_only,
        download_dir=args.download_dir,
        volume=initial_volume,
        stop_word_threshold=initial_threshold,
        oww_global_threshold=oww_global_threshold,
        button_controls_locked=initial_button_controls_locked,
        mic_volume=preferences.mic_volume,
        mic_auto_gain=preferences.mic_auto_gain,
        mic_noise_suppression=preferences.mic_noise_suppression,
        audio_input_channels=args.audio_input_channels,
        timer_max_ring_seconds=args.timer_max_ring_seconds,
        listen_during_wake_sound=args.listen_during_wake_sound,
        wake_volume=_resolve_wake_volume(preferences, config.app.wake_volume if config else None),
        event_sounds_enabled=_resolve_event_sounds_enabled(preferences, config.app.event_sounds_enabled if config else None),
        thinking_sound_loop=_resolve_thinking_sound_loop(preferences, config.app.thinking_sound_loop if config else None),
        sound_options=_scan_sound_files(_REPO_DIR),
    )

    if fallback_used:
        # Fallback to the default model was used, save as active wake words
        _LOGGER.debug("Fallback was used, save default wake words in Preferences.")
        state.preferences.active_wake_words = list(active_wake_words)
        state.active_wake_words = active_wake_words
        state.wake_words = wake_models
        state.save_preferences()
        state.wake_words_changed = True
    elif sensitivities_changed:
        # Persist sensitivities that were filled in from the model files
        state.save_preferences()

    if args.enable_thinking_sound or args.mic_auto_gain or args.mic_noise_suppression:
        state.save_preferences()

    initial_volume_percent = int(round(initial_volume * 100))
    state.music_player.set_volume(initial_volume_percent)
    state.tts_player.set_volume(initial_volume_percent)

    # ------------------------------------------------------------------
    # Peripheral API (optional – LEDs, buttons, HAT boards)
    # ------------------------------------------------------------------
    peripheral_api: Optional[PeripheralAPIServer] = None
    if not args.disable_peripheral_api:
        peripheral_api = PeripheralAPIServer(
            host=args.peripheral_host,
            port=args.peripheral_port,
            volume_step=args.peripheral_volume_step,
        )
        peripheral_api.set_state(state)
        state.peripheral_api = peripheral_api

    # ------------------------------------------------------------------
    # ESPHome TCP server (with retry on EADDRINUSE)
    # ------------------------------------------------------------------
    loop = asyncio.get_running_loop()
    state.loop = loop

    # ------------------------------------------------------------------
    # Fork: hardware controllers (LED, MQTT, buttons) + volume sync
    # ------------------------------------------------------------------
    _init_fork_controllers(loop, state, config)

    # ------------------------------------------------------------------
    # Fork: wake word arbitration
    # ------------------------------------------------------------------
    # The levels ring is fed from the audio thread (raw primary channel,
    # before gain/AGC/NS) and is cheap, so it always runs; the arbiter
    # itself only listens on UDP when the preference (or the HA switch)
    # turns it on.
    state.wake_levels = WakeLevelRing()
    if state.preferences.wake_arbitration_enabled:
        arbiter = WakeArbiter()
        arbiter.start()
        if arbiter.running:
            state.wake_arbiter = arbiter
            _LOGGER.info(
                "Wake arbitration enabled at boot (window %d ms, offset %+.1f dB)", max(100, min(500, state.preferences.wake_arbitration_window_ms)), state.preferences.wake_arbitration_offset_db
            )
        else:
            _LOGGER.warning("Wake arbitration preference is on, but the UDP listener failed to start")
    else:
        _LOGGER.debug("Wake arbitration disabled")

    # Fork: Sendspin multiroom client (optional)
    sendspin_client, sendspin_task = _start_sendspin(loop, state, config)

    if config is not None and config.audio.volume_sync:
        # Fork: align the OS sink volume with the persisted LVA volume.
        # mpv's per-player volume handles ducking; the user-visible volume
        # maps to the OS output (PipeWire/Pulse/ALSA).
        loop.create_task(
            ensure_output_volume(
                volume=initial_volume,
                output_device=config.audio.output_device,
                max_volume_percent=config.audio.max_volume_percent,
                attempts=20,
                delay_seconds=0.5,
            )
        )
    else:
        _LOGGER.debug("Output volume sync disabled (audio.volume_sync=false)")
    max_attempts = 15
    attempt = 1
    server = None

    # Validate VoiceSatelliteProtocol initialization BEFORE starting server
    # This catches errors like missing imports or broken initialization immediately
    # instead of failing silently only when first client connects
    _LOGGER.debug("Validating VoiceSatelliteProtocol initialization...")
    try:
        # Create test instance to run complete __init__ code path
        test_protocol = VoiceSatelliteProtocol(state)
        # Cleanup state reference
        test_protocol.state.satellite = None
        del test_protocol
        _LOGGER.debug("✅ VoiceSatelliteProtocol validation successful")
    except Exception:
        _LOGGER.critical("❌ FATAL ERROR in VoiceSatelliteProtocol initialization!", exc_info=True)
        _LOGGER.critical("Program will exit immediately - fix the error above first!")
        sys.exit(1)

    while attempt <= max_attempts:
        try:
            server = await loop.create_server(
                lambda: VoiceSatelliteProtocol(state),
                host=host_ip_address,
                port=args.port,
            )
            break  # connection successful, exit the loop
        except OSError as err:
            message = err.strerror or str(err)
            if err.errno == errno.EADDRINUSE:
                message = "address already in use"
            if attempt < max_attempts:
                _LOGGER.warning(
                    "Attempt %d/%d failed to bind on address (%s, %s): %s. Retrying in 1 second...",
                    attempt,
                    max_attempts,
                    host_ip_address,
                    args.port,
                    message,
                )
                await asyncio.sleep(1)
                attempt += 1
            else:
                _LOGGER.exception(
                    "All %d attempts failed to bind on address (%s, %s): %s",
                    max_attempts,
                    host_ip_address,
                    args.port,
                    message,
                )
                sys.exit(1)

    # ------------------------------------------------------------------
    # Audio processing thread
    # ------------------------------------------------------------------
    process_audio_thread: Optional[threading.Thread] = None
    microphone_watchdog: Optional[asyncio.Task] = None
    if mic is not None:
        microphone_activity = MicrophoneActivity()
        process_audio_thread = threading.Thread(
            target=process_audio,
            args=(state, mic, args.audio_input_block_size, microphone_activity),
            daemon=True,
        )
        process_audio_thread.start()
        microphone_watchdog = loop.create_task(watch_microphone(microphone_activity, mic.name, _exit_without_microphone))

    # Auto discovery (zeroconf, mDNS)
    discovery = HomeAssistantZeroconf(
        port=args.port,
        name=state.name,
        mac_address=state.mac_address,
        host_ip_address=host_ip_address,
        friendly_name=friendly_name,
    )
    await discovery.register_server()

    # ------------------------------------------------------------------
    # Start peripheral API and signal "getting started" to peripherals
    # ------------------------------------------------------------------
    if peripheral_api is not None:
        await peripheral_api.start()
        await peripheral_api.emit_event(LVAEvent.ZEROCONF, {"status": "getting_started"})

        # Give peripherals a window to connect and register their Light
        # entities before HA enumerates over the ESPHome native API. The
        # ESPHome server is bound but not yet serving (serve_forever runs
        # below), so any HA connection sits queued in the kernel for the
        # duration of this wait. Peripherals that register later still
        # work, but the new entities only show up in HA after the
        # integration reconnects.
        if args.peripheral_startup_wait > 0:
            _LOGGER.info(
                "Waiting %.1fs for peripherals to register entities…",
                args.peripheral_startup_wait,
            )
            await asyncio.sleep(args.peripheral_startup_wait)

    try:
        async with server:  # type: ignore[union-attr]
            _LOGGER.info("Server started (host=%s, port=%s)", host_ip_address, args.port)
            await server.serve_forever()  # type: ignore[union-attr]
    except KeyboardInterrupt:
        pass
    finally:
        if microphone_watchdog is not None:
            microphone_watchdog.cancel()
        if process_audio_thread is not None:
            process_audio_thread.join()
        if peripheral_api is not None:
            await peripheral_api.stop()
        # Fork: shut down the Sendspin subsystem cleanly
        try:
            if sendspin_client is not None:
                sendspin_client.stop()
                await sendspin_client.disconnect(reason="shutdown")
            if sendspin_task is not None:
                sendspin_task.cancel()
        except Exception:  # pylint: disable=broad-except
            _LOGGER.debug("Sendspin shutdown cleanup failed", exc_info=True)
        # Fork: stop the wake arbitration listener
        if state.wake_arbiter is not None:
            state.wake_arbiter.stop()
        state.shutdown = True

    _LOGGER.debug("Server stopped")


# -----------------------------------------------------------------------------
def _setup_logging(args: argparse.Namespace) -> None:
    COLORS = {
        logging.DEBUG: "\033[36m",
        logging.INFO: "\033[32m",
        logging.WARNING: "\033[33m",
        logging.ERROR: "\033[31m",
        logging.CRITICAL: "\033[35m",
    }
    RESET = "\033[0m"

    original_format = logging.Formatter.format

    def colored_format(self, record: logging.LogRecord) -> str:
        color = COLORS.get(record.levelno, RESET)
        return f"{color}{original_format(self, record)}{RESET}"

    logging.Formatter.format = colored_format  # type: ignore

    handler = logging.StreamHandler()
    handler.setFormatter(
        logging.Formatter(
            fmt="%(asctime)s.%(msecs)03d %(levelname)s %(name)s: %(message)s",
            datefmt="%H:%M:%S",
        )
    )
    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        handlers=[handler],
    )


# -----------------------------------------------------------------------------


def process_audio(state: ServerState, mic, block_size: int, microphone_activity: MicrophoneActivity):
    """
    Process audio chunks from the microphone.
    :param state: Shared server state.
    :param mic: soundcard microphone to record from.
    :param block_size: Frames per recorded block.
    :param microphone_activity: Receives every wait for the microphone, for the microphone watchdog.
    """
    n_channels = state.audio_input_channels

    wake_words: List[Union[MicroWakeWord, OpenWakeWord]] = []
    micro_features: Optional[MicroWakeWordFeatures] = None
    micro_inputs: List[np.ndarray] = []

    oww_features: Optional[OpenWakeWordFeatures] = None
    oww_inputs: List[np.ndarray] = []
    has_oww = False

    last_active: Optional[float] = None
    webrtc: Optional[WebRTCProcessor] = None

    try:
        _LOGGER.debug("Opening audio input device: %s", mic.name)
        with ReconnectingRecorder(mic, n_channels, block_size, microphone_activity) as mic_in:
            while True:
                # Shape: (block_size, n_channels) for stereo, (block_size, 1) for mono.
                raw = mic_in.record(block_size)  # float32, range [-1, 1]
                mic_vol_scalar = max(0.1, min(1.0, state.mic_volume / 100.0))

                # Fork: wake arbitration reads the raw primary channel before
                # software gain and WebRTC AGC/NS — the suppressor silences
                # the noise floor the energy metric is measured against.
                if state.wake_levels is not None:
                    col0 = raw[:, 0] if n_channels > 1 else raw.reshape(-1)
                    state.wake_levels.feed(col0)

                # Build per-channel byte arrays.  Channel 0 is the primary
                # microphone; channel 1 (when present) is the reference/speaker
                # feed used for server-side AEC.
                channel_chunks: list[bytes] = []
                for ch in range(n_channels):
                    col = raw[:, ch] if n_channels > 1 else raw.reshape(-1)
                    channel_chunks.append(_float_to_pcm16(col, mic_vol_scalar))

                # Primary channel drives WebRTC and wake-word detection.
                audio_chunk = channel_chunks[0]
                agc = state.preferences.mic_auto_gain or 0
                ns = state.preferences.mic_noise_suppression or 0

                if agc > 0 or ns > 0:
                    if webrtc is None:
                        webrtc = WebRTCProcessor(agc_level=agc, ns_level=ns)
                    else:
                        webrtc.update_settings(agc, ns)
                    audio_chunk = webrtc.process(audio_chunk)
                    if not audio_chunk:
                        continue

                if state.satellite is None or not hasattr(state.satellite, "_is_streaming_audio"):
                    continue

                # WAKE WORD
                if (not wake_words) or (state.wake_words_changed and state.wake_words):
                    # Update list of wake word models to process
                    state.wake_words_changed = False
                    wake_words = [ww for ww_id, ww in state.wake_words.items() if ww_id in state.active_wake_words]

                    # TODO: Load default stop word value from json into state and preferences missing.

                    has_oww = False
                    for idx, wake_word in enumerate(wake_words):

                        # Load default threshold from model json
                        wake_word_id = next((ww_id for ww_id, ww in state.wake_words.items() if ww is wake_word), "")
                        available_word = state.available_wake_words.get(wake_word_id)
                        default_threshold = available_word.probability_cutoff if available_word else state.oww_global_threshold
                        _LOGGER.debug("Using default threshold %.3f for wake word '%s' from model config", default_threshold, wake_word_id)
                        # Check preferences override
                        if idx == 0:
                            old_val = state.wake_word_1_threshold
                            if state.preferences.wake_word_1_sensitivity is not None:
                                state.wake_word_1_threshold = state.preferences.wake_word_1_sensitivity
                            else:
                                state.wake_word_1_threshold = default_threshold
                            _LOGGER.debug("Wake Word 1 threshold set to %.3f (was %.3f, preferences: %s)", state.wake_word_1_threshold, old_val, state.preferences.wake_word_1_sensitivity)
                        elif idx == 1:
                            old_val = state.wake_word_2_threshold
                            if state.preferences.wake_word_2_sensitivity is not None:
                                state.wake_word_2_threshold = state.preferences.wake_word_2_sensitivity
                            else:
                                state.wake_word_2_threshold = default_threshold
                            _LOGGER.debug("Wake Word 2 threshold set to %.3f (was %.3f, preferences: %s)", state.wake_word_2_threshold, old_val, state.preferences.wake_word_2_sensitivity)

                        if isinstance(wake_word, OpenWakeWord):
                            has_oww = True

                    # Sync entity states after threshold values were updated
                    if state.satellite is not None:
                        _LOGGER.debug("Updating WebUI entities with new threshold values")

                        # Wake Word 1
                        if state.satellite.state.sensitivity_1_number_entity is not None:
                            _LOGGER.debug("  → Syncing Wake Word 1 entity to value %.3f", state.wake_word_1_threshold)
                            state.satellite.state.sensitivity_1_number_entity.sync_with_state()
                            _LOGGER.debug("  ✅ Wake Word 1 entity now has value %.3f", state.satellite.state.sensitivity_1_number_entity.value)

                        # Wake Word 2
                        if state.satellite.state.sensitivity_2_number_entity is not None:
                            _LOGGER.debug("  → Syncing Wake Word 2 entity to value %.3f", state.wake_word_2_threshold)
                            state.satellite.state.sensitivity_2_number_entity.sync_with_state()
                            _LOGGER.debug("  ✅ Wake Word 2 entity now has value %.3f", state.satellite.state.sensitivity_2_number_entity.value)

                        # Stop Word
                        if state.satellite.state.stop_sensitivity_number_entity is not None:
                            _LOGGER.debug("  → Syncing Stop Word entity to value %.3f", state.stop_word_threshold)
                            state.satellite.state.stop_sensitivity_number_entity.sync_with_state()
                            _LOGGER.debug("  ✅ Stop Word entity now has value %.3f", state.satellite.state.stop_sensitivity_number_entity.value)

                        _LOGGER.debug("All sensitivity entities synced successfully")

                        # Force push new state to connected Home Assistant instance
                        if state.satellite is not None:
                            try:
                                _LOGGER.debug("Pushing updated state values to Home Assistant")
                                for entity in [
                                    state.satellite.state.sensitivity_1_number_entity,
                                    state.satellite.state.sensitivity_2_number_entity,
                                    state.satellite.state.stop_sensitivity_number_entity,
                                ]:
                                    if entity is not None:
                                        state.satellite.send_messages([NumberStateResponse(key=entity.key, state=entity.value)])  # type: ignore[attr-defined]
                                        _LOGGER.debug("  → Pushed value %.3f for entity %d", entity.value, entity.key)
                            except Exception as e:
                                _LOGGER.debug("Could not push state (no client connected yet): %s", e)

                    # TODO: Save settings: At this moment settings are only saved when changed in the UI. Means that the default value can change while updating since its not saved in preferences.

                    if micro_features is None:
                        micro_features = MicroWakeWordFeatures()

                    if has_oww and (oww_features is None):
                        oww_features = OpenWakeWordFeatures.from_builtin()

                try:
                    # Both channels travel in one message: data=ch0 (enhanced), data2=ch1 (raw reference)
                    audio_chunk_2 = channel_chunks[1] if n_channels >= 2 else None
                    state.satellite.handle_audio(audio_chunk, audio_chunk_2)

                    assert micro_features is not None
                    micro_inputs.clear()
                    micro_inputs.extend(micro_features.process_streaming(audio_chunk))

                    if has_oww:
                        assert oww_features is not None
                        oww_inputs.clear()
                        oww_inputs.extend(oww_features.process_streaming(audio_chunk))

                    for wake_word_index, wake_word in enumerate(wake_words):
                        activated = False

                        # Set dynamic threshold depending on wake word index
                        if wake_word_index == 0:
                            threshold = state.wake_word_1_threshold
                            # _LOGGER.debug("Set wake word %d probability cutoff to %.3f", wake_word_index+1, state.wake_word_1_threshold)
                        elif wake_word_index == 1:
                            threshold = state.wake_word_2_threshold
                            # _LOGGER.debug("Set wake word %d probability cutoff to %.3f", wake_word_index+1, state.wake_word_2_threshold)
                        else:
                            threshold = 0.7
                            # _LOGGER.debug("Set wake word %d probability cutoff to fallback value 0.7", wake_word_index+1)

                        if isinstance(wake_word, MicroWakeWord):
                            # No debugging when no detection
                            wake_word.debug_probabilities = False

                            # set microWakeWord cutoff
                            wake_word.probability_cutoff = threshold

                            for micro_input in micro_inputs:
                                if wake_word.process_streaming(micro_input):
                                    wake_word.debug_probabilities = True
                                    activated = True
                        elif isinstance(wake_word, OpenWakeWord):
                            for oww_input in oww_inputs:
                                for prob in wake_word.process_streaming(oww_input):
                                    if prob > threshold:
                                        _LOGGER.debug("Wake word '%s' activated (probability %.3f exceeded threshold %.3f)", wake_word.wake_word, prob, threshold)  # type: ignore[attr-defined]
                                        activated = True

                        if activated and not state.muted:
                            # Check refractory
                            now = time.monotonic()
                            if (last_active is None) or ((now - last_active) > state.refractory_seconds):
                                state.satellite.wakeup(wake_word)
                                last_active = now

                    # Always process to keep state correct
                    stopped = False

                    # No debugging when no detection
                    state.stop_word.debug_probabilities = False

                    # Apply stop word sensitivity threshold
                    state.stop_word.probability_cutoff = state.stop_word_threshold
                    # _LOGGER.debug("Set stop word probability cutoff to %.3f", state.stop_word_threshold)
                    for micro_input in micro_inputs:
                        if state.stop_word.process_streaming(micro_input):
                            state.stop_word.debug_probabilities = True
                            stopped = True

                    if stopped and (state.stop_word.id in state.active_wake_words) and not state.muted:
                        _LOGGER.debug("Stop word detected")
                        state.satellite.stop()
                except Exception:  # pylint: disable=broad-except
                    _LOGGER.exception("Unexpected error handling audio")
    except Exception:  # pylint: disable=broad-except
        _LOGGER.exception("Unexpected error processing audio, stopping because no audio can be recorded anymore")
        _exit_without_microphone()


# -----------------------------------------------------------------------------


def _float_to_pcm16(samples: np.ndarray, scalar: float) -> bytes:
    """
    Scale float samples in [-1, 1] and convert them to little-endian 16-bit PCM bytes.
    :param samples: Float32 samples of a single channel.
    :param scalar: Gain applied before clipping.
    """
    scaled = samples * scalar
    np.clip(scaled, -1.0, 1.0, out=scaled)
    scaled *= 32767.0
    return scaled.astype("<i2").tobytes()


def _exit_without_microphone() -> None:
    """Exit the whole process at once, so that Docker or systemd restarts it with a working microphone."""
    logging.shutdown()
    os._exit(1)  # pylint: disable=protected-access


def _default_input():
    """Default input of the audio server, or None if it reports none (no input devices, or the default is gone)."""
    try:
        return sc.default_microphone()
    except Exception as err:  # pylint: disable=broad-except
        _LOGGER.debug("The audio server reports no usable default input: %r", err)
        return None


def _exit_with_input_devices() -> NoReturn:
    """Log the available input devices and exit, so that Docker or systemd tries again."""
    _LOGGER.error("Available input devices:")
    for line in input_device_lines(split_input_devices(sc.all_microphones(include_loopback=True))):
        _LOGGER.error("%s", line)
    sys.exit(1)


def run():
    asyncio.run(main())


if __name__ == "__main__":
    run()
