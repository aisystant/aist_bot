"""WP-262 F4 stage 2: fleeting notes written by the platform for the chats on the list.

Covered: who writes (list, "never switched on", every refusal), repeats with the same id
and words, the shared marker of both writers, the pinned voice route, undo routing,
switching on and off, and that note text never reaches the gateway client's log.
"""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import pytest

from clients.gateway_mcp import _note_answer, gateway_mcp
from clients.github_api import NoteTarget
from core import fleeting_notes as fn
from core import platform_notes
from core.fleeting_notes import NoteSource, NoteStatus
from db.queries import voice_operations as voice_ops
from handlers import voice

CHAT = 777
DONE = {
    "outcome": "done",
    "url": "https://github.com/owner/notes/blob/main/inbox/fleeting-notes.md",
    "sha": "abc",
}
WRITTEN_BY_BOT = {"repo": "owner/notes", "path": "inbox/fleeting-notes.md", "branch": "main"}


@pytest.fixture(autouse=True)
def _listed_chat_without_delays():
    fn._sent_wordings.clear()
    platform_notes._unsettled.clear()
    with patch.object(platform_notes, "_CHAT_IDS", frozenset({CHAT})), patch.object(
        platform_notes, "_REPEAT_DELAY_S", 0
    ):
        yield


async def _write(answers, *, chat=CHAT, source=NoteSource.TEXT, ory_id=None, **options):
    """Run write_note against scripted platform answers and a bot writer that succeeds."""
    tool = AsyncMock(side_effect=answers)
    append = AsyncMock(return_value=WRITTEN_BY_BOT)
    trace = AsyncMock()
    options.setdefault("message_id", 5)
    with patch.object(gateway_mcp, "note_tool", tool), patch.object(
        gateway_mcp, "known_ory_id", MagicMock(return_value=ory_id)
    ), patch("clients.github_api.github_notes.append_note", append), patch(
        "clients.github_api.github_notes.resolve_target",
        AsyncMock(return_value=NoteTarget("owner/notes", "inbox/fleeting-notes.md", "main")),
    ), patch.object(fn, "_github_blocker", AsyncMock(return_value=None)), patch.object(
        fn, "capture_note_trace", trace
    ):
        outcome = await fn.write_note(chat, "секретная мысль", source, **options)
        await asyncio.sleep(0)
    return SimpleNamespace(outcome=outcome, tool=tool, append=append, trace=trace)


@pytest.mark.asyncio
async def test_a_chat_off_the_list_never_reaches_the_platform():
    run = await _write([], chat=1)
    assert run.outcome.status is NoteStatus.SAVED
    run.tool.assert_not_awaited()
    assert run.append.await_args.kwargs["queue_retry"] is True
    assert run.append.await_args.kwargs["operation_id"] is None  # no identity: random, as before


@pytest.mark.asyncio
async def test_platform_writes_the_note_and_the_bot_keeps_only_the_trace():
    run = await _write([("ok", DONE)])
    assert run.outcome.status is NoteStatus.SAVED
    assert run.outcome.url == DONE["url"]
    assert run.outcome.undo_ref is None  # undo is for voice only
    run.append.assert_not_awaited()
    arguments = run.tool.await_args.args[1]
    assert arguments == {
        "mode": "note",
        "operation_id": platform_notes.telegram_operation_id(CHAT, 5),
        "text": "секретная мысль",
    }
    assert run.trace.await_args.kwargs["source_ref"] == {
        "repo": "owner/notes",
        "branch": "main",
        "path": "inbox/fleeting-notes.md",
        "sha": "abc",
        "operation_id": arguments["operation_id"],
    }


@pytest.mark.asyncio
async def test_never_switched_on_stays_with_the_bot_without_a_silent_retry_queue():
    run = await _write([("ok", {"outcome": "not_configured"})], ory_id="u1")
    assert run.outcome.status is NoteStatus.SAVED
    assert run.append.await_args.kwargs["queue_retry"] is False
    assert run.append.await_args.kwargs["operation_id"] == platform_notes.marker_id(
        "u1", platform_notes.telegram_operation_id(CHAT, 5)
    )


