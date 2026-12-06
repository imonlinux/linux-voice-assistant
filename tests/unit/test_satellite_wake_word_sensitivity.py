"""Unit tests for the stored wake word sensitivities when Home Assistant changes the active wake words."""

from unittest.mock import MagicMock, patch

from linux_voice_assistant.models import AvailableWakeWord, WakeWordType
from tests.unit.conftest import make_satellite

OKAY_NABU = "okay_nabu"
HEY_JARVIS = "hey_jarvis"


def make_sat_with_okay_nabu_in_first_slot(tmp_path, first_sensitivity):
    sat = make_satellite(tmp_path)
    words = [
        AvailableWakeWord(file_id, WakeWordType.MICRO_WAKE_WORD, phrase, ["en"], tmp_path / f"{file_id}.json", probability_cutoff=cutoff)
        for phrase, file_id, cutoff in (("Okay Nabu", OKAY_NABU, 0.85), ("Hey Jarvis", HEY_JARVIS, 0.97))
    ]
    sat.state.available_wake_words = {word.id: word for word in words}
    sat.state.wake_words = {OKAY_NABU: MagicMock()}
    sat.state.active_wake_words = {OKAY_NABU}
    sat.state.preferences.active_wake_words = [OKAY_NABU, None]
    sat.state.preferences.wake_word_1_sensitivity = first_sensitivity
    return sat


def test_other_wake_word_in_slot_stores_its_cutoff(tmp_path):
    from aioesphomeapi.api_pb2 import VoiceAssistantSetConfiguration

    sat = make_sat_with_okay_nabu_in_first_slot(tmp_path, first_sensitivity=0.5)

    with patch.object(AvailableWakeWord, "load", return_value=MagicMock()):
        list(sat.handle_message(VoiceAssistantSetConfiguration(active_wake_words=[HEY_JARVIS])))

    assert sat.state.preferences.active_wake_words == [HEY_JARVIS, None]
    assert sat.state.preferences.wake_word_1_sensitivity == 0.97


def test_same_wake_word_keeps_its_stored_sensitivity(tmp_path):
    from aioesphomeapi.api_pb2 import VoiceAssistantSetConfiguration

    sat = make_sat_with_okay_nabu_in_first_slot(tmp_path, first_sensitivity=0.5)

    list(sat.handle_message(VoiceAssistantSetConfiguration(active_wake_words=[OKAY_NABU])))

    assert sat.state.preferences.active_wake_words == [OKAY_NABU, None]
    assert sat.state.preferences.wake_word_1_sensitivity == 0.5
