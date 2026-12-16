"""Stage 4 check question «Нравится ли вам то, чем вы сейчас занимаетесь?» (WP-602 Ф17, pilot 16.12.2026).

Asked only to those whose answers reach stage 4; below 4 the stage stays at 3 and the slice
«отношение к своему делу» is the bottleneck. Old records without the answer are not capped.
"""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from db.queries.cp_assessment import ATTITUDE_SLOT, compute_cp_stage
from handlers import diagnose
from tests.test_diagnose_gateway_save import FakeState

FOURS = {"cp.rhy": 4, "cp.wld": 4, "cp.skl": 4, "cp.int": 4, "cp.agt": 4, "cp.iwe": 3}
FIVES = {**FOURS, "cp.rhy": 5, "cp.wld": 5, "cp.skl": 5, "cp.int": 5, "cp.agt": 5}


@pytest.mark.parametrize("attitude, stage, bottleneck", [(4, 4, "none"), (5, 4, "none"), (3, 3, ATTITUDE_SLOT),
                                                         (1, 3, ATTITUDE_SLOT)])
def test_stage_four_needs_the_attitude_item(attitude, stage, bottleneck):
    profile = compute_cp_stage({**FOURS, ATTITUDE_SLOT: attitude})

    assert (profile["stage"], profile["bottleneck_slot"], profile["recommended_stream"]) == \
        (stage, bottleneck, f"S{stage}")


def test_record_without_the_answer_is_not_capped():
    assert compute_cp_stage(FOURS)["stage"] == 4


def test_all_fives_without_the_item_are_no_stage5_candidate():
    assert compute_cp_stage({**FIVES, ATTITUDE_SLOT: 2})["stage5_candidate"] is False
    assert compute_cp_stage({**FIVES, ATTITUDE_SLOT: 4})["stage5_candidate"] is True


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
