"""/diagnose is a thin client of the platform's survey (WP-602, WP-262 В1).

Checks what the person sees and what goes to the platform: text word for word, the pressed number,
where the survey is saved, and what happens when the platform fails or refuses.
"""
import os
import sys
from pathlib import Path

_PROJECT_ROOT = str(Path(__file__).resolve().parents[1])
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "000000000:AAFakeTokenForTests")
os.environ.setdefault("ANTHROPIC_API_KEY", "sk-ant-fake-test-key")
os.environ.setdefault("DATABASE_URL", "[REDACTED-DATABASE-URL]localhost:5432/fake")
os.environ.setdefault("KNOWLEDGE_MCP_URL", "https://fake-mcp.test/mcp")
os.environ.setdefault("USE_STATE_MACHINE", "false")

from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.types import Message

from handlers import diagnose

ACCOUNT = "11111111-1111-1111-1111-111111111111"
CHAT_ID = 777
LOGIN_URL = "https://auth.example/login?state=x"
OUTCOME = {"stage": 2, "bottleneck_slot": "cp.rhy", "recommended_stream": "S2"}


def question_step(question="q1", count=5):
    options = [{"value": n, "label": f"вариант номер {n} с длинным пояснением"} for n in range(1, count + 1)]
    return {"kind": "question", "show": f"Вопрос {question} <не разметка>", "question": question,
            "options": options, "next": "для ИИ"}


def final_step(kind="result", outcome=OUTCOME):
    step = {"kind": kind, "show": f"итог {kind}", "next": "для ИИ"}
    return {**step, "outcome": outcome} if outcome else step


class FakeState:
    def __init__(self, survey=None):
        self.data = {"other": "kept", **({"survey": survey} if survey else {})}
        self.fsm_state = "someone_else"

    async def get_data(self):
        return dict(self.data)

    async def update_data(self, **kwargs):
        self.data.update(kwargs)

    async def set_state(self, value=None):
        self.fsm_state = value


class World:
    """The platform, the profile and the scenarios around the survey."""

    def __init__(self, monkeypatch):
        self.message = MagicMock(spec=Message)
        self.message.chat = MagicMock(id=CHAT_ID)
        self.message.text = "Вопрос"
        self.message.bot = MagicMock(send_chat_action=AsyncMock())
        self.message.answer = AsyncMock()
        self.message.edit_text = AsyncMock()
        self.gateway = MagicMock(last_call_error="ok")
        self.gateway.token_ory_id = AsyncMock(return_value=ACCOUNT)
        self.gateway.is_connected = MagicMock(return_value=True)
        self.gateway.diagnostic_step = AsyncMock(return_value=question_step())
        self.anonymous = AsyncMock(return_value=question_step())
        self.profile_account = AsyncMock(return_value=ACCOUNT)
        self.login_url = AsyncMock(return_value=LOGIN_URL)
        self.bridge, self.sync = AsyncMock(), AsyncMock()
        monkeypatch.setattr(diagnose, "gateway_mcp", self.gateway)
        monkeypatch.setattr(diagnose, "anonymous_step", self.anonymous)
        monkeypatch.setattr(diagnose, "_profile_account", self.profile_account)
        monkeypatch.setattr(diagnose, "_login_url", self.login_url)
        monkeypatch.setattr("core.onboarder.x3.check_x3_return_to_bridge", self.bridge)
        monkeypatch.setattr("db.queries.onboarding_journey.sync_cp_stage_to_onboarding_state", self.sync)

    def disconnect(self):
        self.gateway.token_ory_id.return_value = None
        self.gateway.is_connected.return_value = False

    def texts(self):
        return [call.args[0] for call in self.message.answer.await_args_list]

    def buttons(self, index=-1):
        markup = self.message.answer.await_args_list[index].kwargs.get("reply_markup")
        return [button for row in markup.inline_keyboard for button in row] if markup else []

    async def press(self, state, data, handler=diagnose.on_answer_button):
        callback = MagicMock(data=data, message=self.message, answer=AsyncMock())
        await handler(callback, state)
        return callback


@pytest.fixture
def world(monkeypatch):
    return World(monkeypatch)


def survey(mode=diagnose.ACCOUNT, question="q1", answers=None):
    return {"mode": mode, "question": question, "answers": answers or {}}


