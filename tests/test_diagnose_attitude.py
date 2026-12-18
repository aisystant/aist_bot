"""Stage 4 self-assessment question «Нравится ли вам то, чем вы сейчас занимаетесь?».

Asked only to those whose answers reach stage 4 (WP-602 Ф17); since 18.12 the answer is a
self-assessment item of the stage-4 card and does not change the stage (WP-602 И-45).
"""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from db.queries.cp_assessment import ATTITUDE_SLOT, compute_cp_stage
from handlers import diagnose
from tests.test_diagnose_gateway_save import FakeState

FOURS = {"cp.rhy": 4, "cp.wld": 4, "cp.skl": 4, "cp.int": 4, "cp.agt": 4, "cp.iwe": 3}
FIVES = {**FOURS, "cp.rhy": 5, "cp.wld": 5, "cp.skl": 5, "cp.int": 5, "cp.agt": 5}


@pytest.mark.parametrize("attitude", [1, 3, 4, 5])
def test_attitude_answer_does_not_change_stage_four(attitude):
    profile = compute_cp_stage({**FOURS, ATTITUDE_SLOT: attitude})

    assert (profile["stage"], profile["bottleneck_slot"], profile["recommended_stream"]) == (4, "none", "S4")


def test_record_without_the_answer_gives_the_same_stage():
    assert compute_cp_stage(FOURS)["stage"] == 4


def test_low_attitude_keeps_the_stage5_candidate():
    assert compute_cp_stage({**FIVES, ATTITUDE_SLOT: 2})["stage5_candidate"] is True


def test_the_attitude_slice_does_not_lower_stages_below_four():
    threes = {**FOURS, "cp.agt": 3}

    assert compute_cp_stage({**threes, ATTITUDE_SLOT: 1})["bottleneck_slot"] == "cp.agt"


async def test_asked_only_when_answers_reach_stage_four():
    message = MagicMock()
    message.answer = AsyncMock()
    reaching, below = FakeState({}), FakeState({})
    with patch.object(diagnose, "_finish_diagnose", AsyncMock()) as finish:
        await diagnose._ask_attitude_or_finish(message, reaching, dict(FOURS))
        await diagnose._ask_attitude_or_finish(message, below, {**FOURS, "cp.agt": 3})

    assert reaching.fsm_state == diagnose.DiagnoseStates.attitude
    assert "Нравится ли вам то, чем вы сейчас занимаетесь?" in message.answer.await_args.args[0]
    finish.assert_awaited_once_with(message, below)


async def test_already_answered_goes_to_the_result():
    message = MagicMock()
    message.answer = AsyncMock()
    state = FakeState({})
    with patch.object(diagnose, "_finish_diagnose", AsyncMock()) as finish:
        await diagnose._ask_attitude_or_finish(message, state, {**FOURS, ATTITUDE_SLOT: 4})

    finish.assert_awaited_once()
    message.answer.assert_not_awaited()


async def test_answer_is_stored_counted_and_finishes():
    callback = MagicMock()
    callback.data = f"diag:{ATTITUDE_SLOT}:2:98"
    callback.answer = AsyncMock()
    callback.message.text = "вопрос"
    callback.message.edit_text = AsyncMock()
    state = FakeState({"scores": dict(FOURS), "q_count": 6})
    with patch.object(diagnose, "_finish_diagnose", AsyncMock()) as finish:
        await diagnose.answer_attitude(callback, state)

    assert state.data["scores"][ATTITUDE_SLOT] == 2 and state.data["q_count"] == 7
    assert "✅ Ваш ответ: 2 — Скорее нет" in callback.message.edit_text.await_args.args[0]
    finish.assert_awaited_once()
