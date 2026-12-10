"""LVA Sendspin client built on aiosendspin.

Replaces the fork's hand-rolled resonate-era client (2026-09 protocol):
aiosendspin owns the connection (Noise encryption, pairing, fragmentation,
role negotiation, time sync) and hands us audio via callbacks. This module
owns the LVA-specific wiring:

- identity/pairing persistence (stable player identity across reboots)
- the synchronized output stage (vendored reference AudioPlayer)
- EventBus integration: voice-coordination ducking, state/metadata/volume
  publications consumed by other LVA subsystems
- pairing UX for a headless device: static PIN from config.json, PIN
  displayed in the daemon log, pairing window auto-opened while unpaired
"""

from __future__ import annotations

import asyncio
import copy
import logging
import platform
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Optional, Union

from aiosendspin.client import SendspinClient as _AioSendspinClient
from aiosendspin.client.models import AudioFormat, PairingSupport
from aiosendspin.models import DeviceInfo
from aiosendspin.models.player import ClientHelloPlayerSupport, SupportedAudioFormat
from aiosendspin.models.types import AudioCodec, PlayerCommand, Roles
from aiosendspin.noise.trust_store import FileClientPairingStore

from ..audio_volume import set_output_volume
from ..config import SENDSPIN_VOLUME_CONTROL_SOFTWARE, SENDSPIN_VOLUME_CONTROL_SYSTEM, SENDSPIN_VOLUME_CONTROLS, SendspinConfig
from ..event_bus import EventBus
from ..util import format_mac
from .audio_devices import AudioDevice, query_devices
from .controller import SendspinDuckingHandler
from .discovery import SENDSPIN_SERVER_SERVICE, discover_sendspin_servers
from .identity import load_or_create_identity
from .output import AudioPlayer

_LOGGER = logging.getLogger(__name__)

# How long after boot an unpaired client admits pairing attempts.
_UNPAIRED_PAIRING_WINDOW_S = 600.0
# Reconnect backoff bounds (seconds).
_RECONNECT_MIN_S = 1.0
_RECONNECT_MAX_S = 60.0
# mDNS browse window per connection attempt (pre-2.0 default).
_MDNS_TIMEOUT_S = 2.5
# Manufacturer reported to Music Assistant in client/hello device_info.
_DEVICE_MANUFACTURER = "Linux Voice Assistant"


def _os_pretty_name(path: Path = Path("/etc/os-release")) -> Optional[str]:
    """Human-readable OS string for client/hello device_info.product_name.

    Reads PRETTY_NAME from os-release (e.g. "Debian GNU/Linux 13 (trixie)");
    falls back to the platform name when the file is missing. Inside Docker
    this reports the image's base distribution, not the host's.
    """
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.startswith("PRETTY_NAME="):
                return line.partition("=")[2].strip().strip('"') or None
    except OSError:
        pass
    return platform.system() or None


def _cfg_get(section: Any, key: str, default: Any) -> Any:
    """Read a key from a typed config section or a legacy raw dict."""
    if section is None:
        return default
    if isinstance(section, dict):
        value = section.get(key, default)
    else:
        value = getattr(section, key, default)
    return default if value is None else value