async def test_first_screen_is_the_platform_text_word_for_word(world):
    state = FakeState()
    await diagnose.cmd_diagnose(world.message, state)

    assert world.texts() == ["Вопрос q1 <не разметка>"]
    assert "parse_mode" not in world.message.answer.await_args.kwargs
    assert [b.callback_data for b in world.buttons()] == [f"diag:answer:q1:{n}" for n in range(1, 6)]
    assert world.buttons()[0].text.startswith("1 — вариант")
    world.gateway.diagnostic_step.assert_awaited_once_with(CHAT_ID, question=None, answer=None)
    assert state.fsm_state is None and state.data["other"] == "kept"


async def test_pressed_number_goes_to_the_platform_and_the_buttons_go_away(world):
    state = FakeState(survey())
    world.gateway.diagnostic_step.return_value = question_step("q2")
    await world.press(state, "diag:answer:q1:4")

    world.gateway.diagnostic_step.assert_awaited_once_with(CHAT_ID, question="q1", answer=4)
    world.message.edit_text.assert_awaited_once_with("Вопрос\n\n✅ Ваш ответ: 4")
    assert state.data["survey"]["question"] == "q2"


async def test_question_id_with_a_colon_survives_the_button(world):
    save = question_step("save:0123456789ab", count=2)
    world.gateway.diagnostic_step.return_value = save
    state = FakeState(survey(question="clarify"))
    await world.press(state, "diag:answer:clarify:3")
    data = world.buttons()[0].callback_data
    world.gateway.diagnostic_step.reset_mock()
    await world.press(state, data)

    assert len(data.encode()) <= 64
    world.gateway.diagnostic_step.assert_awaited_once_with(CHAT_ID, question="save:0123456789ab", answer=1)


@pytest.mark.parametrize("second_tap_during", ["telegram", "platform"])
async def test_second_tap_neither_answers_nor_repeats_the_question(world, second_tap_during):
    state = FakeState(survey())
    seen, second_taps = [], []

    async def second_tap(*_args, **_kwargs):
        if not second_taps:
            second_taps.append(MagicMock(data="diag:answer:q1:5", message=world.message, answer=AsyncMock()))
            await diagnose.on_answer_button(second_taps[0], state)

    async def platform(chat_id, question=None, answer=None):
        seen.append(answer)
        if second_tap_during == "platform":
            await second_tap()
        return question_step("q2")

    if second_tap_during == "telegram":
        world.message.edit_text.side_effect = second_tap
    world.gateway.diagnostic_step.side_effect = platform
    await world.press(state, "diag:answer:q1:4")

    assert seen == [4] and len(world.texts()) == 1
    second_taps[0].answer.assert_awaited_once_with(diagnose.IN_PROGRESS)
    await world.press(state, "diag:answer:q2:3")
    assert seen == [4, 3]


async def test_continue_and_command_during_an_answer_do_not_bring_the_old_question_back(world):
    state = FakeState(survey())
    replies = []

    async def platform(chat_id, question=None, answer=None):
        replies.append(await world.press(state, diagnose.CB_CONTINUE, diagnose.on_continue))
        await diagnose.cmd_diagnose(world.message, state)
        return question_step("q2")

    world.gateway.diagnostic_step.side_effect = platform
    await world.press(state, "diag:answer:q1:4")

    replies[0].answer.assert_awaited_once_with(diagnose.IN_PROGRESS)
    assert world.texts() == [diagnose.IN_PROGRESS, "Вопрос q2 <не разметка>"]
    assert state.data["survey"]["question"] == "q2"


async def test_an_error_does_not_leave_the_chat_blocked(world):
    world.gateway.diagnostic_step.side_effect = RuntimeError("unexpected")
    with pytest.raises(RuntimeError):
        await world.press(FakeState(survey()), "diag:answer:q1:4")
    world.gateway.diagnostic_step.side_effect = None
    await diagnose.cmd_diagnose(world.message, FakeState())
    assert world.texts() == ["Вопрос q1 <не разметка>"]


async def test_button_of_a_closed_question_answers_nothing(world):
    callback = await world.press(FakeState(survey(question="q3")), "diag:answer:q1:4")

    callback.answer.assert_awaited_once_with(diagnose.STALE, show_alert=True)
    world.gateway.diagnostic_step.assert_not_awaited()