def test_the_shared_marker_matches_the_platform_derivation():
    # sha256("u1\ntg:1:2:3")[:32], the same input knowledge-mcp noteMarkerId hashes.
    assert platform_notes.marker_id("u1", "tg:1:2:3") == "030b34fde9b46fd21a75f30477a643e5"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answer", "status"),
    [
        (("ok", {"outcome": "consent_revoked"}), NoteStatus.PLATFORM_OFF),
        (("ok", {"outcome": "no_access", "message": "Нет доступа."}), NoteStatus.FAILED),
        (("ok", {"outcome": "github_unavailable", "message": "GitHub."}), NoteStatus.FAILED),
        (("ok", {"outcome": "operation_conflict"}), NoteStatus.CONFLICT),
        (("ok", {"outcome": "done", "removed_after_write": True}), NoteStatus.REMOVED),
        (("no_pass", {}), NoteStatus.SIGN_IN),
        (("no_subscription", {}), NoteStatus.FAILED),
        (("unavailable", {}), NoteStatus.FAILED),
        (("refused", {}), NoteStatus.FAILED),
    ],
)
async def test_no_platform_refusal_ever_turns_into_a_direct_write(answer, status):
    run = await _write([answer])
    assert run.outcome.status is status
    run.append.assert_not_awaited()
    run.trace.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_lost_answer_is_asked_again_with_the_same_id_and_words():
    run = await _write([("unknown", {}), ("ok", {"outcome": "in_progress"}), ("ok", DONE)])
    assert run.outcome.status is NoteStatus.SAVED
    sent = [call.args[1] for call in run.tool.await_args_list]
    assert sent[0] == sent[1] == sent[2]
    run.append.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "later",
    [
        ("unavailable", {}),
        ("no_pass", {}),
        ("ok", {"outcome": "not_configured"}),
        ("ok", {"outcome": "no_access"}),
        ("ok", {"outcome": "github_unavailable"}),
        ("ok", {"outcome": "inbox_too_large"}),
    ],
)
async def test_after_a_lost_answer_nothing_claims_the_note_was_not_written(later):
    run = await _write([("unknown", {}), later])
    assert run.outcome.status is NoteStatus.UNSURE
    assert run.outcome.url == DONE["url"]  # where to look
    run.append.assert_not_awaited()


@pytest.mark.asyncio
async def test_unsure_after_all_repeats():
    run = await _write([("unknown", {})] * 3)
    assert run.outcome.status is NoteStatus.UNSURE
    assert "Не уверен" in fn.platform_reply(run.outcome)


@pytest.mark.asyncio
async def test_a_voice_retry_sends_the_first_wording_and_offers_platform_undo():
    first = await _write([("ok", DONE)], source=NoteSource.VOICE, operation_id="a" * 32)
    assert first.outcome.undo_ref == "3:" + "a" * 32
    tool = AsyncMock(return_value=("ok", DONE))
    with patch.object(gateway_mcp, "note_tool", tool), patch.object(
        fn, "capture_note_trace", AsyncMock()
    ):
        await fn.write_note(
            CHAT, "другое распознавание", NoteSource.VOICE, operation_id="a" * 32,
            via_platform=True,
        )
    assert tool.await_args.args[1]["text"] == "секретная мысль"
    assert tool.await_args.args[1]["source_label"] == "голос"


def _claim(target):
    return SimpleNamespace(target=target, operation_id=UUID(int=1), created_at=None)


async def _write_voice(claim, inbox):
    message = SimpleNamespace(chat=SimpleNamespace(id=CHAT), from_user=SimpleNamespace(id=CHAT))
    mocks = SimpleNamespace(
        bind=AsyncMock(), save=AsyncMock(return_value=fn.NoteOutcome(NoteStatus.SAVED)),
        complete=AsyncMock(), retry=AsyncMock(),
    )
    with patch.object(platform_notes, "inbox", AsyncMock(return_value=inbox)), patch.object(
        voice_ops, "bind_voice_target", mocks.bind
    ), patch.object(voice_ops, "complete_voice_operation", mocks.complete), patch.object(
        voice, "_require_voice_lease", AsyncMock()
    ), patch.object(voice, "_save_as_note", mocks.save), patch.object(
        voice, "_offer_voice_retry", mocks.retry
    ):
        await voice._write_voice_note(message, SimpleNamespace(outcome=None), claim, "мысль")
    return mocks


@pytest.mark.asyncio
async def test_voice_pins_the_platform_route_before_writing():
    mocks = await _write_voice(_claim(None), {"configured": True})
    mocks.bind.assert_awaited_once()
    assert mocks.bind.await_args.args[1] == voice_ops.VOICE_PLATFORM_ROUTE
    assert mocks.save.await_args.kwargs["via_platform"] is True
    mocks.complete.assert_awaited_once()