class LVASendspinClient:
    """LVA's Sendspin player: aiosendspin connection + synchronized output.

    Public surface preserved from the previous hand-rolled client so the
    daemon wiring (``_start_sendspin``) and the EventBus handlers in
    ``controller.py`` keep working: ``run()``, ``stop()``, ``disconnect()``,
    ``set_ducked()``, ``send_controller_command()``.
    """

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        event_bus: EventBus,
        config: Union[SendspinConfig, dict],
        *,
        identity_path: Path,
        pairing_path: Path,
        client_name: str,
        initial_volume: int = 100,
        mac_address: str = "",
        software_version: str = "",
    ) -> None:
        self.loop = loop
        self.event_bus = event_bus
        self.config = config
        self.client_name = client_name

        connection_cfg = _cfg_get(config, "connection", {})
        player_cfg = _cfg_get(config, "player", {})
        pairing_cfg = _cfg_get(config, "pairing", {})
        coord_cfg = _cfg_get(config, "coordination", {})

        self._server_url = self._resolve_server_url(connection_cfg)
        # Endpoint actually in use this attempt (static URL or discovered).
        self._active_url: Optional[str] = None
        self._min_buffer_ms = float(_cfg_get(player_cfg, "sync_target_latency_ms", 250))
        self._static_delay_ms = float(_cfg_get(player_cfg, "output_latency_ms", 0))
        self._buffer_capacity = int(_cfg_get(player_cfg, "buffer_capacity_bytes", 2_000_000))
        self._sample_rate = int(_cfg_get(player_cfg, "sample_rate", 48000))
        self._channels = int(_cfg_get(player_cfg, "channels", 2))
        self._bit_depth = int(_cfg_get(player_cfg, "bit_depth", 16))
        self._output_device_name = _cfg_get(player_cfg, "output_device", None)
        volume_control = str(_cfg_get(player_cfg, "volume_control", SENDSPIN_VOLUME_CONTROL_SOFTWARE)).lower().strip()
        self._volume_control = volume_control if volume_control in SENDSPIN_VOLUME_CONTROLS else SENDSPIN_VOLUME_CONTROL_SOFTWARE
        self._system_volume_pending: Optional[int] = None
        self._system_volume_task: Optional[asyncio.Task] = None

        self._duck_during_voice = bool(_cfg_get(coord_cfg, "duck_during_voice", True))
        self._duck_gain = float(_cfg_get(coord_cfg, "duck_gain", 0.3))
        self._ducked = False

        self._static_pin = _cfg_get(pairing_cfg, "pin", None)
        self._speak_pin = bool(_cfg_get(pairing_cfg, "speak_pin", True))
        self._pairing_voice = _cfg_get(pairing_cfg, "voice", None)
        self._pairing_voice_speed = max(80, min(200, int(_cfg_get(pairing_cfg, "voice_speed", 120))))
        self._pin_speech_procs: list = []
        self._pin_speech_generation = 0
        self._pin_speech_wav_path = Path(identity_path).parent / "piper_pin_announcement.wav"
        # Matches script/setup's pre-download location (repo root)
        self._piper_voices_dir = Path(__file__).parent.parent.parent / "piper_voices"
        self._piper_model_name = _cfg_get(pairing_cfg, "piper_model", "en_US-lessac-medium") or "en_US-lessac-medium"
        self._voice_engine = (_cfg_get(pairing_cfg, "voice_engine", "auto") or "auto").lower()
        self._identity_path = Path(identity_path)
        self._pairing_path = Path(pairing_path)

        # Identity advertised in client/hello: MA renders manufacturer/model on
        # the player's HA device page. product_name carries the OS string, and
        # mac_address reuses the stable persisted identity MAC (preferences.json)
        # so MA's player identifier survives MAC randomization like the HA one.
        self._device_info = DeviceInfo(
            product_name=_os_pretty_name(),
            manufacturer=_DEVICE_MANUFACTURER,
            software_version=software_version or None,
            mac_address=format_mac(mac_address).lower() if mac_address else None,
        )

        self._client: Optional[_AioSendspinClient] = None
        self._output: Optional[AudioPlayer] = None
        self._current_format: Optional[AudioFormat] = None
        self._connected = False
        self._stopping = False
        self._user_volume = max(0, min(100, int(initial_volume)))
        self._muted = False

        # Voice coordination: voice_listen/thinking/responding events duck the
        # music, voice_idle/error restores it. (Self-wired so the daemon
        # wiring can't forget it — the port bug this fixes.)
        self._ducking_handler = SendspinDuckingHandler(event_bus=event_bus, client=self)

    # ------------------------------------------------------------------
    # Config helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _resolve_server_url(connection_cfg: Any) -> Optional[str]:
        """Static endpoint from config, or None when mDNS discovery applies.

        Pre-2.0 semantics: if ``server_host`` is set, discovery is bypassed;
        otherwise ``mdns`` (default true) discovers the server at connect
        time. Both disabled is a hard configuration error.
        """
        host = _cfg_get(connection_cfg, "server_host", None)
        port = int(_cfg_get(connection_cfg, "server_port", 8927) or 8927)
        path = str(_cfg_get(connection_cfg, "server_path", "/sendspin") or "/sendspin")
        if host:
            return f"ws://{host}:{port}{path}"
        if not bool(_cfg_get(connection_cfg, "mdns", True)):
            raise ValueError("sendspin.connection.server_host is not configured and mdns is disabled; set server_host to the Music Assistant server address or enable mdns in config.json")
        return None

    async def _resolve_endpoint(self) -> str:
        """Endpoint for this connection attempt: static URL or mDNS result."""
        if self._server_url is not None:
            return self._server_url
        servers = await discover_sendspin_servers(timeout_s=_MDNS_TIMEOUT_S)
        if not servers:
            raise ConnectionError("Sendspin: no server advertised via mDNS " f"({SENDSPIN_SERVER_SERVICE}); set " "sendspin.connection.server_host in config.json to skip discovery")
        server = servers[0]
        if len(servers) > 1:
            _LOGGER.info(
                "Sendspin: %s servers visible via mDNS; using the first (%s)",
                len(servers),
                server.instance_name,
            )
        _LOGGER.info(
            "Sendspin: discovered server %s at %s:%s%s",
            server.instance_name,
            server.host,
            server.port,
            server.path,
        )
        return f"ws://{server.host}:{server.port}{server.path}"

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def run(self) -> None:
        """Connect, reconnecting with backoff until stopped."""
        backoff = _RECONNECT_MIN_S
        while not self._stopping:
            try:
                await self._connect_once()
                backoff = _RECONNECT_MIN_S
            except Exception:  # pylint: disable=broad-except
                if self._stopping:
                    return
                _LOGGER.warning(
                    "Sendspin: connection to %s failed; retrying in %.0fs",
                    self._active_url or self._server_url or "mDNS discovery",
                    backoff,
                    exc_info=True,
                )
            await asyncio.sleep(backoff)
            backoff = min(_RECONNECT_MAX_S, backoff * 2)

    async def _connect_once(self) -> None:
        identity = load_or_create_identity(self._identity_path)
        pairing_store = await FileClientPairingStore.open(self._pairing_path)
        if self._static_pin:
            await pairing_store.set_static_pin(str(self._static_pin))

        client = _AioSendspinClient(
            identity=identity,
            client_name=self.client_name,
            roles=[Roles.PLAYER, Roles.CONTROLLER, Roles.METADATA],
            pairing_store=pairing_store,
            device_info=self._device_info,
            pairing_support=PairingSupport(
                gesture_prompt=self._on_pairing_gesture,
                pin_display=self._on_pairing_pin,
                pin_speaker=self._on_pairing_speak_pin,
                offer_static_pin=self._static_pin is not None,
            ),
            player_support=ClientHelloPlayerSupport(
                supported_formats=[
                    SupportedAudioFormat(
                        codec=AudioCodec.PCM,
                        sample_rate=self._sample_rate,
                        channels=self._channels,
                        bit_depth=self._bit_depth,
                    ),
                ],
                buffer_capacity=self._buffer_capacity,
                supported_commands=[PlayerCommand.VOLUME, PlayerCommand.MUTE],
            ),
            min_buffer_ms=self._min_buffer_ms,
            static_delay_ms=self._static_delay_ms,
            state_supported_commands=[PlayerCommand.SET_STATIC_DELAY],
            initial_volume=self._user_volume,
            initial_muted=self._muted,
        )
        client.add_audio_chunk_listener(self._on_audio_chunk)
        client.add_stream_start_listener(self._on_stream_start)
        client.add_stream_end_listener(self._on_stream_end)
        client.add_stream_clear_listener(self._on_stream_clear)
        client.add_metadata_listener(self._on_metadata)
        client.add_group_update_listener(self._on_group_update)
        client.add_server_command_listener(self._on_server_command)
        client.add_pairing_abort_listener(self._on_pairing_abort)
        client.add_disconnect_listener(self._on_disconnect)

        self._client = client
        self._current_format = None
        self._output = AudioPlayer(
            client.compute_play_time,
            client.compute_server_time,
            now_us=client.clock.now_us,
            is_clock_synced=client.is_time_synchronized,
            # Begin playback only once the server's send-ahead target has
            # arrived; starting at a bare 200 ms caused immediate underflow.
            min_start_buffer_ms=max(200.0, self._min_buffer_ms),
        )
        self._apply_output_volume()

        self._active_url = None
        url = await self._resolve_endpoint()
        self._active_url = url
        _LOGGER.info("Sendspin: connecting to %s", url)
        await client.connect(url)
        self._connected = True
        self._publish_connection_state(True)
        _LOGGER.info("Sendspin: connected (client_id=%s…)", identity.peer_id[:12])
        self._schedule_system_volume()

        # Headless pairing UX: while unpaired, keep a pairing window open so
        # the operator can pair from MA without shell access.
        server_id = getattr(getattr(client, "server_info", None), "server_id", None)
        if await self._server_is_paired(pairing_store, server_id):
            _LOGGER.debug("Sendspin: paired with server %s", server_id)
        else:
            client.open_pairing_window()
            _LOGGER.info(
                "Sendspin: server not yet paired — pairing window open for %ss. Select the player in Music Assistant to pair.",
                int(_UNPAIRED_PAIRING_WINDOW_S),
            )

        # Block until the connection drops (or we are stopping).
        while not self._stopping and self._connected:
            await asyncio.sleep(0.25)

    def stop(self) -> None:
        self._stopping = True

    async def disconnect(self, reason: str = "shutdown") -> None:  # noqa: ARG002
        self._stopping = True
        self._connected = False
        self._stop_pin_speech()
        client = self._client
        self._client = None
        if client is None:
            return
        try:
            await client.disconnect()
        except Exception:  # pylint: disable=broad-except
            _LOGGER.debug("Sendspin: disconnect failed", exc_info=True)

    # ------------------------------------------------------------------
    # Ducking / controller commands (previous public surface)
    # ------------------------------------------------------------------

    def set_ducked(self, ducked: bool) -> None:
        """Coordinate with voice activity: duck music while LVA listens/responds."""
        if not self._duck_during_voice:
            return
        ducked = bool(ducked)
        if ducked == self._ducked:
            return
        self._ducked = ducked
        self._apply_output_volume()
        _LOGGER.info(
            "Sendspin: music %s (gain %.2f)",
            "ducked" if ducked else "restored",
            self._duck_gain if ducked else 1.0,
        )

    async def send_controller_command(
        self,
        command: str,
        volume: Optional[float] = None,
        mute: Optional[bool] = None,
    ) -> None:
        """Controller-role hook kept for EventBus compatibility (v1: log only)."""
        _LOGGER.debug("Sendspin: controller command %s (volume=%s mute=%s)", command, volume, mute)

    # ------------------------------------------------------------------
    # aiosendspin listeners
    # ------------------------------------------------------------------

    @staticmethod
    async def _server_is_paired(pairing_store: Any, server_id: Optional[str]) -> bool:
        """Paired = a long-term record exists for this server (dynamic-PIN or
        static-PIN pairing), or an accepted pairing PSK token. Checking only
        the pairing PSK misses PIN-paired servers."""
        if not server_id:
            return False
        if await pairing_store.record_by_server_id(server_id):
            return True
        return await pairing_store.pairing_psk() is not None

    def _apply_output_volume(self) -> None:
        if self._output is None:
            return
        # With volume_control "system" the volume lives on the OS output, so the
        # stream itself stays at full scale; mute and ducking stay in software.
        software_volume = 100 if self._volume_control == SENDSPIN_VOLUME_CONTROL_SYSTEM else self._user_volume
        self._output.set_volume(software_volume, muted=self._muted)
        self._output.set_duck_gain(self._duck_gain if self._ducked else 1.0)

    def _schedule_system_volume(self) -> None:
        """Queue the current volume for the OS output when ``volume_control`` is "system"."""
        if self._volume_control != SENDSPIN_VOLUME_CONTROL_SYSTEM:
            return
        self._system_volume_pending = self._user_volume
        task = self._system_volume_task
        if task is not None and not task.done():
            return
        if not self.loop.is_running():
            return
        self._system_volume_task = self.loop.create_task(self._system_volume_worker())

    async def _system_volume_worker(self) -> None:
        """Apply queued volumes to the OS output; a slider drag sends bursts, the newest value wins."""
        while self._system_volume_pending is not None:
            volume = self._system_volume_pending
            self._system_volume_pending = None
            if not await asyncio.to_thread(set_output_volume, volume / 100.0):
                _LOGGER.warning("Sendspin: could not set the system output volume to %d%% (no wpctl/pactl/amixer backend succeeded)", volume)

    def _report_state(self) -> None:
        """Report player volume/mute back to the server (client/state).

        MA renders the last reported state, so every applied command must be
        echoed or the MA volume slider desyncs from the device.
        """
        client = self._client
        if client is None or not self._connected:
            return
        if not self.loop.is_running():
            return
        try:
            self.loop.create_task(
                client.send_player_state(
                    available=True,
                    volume=self._user_volume,
                    muted=self._muted,
                )
            )
        except Exception:  # pylint: disable=broad-except
            _LOGGER.debug("Sendspin: failed to report player state", exc_info=True)

    def _on_audio_chunk(self, server_timestamp_us: int, audio_data: bytes, fmt: AudioFormat) -> None:
        if self._output is None:
            return
        if self._current_format != fmt:
            # PCM-only v1: mid-stream format changes re-open the device
            # (a brief click is acceptable; FLAC/Opus support comes later).
            device = self._select_output_device()
            self._output.set_format(fmt, device=device)
            self._current_format = fmt
            self._apply_output_volume()
        self._output.submit(server_timestamp_us, audio_data)

    def _on_stream_start(self, message: Any) -> None:
        if self._output is not None:
            # Drop any stale buffered audio from a previous stream
            self._output.clear()
        self.event_bus.publish("sendspin_playback_state", {"state": "playing"})
        _LOGGER.info("Sendspin: stream started")

    def _on_stream_end(self, roles: Optional[list[str]] = None) -> None:
        """Stream finished: release the output device.

        ``roles`` (per spec) filters the event to the player role; ``None``
        means it applies to us.
        """
        if roles is not None and "player" not in roles:
            return
        if self._output is not None:
            self._output.close_stream()
        self._current_format = None
        self.event_bus.publish("sendspin_playback_state", {"state": "stopped"})
        _LOGGER.info("Sendspin: stream ended")

    def _on_stream_clear(self, roles: Optional[list[str]] = None) -> None:
        """Stream cleared (seek/jump): drop buffered audio so it can't play stale."""
        if roles is not None and "player" not in roles:
            return
        if self._output is not None:
            self._output.clear()
        _LOGGER.debug("Sendspin: stream cleared")

    def _on_metadata(self, metadata: Any) -> None:
        try:
            self.event_bus.publish("sendspin_metadata", copy.deepcopy(metadata))
        except Exception:  # pylint: disable=broad-except
            _LOGGER.debug("Sendspin: failed to publish metadata", exc_info=True)

    def _on_group_update(self, update: Any) -> None:
        try:
            self.event_bus.publish(
                "sendspin_playback_state",
                {
                    "state": str(getattr(update, "playback_state", "")),
                    "group_id": getattr(update, "group_id", None),
                },
            )
        except Exception:  # pylint: disable=broad-except
            _LOGGER.debug("Sendspin: failed to publish group update", exc_info=True)

    def _on_server_command(self, payload: Any) -> None:
        """Server-initiated volume/mute changes apply to the output stage.

        The callback receives a ``ServerCommandPayload`` whose ``player``
        attribute carries the ``PlayerCommandPayload`` (set_static_delay
        is handled inside aiosendspin itself).
        """
        player = getattr(payload, "player", None)
        if player is None:
            return
        command = getattr(player, "command", None)
        if command == PlayerCommand.VOLUME:
            self._user_volume = int(getattr(player, "volume", 100))
        elif command == PlayerCommand.MUTE:
            self._muted = bool(getattr(player, "mute", False))
        else:
            return
        self._apply_output_volume()
        if command == PlayerCommand.VOLUME:
            self._schedule_system_volume()
            self.event_bus.publish("sendspin_volume_changed", {"volume": self._user_volume})
        # Echo the applied state back: MA's UI displays the volume/mute last
        # reported via client/state, not what it commanded. Without this the
        # slider desyncs after a mute cycle.
        self._report_state()

    def _on_disconnect(self) -> None:
        self._connected = False
        if self._output is not None:
            self._output.close_stream()
        self._current_format = None
        self._publish_connection_state(False)
        _LOGGER.info("Sendspin: disconnected from server")

    # ------------------------------------------------------------------
    # Pairing UX (headless)
    # ------------------------------------------------------------------

    async def _on_pairing_gesture(self, active: bool) -> None:
        """Auto-open the window when a gated pairing attempt starts."""
        if active:
            _LOGGER.info("Sendspin: pairing attempt detected — opening pairing window")
            if self._client is not None:
                self._client.open_pairing_window()
        else:
            _LOGGER.info("Sendspin: pairing wait ended")

    def _on_pairing_abort(self, reason: Any) -> None:
        _LOGGER.info("Sendspin: pairing attempt aborted (%s)", getattr(reason, "value", reason))

    def _find_espeak(self) -> Optional[str]:
        for name in ("espeak-ng", "espeak"):
            path = shutil.which(name)
            if path:
                return path
        return None

    def _piper_model_path(self) -> Optional[Path]:
        """Path to the piper voice model, if already downloaded."""
        model_path = self._piper_voices_dir / f"{self._piper_model_name}.onnx"
        if model_path.exists():
            return model_path
        return None

    def _ensure_piper_model(self) -> Optional[Path]:
        """Return the piper model path, downloading it on first use (blocking).

        Only called when the operator explicitly selects ``voice_engine: piper``;
        the one-time ~60 MB download is expected in that case.
        """
        existing = self._piper_model_path()
        if existing is not None:
            return existing

        self._piper_voices_dir.mkdir(parents=True, exist_ok=True)
        _LOGGER.info(
            "Sendspin: downloading piper voice %s (~60 MB, one-time)…",
            self._piper_model_name,
        )
        result = subprocess.run(
            [sys.executable, "-m", "piper.download_voices", self._piper_model_name],
            cwd=str(self._piper_voices_dir),
            capture_output=True,
            text=True,
            check=False,
            timeout=300,
        )
        if result.returncode != 0:
            _LOGGER.warning("Sendspin: piper voice download failed: %s", result.stderr[-500:] if result.stderr else "unknown")
            return None

        model_path = self._piper_voices_dir / f"{self._piper_model_name}.onnx"
        if model_path.exists():
            _LOGGER.info("Sendspin: piper voice downloaded to %s", model_path)
            return model_path
        return None

    def _resolve_pin_tts(self) -> tuple[Optional[str], Optional[Union[str, list]]]:
        """Resolve which TTS engine speaks the pairing PIN.

        Returns (engine_name, command_prefix) or (None, None) when nothing
        is available.
        """
        engine = self._voice_engine

        if engine in ("auto", "piper"):
            model_path = self._piper_model_path()
            if model_path is not None:
                return "piper", str(model_path)
            # Auto/piper: download the model on first use so the neural
            # voice works out of the box (falls back to espeak-ng if the
            # download fails — e.g. offline or disk full).
            model_path = self._ensure_piper_model()
            if model_path is not None:
                return "piper", str(model_path)

        if engine == "piper" and self._ensure_piper_model() is not None:
            model_path = self._piper_voices_dir / f"{self._piper_model_name}.onnx"
            return "piper", str(model_path)

        espeak = self._find_espeak()
        if espeak is not None:
            return "espeak-ng", [espeak]

        return None, None

    def _stop_pin_speech(self) -> None:
        """Terminate a running PIN announcement (pairing ended or re-announce)."""
        self._pin_speech_generation += 1
        for proc in self._pin_speech_procs:
            if proc is not None and proc.poll() is None:
                proc.terminate()
        self._pin_speech_procs = []

    async def _on_pairing_speak_pin(
        self,
        pin: Optional[str],
        *,
        languages: tuple[str, ...] = (),
    ) -> None:
        """PinSpeaker out-channel: announce the pairing PIN through the speaker.

        Contract (aiosendspin): return once emission has *started* — the
        pairing exchange is blocked while this runs, so playback proceeds in
        background processes. ``pin=None`` stops the current announcement.

        Engine selection (``pairing.voice_engine``): "auto" uses the piper
        neural voice when a model is already downloaded, else espeak-ng;
        "piper" additionally downloads the model (~60 MB, one-time) on
        first use. The announcement text (digits comma-separated, spoken
        twice) is common to both engines.
        """
        if not self._speak_pin:
            return

        self._stop_pin_speech()
        if pin is None:
            return

        # Commas insert pauses between digits; the code is spoken twice so
        # a misheard digit doesn't force another pairing round.
        spaced = ", ".join(pin)
        announcement = f"Your pairing code is: {spaced}. I repeat: {spaced}."
        engine, cmd = self._resolve_pin_tts()

        if engine == "piper":
            # piper reads the text on stdin, writes WAV; mpv plays it.
            wav = self._pin_speech_wav_path
            pipeline = (
                f"{shlex.quote(sys.executable)} -m piper -m " f"{shlex.quote(str(cmd))} -f {shlex.quote(str(wav))} && " f"mpv --no-video --really-quiet --audio-display=no " f"{shlex.quote(str(wav))}"
            )
            text_file = Path(str(wav) + ".txt")
            text_file.parent.mkdir(parents=True, exist_ok=True)
            text_file.write_text(announcement, encoding="utf-8")
            try:
                proc = subprocess.Popen(
                    pipeline,
                    shell=True,
                    executable="/bin/bash",
                    stdin=open(text_file, "rb"),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                self._pin_speech_procs = [proc]
                _LOGGER.info("Sendspin: speaking pairing PIN (piper voice)")
            except Exception:  # pylint: disable=broad-except
                _LOGGER.warning("Sendspin: failed to speak the pairing PIN", exc_info=True)
            return

        if engine == "espeak-ng":
            voice = self._pairing_voice or next((lang.replace("_", "-") for lang in languages if lang), None)
            cmd = list(cmd if isinstance(cmd, list) else [])
            cmd += ["-s", str(self._pairing_voice_speed)]
            if voice:
                cmd += ["-v", voice]
            cmd.append(announcement)
            try:
                espeak_proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                mpv_proc = subprocess.Popen(
                    ["mpv", "--no-video", "--really-quiet", "--audio-display=no", "-"],
                    stdin=espeak_proc.stdout,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                if espeak_proc.stdout is not None:
                    espeak_proc.stdout.close()
                self._pin_speech_procs = [espeak_proc, mpv_proc]
                _LOGGER.info("Sendspin: speaking pairing PIN")
            except Exception:  # pylint: disable=broad-except
                _LOGGER.warning("Sendspin: failed to speak the pairing PIN", exc_info=True)

    async def _on_pairing_pin(self, pin: Optional[str]) -> None:
        """PinDisplay out-channel: the PIN goes to the daemon log."""
        if pin is None:
            _LOGGER.info("Sendspin: pairing ended; PIN cleared")
        else:
            _LOGGER.info("Sendspin: PAIRING PIN — enter this in Music Assistant: %s", pin)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _select_output_device(self) -> AudioDevice:
        devices = query_devices()
        if self._output_device_name:
            for device in devices:
                if device.name == self._output_device_name:
                    return device
            _LOGGER.warning(
                "Sendspin: output device %r not found; using system default",
                self._output_device_name,
            )
        for device in devices:
            if device.is_default:
                return device
        return devices[0]

    def _publish_connection_state(self, connected: bool) -> None:
        self.event_bus.publish(
            "sendspin_connection_state",
            {"connected": connected, "endpoint": self._active_url or self._server_url},
        )