@pytest.mark.parametrize("kind, saved", [("result", True), ("declined", False)])
async def test_finished_survey_continues_the_onboarding_with_the_platform_outcome(world, kind, saved):
    state = FakeState(survey(question="save:1"))
    world.gateway.diagnostic_step.return_value = final_step(kind)
    await world.press(state, "diag:answer:save:1:1")

    assert world.texts() == [f"итог {kind}"] and world.buttons() == []
    assert state.data["survey"] is None
    world.bridge.assert_awaited_once_with(world.message.bot, CHAT_ID, OUTCOME)
    assert world.sync.await_count == int(saved)
    if saved:
        world.sync.assert_awaited_once_with(ACCOUNT, 2)


async def test_kept_old_result_continues_nothing(world):
    world.gateway.diagnostic_step.return_value = final_step("declined", outcome=None)
    await world.press(FakeState(survey(question="again")), "diag:answer:again:2")

    world.bridge.assert_not_awaited()
    world.sync.assert_not_awaited()


async def test_refused_answer_shows_where_the_survey_is_now(world):
    world.gateway.last_call_error = "rpc_error"
    world.gateway.diagnostic_step.side_effect = [None, question_step("q4")]
    await world.press(FakeState(survey()), "diag:answer:q1:4")

    assert world.gateway.diagnostic_step.await_args.args == (CHAT_ID,)
    assert world.texts() == ["Вопрос q4 <не разметка>"]


RECENT = {**question_step("again", count=2), "kind": "recent_result", "outcome": OUTCOME}


async def test_result_saved_but_reply_lost_still_continues_the_onboarding(world):
    state = FakeState(survey(question="attitude"))
    world.gateway.last_call_error = "timeout"
    world.gateway.diagnostic_step.return_value = None
    await world.press(state, "diag:answer:attitude:4")
    world.bridge.assert_not_awaited()

    world.gateway.diagnostic_step.return_value = RECENT
    await world.press(state, diagnose.CB_CONTINUE, diagnose.on_continue)
    world.sync.assert_awaited_once_with(ACCOUNT, 2)
    world.bridge.assert_awaited_once()


async def test_recent_result_on_start_waits_for_the_choice(world):
    world.gateway.diagnostic_step.return_value = RECENT
    await diagnose.cmd_diagnose(world.message, FakeState())
    assert len(world.buttons()) == 2
    world.bridge.assert_not_awaited()


async def test_result_without_outcome_is_shown_and_reported(world, caplog):
    world.gateway.diagnostic_step.return_value = final_step(outcome=None)
    await world.press(FakeState(survey()), "diag:answer:q1:4")
    assert world.texts() == ["итог result"] and "gave no outcome" in caplog.text


async def test_old_message_telegram_does_not_give_back_still_takes_the_answer(world):
    from aiogram.types import InaccessibleMessage

    old = MagicMock(spec=InaccessibleMessage, chat=MagicMock(id=CHAT_ID), bot=world.message.bot, answer=AsyncMock())
    callback = MagicMock(data="diag:answer:q1:4", message=old, answer=AsyncMock())
    await diagnose.on_answer_button(callback, FakeState(survey()))
    world.gateway.diagnostic_step.assert_awaited_once_with(CHAT_ID, question="q1", answer=4)
    old.answer.assert_awaited_once()


async def test_failure_offers_to_continue_and_continue_asks_without_an_answer(world):
    state = FakeState(survey())
    world.gateway.last_call_error = "timeout"
    world.gateway.diagnostic_step.return_value = None
    await world.press(state, "diag:answer:q1:4")
    assert world.texts() == [diagnose.STEP_FAILED]
    world.gateway.diagnostic_step.assert_awaited_once()

    world.gateway.diagnostic_step.return_value = question_step("q1")
    await world.press(state, world.buttons()[0].callback_data, diagnose.on_continue)
    world.gateway.diagnostic_step.assert_awaited_with(CHAT_ID, question=None, answer=None)
    assert state.data["survey"]["question"] == "q1"


@pytest.mark.parametrize("error", ["not_authorized", "token_expired"])
async def test_expired_login_asks_to_sign_in_with_the_same_account(world, error):
    world.gateway.last_call_error = error
    world.gateway.diagnostic_step.return_value = None
    await world.press(FakeState(survey()), "diag:answer:q1:4")

    assert world.texts()[0].startswith(diagnose.SESSION_EXPIRED)
    assert diagnose.SIGN_IN_EXISTING in world.texts()[0]
    assert world.buttons()[0].url == LOGIN_URL


