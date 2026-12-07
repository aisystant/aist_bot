"""Fleeting notes written by the platform instead of the bot (WP-262 F4 stage 2).

The bot is only a window here: it passes the text with a stable operation id and shows the
outcome. The note format, the file, retries after a lost answer and undo live in the platform
(gateway tools personal_write mode "note"/"note_undo" and personal_note_inbox).
Switched on per chat by NOTES_PLATFORM_CHAT_IDS; empty means nobody.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from dataclasses import dataclass
from enum import Enum
from urllib.parse import unquote, urlsplit

from config.settings import BOT_TOKEN, NOTES_PLATFORM_CHAT_IDS

logger = logging.getLogger(__name__)

TELEGRAM_DEADLINE_S = 45
SIRI_DEADLINE_S = 20
_ATTEMPT_TIMEOUT_S = 20
_MAX_ATTEMPTS = 3
_REPEAT_DELAY_S = 3

# Platform outcomes under which this note was not written and never will be by itself.
_REFUSED_FOR_GOOD = frozenset({"failed", "invalid_request", "scope_denied", "retry_window_expired"})
# Not written either, but the operation stays open: an earlier request still on its way may
# write it later, so after a lost answer these prove nothing.
_REFUSED_FOR_NOW = frozenset({"no_access", "github_unavailable", "inbox_too_large"})


class PlatformStatus(Enum):
    SAVED = "saved"
    REMOVED = "removed"  # written, then taken out of the inbox
    UNSURE = "unsure"  # may or may not be written: never send it again as a new note
    NOT_SAVED = "not_saved"
    CONFLICT = "conflict"  # this id was already used for other words
    OFF = "off"  # the person switched platform writing off
    SIGN_IN = "sign_in"
    NOT_CONFIGURED = "not_configured"  # never switched on: the bot writes as before


@dataclass(frozen=True)
class PlatformResult:
    status: PlatformStatus
    url: str | None = None
    sha: str | None = None
    reason: str | None = None


def _parse_chat_ids(raw: str) -> frozenset[int]:
    chat_ids = set()
    for item in (raw or "").split(","):
        item = item.strip()
        if not item:
            continue
        try:
            chat_ids.add(int(item))
        except ValueError:
            logger.warning("[platform_notes] NOTES_PLATFORM_CHAT_IDS: skipped non-numeric item")
    return frozenset(chat_ids)


_CHAT_IDS = _parse_chat_ids(NOTES_PLATFORM_CHAT_IDS)


# Operations sent without a known outcome: a later refusal of the same operation must not turn
# into "not written". Marked before the request leaves, so a cancelled task is remembered too.
# Memory only, oldest dropped first.
_unsettled: dict[str, None] = {}
_UNSETTLED_LIMIT = 200


def _mark_unsettled(operation_id: str) -> None:
    if operation_id not in _unsettled and len(_unsettled) >= _UNSETTLED_LIMIT:
        _unsettled.pop(next(iter(_unsettled)))
    _unsettled[operation_id] = None


def _settle(operation_id: str, result: PlatformResult) -> PlatformResult:
    if result.status is not PlatformStatus.UNSURE:
        _unsettled.pop(operation_id, None)
    return result


def enabled_for(chat_id: int) -> bool:
    return chat_id in _CHAT_IDS


def telegram_operation_id(chat_id: int, message_id: int) -> str:
    """The same Telegram message always gives the same id, across restarts and redeliveries."""
    bot_id = (BOT_TOKEN or "").split(":", 1)[0]
    return f"tg:{bot_id}:{chat_id}:{message_id}"


def marker_id(ory_id: str, operation_id: str) -> str:
    """The marker the platform puts around this operation's note (knowledge-mcp noteMarkerId).

    The bot's own writer uses it too, so one message never lands twice, whichever of the two
    writers gets a redelivery.
    """
    return hashlib.sha256(f"{ory_id}\n{operation_id}".encode()).hexdigest()[:32]


async def save(
    chat_id: int, operation_id: str, text: str, source_label: str | None, deadline_s: float
) -> PlatformResult:
    """Send one note. Repeats keep the id and the text, so they can never write twice."""
    from clients.gateway_mcp import gateway_mcp

    arguments = {"mode": "note", "operation_id": operation_id, "text": text}
    if source_label:
        arguments["source_label"] = source_label
    deadline = time.monotonic() + deadline_s
    may_be_written = operation_id in _unsettled
    for _ in range(_MAX_ATTEMPTS):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        _mark_unsettled(operation_id)
        transport, answer = await gateway_mcp.note_tool(
            "personal_write", arguments, chat_id, timeout=min(_ATTEMPT_TIMEOUT_S, remaining)
        )
        result = _write_result(transport, answer, may_be_written)
        if result is not None:
            return _settle(operation_id, result)
        may_be_written = True
        await asyncio.sleep(_REPEAT_DELAY_S)
    return PlatformResult(PlatformStatus.UNSURE)


def _write_result(transport: str, answer: dict, may_be_written: bool) -> PlatformResult | None:
    """The final result of one attempt, or None when asking again with the same id may settle it."""
    if transport == "unknown":
        return None
    if transport != "ok":
        # An earlier attempt with a lost answer outweighs a later refusal to even try.
        if may_be_written:
            return PlatformResult(PlatformStatus.UNSURE)
        return _not_sent_result(transport)
    outcome = answer.get("outcome")
    if outcome in ("in_progress", "unknown"):
        return None
    if outcome == "done" and not answer.get("removed_after_write"):
        return PlatformResult(PlatformStatus.SAVED, url=answer.get("url"), sha=answer.get("sha"))
    if outcome in ("done", "undone"):
        return PlatformResult(PlatformStatus.REMOVED)
    if outcome == "consent_revoked":
        return PlatformResult(PlatformStatus.OFF)
    if outcome == "not_configured" and not may_be_written:
        return PlatformResult(PlatformStatus.NOT_CONFIGURED)
    if outcome == "operation_conflict":
        return PlatformResult(PlatformStatus.CONFLICT)
    if outcome in _REFUSED_FOR_GOOD or (outcome in _REFUSED_FOR_NOW and not may_be_written):
        return PlatformResult(PlatformStatus.NOT_SAVED, reason=answer.get("message"))
    return PlatformResult(PlatformStatus.UNSURE)


def _not_sent_result(transport: str) -> PlatformResult:
    if transport == "no_pass":
        return PlatformResult(PlatformStatus.SIGN_IN)
    reasons = {
        "no_subscription": "Нужна действующая подписка.",
        "unavailable": "Платформа сейчас недоступна, повторите позже.",
    }
    return PlatformResult(
        PlatformStatus.NOT_SAVED, reason=reasons.get(transport, "Платформа отклонила запрос.")
    )


def note_location(url: str | None) -> dict:
    """Repository, branch and path of a GitHub blob link returned by the platform."""
    parts = urlsplit(url or "").path.split("/", 5)
    if len(parts) < 6 or parts[3] != "blob":
        return {}
    _, owner, repo, _, branch, path = parts
    return {"repo": f"{owner}/{repo}", "branch": unquote(branch), "path": unquote(path)}


async def undo(chat_id: int, operation_id: str) -> str:
    """"undone", "not_found", "edited" or "failed" (the button stays for another try)."""
    from clients.gateway_mcp import gateway_mcp

    transport, answer = await gateway_mcp.note_tool(
        "personal_write",
        {"mode": "note_undo", "operation_id": operation_id},
        chat_id,
        timeout=_ATTEMPT_TIMEOUT_S,
    )
    outcome = answer.get("outcome") if transport == "ok" else None
    return outcome if outcome in ("undone", "not_found", "edited") else "failed"


async def inbox(chat_id: int) -> dict | None:
    """The stored inbox setting; None when the platform could not be asked."""
    from clients.gateway_mcp import gateway_mcp

    transport, answer = await gateway_mcp.note_tool(
        "personal_note_inbox", {"action": "get"}, chat_id, timeout=_ATTEMPT_TIMEOUT_S
    )
    return answer if transport == "ok" and "configured" in answer else None


_NOT_ENABLED_REASONS = {
    "no_pass": "нужно переподключить платформу (Настройки → Подключения)",
    "no_subscription": "нужна действующая подписка",
    "unavailable": "платформа сейчас недоступна",
    "unknown": "платформа не ответила",
}


_FAILED_CHECKS = {
    "source_connected": "репозиторий не подключён к платформе",
    "write_access": "у платформы нет права записи в репозиторий",
    "repository_matches": "платформа видит под этим именем другой репозиторий",
    "branch_matches": "ветка бота не совпадает с основной веткой репозитория",
    "path_matches": "платформа писала бы в другой файл",
}


async def enable(chat_id: int, repo: str, branch: str, path: str) -> str | None:
    """Switch platform writing on for the inbox the bot uses now. None on success, else why not.

    The platform saves the setting only after confirming it would write to this very
    repository, branch and file, so a failed attempt leaves the person where they were.
    """
    from clients.gateway_mcp import gateway_mcp

    reason = "репозиторий не подключён к платформе"
    # A personal source is named after the repository, a team source "owner/repository".
    for source in (repo.rsplit("/", 1)[-1], repo):
        transport, answer = await gateway_mcp.note_tool(
            "personal_note_inbox",
            {
                "action": "set", "source": source, "path": path, "enabled": True,
                "expected_repository": repo, "expected_branch": branch, "expected_path": path,
            },
            chat_id,
            timeout=_ATTEMPT_TIMEOUT_S,
        )
        if transport == "ok" and answer.get("outcome") == "ok":
            return None
        if transport == "ok":
            checks = answer.get("checks") or {}
            failed = [text for key, text in _FAILED_CHECKS.items() if checks.get(key) is False]
            reason = "; ".join(failed) or reason
        elif transport != "refused":
            return _NOT_ENABLED_REASONS[transport]
    return reason


async def disable(chat_id: int) -> bool:
    current = await inbox(chat_id)
    if current is None:
        return False
    if not current.get("configured"):
        return True
    from clients.gateway_mcp import gateway_mcp

    transport, answer = await gateway_mcp.note_tool(
        "personal_note_inbox",
        {"action": "set", "source": current["source"], "path": current["path"], "enabled": False},
        chat_id,
        timeout=_ATTEMPT_TIMEOUT_S,
    )
    return transport == "ok" and answer.get("outcome") == "ok"