@pytest.mark.asyncio
async def test_voice_does_not_write_when_the_route_cannot_be_decided():
    mocks = await _write_voice(_claim(None), None)
    mocks.save.assert_not_awaited()
    mocks.bind.assert_not_awaited()
    assert "Не записано" in mocks.retry.await_args.args[1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("data", "platform_calls", "bot_calls"),
    [("nu:3:" + "a" * 32, 1, 0), ("nu:2:" + "a" * 32 + ":" + "b" * 12 + ":" + "c" * 12, 0, 1)],
)
async def test_undo_goes_to_whoever_wrote_the_note(data, platform_calls, bot_calls):
    callback = MagicMock()
    callback.data = data
    callback.from_user.id = CHAT
    callback.answer = AsyncMock()
    callback.message.edit_text = AsyncMock()
    undo = AsyncMock(return_value="undone")
    remove = AsyncMock()
    with patch.object(platform_notes, "undo", undo), patch.object(
        voice.github_notes, "remove_note_block", remove
    ):
        await voice.on_note_undo(callback)
    assert (undo.await_count, remove.await_count) == (platform_calls, bot_calls)


@pytest.mark.asyncio
async def test_enabling_asks_for_the_bot_s_own_target_and_tries_both_source_names():
    tool = AsyncMock(side_effect=[("refused", {}), ("ok", {"outcome": "ok"})])
    with patch.object(gateway_mcp, "note_tool", tool):
        assert await platform_notes.enable(CHAT, "team/notes", "main", "inbox/n.md") is None
    first, second = (call.args[1] for call in tool.await_args_list)
    assert (first["source"], second["source"]) == ("notes", "team/notes")
    assert second["expected_repository"] == "team/notes"
    assert (second["expected_branch"], second["expected_path"]) == ("main", "inbox/n.md")


@pytest.mark.asyncio
async def test_enabling_reports_why_the_platform_is_not_ready():
    answer = ("ok", {"outcome": "not_ready", "checks": {"branch_matches": False}})
    with patch.object(gateway_mcp, "note_tool", AsyncMock(return_value=answer)):
        problem = await platform_notes.enable(CHAT, "owner/notes", "dev", "inbox/n.md")
    assert "ветка" in problem


@pytest.mark.parametrize(
    ("result", "transport"),
    [
        ({"content": [{"type": "text", "text": '{"outcome": "done"}'}]}, "ok"),
        ({"isError": True, "error_code": "validation", "content": []}, "refused"),
        ({"isError": True, "content": [{"type": "text", "text": "Backend error: 500"}]}, "unknown"),
        ({"content": [{"type": "text", "text": "не JSON"}]}, "unknown"),
    ],
)
def test_note_answers_are_classified_by_what_may_have_been_written(result, transport):
    assert _note_answer(result)[0] == transport


@pytest.mark.asyncio
async def test_the_gateway_client_never_logs_the_note(caplog):
    session = MagicMock()
    session.post = MagicMock(side_effect=asyncio.TimeoutError())
    with patch.object(gateway_mcp, "_get_session", AsyncMock(return_value=session)), patch.object(
        gateway_mcp, "_tokens", {CHAT: {"access_token": "t"}}
    ), patch.object(gateway_mcp, "_is_circuit_open", MagicMock(return_value=False)):
        with caplog.at_level(logging.DEBUG):
            transport, _ = await gateway_mcp.note_tool(
                "personal_write", {"text": "секретная мысль"}, CHAT, timeout=1
            )
    assert transport == "unknown"
    assert "personal_write" in caplog.text
    assert "секретная мысль" not in caplog.text


@pytest.mark.asyncio
async def test_one_siri_request_id_with_other_words_is_another_note():
    ids = []
    for _ in range(2):
        run = await _write([("ok", DONE)], source=NoteSource.SIRI, request_id="same")
        ids.append(run.tool.await_args.args[1]["operation_id"])
    assert ids[0] == ids[1]
    other = fn._platform_operation(CHAT, "другая", NoteSource.SIRI, None, None, "same")
    assert other != ids[0]


