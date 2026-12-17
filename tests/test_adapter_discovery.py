"""Finding the Discord adapter the gateway runs, whatever name hermes imported it under.

Run from the repository root: ``python3 -m unittest discover -s tests``

hermes imports a directory plugin as ``hermes_plugins.<slug>``, with the slug
taken from the manifest key (``platforms/discord`` → ``platforms__discord``)
and a ``__home_<digest>`` suffix for a second profile; other modules import the
same file again as ``plugins.platforms.discord.adapter``. Each import is a
separate class. The stand-in adapter file here is loaded under those names.
"""

from __future__ import annotations

import gc
import importlib
import importlib.util
import logging
import os
import sys
import tempfile
import textwrap
import time
import types
import unittest
from unittest import mock

_ADAPTER_SOURCE = textwrap.dedent(
    """
    class VoiceReceiver:
        MIN_SPEECH_DURATION = 0.5

        def check_silence(self):
            return []


    class DiscordAdapter:
        def __init__(self, client=None):
            self._client = client

        async def connect(self):
            return True
    """
)

LIVE = "hermes_plugins.platforms__discord.adapter"
SECOND_PROFILE = "hermes_plugins.platforms__discord__home_0123456789ab.adapter"
PATH_STYLE = "plugins.platforms.discord.adapter"


class _Bot:
    def __init__(self):
        self.listeners = []

    def add_listener(self, func, name):
        self.listeners.append(name)


class _AdapterFiles(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = self._tmp.name
        self.adapter_file = self._write(root, "plugins/platforms/discord/adapter.py")
        self.other_file = self._write(root, "elsewhere/discord_platform/adapter.py")
        modules = mock.patch.dict(sys.modules)
        modules.start()
        self.addCleanup(modules.stop)
        from discord_meeting import patching

        self.patching = importlib.reload(patching)

    @staticmethod
    def _write(root, relpath):
        path = os.path.join(root, *relpath.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(_ADAPTER_SOURCE)
        return path

    @staticmethod
    def _load(name, path):
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        return module


class LiveAttr(_AdapterFiles):
    def test_finds_every_import_of_the_adapter_file(self):
        live = self._load(LIVE, self.adapter_file)
        second = self._load(SECOND_PROFILE, self.adapter_file)
        path_style = self._load(PATH_STYLE, self.adapter_file)
        found = self.patching.live_attr("DiscordAdapter", self.patching.DISCORD_ADAPTER_FILES)
        self.assertCountEqual(
            [cls for _m, cls in found],
            [live.DiscordAdapter, second.DiscordAdapter, path_style.DiscordAdapter],
        )

    def test_ignores_another_file_with_a_matching_name(self):
        self._load("hermes_plugins.discord_platform.adapter", self.other_file)
        with self.assertLogs("discord_meeting.patching", logging.WARNING):
            found = self.patching.live_attr("DiscordAdapter", self.patching.DISCORD_ADAPTER_FILES)
        self.assertEqual(found, [])


class AttachWatcher(_AdapterFiles):
    def setUp(self):
        super().setUp()
        # The watcher also retries the STT and SSRC patches; keep them off hermes.
        sys.modules["tools"] = None
        from discord_meeting import boundary, ssrc_recovery, stt_tuning

        for module in (stt_tuning, ssrc_recovery, boundary):
            importlib.reload(module)
        self.boundary = sys.modules["discord_meeting.boundary"]

    def test_attaches_to_the_instance_the_gateway_created(self):
        live = self._load(LIVE, self.adapter_file)
        self._load(PATH_STYLE, self.adapter_file)
        bot = _Bot()
        adapter = live.DiscordAdapter(bot)
        self.boundary.start_attach_watcher(interval=0.01, attempts=50)
        deadline = time.monotonic() + 5
        while not bot.listeners and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(bot.listeners, ["on_voice_state_update"])
        self.assertTrue(adapter._discord_meeting_attached)
        self.assertTrue(getattr(live.DiscordAdapter.connect, "_discord_meeting_wrapped", False))
        del adapter
        gc.collect()


class SttWarnings(unittest.TestCase):
    def setUp(self):
        modules = mock.patch.dict(sys.modules, {"tools": None})
        modules.start()
        self.addCleanup(modules.stop)
        from discord_meeting import stt_tuning

        self.stt = importlib.reload(stt_tuning)

    def test_unavailable_hermes_module_is_reported_once(self):
        with self.assertLogs("discord_meeting.stt_tuning", logging.WARNING) as logs:
            for _ in range(5):
                self.assertFalse(self.stt.install())
        tuning = [r for r in logs.output if "STT tuning unavailable" in r]
        failure = [r for r in logs.output if "STT failure logging unavailable" in r]
        self.assertEqual((len(tuning), len(failure)), (1, 1), logs.output)


if __name__ == "__main__":
    unittest.main()
