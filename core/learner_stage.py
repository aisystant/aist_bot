"""Learner-role stage on profile screens: one order of sources.

Screens /twin, /me, «Мои данные» and the twin connection in settings show the stage the same way:

0. the platform's answer (learning-context-service get_my_stage, WP-602 Ф14.1, pilot 05.12.2026):
   the stage lives in one place, the stage journal, with its date and who assigned it — the
   calculation or a mentor, or a stage transferred once from the LMS (shown as such, pilot
   05.12, variant A); without a journal row, the latest self-assessment (at most 4).
   When the platform answers, it is the only source: «unknown» means no stage on the screen.
1. without a platform answer (no gateway token, the call failed) — the previous order
   (WP-417 Ф8, pilot 18.11.2026, option 1A): the Profiler's nightly stage
   `3_derived.3_4_qualification.stage`;
2. if it is empty — the stage of the latest self-assessment from /diagnose (`learning.cp_assessments`),
   labelled as a self-assessment with its date. An expired assessment is not shown; one without
   `valid_until` counts only within CP_TTL_DAYS of `assessed_at`, the term new assessments get;
3. otherwise no stage. The legacy profile field `stage` is never shown.

From «Работник» up a person has a qualification and no stage (core/qualification.py), so no stage
and no platform or database read for them.
"""

import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from core.qualification import qualified_level
from db.queries.cp_assessment import CP_TTL_DAYS, STAGE_NAMES
from i18n import t

logger = logging.getLogger(__name__)

_MOSCOW = ZoneInfo("Europe/Moscow")

# Platform statuses (get_my_stage) → the label key after the stage; self_assessment keeps
# the existing «самооценка по диагностике от …» label.
_ASSIGNED_LABELS = {
    "calculated": "twin.stage_assigned_calculated",
    "mentor": "twin.stage_assigned_mentor",
    "lms_transfer": "twin.stage_lms_transfer",
}
_PLATFORM_STATUSES = {*_ASSIGNED_LABELS, "self_assessment", "unknown"}


@dataclass(frozen=True)
class StageSources:
    """What a profile screen reads besides the twin: the platform's answer, else the self-assessment."""
    platform: Optional[dict] = None
    self_assessment: Optional[dict] = None


def _derived_stage(derived: Optional[dict]):
    return ((derived or {}).get("3_4_qualification") or {}).get("stage")


def learner_stage(derived: Optional[dict], degree: Optional[dict], sources: Optional[StageSources],
                  now: datetime) -> Optional[dict]:
    """{"stage": int, "assessed_on": date | None, "assigned": str | None} for the screen, or None.

    `derived` is the twin's 3_derived group, `degree` the qualification record
    (core.qualification.degree_from_profile). `assigned` is "calculated" or "mentor" for a stage
    the platform assigned; `assessed_on` (Moscow date) is set for an assigned stage and for a
    self-assessment.
    """
    if qualified_level(degree):
        return None
    sources = sources or StageSources()
    if sources.platform is not None:
        return _from_platform(sources.platform)
    stage = _derived_stage(derived)
    if stage is not None:
        return {"stage": stage, "assessed_on": None, "assigned": None}
    return _from_self_assessment(sources.self_assessment, now)


def _moscow_date(value) -> Optional[date]:
    try:
        moment = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is None:  # TIMESTAMPTZ always has a zone; a bare value is UTC
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(_MOSCOW).date()


def _from_platform(answer: dict) -> Optional[dict]:
    status = answer.get("status")
    stage = answer.get("stage")
    if status == "unknown" or not isinstance(stage, int):
        return None
    return {
        "stage": stage,
        "assessed_on": _moscow_date(answer.get("as_of")),
        "assigned": status if status in _ASSIGNED_LABELS else None,
    }


def _from_self_assessment(assessment: Optional[dict], now: datetime) -> Optional[dict]:
    if not assessment or not isinstance(assessment.get("stage"), int):
        return None
    try:
        assessed_at = datetime.fromisoformat(str(assessment["assessed_at"]))
    except (KeyError, TypeError, ValueError):
        return None
    if assessed_at.tzinfo is None:  # TIMESTAMPTZ always has a zone; a bare value is UTC
        assessed_at = assessed_at.replace(tzinfo=timezone.utc)
    if not assessment.get("valid_until") and now - assessed_at > timedelta(days=CP_TTL_DAYS):
        return None
    return {"stage": assessment["stage"], "assessed_on": assessed_at.astimezone(_MOSCOW).date(),
            "assigned": None}


def stage_text(info: dict, lang: str) -> str:
    """«Систематический (3/5)», plus who assigned it and when, or «— самооценка по диагностике от …»."""
    names = STAGE_NAMES.get(lang) or STAGE_NAMES["ru"]
    text = f"{names.get(info['stage'], '?')} ({info['stage']}/5)"
    assessed_on: Optional[date] = info.get("assessed_on")
    if assessed_on is None:
        return text
    key = _ASSIGNED_LABELS.get(info.get("assigned"), "twin.stage_self_assessed")
    return text + f" — {t(key, lang, date=assessed_on.strftime('%d.%m.%Y'))}"


async def load_platform_stage(chat_id: int) -> Optional[dict]:
    """The platform's answer, or None when it is unavailable or malformed (screen falls back)."""
    from clients.gateway_mcp import gateway_mcp

    try:
        answer = await gateway_mcp.get_my_stage(chat_id)
    except Exception as e:
        logger.warning("[learner_stage] platform stage call failed (chat=%s): %r", chat_id, e)
        return None
    if not isinstance(answer, dict) or answer.get("status") not in _PLATFORM_STATUSES:
        if answer is not None:
            logger.warning("[learner_stage] unexpected platform stage answer (chat=%s): %r", chat_id, answer)
        return None
    return answer


async def load_higher_assigned_stage(chat_id: int, self_stage) -> Optional[dict]:
    """The stage the platform or a mentor assigned, when it is above the self-assessment; None otherwise.

    The larger of the two is counted, as in the /diagnose result (learning-context-service).
    """
    if not isinstance(self_stage, int):
        return None
    info = _from_platform(await load_platform_stage(chat_id) or {})
    return info if info and info["assigned"] and info["stage"] > self_stage else None


async def load_self_assessment(derived: Optional[dict], degree: Optional[dict], chat_id: int) -> Optional[dict]:
    """Latest unexpired self-assessment, read only when the screen will use it; None otherwise.

    Best effort: a failed read leaves the screen without a stage instead of breaking it.
    """
    if qualified_level(degree) or _derived_stage(derived) is not None:
        return None
    from db.queries.cp_assessment import get_latest_cp_assessment
    from helpers.dual_write import resolve_ory_id_from_chat

    try:
        account_id = await resolve_ory_id_from_chat(chat_id)
        if not account_id:
            return None
        return await get_latest_cp_assessment(account_id)
    except Exception as e:
        logger.warning("[learner_stage] self-assessment read failed (chat=%s): %r", chat_id, e)
        return None


async def load_stage_sources(derived: Optional[dict], degree: Optional[dict], chat_id: int) -> StageSources:
    """Platform answer first; the self-assessment is read only when the platform is unavailable."""
    if qualified_level(degree):
        return StageSources()
    platform = await load_platform_stage(chat_id)
    if platform is not None:
        return StageSources(platform=platform)
    return StageSources(self_assessment=await load_self_assessment(derived, degree, chat_id))
