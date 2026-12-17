"""Make local speech-to-text fast enough to keep up with a meeting.

Two measured problems, both fixed here from plugin land rather than by editing
hermes core.

**1. The GPU is not being used at all.** ``ctranslate2.get_cuda_device_count()``
can return 0 on a host with a perfectly good NVIDIA GPU, so faster-whisper's
``device="auto", compute_type="auto"`` resolves to CPU + float32 — which is
what produced the "target device does not support efficient float16" warning.
On CPU the supported types are ``{float32, int8, int8_float32}``, and int8 is
measurably faster on the same audio:

    float32   10s audio → 10.0s
    int8      10s audio →  6.2s

Real CUDA would be a different order of magnitude, but that needs a ctranslate2
build with CUDA support for the host's architecture — out of scope for a plugin.

**2. Half-second blips get transcribed.** ``MIN_SPEECH_DURATION = 0.5`` sends
sub-second fragments to Whisper, and near-silence is exactly what makes it
hallucinate ("시청해주셔서 감사합니다", "자막 제공 …"). Raising the floor stops
those from being generated at all, which beats filtering them afterwards.
"""

from __future__ import annotations

import functools
import inspect
import logging
import os

logger = logging.getLogger(__name__)

_APPLIED = False
_LOADER_UNSUPPORTED = False
# install() is retried every few seconds until the adapter loads; a cause that
# will not go away (a missing module) is reported on the first try only.
_WARNED: set = set()


def _warn_once(key: str, msg: str, *args) -> None:
    if key in _WARNED:
        return
    _WARNED.add(key)
    logger.warning(msg, *args)


def _compute_type() -> str:
    return os.environ.get("HERMES_STT_COMPUTE_TYPE", "int8").strip()


def _device() -> str:
    return os.environ.get("HERMES_STT_DEVICE", "auto").strip()


def _min_speech() -> float:
    try:
        return float(os.environ.get("HERMES_DISCORD_MIN_SPEECH_S", "1.0"))
    except ValueError:
        return 1.0


def _patch_whisper_loader() -> bool:
    """Fill in ``auto`` so it does not settle on float32, inside hermes' loader.

    hermes calls the loader with ``device``/``compute_type`` from
    ``stt.local`` (``auto`` when unset), and with ``cpu``/``int8`` after a CUDA
    failure. Only an ``auto`` is replaced by the plugin's setting; a value the
    caller chose is passed through. Loading itself, including the CUDA → CPU
    fallback, stays hermes' own.
    """
    global _LOADER_UNSUPPORTED
    if _LOADER_UNSUPPORTED:
        return False
    try:
        from tools import transcription_tools as tt
    except Exception as exc:
        _warn_once("tuning", "discord_meeting: STT tuning unavailable: %s", exc)
        return False

    original = tt._load_local_whisper_model
    if getattr(original, "_discord_meeting_wrapped", False):
        return True
    try:
        signature = inspect.signature(original)
    except (TypeError, ValueError):
        signature = None
    if signature is None or not {"device", "compute_type"} <= set(signature.parameters):
        _LOADER_UNSUPPORTED = True
        logger.warning(
            "discord_meeting: hermes' whisper loader takes no device/compute_type "
            "— STT compute tuning off"
        )
        return False

    @functools.wraps(original)
    def _load(*args, **kwargs):
        bound = signature.bind(*args, **kwargs)
        bound.apply_defaults()
        requested = (bound.arguments["device"], bound.arguments["compute_type"])
        if requested[0] == "auto":
            bound.arguments["device"] = _device()
        if requested[1] == "auto":
            bound.arguments["compute_type"] = _compute_type()
        tuned = (bound.arguments["device"], bound.arguments["compute_type"])
        if tuned == requested:
            return original(*args, **kwargs)
        try:
            model = original(*bound.args, **bound.kwargs)
        except Exception as exc:
            # Never trade transcription for tuning.
            logger.warning(
                "discord_meeting: whisper load as %s/%s failed (%s) — retrying as %s/%s",
                *tuned, exc, *requested,
            )
            return original(*args, **kwargs)
        logger.info("discord_meeting: whisper loaded (device=%s compute=%s)", *tuned)
        return model

    _load._discord_meeting_wrapped = True
    tt._load_local_whisper_model = _load
    return True