async def _switch_on(problem, stored):
    from handlers import github

    with patch.object(platform_notes, "enable", AsyncMock(return_value=problem)), patch.object(
        platform_notes, "inbox", AsyncMock(return_value=stored)
    ), patch(
        "clients.github_api.github_notes.resolve_target",
        AsyncMock(return_value=NoteTarget("owner/notes", "inbox/n.md", "main")),
    ):
        return await github._switch_platform_notes_on(CHAT)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        (None, "Не уверен, включилось ли"),
        ({"configured": False}, "Заметки записывает бот."),
        ({"configured": True, "enabled": False}, "заметки не записываются"),
        ({"configured": True, "enabled": True, "source": "notes", "path": "inbox/n.md"}, "Включено."),
        ({"configured": True, "enabled": True, "source": "old", "path": "inbox/n.md"}, "прежний ящик"),
    ],
)
async def test_a_failed_switch_reports_what_is_really_stored(stored, expected):
    assert expected in await _switch_on("платформа не ответила", stored)


@pytest.mark.asyncio
async def test_a_retry_after_unsure_never_claims_the_note_was_not_written():
    first = await _write([("unknown", {})] * 3, source=NoteSource.VOICE, operation_id="b" * 32)
    assert first.outcome.status is NoteStatus.UNSURE
    retry = await _write([("no_pass", {})], source=NoteSource.VOICE, operation_id="b" * 32)
    assert retry.outcome.status is NoteStatus.UNSURE


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "body"),
    [(500, "echo: секретная мысль"), (200, {"error": {"code": -1, "message": "секретная мысль"}})],
)
@pytest.mark.parametrize("tool_name", ["personal_write", "capture_trace"])
async def test_error_bodies_of_note_tools_are_not_logged(caplog, tool_name, status, body):
    response = MagicMock(status=status)
    response.text = AsyncMock(return_value=str(body))
    response.json = AsyncMock(return_value=body)
    session = MagicMock()
    session.post.return_value.__aenter__ = AsyncMock(return_value=response)
    session.post.return_value.__aexit__ = AsyncMock(return_value=False)
    with patch.object(gateway_mcp, "_get_session", AsyncMock(return_value=session)), patch.object(
        gateway_mcp, "_tokens", {CHAT: {"access_token": "t"}}
    ), patch.object(gateway_mcp, "_is_circuit_open", MagicMock(return_value=False)):
        with caplog.at_level(logging.DEBUG):
            await gateway_mcp.note_tool(tool_name, {"text": "секретная мысль"}, CHAT, timeout=1)
    assert "<redacted>" in caplog.text
    assert "секретная мысль" not in caplog.text


@pytest.mark.asyncio
async def test_a_cancelled_send_is_remembered_as_possibly_written():
    with pytest.raises(asyncio.CancelledError):
        await _write([asyncio.CancelledError()], source=NoteSource.VOICE, operation_id="c" * 32)
    retry = await _write([("unavailable", {})], source=NoteSource.VOICE, operation_id="c" * 32)
    assert retry.outcome.status is NoteStatus.UNSURE


@pytest.mark.asyncio
async def test_a_pinned_voice_operation_never_falls_back_to_the_bot_writer():
    run = await _write(
        [("ok", {"outcome": "not_configured"})],
        source=NoteSource.VOICE, operation_id="d" * 32, via_platform=True,
    )
    assert run.outcome.status is NoteStatus.UNSURE
    run.append.assert_not_awaited()


def _note_tool(*answers):
    return patch("clients.gateway_mcp.gateway_mcp.note_tool", AsyncMock(side_effect=answers))


@pytest.mark.asyncio
async def test_disconnecting_without_a_subscription_still_withdraws_the_consent():
    from handlers.github import _revoke_platform_notes

    message = AsyncMock()
    with (
        patch.object(platform_notes, "enabled_for", return_value=True),
        _note_tool(("no_subscription", {}), ("ok", {"outcome": "ok", "configured": True, "enabled": False})) as tool,
    ):
        await _revoke_platform_notes(message, CHAT)
    assert tool.await_args.args[1] == {"action": "revoke"}
    message.answer.assert_awaited_once_with("Запись заметок через платформу тоже выключена.")


@pytest.mark.asyncio
async def test_a_failed_withdrawal_is_reported():
    from handlers.github import _switch_platform_notes_off

    with _note_tool(("unknown", {})):
        assert (await _switch_platform_notes_off(CHAT)).startswith("Не получилось выключить")
    with _note_tool(("ok", {"outcome": "ok", "configured": False})):
        assert await _switch_platform_notes_off(CHAT) == "Заметки записывает бот."
