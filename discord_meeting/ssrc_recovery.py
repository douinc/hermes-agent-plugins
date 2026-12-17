"""Stop losing whole speakers when the bot reconnects mid-meeting.

Discord announces who an audio stream belongs to with a SPEAKING event, and it
only sends one when someone *starts* speaking while the bot is connected. If
the bot joins (or rejoins) a channel where people are already talking, their
SSRCs are never announced — their audio arrives unattributable and is dropped
on the floor. Someone already talking when the bot arrives can be missing from
the entire transcript, while whoever happens to leave and rejoin is recorded
normally.

hermes decides each packet's speaker on arrival (``voice/speaker.py``
``packet_speaker``): the SPEAKING mapping, else the sole other participant in
the channel. Deciding on arrival already credits audio to whoever was in the
room while it was spoken, not whoever is left when the buffer closes. What it
does not do is help an actual meeting — with three people in the room the
fallback never fires, even when two of them are already mapped.

Two changes here, both made at that per-packet decision:

* **Infer from the sole *unmapped* participant**, not the sole participant.
  With three people and two already mapped, the third is no longer a guess —
  it is the only source left. Every unmapped participant counts toward that,
  including bots and people outside the allow-list, because they are audio
  sources too; the answer is used only when that one participant is a human
  on the allow-list. Like hermes' own fallback, the result is per packet and
  never stored as a SPEAKING mapping, so a later SPEAKING event still wins and
  a buffer whose packets disagree is attributed to nobody.

* **Make the remaining losses loud.** When attribution genuinely is ambiguous
  the audio is still not attributed — guessing between three people would put
  words in someone's mouth, which is worse in a meeting record than a gap. But
  it now reports how much arrived that way and on which streams, instead of
  failing silently.
"""

from __future__ import annotations

import logging
import sys
import threading
import time

logger = logging.getLogger(__name__)

_APPLIED = False
_UNSUPPORTED = False
_LOCK = threading.Lock()
_unattributed: dict[int, int] = {}
_last_report = 0.0
_REPORT_EVERY_S = 60.0
# Discord sends one 20 ms Opus frame per RTP packet.
_FRAME_S = 0.02
_MARKER = "_discord_meeting_wrapped"


def _report_unattributed(ssrc: int) -> None:
    """Count a packet nobody could be credited with and warn periodically."""
    global _last_report
    now = time.time()
    with _LOCK:
        _unattributed[ssrc] = _unattributed.get(ssrc, 0) + 1
        if now - _last_report < _REPORT_EVERY_S:
            return
        _last_report = now
        summary = ", ".join(f"ssrc={s}×{n}" for s, n in sorted(_unattributed.items()))
        total = sum(_unattributed.values())
        _unattributed.clear()
    logger.warning(
        "discord_meeting: %d audio packet(s) (~%.1fs) arrived on streams Discord "
        "never announced, with more than one possible speaker in the room — "
        "not recorded unless a SPEAKING event names the speaker before the "
        "utterance ends (%s). Usually means the bot joined after they were "
        "already talking.",
        total, total * _FRAME_S, summary,
    )


def sole_unmapped_speaker(receiver) -> int:
    """User ID of the only participant no SPEAKING event has mapped, or 0.

    Reads the roster the same way hermes' ``sole_allowed_speaker`` does:
    ``voice_states`` (every connected user) must agree with ``members`` (which
    omits users without a cached Member), or the roster is mid-update.
    """
    vc = receiver._vc
    try:
        channel = vc.channel
        bot_id = vc.user.id if vc.user else 0
        present = {int(uid) for uid in channel.voice_states if int(uid) != bot_id}
        members = {m.id: m for m in channel.members if m.id != bot_id}
    except (AttributeError, TypeError, ValueError, RuntimeError):
        return 0
    if set(members) != present:
        return 0
    mapped = set(receiver._ssrc_to_user.values())
    unmapped = [uid for uid in members if uid not in mapped]
    if len(unmapped) != 1:
        return 0
    member = members[unmapped[0]]
    allowed = receiver._allowed_user_ids
    if getattr(member, "bot", False) or (allowed and str(member.id) not in allowed):
        return 0
    return member.id


def _note_recovered(receiver, ssrc: int, uid: int) -> None:
    """Log an inference once per stream and speaker, not once per packet."""
    inferred = receiver.__dict__.setdefault("_dm_inferred", {})
    if inferred.get(ssrc) == uid:
        return
    inferred[ssrc] = uid
    logger.info(
        "discord_meeting: recovered ssrc=%d -> user=%d (sole unmapped participant)",
        ssrc, uid,
    )


def _wrap(original):
    def packet_speaker(receiver, ssrc: int) -> int:
        uid = original(receiver, ssrc)
        if uid:
            return uid
        uid = sole_unmapped_speaker(receiver)
        if uid:
            _note_recovered(receiver, ssrc, uid)
        else:
            _report_unattributed(ssrc)
        return uid

    setattr(packet_speaker, _MARKER, True)
    return packet_speaker


def install() -> bool:
    """Wrap the receiver module's ``packet_speaker``. Returns True if applied.

    ``VoiceReceiver._on_packet`` calls ``packet_speaker`` through its module
    globals, so the wrapper goes on the module that defines the class the
    gateway actually holds.
    """
    global _APPLIED, _UNSUPPORTED
    if _APPLIED or _UNSUPPORTED:
        return _APPLIED

    from .patching import DISCORD_ADAPTER_MODULES, live_attr

    modules = {}
    for _module, cls in live_attr("VoiceReceiver", DISCORD_ADAPTER_MODULES):
        module = sys.modules.get(getattr(cls, "__module__", ""))
        if module is not None:
            modules[module.__name__] = module
    if not modules:
        return False

    for name, module in modules.items():
        original = getattr(module, "packet_speaker", None)
        if not callable(original):
            # Terminal: the boundary watcher retries install() every few
            # seconds, and this will not start existing on its own.
            _UNSUPPORTED = True
            logger.warning(
                "discord_meeting: %s has no packet_speaker() — this hermes "
                "version decides voice speakers differently, so SSRC recovery "
                "is off and unannounced speakers stay unattributed",
                name,
            )
            return False
        if not getattr(original, _MARKER, False):
            module.packet_speaker = _wrap(original)

    logger.info("discord_meeting: ssrc recovery patched on %s", ", ".join(sorted(modules)))
    _APPLIED = True
    return True