def _patch_min_speech() -> bool:
    """Raise the floor on what counts as an utterance worth transcribing."""
    from .patching import DISCORD_ADAPTER_FILES, live_attr

    patched = 0
    for _module, cls in live_attr("VoiceReceiver", DISCORD_ADAPTER_FILES):
        before = cls.MIN_SPEECH_DURATION
        cls.MIN_SPEECH_DURATION = _min_speech()
        logger.info(
            "discord_meeting: MIN_SPEECH_DURATION %.2fs → %.2fs (%s)",
            before, cls.MIN_SPEECH_DURATION, _module.__name__,
        )
        patched += 1
    return patched > 0


def install() -> bool:
    """Apply the STT patches. Returns True only when they actually landed.

    Returning True unconditionally made this un-retryable: register() runs
    before the Discord adapter module is imported, so the VoiceReceiver patch
    silently found nothing and was never attempted again.
    """
    global _APPLIED
    if _APPLIED:
        return True
    loader = _patch_whisper_loader()
    min_speech = _patch_min_speech()
    _patch_utterance_logging()
    failure_log = _patch_stt_failure_logging()
    _APPLIED = bool(loader and min_speech and failure_log)
    return _APPLIED


def _patch_utterance_logging() -> bool:
    """Log every completed utterance before it reaches speech-to-text.

    ``_process_voice_input`` returns silently on four different paths (STT
    failure, empty transcript, hallucination match, exception), and
    ``check_silence`` drops unattributable buffers without a word, so "nothing
    was transcribed" and "nothing was ever captured" look identical in the log.
    This makes the capture stage itself visible: if these lines are absent, the
    audio never arrived; if they are present but no "Voice input from user"
    follows, speech-to-text is the problem.
    """
    from .patching import DISCORD_ADAPTER_FILES, live_attr

    patched = 0
    for _module, cls in live_attr("VoiceReceiver", DISCORD_ADAPTER_FILES):
        if getattr(cls.check_silence, "_discord_meeting_wrapped", False):
            patched += 1
            continue

        original = cls.check_silence

        def check_silence(self, __original=original):
            completed = __original(self)
            try:
                for user_id, pcm in completed or []:
                    # 16-bit stereo at 48 kHz — the receiver's native format.
                    seconds = len(pcm) / (48000 * 2 * 2)
                    logger.info(
                        "discord_meeting: utterance captured user=%s %.1fs (%d bytes)",
                        user_id, seconds, len(pcm),
                    )
            except Exception:
                pass
            return completed

        check_silence._discord_meeting_wrapped = True
        cls.check_silence = check_silence
        patched += 1
    return patched > 0


def _patch_stt_failure_logging() -> bool:
    """Say so when speech-to-text fails on a voice-channel utterance.

    ``_process_voice_input`` returns silently when ``transcribe_audio`` reports
    ``success: False``, so a backend that is missing, refusing, or timing out
    leaves only "utterance captured" lines behind — the same picture as a quiet
    room, until someone asks where the transcript went. The adapter imports
    ``transcribe_audio`` at call time, so wrapping the module attribute reaches
    it. Callers that pass ``source`` (voice mode, inbound voice notes) report
    their own failures and are left alone.
    """
    try:
        from tools import transcription_tools as tt
    except Exception as exc:
        _warn_once("failure_log", "discord_meeting: STT failure logging unavailable: %s", exc)
        return False

    original = tt.transcribe_audio
    if getattr(original, "_discord_meeting_wrapped", False):
        return True

    @functools.wraps(original)
    def transcribe_audio(file_path, *args, **kwargs):
        result = original(file_path, *args, **kwargs)
        try:
            source = kwargs.get("source", args[1] if len(args) > 1 else None)
            if source is None and isinstance(result, dict) and not result.get("success"):
                logger.warning(
                    "discord_meeting: speech-to-text failed for %s (provider=%s): %s",
                    os.path.basename(str(file_path)),
                    result.get("provider") or "unknown",
                    result.get("error") or "no error reported",
                )
        except Exception:
            pass
        return result

    transcribe_audio._discord_meeting_wrapped = True
    tt.transcribe_audio = transcribe_audio
    return True
