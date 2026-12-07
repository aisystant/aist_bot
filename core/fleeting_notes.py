"""One way to save a fleeting note, whatever the user did to create it (WP-384).

A note can come from typed ".text" (and forwards), from a voice message or from a
Siri / iOS Shortcuts command. All three go through this module, so they check the
same things, write the same file, mark where the note came from and leave the same
trace for the platform. `write_note` picks the writer: the platform for chats switched on
(core.platform_notes, WP-262 F4), the bot's own GitHub client otherwise.

- notes_blocker(chat_id): the gate (access -> GitHub connected -> notes repo) as a status.
- write_note(...): write the note + trace + metric line; no gate.
- save_fleeting_note(...): gate + write, for callers without their own gate order (voice, Siri).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from dataclasses import dataclass
from enum import Enum
from uuid import uuid4

from core import platform_notes
from core.platform_notes import PlatformStatus

logger = logging.getLogger(__name__)

_TRACE_PAYLOAD_LIMIT = 65_536


class NoteSource(str, Enum):
    TEXT = "text"
    VOICE = "voice"
    SIRI = "siri"


# Shown in the note itself (the date line); typed notes stay unmarked, as before.
_SOURCE_LABELS: dict[NoteSource, str] = {
    NoteSource.VOICE: "голос",
    NoteSource.SIRI: "Siri",
}


class NoteStatus(Enum):
    SAVED = "saved"
    NO_ACCESS = "no_access"
    NO_GITHUB = "no_github"
    NO_REPO = "no_repo"
    RECONNECT = "reconnect"
    FAILED = "failed"
    # Platform writer only.
    UNSURE = "unsure"
    CONFLICT = "conflict"
    REMOVED = "removed"
    PLATFORM_OFF = "platform_off"
    SIGN_IN = "sign_in"


@dataclass(frozen=True)
class NoteOutcome:
    status: NoteStatus
    url: str | None = None
    repo: str | None = None
    undo_ref: str | None = None
    write_ref: dict | None = None
    reason: str | None = None


async def notes_blocker(telegram_user_id: int) -> NoteStatus | None:
    """Why the user cannot save notes right now, or None when they can."""
    from core.access import access_layer

    if not await access_layer.has_access(telegram_user_id, "notes"):
        return NoteStatus.NO_ACCESS
    # The platform checks its own repository access; the GitHub checks below run in
    # write_note if it turns out the bot has to write this note itself.
    if platform_notes.enabled_for(telegram_user_id):
        return None
    return await _github_blocker(telegram_user_id)


async def _github_blocker(telegram_user_id: int) -> NoteStatus | None:
    from clients.github_oauth import github_oauth

    if not await github_oauth.is_connected(telegram_user_id):
        return NoteStatus.NO_GITHUB
    if not await github_oauth.get_target_repo(telegram_user_id):
        return NoteStatus.NO_REPO
    return None


async def write_note(
    telegram_user_id: int,
    text: str,
    source: NoteSource = NoteSource.TEXT,
    *,
    message_id: int | None = None,
    operation_id: str | None = None,
    target=None,
    created_at=None,
    bind_block_hash=None,
    queue_retry: bool = True,
    request_id: str | None = None,
    via_platform: bool | None = None,
) -> NoteOutcome:
    """Write the note to the user's fleeting notes, leave the platform trace, log a metric.

    `via_platform` is given by a caller that has already pinned the route (voice); otherwise
    the chat list decides, and a person who never switched the platform on stays with the bot.
    """
    from clients.github_api import github_notes
    from clients.github_auth import GitHubAuthUnavailable

    started = time.monotonic()
    platform_operation = _platform_operation(
        telegram_user_id, text, source, message_id, operation_id, request_id
    )
    listed = platform_notes.enabled_for(telegram_user_id)
    pinned = via_platform is True
    if via_platform is None:
        via_platform = listed and platform_operation is not None
    if via_platform:
        outcome = await _write_via_platform(
            telegram_user_id, text, source, message_id, platform_operation
        )
        if outcome is None and pinned:
            # A pinned operation never changes writers, even if the setting is gone.
            outcome = NoteOutcome(NoteStatus.UNSURE, url=await _inbox_url(telegram_user_id))
        if outcome is not None:
            _log_metric(source, outcome.status, len(text), started)
            return outcome
    if listed:
        blocker = await _github_blocker(telegram_user_id)
        if blocker is not None:
            _log_metric(source, blocker, len(text), started)
            return NoteOutcome(blocker)
        # A queued retry could land after the person switches the platform on or off.
        queue_retry = False
    operation_id = operation_id or _shared_marker(telegram_user_id, platform_operation)

    async def after_attempt(result, attempt_started):
        _finish_note(
            telegram_user_id, text, source, message_id, result, attempt_started
        )

    async def can_retry():
        return await notes_blocker(telegram_user_id) is None

    try:
        result = await github_notes.append_note(
            telegram_user_id,
            text,
            _SOURCE_LABELS.get(source),
            operation_id=operation_id,
            target=target,
            created_at=created_at,
            bind_block_hash=bind_block_hash,
            after_attempt=after_attempt,
            can_retry=can_retry,
            queue_retry=queue_retry,
        )
    except GitHubAuthUnavailable as exc:
        logger.warning(
            "[fleeting_notes] auth unavailable for chat_id=%s: %s",
            telegram_user_id,
            exc,
        )
        outcome = NoteOutcome(NoteStatus.RECONNECT)
        _log_metric(source, outcome.status, len(text), started)
        return outcome
    return _finish_note(telegram_user_id, text, source, message_id, result, started)


def _platform_operation(
    telegram_user_id, text, source, message_id, operation_id, request_id
) -> str | None:
    """The id of this note for the platform: stable for the same message or request."""
    if source is NoteSource.VOICE:
        return operation_id
    if source is NoteSource.SIRI:
        if not request_id:
            return f"siri:{uuid4().hex}"
        # The words are part of the id: a Shortcut that always sends one request_id still
        # gets every different note written, while a resend of one note stays one note.
        return f"siri:{request_id}:{hashlib.sha256(text.encode()).hexdigest()[:8]}"
    if message_id is None:
        return None
    return platform_notes.telegram_operation_id(telegram_user_id, message_id)


def _shared_marker(telegram_user_id, platform_operation) -> str | None:
    """Marker for the bot's own writer, equal to the platform's one (None = a random one)."""
    from clients.gateway_mcp import gateway_mcp

    ory_id = gateway_mcp.known_ory_id(telegram_user_id)
    if not ory_id or not platform_operation:
        return None
    return platform_notes.marker_id(ory_id, platform_operation)


_PLATFORM_STATUSES = {
    PlatformStatus.SAVED: NoteStatus.SAVED,
    PlatformStatus.REMOVED: NoteStatus.REMOVED,
    PlatformStatus.UNSURE: NoteStatus.UNSURE,
    PlatformStatus.CONFLICT: NoteStatus.CONFLICT,
    PlatformStatus.NOT_SAVED: NoteStatus.FAILED,
    PlatformStatus.OFF: NoteStatus.PLATFORM_OFF,
    PlatformStatus.SIGN_IN: NoteStatus.SIGN_IN,
}


# Words already sent to the platform, by voice operation. A retry recognizes the speech again
# and may get other words, which the platform would refuse as a different note under one id.
# Memory only: no transcript is ever stored.
_sent_wordings: dict[str, str] = {}
_SENT_WORDINGS_LIMIT = 100


def _first_wording(operation_id: str, text: str) -> str:
    if operation_id not in _sent_wordings and len(_sent_wordings) >= _SENT_WORDINGS_LIMIT:
        _sent_wordings.pop(next(iter(_sent_wordings)))
    return _sent_wordings.setdefault(operation_id, text)


def platform_reply(outcome: NoteOutcome) -> str | None:
    """What to tell the person about a platform outcome other than "saved"; None otherwise."""
    where = f": {outcome.url}" if outcome.url else "."
    if outcome.status is NoteStatus.UNSURE:
        return f"Не уверен, записалась ли заметка. Проверьте ящик заметок{where}"
    if outcome.status is NoteStatus.CONFLICT:
        return (
            "Эта заметка уже отправлялась на запись другими словами. "
            f"Проверьте ящик заметок{where}"
        )
    if outcome.status is NoteStatus.REMOVED:
        return "Эта заметка уже была записана, потом её убрали из ящика."
    if outcome.status is NoteStatus.PLATFORM_OFF:
        return "Не записано: запись заметок через платформу выключена. Включить: /github"
    if outcome.status is NoteStatus.SIGN_IN:
        return (
            "Не записано: переподключите платформу (Настройки → Подключения → "
            "Aisystant MCP → Переподключить)."
        )
    if outcome.status is NoteStatus.FAILED:
        return outcome.reason
    return None


async def _write_via_platform(
    telegram_user_id, text, source, message_id, operation_id
) -> NoteOutcome | None:
    """None: the person never switched the platform on, so the bot writes the note itself."""
    if source is NoteSource.VOICE:
        text = _first_wording(operation_id, text)
    deadline_s = (
        platform_notes.SIRI_DEADLINE_S
        if source is NoteSource.SIRI
        else platform_notes.TELEGRAM_DEADLINE_S
    )
    result = await platform_notes.save(
        telegram_user_id, operation_id, text, _SOURCE_LABELS.get(source), deadline_s
    )
    if result.status is PlatformStatus.NOT_CONFIGURED:
        return None
    status = _PLATFORM_STATUSES[result.status]
    if status in (NoteStatus.UNSURE, NoteStatus.CONFLICT):
        return NoteOutcome(status, url=await _inbox_url(telegram_user_id))
    if status is not NoteStatus.SAVED:
        return NoteOutcome(status, reason=result.reason or "Платформа не записала заметку.")

    source_ref = {
        **platform_notes.note_location(result.url),
        "sha": result.sha,
        "operation_id": operation_id,
    }
    asyncio.create_task(
        capture_note_trace(
            telegram_user_id, text, message_id, source=source, source_ref=source_ref
        )
    )
    # Undo is offered for voice only; its operation id is short enough for a button.
    return NoteOutcome(
        status,
        url=result.url,
        repo=source_ref.get("repo"),
        undo_ref=f"3:{operation_id}" if source is NoteSource.VOICE else None,
    )


async def _inbox_url(telegram_user_id) -> str | None:
    """Where to look when the outcome is unknown: the inbox the bot knows."""
    from clients.github_api import github_notes

    target = await github_notes.resolve_target(telegram_user_id)
    if target is None:
        return None
    return f"https://github.com/{target.repo}/blob/{target.branch}/{target.path}"


def _finish_note(
    telegram_user_id, text, source, message_id, result, started
) -> NoteOutcome:
    """Common completion of an initial write and a queued retry, with the original source."""
    outcome = _saved_outcome(result) if result else NoteOutcome(NoteStatus.FAILED)

    _log_metric(source, outcome.status, len(text), started)
    if outcome.status is NoteStatus.SAVED:
        asyncio.create_task(
            capture_note_trace(
                telegram_user_id,
                text,
                message_id,
                source=source,
                source_ref=result,
            )
        )
    return outcome


async def save_fleeting_note(
    telegram_user_id: int,
    text: str,
    source: NoteSource,
    *,
    message_id: int | None = None,
    request_id: str | None = None,
) -> NoteOutcome:
    """Gate + write, for callers that need nothing between the two (Siri)."""
    started = time.monotonic()
    blocker = await notes_blocker(telegram_user_id)
    if blocker is not None:
        _log_metric(source, blocker, len(text), started)
        return NoteOutcome(blocker)
    return await write_note(
        telegram_user_id, text, source, message_id=message_id, request_id=request_id
    )


def _log_metric(
    source: NoteSource, status: NoteStatus, chars: int, started: float
) -> None:
    """One line per note attempt, to count notes by source and outcome."""
    logger.info(
        "[note-metric] source=%s outcome=%s chars=%d ms=%d",
        source.value,
        status.value,
        chars,
        (time.monotonic() - started) * 1000,
    )


def _saved_outcome(result: dict) -> NoteOutcome:
    from clients.github_api import NoteRef

    repo = result["repo"]
    branch = result.get("branch", "main")
    undo_ref = None
    if result.get("content_matches", True) and all(
        result.get(key) for key in ("operation_id", "block_hash", "target_hash")
    ):
        undo_ref = NoteRef(
            result["operation_id"], result["block_hash"], result["target_hash"]
        ).encode()
    return NoteOutcome(
        NoteStatus.SAVED,
        url=f"https://github.com/{repo}/blob/{branch}/{result['path']}",
        repo=repo,
        undo_ref=undo_ref,
        write_ref=result,
    )


# --- platform trace (WP-427, sensor bot_note) ---------------------------------


def build_note_payload(
    note_text: str, source: NoteSource, source_ref: dict | None
) -> dict:
    """Trace content respecting the 64 KiB limit: full text, or the reference only."""
    base: dict = {"source": source.value}
    if source_ref:
        base["source_ref"] = {
            "type": "github_blob",
            "repo": source_ref.get("repo"),
            "path": source_ref.get("path"),
            "sha": source_ref.get("sha"),
            "branch": source_ref.get("branch"),
            "line_start": source_ref.get("line_start"),
            "operation_id": source_ref.get("operation_id"),
        }

    if source_ref and (
        not source_ref.get("content_matches", True)
        or not source_ref.get("input_matches", True)
    ):
        return {**base, "text": None}
    candidate = {**base, "text": note_text}
    size = len(json.dumps(candidate, ensure_ascii=False).encode("utf-8"))
    if size <= _TRACE_PAYLOAD_LIMIT:
        return candidate

    logger.info(
        "bot_note payload oversized (%d bytes); falling back to reference-only for note",
        size,
    )
    return {**base, "text": None}


async def capture_note_trace(
    telegram_user_id: int,
    note_text: str,
    message_id: int | None,
    *,
    source: NoteSource = NoteSource.TEXT,
    source_ref: dict | None = None,
) -> None:
    """Best-effort fire-and-forget: record the saved note as a trace for the platform.

    A repeated operation keeps its external id. Two separate Siri notes have distinct
    operation ids even when their text and timestamp are identical.
    """
    try:
        from clients.gateway_mcp import gateway_mcp

        if not gateway_mcp.is_connected(telegram_user_id):
            logger.info(
                "capture_trace(bot_note) skipped: user %s not connected to Aisystant",
                telegram_user_id,
            )
            return

        operation_id = (source_ref or {}).get("operation_id")
        if operation_id:
            external_id = f"note_{operation_id}"
        elif message_id is not None:
            external_id = f"tg_note_{message_id}"
        else:
            external_id = f"{source.value}_note_{uuid4().hex}"

        await gateway_mcp.capture_trace(
            sensor_id="bot_note",
            event_type="note_created",
            content=build_note_payload(note_text, source, source_ref),
            telegram_user_id=telegram_user_id,
            external_id=external_id,
        )
    except Exception as exc:  # noqa: BLE001 — best-effort trace must not undo a saved note
        logger.warning(
            "capture_trace(bot_note) failed for user %s: %s",
            telegram_user_id,
            type(exc).__name__,
        )