async def test_without_an_account_says_so_first_and_runs_the_same_survey(world):
    world.disconnect()
    world.profile_account.return_value = None
    state = FakeState()
    await diagnose.cmd_diagnose(world.message, state)

    note, first = world.texts()
    assert diagnose.NOT_CONNECTED in note and "не сохранится" in note and diagnose.SIGN_IN_OR_UP in note
    assert world.buttons(0)[0].url == LOGIN_URL
    assert first == "Вопрос q1 <не разметка>"
    world.gateway.diagnostic_step.assert_not_awaited()

    world.anonymous.return_value = question_step("q2")
    await world.press(state, "diag:answer:q1:3")
    world.anonymous.return_value = final_step()
    await world.press(state, "diag:answer:q2:5")
    assert world.anonymous.await_args.args == ({"q1": 3, "q2": 5},)
    world.sync.assert_not_awaited()
    world.bridge.assert_awaited_once()
    assert state.data["survey"] is None


async def test_anonymous_answer_lost_on_failure_is_asked_again(world):
    state = FakeState(survey(diagnose.ANONYMOUS, "q2", {"q1": 3}))
    world.anonymous.return_value = None
    await world.press(state, "diag:answer:q2:5")
    world.anonymous.return_value = question_step("q2")
    await world.press(state, diagnose.CB_CONTINUE, diagnose.on_continue)

    assert world.anonymous.await_args.args == ({"q1": 3},)
    assert world.texts()[-1] == "Вопрос q2 <не разметка>"


async def test_token_of_another_account_never_gets_the_result(world):
    world.gateway.token_ory_id.return_value = "22222222-2222-2222-2222-222222222222"
    await diagnose.cmd_diagnose(world.message, FakeState())

    assert diagnose.OTHER_ACCOUNT in world.texts()[0] and diagnose.SIGN_IN_EXISTING in world.texts()[0]
    world.gateway.diagnostic_step.assert_not_awaited()
    world.anonymous.assert_awaited_once_with({})


async def test_token_without_a_known_profile_account_does_not_save(world):
    world.profile_account.return_value = None
    await diagnose.cmd_diagnose(world.message, FakeState())

    assert diagnose.OTHER_ACCOUNT in world.texts()[0] and diagnose.SIGN_IN_EXISTING in world.texts()[0]
    world.gateway.diagnostic_step.assert_not_awaited()


async def test_answers_of_the_former_survey_leave_the_dialog_state(world):
    state = FakeState()
    state.data.update(scores={"cp.rhy": 3}, pending_save={"cp_scores": {}})
    await diagnose.cmd_diagnose(world.message, state)
    assert state.data["scores"] is None and state.data["pending_save"] is None and state.data["other"] == "kept"


@pytest.mark.parametrize("data", ["diag:answer:q1:4", "diag:cp.rhy:3:0"])
def test_answer_in_a_button_does_not_reach_traces(data):
    from core.tracing import callback_label

    assert callback_label(data) == "diag:*"


async def test_account_comparison_ignores_case(world):
    world.profile_account.return_value = "ABCDEF00-1111-1111-1111-111111111111"
    world.gateway.token_ory_id.return_value = "abcdef00-1111-1111-1111-111111111111"
    await diagnose.cmd_diagnose(world.message, FakeState())
    world.gateway.diagnostic_step.assert_awaited_once()


async def test_missing_login_link_is_said_in_text(world):
    world.disconnect()
    world.login_url.return_value = None
    await diagnose.cmd_diagnose(world.message, FakeState())
    assert diagnose.LOGIN_UNAVAILABLE in world.texts()[0] and world.buttons(0) == []


@pytest.mark.parametrize("data", ["diag:cp.rhy:3:0", "diag-force:restart", "diag-save:retry"])
async def test_buttons_of_the_former_survey_start_the_new_one(world, data):
    await world.press(FakeState(), data, diagnose.on_old_button)
    assert world.texts() == [diagnose.MOVED, "Вопрос q1 <не разметка>"]


async def test_long_text_is_split_and_the_buttons_stay_under_the_last_part(world):
    paragraphs = ["а" * 1500, "б" * 1500, "в" * 1500]
    world.gateway.diagnostic_step.return_value = {**question_step(), "show": "\n\n".join(paragraphs)}
    await diagnose.cmd_diagnose(world.message, FakeState())

    assert "\n\n".join(world.texts()) == "\n\n".join(paragraphs)
    assert len(world.texts()) == 2 and not world.buttons(0) and world.buttons(1)


