"""
What the plan screens show: day plan, week plan, week report (WP-262 F4).

The only place that decides where a plan comes from: the platform reads the plan live through
the gateway (personal_day_plan, personal_week_plan). It finds the governance repository, knows
where plans live and which one is the latest; the bot keeps no GitHub token or file layout for it.

The kill switch PLANS_VIA_GATEWAY and the old direct GitHub read (clients/github_strategy.py)
were removed once the gateway path had run a day in the production bot (WP-262 F4, step 2,
peer session 2026-12-06-01).
"""

import html
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Optional
from zoneinfo import ZoneInfo

from i18n import t

logger = logging.getLogger(__name__)

PLAN_DAY = "day"
PLAN_WEEK = "week"
PLAN_REPORT = "report"
PLAN_KINDS = (PLAN_DAY, PLAN_WEEK, PLAN_REPORT)

_NOT_FOUND_KEYS = {PLAN_DAY: 'plans.not_found_day', PLAN_WEEK: 'plans.not_found_week', PLAN_REPORT: 'plans.not_found_report'}


@dataclass
class PlanView:
    """A plan to show (content is the plan's Markdown) or an explanation why there is none."""
    content: Optional[str] = None
    # Plain text shown above the plan (already HTML-escaped), e.g. which day was taken.
    note: Optional[str] = None
    # Shown instead of a plan (already HTML-escaped).
    message: Optional[str] = None
    # The day plan of the person's Monday is missing: the caller offers the week plan instead.
    monday: bool = False


async def plan_view(chat_id: int, kind: str, lang: str) -> PlanView:
    if kind not in PLAN_KINDS:
        raise ValueError(f"unknown plan kind: {kind}")
    view = await _gateway_plan_view(chat_id, kind, lang)
    logger.info(f"[plan_view] kind={kind} via=gateway shown={view.content is not None}")
    return view


# --- through the platform ---

async def _person_today(chat_id: int) -> Optional[str]:
    """The person's own date (YYYY-MM-DD) from the time zone in the platform profile, or None
    when the zone is not set or cannot be read: then no date is guessed."""
    from clients.gateway_mcp import gateway_mcp, TIME_ZONE_SET
    outcome, zone = await gateway_mcp.person_time_zone(chat_id)
    if outcome != TIME_ZONE_SET:
        return None
    try:
        return datetime.now(ZoneInfo(zone)).date().isoformat()
    except (KeyError, ValueError) as error:
        logger.warning(f"[plan_view] unusable time zone from the profile: {error}")
        return None


def _is_monday(date: str) -> bool:
    return datetime.fromisoformat(date).weekday() == 0


def _refusal(outcome: str, payload: dict, kind: str, lang: str, today: Optional[str]) -> PlanView:
    from clients.gateway_mcp import (
        PLAN_AMBIGUOUS, PLAN_MISSING, PLAN_NO_SIGNIN, PLAN_NO_SUBSCRIPTION, PLAN_REPO_ACCESS, PLAN_REPO_NOT_FOUND,
    )
    logger.info(f"[plan_view] kind={kind} gateway outcome={outcome}")
    if outcome == PLAN_NO_SIGNIN:
        return PlanView(message=html.escape(t('plans.need_signin', lang)))
    if outcome == PLAN_NO_SUBSCRIPTION:
        return PlanView(message=html.escape(t('plans.need_subscription', lang)))
    if outcome == PLAN_REPO_ACCESS:
        return PlanView(message=html.escape(t('plans.repo_access', lang)))
    if outcome == PLAN_REPO_NOT_FOUND:
        return PlanView(message=html.escape(t('plans.repo_not_found', lang)))
    if outcome == PLAN_AMBIGUOUS:
        sources = ", ".join(str(source) for source in payload.get("sources") or [])
        return PlanView(message=html.escape(t('plans.repo_ambiguous', lang, sources=sources)))
    if outcome == PLAN_MISSING:
        if kind == PLAN_DAY and today:
            return PlanView(message=html.escape(t('plans.not_found_day_date', lang, date=today)), monday=_is_monday(today))
        return PlanView(message=html.escape(t(_NOT_FOUND_KEYS[kind], lang)))
    return PlanView(message=html.escape(t('plans.unavailable', lang)))


async def _gateway_plan_view(chat_id: int, kind: str, lang: str) -> PlanView:
    from clients.gateway_mcp import gateway_mcp, PLAN_OK
    if kind != PLAN_DAY:
        outcome, payload = await gateway_mcp.personal_week_plan(chat_id, "plan" if kind == PLAN_WEEK else "report")
        if outcome != PLAN_OK:
            return _refusal(outcome, payload, kind, lang, None)
        notes = [t('plans.truncated', lang)] if payload.get("truncated") else []
        return PlanView(content=payload["content"], note=html.escape("\n".join(notes)) if notes else None)

    today = await _person_today(chat_id)
    outcome, payload = await gateway_mcp.personal_day_plan(chat_id, date=today)
    if outcome != PLAN_OK:
        return _refusal(outcome, payload, kind, lang, today)
    notes = []
    if today is None:
        plan_date = str(payload.get("date") or "")
        notes.append(t('plans.tz_unset_latest', lang, date=plan_date))
        if plan_date and plan_date > str(payload.get("today_utc") or ""):
            notes.append(t('plans.tz_unset_future', lang, date=plan_date))
    if payload.get("day_closed"):
        notes.append(t('plans.day_closed', lang))
    if payload.get("truncated"):
        notes.append(t('plans.truncated', lang))
    return PlanView(content=payload["content"], note=html.escape("\n".join(notes)) if notes else None)
