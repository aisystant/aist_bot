"""WP-330 Block MAR — гейт cutover для legacy-напоминаний.

send_reminder обязан гасить legacy +1h/+3h напоминания для пользователей,
переведённых на новый движок марафона (есть строка в learning.marathon_progress).

Регрессия (6 июня): после cutover legacy-доставка была отключена, а напоминания
продолжали лететь («День 1 ещё не начат» при пройденном «Дне 2») — два движка
работали параллельно.
"""

import os
import sys
from unittest.mock import AsyncMock, patch

import pytest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, REPO_ROOT)

from core.scheduler import send_reminder  # noqa: E402


@pytest.mark.asyncio
async def test_reminder_suppressed_for_newcomer_marathon():
    """Пользователь на новом движке → legacy-напоминание погашено до любой отправки."""
    with patch("core.scheduler.get_intern", new=AsyncMock(return_value={"language": "ru"})), \
         patch("core.scheduler.get_topics_today") as mock_topics, \
         patch("core.scheduler._enqueue_reminder", new=AsyncMock()) as mock_enqueue, \
         patch("db.queries.marathon_newcomer.is_on_newcomer_marathon",
               new=AsyncMock(return_value=True)):
        assert await send_reminder(12345, "+1h") is None

    mock_enqueue.assert_not_called()
    # Гейт стоит ДО проверки topics_today — короткое замыкание.
    mock_topics.assert_not_called()


@pytest.mark.asyncio
async def test_reminder_flows_through_for_legacy_user():
    """Legacy-пользователь (нет строки в marathon_progress) проходит гейт дальше."""
    with patch("core.scheduler.get_intern", new=AsyncMock(return_value={"language": "ru"})), \
         patch("core.scheduler.get_topics_today", return_value=1) as mock_topics, \
         patch("core.scheduler._enqueue_reminder", new=AsyncMock()) as mock_enqueue, \
         patch("db.queries.marathon_newcomer.is_on_newcomer_marathon",
               new=AsyncMock(return_value=False)) as mock_gate:
        assert await send_reminder(12345, "+1h") is None

    mock_gate.assert_awaited_once()
    mock_topics.assert_called_once()       # legacy-пользователь прошёл гейт
    mock_enqueue.assert_not_called()       # но остановлен на «topics_today > 0»


@pytest.mark.asyncio
async def test_lesson_reminder_names_the_kind_of_its_switch():
    with patch("core.scheduler.get_intern", new=AsyncMock(return_value={"language": "ru"})), \
         patch("core.scheduler.get_topics_today", return_value=0), \
         patch("core.topics.get_marathon_day", return_value=3), \
         patch("core.topics.get_display_day", return_value=3), \
         patch("core.scheduler._enqueue_reminder", new=AsyncMock()) as mock_enqueue, \
         patch("db.queries.marathon_newcomer.is_on_newcomer_marathon",
               new=AsyncMock(return_value=False)):
        await send_reminder(12345, "+1h")

    spec = next(arg for arg in mock_enqueue.await_args.args if isinstance(arg, dict))
    assert spec["nc_kind"] == "marathon_reminders"
