"""discord_meeting.stt_tuning's whisper loader patch, against a stand-in hermes.

Run from the repository root: ``python3 -m unittest discover -s tests``

The stand-in loader has the signature hermes v1.0.6 defines
(``speech/transcription/local.py``) and is called the way its transcriber
calls it, so no hermes install and no faster-whisper are needed.
"""

from __future__ import annotations

import importlib
import inspect
import os
import sys
import types
import unittest
from unittest import mock


def _hermes_loader(calls, fail_on=()):
    def _load_local_whisper_model(model_name: str, device: str = "auto", compute_type: str = "auto"):
        calls.append((model_name, device, compute_type))
        if (device, compute_type) in fail_on:
            raise ValueError(f"unsupported {device}/{compute_type}")
        return ("model", model_name, device, compute_type)

    return _load_local_whisper_model


class WhisperLoaderPatch(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.tt = types.ModuleType("tools.transcription_tools")
        self.tt._load_local_whisper_model = _hermes_loader(self.calls)
        tools = types.ModuleType("tools")
        tools.transcription_tools = self.tt
        patcher = mock.patch.dict(sys.modules, {
            "tools": tools,
            "tools.transcription_tools": self.tt,
            # The patch must not need faster-whisper: hermes' loader imports it.
            "faster_whisper": None,
        })
        patcher.start()
        self.addCleanup(patcher.stop)
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("HERMES_STT_COMPUTE_TYPE", None)
        os.environ.pop("HERMES_STT_DEVICE", None)
        self.stt = importlib.reload(importlib.import_module("discord_meeting.stt_tuning"))

    def _patch(self):
        self.assertTrue(self.stt._patch_whisper_loader())
        return self.tt._load_local_whisper_model

    def test_accepts_the_transcriber_call(self):
        load = self._patch()
        # speech/transcription/transcriber.py:_get_or_load_local_model
        model = load("large-v3", device="auto", compute_type="auto")
        self.assertEqual(model, ("model", "large-v3", "auto", "int8"))
        self.assertEqual(self.calls, [("large-v3", "auto", "int8")])

    def test_cpu_fallback_call_passes_through(self):
        load = self._patch()
        # speech/transcription/transcriber.py:_replace_cached_model_on_cpu
        load("large-v3", device="cpu", compute_type="int8")
        self.assertEqual(self.calls, [("large-v3", "cpu", "int8")])

    def test_configured_values_win(self):
        load = self._patch()
        load("base", device="cuda", compute_type="float16")
        self.assertEqual(self.calls, [("base", "cuda", "float16")])

    def test_positional_and_default_calls(self):
        load = self._patch()
        load("base", "cpu")
        load("base")
        self.assertEqual(self.calls, [("base", "cpu", "int8"), ("base", "auto", "int8")])

    def test_env_settings_fill_auto(self):
        os.environ["HERMES_STT_COMPUTE_TYPE"] = "int8_float32"
        os.environ["HERMES_STT_DEVICE"] = "cpu"
        load = self._patch()
        load("base", device="auto", compute_type="auto")
        self.assertEqual(self.calls, [("base", "cpu", "int8_float32")])

    def test_tuned_failure_retries_with_requested_values(self):
        self.tt._load_local_whisper_model = _hermes_loader(self.calls, fail_on={("auto", "int8")})
        load = self._patch()
        model = load("base", device="auto", compute_type="auto")
        self.assertEqual(model, ("model", "base", "auto", "auto"))
        self.assertEqual(self.calls, [("base", "auto", "int8"), ("base", "auto", "auto")])

    def test_untuned_failure_propagates(self):
        self.tt._load_local_whisper_model = _hermes_loader(self.calls, fail_on={("cpu", "int8")})
        load = self._patch()
        with self.assertRaises(ValueError):
            load("base", device="cpu", compute_type="int8")
        self.assertEqual(self.calls, [("base", "cpu", "int8")])

    def test_signature_matches_hermes(self):
        original = self.tt._load_local_whisper_model
        load = self._patch()
        self.assertEqual(inspect.signature(load), inspect.signature(original))

    def test_wraps_once(self):
        self._patch()
        load = self._patch()
        load("base", device="auto", compute_type="auto")
        self.assertEqual(len(self.calls), 1)

    def test_loader_without_device_args_is_left_alone(self):
        def legacy(model_name):
            return model_name

        self.tt._load_local_whisper_model = legacy
        self.assertFalse(self.stt._patch_whisper_loader())
        self.assertIs(self.tt._load_local_whisper_model, legacy)


if __name__ == "__main__":
    unittest.main()
