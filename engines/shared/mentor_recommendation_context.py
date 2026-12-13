"""
WP-498 Ф19 — контекст выбора метода для Наставника (ответ РП-521, письма И-12, И-13).

Шлюз отдаёт инструмент `recommendation_context` (только чтение): неделя человека и
последний выбор метода — выдан или отказ — с причиной. Здесь из ответа строится
короткий блок промпта. Принятое пилотом 09.12 отображение причины в основание:
  first_eligible          -> основание start_point («с чего начать»);
  skipped_recent_issuance -> основание задаёт запрос, причину не называть, пока не спросят;
  repeat_not_mastered     -> stuck, но только с флагом неуверенности.
В блок попадают только значения из закрытых перечней; коды методов и идентификаторы
записей модели не передаются (код метода запрещён в ответе участнику).
При отказе версия 2 инструмента кладёт рядом последнюю выданную рекомендацию (last_issued): тогда
подтверждается только факт прошлой выдачи, без названия метода, кода и давности.
Любой сбой — блока нет, ответ Наставника идёт как раньше.
"""

import logging
from typing import Optional

from clients.gateway_mcp import RC_OK, gateway_mcp
from config import MENTOR_RECOMMENDATION_CONTEXT_ENABLED

logger = logging.getLogger(__name__)

# Читаем недолго: чтение ждёт блокировку базы до 5 с (И-13), ответ участнику важнее.
CONTEXT_TIMEOUT_S = 4

SELECTION_REASONS = frozenset({"first_eligible", "skipped_recent_issuance", "repeat_not_mastered"})
REFUSAL_REASONS = frozenset({"no_verifiable_method", "all_recently_issued", "handoff_to_mentor"})

_REASON_RULES = {
    "first_eligible": (
        "Последний метод выдан человеку как «с чего начать». Если вопрос про старт или "
        "про эту неделю, основание — start_point."
    ),
    "skipped_recent_issuance": (
        "Последний выбор пропустил метод, выданный недавно. Причина не ограничивает "
        "основание: определяй его по вопросу, как обычно. Эту причину не называй, "
        "пока человек сам не спросил, почему ему выбран именно этот метод."
    ),
    "repeat_not_mastered": (
        "Метод выдан повторно: прошлый раз он не освоен. Человек мог просто не дойти до "
        "метода, поэтому это догадка. Для вопроса о застревании поставь basis=stuck, "
        "uncertain=1 и используй оговорку «похоже,». Это правило сильнее правила 2а."
    ),
}


_REFUSAL_NOTHING_ISSUED = (
    "Последний запрос метода закончился отказом: подходящий метод не выдан. "
    "Не говори, что человеку выдан метод."
)
# Версия 2 инструмента (И-18): при отказе рядом лежит последняя доставленная рекомендация.
# Подтверждаем только факт прошлой выдачи: названия, кода, давности и обещания новой выдачи нет.
# Кодекс (пир-сессия 13.12): «запросить заново» запрещено, оно читается как обход отказа.
_REFUSAL_BUT_ISSUED_BEFORE = (
    "Последний запрос метода закончился отказом: новый метод не выдан. "
    "До этого человеку уже доставлялась рекомендация метода. Говори об этом только если человек "
    "сам спрашивает о ранее полученном методе; на любой другой вопрос о прежней выдаче не "
    "заговаривай и о ней не спрашивай. Если спрашивает, подтверждай только факт "
    "прежней выдачи; не называй и не описывай метод, не сообщай его код или идентификатор, "
    "не утверждай, когда он был выдан, не обещай новую выдачу. Если спросят, какой это метод: "
    "скажи, что описания его у тебя здесь нет, и предложи поискать сообщение с рекомендацией; "
    "если не найдётся, предложи обратиться к живому наставнику."
)


def _was_issued_before(payload: dict, selection: dict) -> bool:
    """Подтверждена ли прошлая выдача: только при отказе и записи last_issued со state=issued.

    Всё прочее (нет поля, null, не словарь, другой state, противоречие с history_state)
    считается «выдачи не подтверждено» и даёт прежний безопасный текст.
    """
    if payload.get("history_state") == "last_issued":
        return False  # по контракту при таком состоянии поля нет; пришло — данным не верим
    last_issued = selection.get("last_issued")
    return isinstance(last_issued, dict) and last_issued.get("state") == "issued"


def build_context_section(payload: Optional[dict]) -> str:
    """Блок промпта по ответу инструмента; пустая строка, если сказать нечего."""
    if not isinstance(payload, dict):
        return ""
    selection = payload.get("last_selection")
    if not isinstance(selection, dict):
        return ""
    lines = []
    reason = selection.get("selection_reason")
    if selection.get("outcome") == "refused":
        refusal = selection.get("reason_code")
        if refusal in REFUSAL_REASONS:
            issued_before = _was_issued_before(payload, selection)
            lines.append(_REFUSAL_BUT_ISSUED_BEFORE if issued_before else _REFUSAL_NOTHING_ISSUED)
    elif selection.get("outcome") == "recommendation" and reason in SELECTION_REASONS:
        lines.append(_REASON_RULES[reason])
    week = (payload.get("now") or {}).get("week") if isinstance(payload.get("now"), dict) else None
    if isinstance(week, dict) and isinstance(week.get("iso_year"), int) and isinstance(week.get("iso_week"), int):
        lines.append(f"Неделя человека по его поясу: {week['iso_year']}-W{week['iso_week']:02d}.")
    if not lines:
        return ""
    return "\n".join(
        ["", "", "КОНТЕКСТ ВЫБОРА МЕТОДА (WP-498 Ф19, служебный, участнику не показывай):"] + lines
    )


async def fetch_context_section(user_chat_id: int) -> str:
    """Читает инструмент шлюза и строит блок; при выключенном флаге, без входа или сбое — пустая строка."""
    if not MENTOR_RECOMMENDATION_CONTEXT_ENABLED or not gateway_mcp.is_connected(user_chat_id):
        return ""
    try:
        outcome, payload = await gateway_mcp.recommendation_context(user_chat_id, timeout=CONTEXT_TIMEOUT_S)
    except Exception as exc:  # чтение контекста не должно ронять ответ Наставника
        logger.warning("[MentorContext] read failed: %s", type(exc).__name__)
        return ""
    if outcome != RC_OK:
        logger.info("[MentorContext] no context: %s", outcome)
        return ""
    return build_context_section(payload)
