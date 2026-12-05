"""Stage of the learner role on profile screens.

Platform answer first (WP-602 Ф14.1, pilot 05.12.2026); without it the previous order
(WP-417 Ф8, pilot 18.11.2026, option 1A).
"""

from datetime import date, datetime, timedelta, timezone

from core.learner_stage import StageSources, learner_stage, stage_text

NOW = datetime(2026, 11, 18, 12, 0, tzinfo=timezone.utc)
LEARNER = {"level": "Ученик", "numeric": 10}
REFORMER = {"level": "Реформатор", "numeric": 60}


def _derived(stage):
    return {"3_4_qualification": {"stage": stage}}


def _assessment(stage=3, days_ago=10, valid_until="2027-01-01T00:00:00+00:00"):
    return StageSources(self_assessment={"stage": stage, "assessed_at": (NOW - timedelta(days=days_ago)).isoformat(),
                                         "valid_until": valid_until})


def _platform(status, stage, as_of="2026-12-01T03:36:00Z"):
    return StageSources(platform={"status": status, "stage": stage, "as_of": as_of,
                                  "assigned_by": None, "missing": [], "next_step": None})


# ── Without a platform answer: the previous order (WP-417 Ф8 1A) ──

def test_nightly_stage_comes_first_even_with_a_newer_self_assessment():
    assert learner_stage(_derived(2), LEARNER, _assessment(stage=4, days_ago=1), NOW) == {
        "stage": 2, "assessed_on": None, "assigned": None}


def test_self_assessment_fills_an_empty_nightly_stage_with_its_moscow_date():
    late_evening_utc = StageSources(self_assessment={"stage": 3, "assessed_at": "2026-11-10T22:30:00+00:00",
                                                     "valid_until": None})
    assert learner_stage({}, LEARNER, late_evening_utc, NOW) == {
        "stage": 3, "assessed_on": date(2026, 11, 11), "assigned": None}


def test_self_assessment_without_valid_until_counts_only_within_ttl():
    assert learner_stage({}, None, _assessment(days_ago=179, valid_until=None), NOW)["stage"] == 3
    assert learner_stage({}, None, _assessment(days_ago=181, valid_until=None), NOW) is None


def test_no_stage_for_qualified_people_and_without_sources():
    assert learner_stage(_derived(2), REFORMER, _assessment(), NOW) is None
    assert learner_stage(_derived(2), REFORMER, _platform("calculated", 3), NOW) is None
    assert learner_stage({}, LEARNER, None, NOW) is None
    assert learner_stage({}, LEARNER, StageSources(self_assessment={"stage": 3, "assessed_at": "not a date"}),
                         NOW) is None


def test_stage_zero_from_the_nightly_run_is_a_stage_not_a_gap():
    assert learner_stage(_derived(0), LEARNER, _assessment(), NOW) == {
        "stage": 0, "assessed_on": None, "assigned": None}


# ── Platform answer (WP-602 Ф14.1): the only source when present ──

def test_platform_stage_wins_over_the_nightly_twin_stage():
    assert learner_stage(_derived(2), LEARNER, _platform("calculated", 3), NOW) == {
        "stage": 3, "assessed_on": date(2026, 12, 1), "assigned": "calculated"}


def test_platform_mentor_stage_is_marked_as_mentor():
    assert learner_stage({}, LEARNER, _platform("mentor", 4), NOW)["assigned"] == "mentor"


def test_platform_self_assessment_is_a_self_assessment():
    assert learner_stage({}, LEARNER, _platform("self_assessment", 4, "2026-11-10T22:30:00+00:00"), NOW) == {
        "stage": 4, "assessed_on": date(2026, 11, 11), "assigned": None}


def test_platform_lms_transfer_is_shown_as_transferred():
    info = learner_stage({}, LEARNER, _platform("lms_transfer", 2, "2026-06-11T09:00:00+00:00"), NOW)
    assert info == {"stage": 2, "assessed_on": date(2026, 6, 11), "assigned": "lms_transfer"}
    assert stage_text(info, "ru") == "Практикующий (2/5) — перенесена из LMS 11.06.2026"


def test_platform_unknown_means_no_stage_even_with_a_twin_stage():
    assert learner_stage(_derived(2), LEARNER, _platform("unknown", None, None), NOW) is None


def test_stage_text_marks_who_assigned_and_the_self_assessment():
    assert stage_text({"stage": 3, "assessed_on": None}, "ru") == "Систематический (3/5)"
    assert stage_text({"stage": 3, "assessed_on": date(2026, 11, 11)}, "ru") == (
        "Систематический (3/5) — самооценка по диагностике от 11.11.2026")
    assert stage_text({"stage": 2, "assessed_on": date(2026, 11, 11)}, "en") == (
        "Practicing (2/5) — self-assessment from the diagnostic on 11.11.2026")
    assert stage_text({"stage": 3, "assessed_on": date(2026, 12, 1), "assigned": "calculated"}, "ru") == (
        "Систематический (3/5) — присвоена расчётом 01.12.2026")
    assert stage_text({"stage": 3, "assessed_on": date(2026, 12, 1), "assigned": "mentor"}, "ru") == (
        "Систематический (3/5) — присвоена наставником 01.12.2026")


async def test_platform_stage_is_an_optional_read(monkeypatch):
    """A slow platform must neither delay the screen nor trip the breaker for other gateway tools."""
    from unittest.mock import AsyncMock

    from clients.gateway_mcp import gateway_mcp

    call = AsyncMock(return_value=None)
    monkeypatch.setattr(gateway_mcp, "_call", call)
    assert await gateway_mcp.get_my_stage(42) is None
    assert call.await_args.kwargs["timeout"] == 5
    assert call.await_args.kwargs["best_effort"] is True