async def test_client_sends_the_channel_and_hides_answers_from_the_log():
    from clients.gateway_mcp import _REDACTED_ARGUMENT_TOOLS, GatewayMCPClient

    client = GatewayMCPClient("https://gateway.test/mcp")
    client._call = AsyncMock(return_value={"content": [{"type": "text", "text": '{"kind": "question"}'}]})
    assert await client.diagnostic_step(CHAT_ID, question="q1", answer=2) == {"kind": "question"}
    tool, args = client._call.await_args.args
    assert args == {"channel": "telegram", "question": "q1", "answer": 2}
    assert tool == "learning_ctx_diagnostic_step" and tool in _REDACTED_ARGUMENT_TOOLS
    await client.diagnostic_step(CHAT_ID)
    assert client._call.await_args.args[1] == {"channel": "telegram"}


def test_bot_keeps_no_questions_or_calculation_of_its_own():
    import db.queries.cp_assessment as cp_queries
    from clients.gateway_mcp import GatewayMCPClient

    for name in ("PHASE1_QUESTIONS", "PHASE2_QUESTIONS", "ATTITUDE_QUESTION", "RUBRIC_VERSION"):
        assert not hasattr(diagnose, name), name
    assert not hasattr(cp_queries, "compute_cp_stage")
    assert not hasattr(GatewayMCPClient, "record_cp_assessment")


def test_external_client_revoke_keeps_its_owner_check():
    """K1 (review 23.11): revoke_client_token still requires the owner account."""
    import inspect
    from db.queries import external_clients

    assert list(inspect.signature(external_clients.revoke_client_token).parameters) == ["token_id", "account_id"]


DETAILS = {"question": "details:2", "options": [{"value": 1, "label": "Подробнее о ступени"}]}


@pytest.mark.parametrize("mode", [diagnose.ACCOUNT, diagnose.ANONYMOUS])
@pytest.mark.parametrize("kind", ["result", "declined"])
async def test_short_result_ends_the_survey_and_offers_the_details(world, kind, mode):
    state = FakeState(survey(mode, question="q6", answers={"q1": 2}))
    world.gateway.diagnostic_step.return_value = world.anonymous.return_value = {**final_step(kind), **DETAILS}
    await world.press(state, "diag:answer:q6:4")

    world.bridge.assert_awaited_once_with(world.message.bot, CHAT_ID, OUTCOME)
    assert state.data["survey"] is None  # the answers are not kept after the end
    assert [(b.text, b.callback_data) for b in world.buttons()] == [("Подробнее о ступени", "diag:more:details:2:1")]


async def test_details_open_without_the_survey_and_can_be_retried(world):
    callback = MagicMock(data="diag:more:details:2:1", message=world.message, answer=AsyncMock())
    world.anonymous.return_value = None
    await diagnose.on_more(callback)
    callback.answer.assert_awaited_once_with()
    world.message.edit_text.assert_not_awaited()  # the button stays

    world.anonymous.return_value = {"kind": "details", "show": "подробно", "next": "для ИИ"}
    await diagnose.on_more(callback)
    world.anonymous.assert_awaited_with({"details:2": 1})
    assert world.texts() == [diagnose.MORE_FAILED, "подробно"]
    world.bridge.assert_not_awaited()


async def test_button_on_the_progress_screen_starts_the_survey(world, monkeypatch):
    """The person is on that screen: the general handler of its buttons must not take the tap first."""
    from handlers import callbacks

    dispatcher = MagicMock(is_sm_active=True, route_callback=AsyncMock())
    monkeypatch.setattr("handlers.get_dispatcher", lambda: dispatcher)
    monkeypatch.setattr(callbacks, "get_intern", AsyncMock(return_value={"current_state": "utility.progress"}))
    callback = MagicMock(data="progress_go_diagnose", message=world.message, answer=AsyncMock())

    await callbacks.callbacks_router.callback_query.trigger(callback, state=FakeState())

    dispatcher.route_callback.assert_not_awaited()
    callback.answer.assert_awaited_once_with()
    world.gateway.diagnostic_step.assert_awaited_once_with(CHAT_ID, question=None, answer=None)
    assert world.texts() == [question_step()["show"]]
