from __future__ import annotations

"""
Стейт: Консультация (Слой 1 архитектуры бота).

Консультант — слой поверх всего бота, не отдельный домен.
Знает структуру бота (из Self-Knowledge) и может перенаправить в сервис (deep links).

Два пути обработки:
- "bot": вопрос о боте → FAQ или Claude + self-knowledge (без MCP, быстрее)
- "domain": вопрос о предмете → handle_question() + self-knowledge в system prompt

Progressive Refinement:
- После каждого ответа (кроме FAQ) — кнопки 👍 / 🔍 Подробнее
- 🔍 → повторный запрос с deep_search + previous_answer в контексте
- Максимум 3 раунда (initial + 2 refinements)

Persistent Session:
- После ответа бот остаётся в стейте (enter() → None)
- Текст без "?" трактуется как follow-up вопрос
- Claude получает conversation history (последние 3-5 пар)
- Выход: кнопка "Завершить" / таймаут 15 мин (только без нового вопроса) / глобальная команда

Вызывается из любого стейта, где allow_global содержит "consultation".
Триггер: сообщение начинается с "?"
"""

import asyncio
import json
import logging
import re
import time
from typing import Optional

from aiogram.enums import ChatAction
from aiogram.types import Message, InlineKeyboardMarkup, InlineKeyboardButton

from states.base import BaseState
from core.registry import registry
from core.self_knowledge import get_self_knowledge, match_faq
from engines.shared.structured_lookup import structured_lookup, format_structured_context
from engines.shared.wp_query_detector import is_wp_query
from db.queries.qa import save_qa, get_latest_qa_id
from clients.gateway_mcp import gateway_mcp
from clients.github_oauth import github_oauth
from i18n import t
from helpers.message_split import prepare_html_parts

logger = logging.getLogger(__name__)

# Максимум раундов уточнения (1 = initial, 2 = first refine, 3 = max)
MAX_REFINEMENT_ROUNDS = 3

# --- Role routing patterns (DP.D.044) ---
_NAVIGATOR_PATTERNS = [
    # SS.1: С чего начать / выбор пути. WP-498 Ф12 (05.09, верификация): "куда
    # пойти"/"что выбрать"/"какой курс" убраны — без учебного контекста ловили
    # бытовые вопросы (куда пойти поужинать, что выбрать в подарок, какой курс
    # валют); "какую программу"/"программа обучения"/"порекомендуй программу"
    # уже покрывают тот же смысл без этого риска.
    "с чего начать", "с чего мне начать", "что мне изучать", "какую программу",
    "программа обучения",
    "не знаю с чего", "подскажи путь", "что посоветуешь изучать",
    "как начать учиться", "помоги выбрать", "что дальше учить",
    "какой путь", "порекомендуй программу", "подскажи программу",
    # SS.3: Мемы (учебные барьеры)
    # WP-498 Ф12 (05.09, холодное ревью): "нет времени"/"не хватает времени" без
    # "учиться" ловили любую жалобу на нехватку времени вообще — теперь эта же
    # лексика гейтит не только тон приветствия, но и бесплатный доступ (см.
    # _role_exempt_from_paywall), поэтому сузил до учебного контекста.
    "нет времени учиться", "не хватает времени учиться", "не получается учиться",
    "сбиваюсь", "бросаю", "не могу учиться", "мешает учиться",
    "нужно идеально", "потом начну", "сначала пойму",
    "не мне это", "поздно учиться", "нет способностей",
    # SS.4: Помидорки (ритм обучения). WP-498 Ф12 (05.09, верификация round 2):
    # "как спланировать неделю"/"план на неделю"/"сколько времени уделять" без
    # учебного якоря ловили "план на неделю ремонта", "сколько времени уделять
    # сну" и т.п. — сузил до явного учебного контекста.
    "сколько помидорок", "сколько учиться", "как спланировать неделю учёбы",
    "помоги с ритмом", "ритм обучения", "план на неделю учёбы",
    "сколько времени уделять учёбе", "расписание обучения",
    # SS.5: Итоги. WP-498 Ф12: голое "итоги" убрано — избыточно (уже покрыто
    # "итоги недели"/"подведи итоги") и слишком широко ловило любой чужой текст
    # со словом "итоги" (эта лексика теперь гейтит не только тон, но и платный
    # доступ — см. _role_exempt_from_paywall).
    # WP-498 Ф12 (05.09, верификация round 2): "как у меня дела"/"мой прогресс
    # за неделю" без учебного якоря ловили "как у меня дела со здоровьем",
    # "мой прогресс за неделю в спортзале" — сузил.
    "итоги недели", "как у меня дела с учёбой", "как я продвинулся в учёбе",
    "мой прогресс за неделю в учёбе", "подведи итоги",
    # SS.6: Зачем. WP-498 Ф12: "какой смысл"/"почему это важно" убраны —
    # слишком общие (матчат любой вопрос "почему X важно», не только про
    # учёбу); оставшихся фраз достаточно без ложных срабатываний.
    "зачем это учить", "зачем мне это", "не понимаю зачем",
    "для чего это нужно",
]

_DIAGNOSTICIAN_PATTERNS = [
    # WP-498 Ф12 (05.09, верификация): голые "протестируй"/"диагностика" убраны
    # — ловили "протестируй мой скрипт на баги", "диагностика двигателя" и т.п.;
    # "протестируй меня"/"тестирование ступени" уже покрывают учебный смысл.
    "протестируй меня", "какая у меня ступень",
    "определи мою ступень", "на какой я ступени", "моя ступень",
    "оцени мой уровень", "тестирование ступени",
]

# WP-498 Ф5: Наставник (MIM.R.001 Режим 2) — always-on 1:1 диагноз+рекомендация.
# Черновик лексики из WP-498.md варианта B (25.07), + ближайшие естественные
# вариации написания (без запятой / без окончания). Осознанно НЕ расширено
# дальше — более широкий список не пройден пилотом, риск ложного
# срабатывания уже отмечен как повышенный (см. WP-498.md, вариант B, минус).
_MENTOR_PATTERNS = [
    "застрял", "застряла",
    # WP-498 Ф12 (05.09, холодное ревью): голое "не получается" убрано —
    # слишком общая жалоба, матчит что угодно, не только "застрял в практикуме".
    "не знаю, что делать", "не знаю что делать",
    "упал мотивацией", "упала мотивация", "потерял мотивацию", "нет мотивации",
    "в тупике",
]


# WP-498 Ф11: под-интент Наставника «назвать понятие» (РП-522 §Этап М,
# писатель М10/М11/М14). Без префикса — только фразы с явным якорем на язык
# IWE («понятие», «гейт»): слова «метод»/«что мы сделали» сами по себе
# семантически пересекаются с Навигатором (SS.5 «итоги») и обычной
# консультацией (пир-сессия 2026-09-05-06 с Kimi, ход 2-3). Расширенный
# список действует ТОЛЬКО после явного префикса «Наставник, …» — префикс
# сам снимает неоднозначность.
_CONCEPT_NAMING_PATTERNS = [
    "через понятия",
    "какое понятие", "какие понятия",
    # «какой гейт» само по себе — ещё и вопрос об устройстве системы («какой
    # гейт блокирует создание репо?»), поэтому только рефлексивные формы
    # (холодное ревью 05.09, Medium).
    "какой гейт мы применили", "какой гейт я применил", "какой гейт сработал",
    "назови понятие", "назови гейт",
]
_CONCEPT_NAMING_PREFIXED_PATTERNS = _CONCEPT_NAMING_PATTERNS + [
    "что нового мы сделали", "что мы сейчас сделали",
    "какой метод я применил", "какой метод мы применили",
    "что я применил",
]

MENTOR_INTENT_CONCEPT_NAMING = "concept_naming"

# WP-156: Explicit role prefixes — user can address a role directly
# WP-498 Ф5: "наставник" добавлен по тому же образцу (25.07).
_ROLE_PREFIXES = {
    'navigator': ['навигатор', 'navigator'],
    'diagnostician': ['диагност', 'diagnostician'],
    'mentor': ['наставник', 'mentor'],
}


def _normalize_question(question: str) -> str:
    """Lowercase text without opening quotes: a pasted «Наставник, …» still names the role."""
    return question.lower().strip().lstrip(' «"„“\'')


def detect_mentor_intent(question: str) -> Optional[str]:
    """Под-интент Наставника (WP-498 Ф11): «назвать понятие» или None (= «застрял»).

    Явный префикс «Наставник, …» → проверка по расширенному списку остатка
    фразы; без префикса → только якорные фразы (_CONCEPT_NAMING_PATTERNS).
    """
    q = _normalize_question(question)
    for prefix in _ROLE_PREFIXES['mentor']:
        if q.startswith(prefix):
            rest = q[len(prefix):].lstrip(" ,:;!-—")
            if any(pattern in rest for pattern in _CONCEPT_NAMING_PREFIXED_PATTERNS):
                return MENTOR_INTENT_CONCEPT_NAMING
            return None
    if any(pattern in q for pattern in _CONCEPT_NAMING_PATTERNS):
        return MENTOR_INTENT_CONCEPT_NAMING
    return None


# WP-156: команды, ставящие force_role, поддерживают только эти две роли
# (нет /diagnose или /mentor — см. core/dispatcher.py). Общая константа для
# _role_exempt_from_paywall и приветственного блока ниже — холодное ревью 05.09
# нашло, что два хардкода одного кортежа рискуют разойтись при добавлении
# новой команды.
_FORCE_ROLE_COMMANDS = ('navigator', 'diagnostician')


def _role_exempt_from_paywall(question: str, force_role: Optional[str]) -> Optional[str]:
    """WP-498 Ф12 (05.09, решение пилота): роль, которая освобождает от платного
    барьера подписки, если распознана.

    Наставник/Диагност/Навигатор — всегда и для всех тиров, независимо от
    подписки: у людей нет причин различать эти роли по имени, распознавание
    делает та же лексика _detect_role, что и внутри самой консультации, ничего
    отдельного не изобретаем. Generic-вопрос без роли (дефолтный Консультант,
    поиск по общей базе знаний) paywall НЕ освобождён — платный барьер и
    T4-редирект в Hermes для него остаются как были.

    `force_role` (из /navigator, /diagnose — WP-156) побеждает независимо от
    текста вопроса: явная команда уже есть явное намерение позвать роль.
    """
    if force_role in _FORCE_ROLE_COMMANDS:
        return force_role
    return _detect_role(question) if question else None


def _is_paywall_exempt(entry_role: Optional[str], session_ctx: dict) -> bool:
    """WP-498 Ф13 (05.09): платёжный барьер снят, если роль распознана в этом
    сообщении ИЛИ уже была распознана раньше в этой персистентной сессии
    консультации (``session_ctx['active_free_role']``, Fable-ревью — без
    этого follow-up без ролевой лексики падал обратно на paywall)."""
    return entry_role is not None or bool(session_ctx.get('active_free_role'))


def _detect_role(question: str) -> Optional[str]:
    """Определяет, нужна ли смена роли (DP.D.044).

    WP-498 Ф14 (05.09, находка Fable-ревью «одно имя наружу»): участники не
    различают Наставника/Навигатора/Диагноста между собой (дословно пилот:
    «люди не разделяют эти роли у себя»), а по DP.SC.197/DP.ROLE.042 §5-6
    Навигатор и Диагност — компоненты связки Наставника, не отдельные роли
    того же уровня. Поэтому: угадывание по СОДЕРЖАНИЮ текста (без явного
    имени) теперь ВСЕГДА ведёт к Наставнику — он сам решает внутри диспетчер-
    промпта (mentor.md), какой компонент нужен, по той же ситуации. Отдельные
    имена navigator/diagnostician остаются доступны только тем, кто их
    осознанно назвал явно — префиксом («Навигатор, …») или командой
    (/navigator, /diagnose, WP-156, `force_role`) — это ярлык для тех, кто
    знает, не изменение автодетекта.

    Priority:
    1. Explicit prefix: "Навигатор, ..." / "Диагност, ..." / "Наставник, ..."
       — единственный путь к самостоятельным ролям navigator/diagnostician.
    1a. Mentor «назвать понятие» anchor phrases (WP-498 Ф11) — narrow, checked first.
    2. Pattern match from question content — вся лексика (бывшая
       diagnostician/navigator/mentor) теперь ведёт к "mentor". Списки
       _DIAGNOSTICIAN_PATTERNS/_NAVIGATOR_PATTERNS сохранены и проверяются
       в том же порядке (специфичные раньше широких) — они по-прежнему
       нужны как узкие фильтры от ложных срабатываний, просто общий выход
       один.

    Returns:
        "navigator" | "diagnostician" | "mentor" | None (Консультант по умолчанию)
    """
    q = _normalize_question(question)

    # 1. Explicit role prefix (highest priority) — единственный путь к
    # самостоятельным navigator/diagnostician.
    for role, prefixes in _ROLE_PREFIXES.items():
        for prefix in prefixes:
            if q.startswith(prefix):
                return role

    # 1a. WP-498 Ф11: якорные фразы «назвать понятие» — уже лексики обеих
    # других ролей, поэтому проверяются ДО них (см. _CONCEPT_NAMING_PATTERNS).
    if detect_mentor_intent(q) == MENTOR_INTENT_CONCEPT_NAMING:
        return "mentor"

    # 2. Content pattern matching — Ф14: без явного имени всё ведёт к mentor.
    for pattern in _DIAGNOSTICIAN_PATTERNS:
        if pattern in q:
            return "mentor"

    for pattern in _NAVIGATOR_PATTERNS:
        if pattern in q:
            return "mentor"

    for pattern in _MENTOR_PATTERNS:
        if pattern in q:
            return "mentor"

    return None

# Persistent session: максимум пар (user/assistant) в истории
MAX_HISTORY_PAIRS = 5
# Усечение истории «голова + хвост» (РП-498 Ф17), пары (голова, хвост) в символах.
# Последняя пара держится почти целиком: в конце ответа бот предлагает продолжение
# («Хочешь — опишем?»), и реплика «опиши» / «да» относится именно к нему. Предыдущие пары
# при добавлении новой сжимаются до смысла. Хранится ровно то, что увидит модель.
LAST_PAIR_Q = (2500, 500)
LAST_PAIR_A = (3000, 1000)
OLD_PAIR_Q = (300, 150)
OLD_PAIR_A = (300, 300)
# «Подробнее»: цитата предыдущего ответа в запросе (раньше первые 800 символов)
PREVIOUS_ANSWER_QUOTE = (1200, 600)
# Таймаут неактивности (секунды) — после него новый вопрос начинает сессию заново.
# РП-498 Ф17: 5 → 15 минут (по базе пауза 5-20 минут между репликами обычна, а Лента
# после перевода текста в консультацию приносит такие же паузы). Держать равным
# SM_EXPECTING_REPLY_STATES["common.consultation"] * 60 (config/settings.py, тест-равенство).
SESSION_TIMEOUT_SEC = 900  # 15 минут


def _head_tail(text: str, head: int, tail: int) -> str:
    """Короткий текст целиком; длинный - голова и хвост с маркером пропуска, рез по границе слова.

    Маркер обязателен: без него модель читает склейку головы и хвоста как цельный текст.
    """
    if len(text) <= head + tail:
        return text
    head_part = text[:head]
    if not text[head].isspace():  # рез пришёлся на середину слова: недоговорённое слово отбрасываем
        # (?<!\S): начало совпадения только у границы слова, иначе на длинном слове без пробелов
        # регулярка перебирает каждую позицию и блокирует цикл событий (до 0,5 с на 3000 символов)
        head_part = re.sub(r'(?<!\S)\S+$', '', head_part) or head_part
    tail_part = text[len(text) - tail:]
    if not text[len(text) - tail - 1].isspace():
        tail_part = re.sub(r'^\S+', '', tail_part) or tail_part
    head_part, tail_part = head_part.rstrip(), tail_part.lstrip()
    omitted = len(text) - len(head_part) - len(tail_part)
    return f"{head_part}\n[…пропущено {omitted} символов…]\n{tail_part}"



# --- Meta-question patterns: hardcoded rich answers (instant, no Claude API) ---
_META_PATTERNS = {
    'capabilities': {
        'patterns_ru': [
            "что ты умеешь", "что ты можешь", "что умеешь", "что можешь",
            "твои возможности", "твои функции", "что ты делаешь",
            "что бот умеет", "что бот может", "на что способен",
        ],
        'patterns_en': [
            "what can you do", "what are your capabilities", "your features",
            "what do you do", "what are you capable of",
        ],
        'answer_ru': (
            "*Что я умею:*\n\n"
            "*Развитие*\n"
            "  /learn — Марафон (14 дней) или Лента (гибкие темы)\n"
            "  /test — тест систематичности (адаптирует контент)\n"
            "  ?вопрос — консультант по системному мышлению\n\n"
            "*Организация*\n"
            "  .текст — сохранить заметку\n"
            "  /progress — статистика развития\n"
            "  /rp /plan /report — рабочие продукты и планы\n\n"
            "*Настройки*\n"
            "  /mode — переключить режим\n"
            "  /settings — язык, профиль, подключения\n"
            "  /mydata — просмотр данных с ИИ-объяснениями\n\n"
            "_Начни с_ /mode _для выбора режима._"
        ),
        'answer_en': (
            "*What I can do:*\n\n"
            "*Learning*\n"
            "  /learn — Marathon (14 days) or Feed (flexible topics)\n"
            "  /test — systematicity assessment (adapts content)\n"
            "  ?question — systems thinking consultant\n\n"
            "*Organization*\n"
            "  .text — save a note\n"
            "  /progress — learning statistics\n"
            "  /rp /plan /report — work products and plans\n\n"
            "*Settings*\n"
            "  /mode — switch mode\n"
            "  /settings — language, profile, connections\n"
            "  /mydata — view data with AI explanations\n\n"
            "_Start with_ /mode _to choose a mode._"
        ),
    },
    'identity': {
        'patterns_ru': [
            "кто ты", "кто вы", "представься", "расскажи о себе",
            "ты кто", "что ты такое", "что это за бот",
        ],
        'patterns_en': [
            "who are you", "what are you", "introduce yourself",
            "tell me about yourself", "what is this bot",
        ],
        'answer_ru': (
            "*Я — AIST Bot* (@aist\\_me\\_bot)\n\n"
            "Твой личный наставник в систематическом развитии. "
            "Помогаю разобраться в системном мышлении, выстроить привычку учиться "
            "и отслеживать прогресс — всё в одном боте.\n\n"
            "*Что я умею:*\n"
            "  /learn — Марафон (14 дней) или Лента (дайджесты по темам)\n"
            "  /test — Тест систематичности — определит твоё состояние\n"
            "  `?` — Задай вопрос консультанту (например: `?Что такое системное мышление?`)\n"
            "  /progress — Статистика развития\n"
            "  /profile — Твой профиль и цели\n"
            "  /rp /plan /report — Планы и рабочие продукты\n\n"
            "*Уровни доступа:*\n"
            "  🟢 T0/T1 — Марафон, тест, прогресс — бесплатно\n"
            "  📘 T2 — Лента, консультант, заметки, планы (подписка «Инженерия интеллекта»)\n"
            "  🧬 T3 — Персональные рекомендации (цифровой двойник)\n"
            "  🚀 T4 — Локальный экзокортекс, Claude Code + агенты\n\n"
            "_Начни с_ /mode _— выбрать режим._"
        ),
        'answer_en': (
            "*I'm AIST Bot* (@aist\\_me\\_bot)\n\n"
            "Your personal mentor for systematic learning and development. "
            "I help you understand systems thinking, build a learning habit, "
            "and track your progress — all in one bot.\n\n"
            "*What I can do:*\n"
            "  /learn — Marathon (14 days) or Feed (topic digests)\n"
            "  /test — Systematicity test — identifies your state\n"
            "  `?` — Ask the consultant (e.g.: `?What is systems thinking?`)\n"
            "  /progress — Learning statistics\n"
            "  /profile — Your profile and goals\n"
            "  /rp /plan /report — Plans and work products\n\n"
            "*Access tiers:*\n"
            "  🟢 T0/T1 — Marathon, test, progress — free\n"
            "  📘 T2 — Feed, consultant, notes, plans (subscription «Инженерия интеллекта»)\n"
            "  🧬 T3 — Personal recommendations (digital twin)\n"
            "  🚀 T4 — Local exocortex, Claude Code + agents\n\n"
            "_Start with_ /mode _— choose a mode._"
        ),
    },
}


def _match_meta_question(question: str, lang: str) -> Optional[str]:
    """Fast pattern match for meta-questions (who are you, what can you do).

    Returns formatted answer or None. ~0ms, no API calls.
    """
    q = question.lower().strip().rstrip('?!.))')
    lang_key = 'ru' if lang == 'ru' else 'en'

    for meta_key, meta in _META_PATTERNS.items():
        patterns = meta.get(f'patterns_{lang_key}', []) + meta.get('patterns_ru', [])
        for pattern in patterns:
            if pattern in q:
                return meta.get(f'answer_{lang_key}', meta.get('answer_ru', ''))

    return None


def _build_feedback_keyboard(qa_id: int, refinement_round: int, lang: str) -> InlineKeyboardMarkup:
    """Собрать inline-клавиатуру с кнопками feedback + завершить сессию."""
    row1 = [
        InlineKeyboardButton(
            text=t('consultation.btn_helpful', lang),
            callback_data=f"qa_helpful_{qa_id}"
        ),
    ]

    if refinement_round < MAX_REFINEMENT_ROUNDS:
        refine_key = 'consultation.btn_refine' if refinement_round <= 1 else 'consultation.btn_refine_more'
        row1.append(
            InlineKeyboardButton(
                text=t(refine_key, lang),
                callback_data=f"qa_refine_{qa_id}"
            )
        )

    row2 = [
        InlineKeyboardButton(
            text=t('consultation.btn_comment', lang),
            callback_data=f"qa_comment_{qa_id}"
        ),
        InlineKeyboardButton(
            text=t('consultation.btn_end_session', lang),
            callback_data="qa_end_session"
        ),
    ]

    return InlineKeyboardMarkup(inline_keyboard=[row1, row2])


_background_tasks: set = set()


def _in_background(coro, what: str) -> None:
    """Run a fire-and-forget write that never blocks the answer.

    The reference is kept until the task ends (a bare task may be collected mid-flight), and a
    failure is logged here instead of surfacing only as "Task exception was never retrieved".
    """
    task = asyncio.create_task(coro)
    _background_tasks.add(task)

    def _done(finished: asyncio.Task) -> None:
        _background_tasks.discard(finished)
        if not finished.cancelled() and finished.exception() is not None:
            logger.warning(f"[Consultation] background {what} failed: {type(finished.exception()).__name__}")

    task.add_done_callback(_done)


def _turn_ref(message) -> Optional[str]:
    """Stable retry key part of a Telegram message: a re-delivered update keeps the same id (F10)."""
    message_id = getattr(message, 'message_id', None)
    return f"m{message_id}" if isinstance(message_id, int) else None


def _question_context(question: str, message) -> dict:
    """Context of a follow-up question; carries the retry key only when Telegram gave one."""
    context = {'question': question}
    turn_ref = _turn_ref(message)
    if turn_ref:
        context['turn_ref'] = turn_ref
    return context


def _build_forget_keyboard(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=t('consultation.btn_forget', lang), callback_data="qa_forget")
    ]])


def _mark_thread_after_forget(ctx: dict, outcome: str) -> None:
    """Record what the agent confirmed: gone (no markers), or still there and to be retried (dirty)."""
    ctx.pop('agent_thread_live', None)
    if outcome in ("failed", "refused"):
        ctx['agent_thread_dirty'] = True  # the next question retries the DELETE before asking
    else:
        ctx.pop('agent_thread_dirty', None)


async def forget_conversation(chat_id: int, lang: str) -> tuple:
    """The "Forget" button (F10): erase the agent thread and the bot copy; return (ok, text to show).

    "Deleted" is said only when the agent confirmed it. Otherwise the person is told honestly that
    the thread expires on its own within 30 minutes and the next question retries the erasing
    (the bot copy is cleared in both cases).
    """
    from db.queries.users import get_intern, update_intern
    from engines.shared import interlocutor_client as ic

    # The context is read and written under the same lock as an agent turn saves its markers:
    # otherwise a turn in flight could put the "live" flag back after the thread is erased.
    async with ic.chat_lock(chat_id):
        outcome = await ic.forget(chat_id)
        try:
            ConsultationState._count(f"forget_{outcome}")
            intern = await get_intern(chat_id)
            ctx = dict((intern or {}).get('current_context') or {})
            ConsultationState._clear_session(None, ctx, reason="forget")
            _mark_thread_after_forget(ctx, outcome)
            await update_intern(chat_id, current_context=ctx)
        except Exception as e:
            logger.warning(f"[Consultation] forget copy cleanup error: {type(e).__name__}")
    ok = outcome == "forgotten"
    return ok, t('consultation.forgotten' if ok else 'consultation.forget_failed', lang)


class ConsultationState(BaseState):
    """
    Стейт консультации.

    Обрабатывает вопросы пользователя через два пути:
    - bot: вопросы о боте (FAQ + Claude с self-knowledge)
    - domain: предметные вопросы (MCP + Claude)

    После ответа автоматически возвращается в предыдущий стейт.
    """

    name = "common.consultation"
    display_name = {"ru": "Консультация", "en": "Consultation", "es": "Consulta", "fr": "Consultation"}
    keyboard_type = "none"
    # Кнопки «Подробнее»/«Обратная связь» делают go_to() в это же состояние; exit() стёр бы диалог.
    keeps_session_on_reentry = True

    def _keep_typing(self, chat_id: int) -> asyncio.Task:
        """Фоновая задача: продлевает typing indicator каждые 4 сек."""
        async def _loop():
            try:
                while True:
                    await asyncio.sleep(4)
                    await self.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
        return asyncio.create_task(_loop())

    def _get_lang(self, user) -> str:
        """Получить язык пользователя."""
        if isinstance(user, dict):
            return user.get('language', 'ru')
        return getattr(user, 'language', 'ru') or 'ru'

    def _get_chat_id(self, user) -> int:
        """Получить chat_id пользователя."""
        if isinstance(user, dict):
            return user.get('chat_id')
        return getattr(user, 'chat_id', None)

    async def _detect_tier(self, user_chat_id: int) -> tuple:
        """Определяет тир обслуживания: (tier, has_github, has_dt).

        DP.ARCH.002:
        - T1 Expert: нет GitHub, нет ЦД
        - T2 Mentor: есть ЦД (без GitHub)
        - T3 Co-thinker: есть GitHub (the personal CLAUDE.md is no longer read, WP-262 wave 0)
        - T4 Architect: reserved (= T3 пока нет tools)
        """
        if not user_chat_id:
            return 1, False, False

        has_github = await github_oauth.is_connected(user_chat_id)
        has_dt = gateway_mcp.is_connected(user_chat_id)

        if has_github:
            return 3, True, has_dt
        elif has_dt:
            return 2, False, True
        return 1, False, False

    def _get_mode(self, user) -> str:
        """Получить текущий режим пользователя."""
        if isinstance(user, dict):
            return user.get('mode', 'marathon')
        return getattr(user, 'mode', 'marathon')

    def _get_current_topic(self, user) -> Optional[str]:
        """Получить текущую тему для контекста."""
        if isinstance(user, dict):
            return user.get('current_topic')
        return getattr(user, 'current_topic', None)

    def _user_to_dict(self, user) -> dict:
        """Преобразовать user в dict для handle_question."""
        if isinstance(user, dict):
            return user
        return {
            'chat_id': getattr(user, 'chat_id', None),
            'name': getattr(user, 'name', None),
            'language': getattr(user, 'language', 'ru'),
            'mode': getattr(user, 'mode', 'marathon'),
            'occupation': getattr(user, 'occupation', None),
            'completed_topics': getattr(user, 'completed_topics', []),
            'current_topic_index': getattr(user, 'current_topic_index', 0),
            'complexity_level': getattr(user, 'complexity_level', 1),
            'interests': getattr(user, 'interests', []),
            'goals': getattr(user, 'goals', ''),
            'assessment_state': getattr(user, 'assessment_state', None),
            'marathon_status': getattr(user, 'marathon_status', 'not_started'),
            'marathon_start_date': getattr(user, 'marathon_start_date', None),
            'active_days_streak': getattr(user, 'active_days_streak', 0),
            'active_days_total': getattr(user, 'active_days_total', 0),
            'longest_streak': getattr(user, 'longest_streak', 0),
            'last_active_date': getattr(user, 'last_active_date', None),
            'feed_status': getattr(user, 'feed_status', 'not_started'),
            'created_at': getattr(user, 'created_at', None),
            'onboarding_completed': getattr(user, 'onboarding_completed', False),
        }

    def _detect_service_intent(self, question: str) -> Optional[str]:
        """Определяет, относится ли вопрос к конкретному сервису.

        Если да — возвращает service_id для deep link.
        """
        q = question.lower()
        keyword_map = {
            "learning": ["учи", "урок", "тем", "марафон", "лент", "learn", "lesson", "marathon", "feed"],
            "plans": ["план", "рп", "отчет", "report", "plan"],
            "notes": ["замет", "note"],
            "progress": ["прогресс", "статистик", "progress"],
            "assessment": ["тест", "оценк", "assessment", "test"],
            "settings": ["настрой", "setting", "язык", "language"],
        }

        for service_id, keywords in keyword_map.items():
            if any(kw in q for kw in keywords):
                if registry.get(service_id):
                    return service_id

        return None

    async def _load_session_context(self, user) -> dict:
        """Загрузить consultation session context из current_context в DB."""
        raw = user.get('current_context') if isinstance(user, dict) else getattr(user, 'current_context', None)
        if isinstance(raw, str):
            try:
                return json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                return {}
        return raw or {}

    async def _save_session_context(self, chat_id: int, ctx: dict):
        """Сохранить consultation session context в DB."""
        from db.queries.users import update_intern
        await update_intern(chat_id, current_context=ctx)

    def _append_history(self, ctx: dict, question: str, answer: str) -> dict:
        """Добавить пару (вопрос, ответ) в conversation history.

        Новая пара хранится почти целиком, предыдущая последняя сжимается до головы и хвоста.
        """
        history = ctx.get('consultation_history', [])
        if history:
            history[-1] = {
                'q': _head_tail(history[-1]['q'], *OLD_PAIR_Q),
                'a': _head_tail(history[-1]['a'], *OLD_PAIR_A),
            }
        history.append({
            'q': _head_tail(question, *LAST_PAIR_Q),
            'a': _head_tail(answer, *LAST_PAIR_A),
        })
        # Оставляем последние MAX_HISTORY_PAIRS пар
        if len(history) > MAX_HISTORY_PAIRS:
            history = history[-MAX_HISTORY_PAIRS:]
        ctx['consultation_history'] = history
        ctx['consultation_last_activity'] = time.time()
        return ctx

    @staticmethod
    def _dialog_is_live(ctx: dict) -> bool:
        """True if this session has a conversation to continue (the timeout is checked by the caller).

        Old path: the bot's own history. Thread mode (release B1): the bot keeps no copy, so an
        answered agent turn with a recorded activity time counts; the flag alone does not, and it
        is ignored once the mode is switched off (rollback), because the old path has no history then.
        """
        if ctx.get('consultation_history'):
            return True
        from engines.shared import interlocutor_client as ic
        return bool(
            ic.thread_mode_enabled()
            and ctx.get('agent_thread_live')
            and ctx.get('consultation_last_activity')
        )

    @staticmethod
    def _is_last_answer_in_history(ctx: dict, answer: str) -> bool:
        """True, если answer уже стоит последним ответом бота в истории диалога.

        Сравниваются начало (200 символов) и конец (100): в истории ответ может быть сжат или
        с подписью роли в хвосте, а два разных ответа редко совпадают и началом, и концом.
        """
        history = ctx.get('consultation_history') or []
        text = (answer or '').strip()
        stored = history[-1].get('a', '') if history else ''
        return bool(text and stored.strip().startswith(text[:200]) and text[-100:] in stored)

    def _build_history_messages(self, ctx: dict, current_question: str) -> list:
        """Собрать messages[] для Claude из conversation history."""
        messages = []
        history = ctx.get('consultation_history', [])
        for pair in history:
            messages.append({"role": "user", "content": pair['q']})
            messages.append({"role": "assistant", "content": pair['a']})
        # Текущий вопрос — последнее user-сообщение
        messages.append({"role": "user", "content": current_question})
        return messages

    def _clear_session(self, ctx: dict, reason: str = "unknown") -> dict:
        """Очистить consultation session данные из context.

        reason (exit | timeout | end_session | role_entry) попадает в лог: по нему видно,
        стёрта история по замыслу или потеряна (РП-498 Ф17). Пустую сессию не логируем.
        """
        pairs = len(ctx.get('consultation_history') or [])
        if pairs:
            logger.info(f"[Consultation] session cleared: reason={reason} pairs={pairs}")
        ctx.pop('consultation_history', None)
        ctx.pop('agent_thread_live', None)  # 'agent_thread_dirty' stays: a failed erase is retried later
        ctx.pop('consultation_last_activity', None)
        ctx.pop('qa_comment_id', None)
        ctx.pop('consultation_topic', None)  # темы недели Ленты (РП-498 Ф17)
        ctx.pop('active_free_role', None)  # WP-498 Ф13: не переживает новую сессию
        return ctx

    async def enter(self, user, context: dict = None) -> Optional[str]:
        """
        Обрабатываем вопрос пользователя.

        Context содержит:
        - question: текст вопроса (без префикса ?)
        - previous_state: откуда пришли
        - refinement: True если это уточнение (из callback)
        - previous_answer: предыдущий ответ (для refinement)
        - refinement_round: номер раунда (2, 3)
        - comment_mode: True если ожидаем текст замечания
        - comment_qa_id: ID записи для замечания

        Returns:
        - None → остаёмся в стейте (persistent session)
        - "done" → доступ запрещён → возврат
        """
        context = context or {}

        # --- Проверка доступа (подписка/триал) ---
        chat_id = self._get_chat_id(user)
        # WP-498 Ф13 (05.09, находка Fable-ревью): _load_session_context — синхронное
        # чтение уже загруженного поля user['current_context'], без похода в БД —
        # дешёво вызвать здесь же, до платёжного барьера — дубль загрузки ниже убран.
        session_ctx = await self._load_session_context(user)
        _entry_role = _role_exempt_from_paywall(
            context.get('question', '') or '', context.get('force_role'),
        )
        # Бесплатная роль остаётся бесплатной на всю персистентную сессию
        # консультации, не только на первое сообщение — иначе follow-up без
        # ролевой лексики («да, на втором задании») снова падает на платный
        # барьер. Сбрасывается в _clear_session() при выходе/таймауте.
        if _entry_role is not None:
            session_ctx['active_free_role'] = _entry_role
            if chat_id:
                await self._save_session_context(chat_id, session_ctx)
        _paywall_exempt = _is_paywall_exempt(_entry_role, session_ctx)
        _history = session_ctx.get('consultation_history') or []
        logger.info(
            f"[Consultation] enter: chat_id={chat_id}, force_role={context.get('force_role')}, "
            f"question={bool(context.get('question'))}, paywall_exempt_role={_entry_role}, "
            f"sticky_free_role={session_ctx.get('active_free_role')}, "
            f"history_pairs={len(_history)}, "
            f"history_chars={sum(len(p.get('q', '')) + len(p.get('a', '')) for p in _history)}"
        )
        if chat_id and not _paywall_exempt:
            from core.access import access_layer
            has_access = await access_layer.has_access(chat_id, 'consultation')
            logger.info(f"[Consultation] access check for chat_id={chat_id}: {has_access}")
            if not has_access:
                lang = self._get_lang(user)
                text, kb = await access_layer.get_paywall('consultation', lang)
                await self.send(user, text, reply_markup=kb)
                return "done"

        # --- Comment mode: ожидаем текст замечания ---
        if context.get('comment_mode'):
            lang = self._get_lang(user)
            qa_id = context.get('comment_qa_id')
            # Сохраняем qa_id в current_context для handle()
            chat_id = self._get_chat_id(user)
            if chat_id and qa_id:
                ctx = await self._load_session_context(user)
                ctx['qa_comment_id'] = qa_id
                ctx['consultation_last_activity'] = time.time()  # замечание тоже активность: окно не истекает посреди него
                await self._save_session_context(chat_id, ctx)
            await self.send(user, t('consultation.comment_prompt', lang))
            return None  # Остаёмся в стейте, ждём текст

        question = context.get('question', '')
        lang = self._get_lang(user)
        is_refinement = context.get('refinement', False)
        previous_answer = context.get('previous_answer', '')
        refinement_round = context.get('refinement_round', 1)

        # Любой новый вопрос («Подробнее», вопрос с «?», вопрос из Ленты) отменяет ожидание
        # замечания: «Подробнее» раньше отменял его через exit() при самопереходе, а без снятия флага
        # следующий текст ушёл бы в замечание, а не в диалог. Запись явная: ответ может не дойти до конца.
        if question and session_ctx.pop('qa_comment_id', None) is not None and chat_id:
            await self._save_session_context(chat_id, session_ctx)

        # WP-156: Explicit role entry (/navigator) — save in session, show greeting
        force_role = context.get('force_role')
        if force_role and force_role in _FORCE_ROLE_COMMANDS:
            if chat_id:
                # WP-498 Ф13 (05.09, второй раунд Fable-ревью): раньше здесь
                # заново грузился ОТДЕЛЬНЫЙ session_ctx_fr тем же chat_id и
                # сохранялся поверх — стирал active_free_role, записанный
                # выше в этом же вызове enter() (правило одного источника
                # правды на сессию). Теперь переиспользуем session_ctx;
                # active_free_role ставим заново ПОСЛЕ _clear_session, т.к.
                # она его тоже чистит (новая сессия роли).
                # The agent's thread ends with the old session too; re-entry skips exit().
                await self._forget_agent_thread(chat_id, session_ctx, "role_entry")
                self._clear_session(session_ctx, reason="role_entry")  # New session for role
                session_ctx['force_role'] = force_role
                session_ctx['active_free_role'] = force_role
                session_ctx['consultation_last_activity'] = time.time()
                await self._save_session_context(chat_id, session_ctx)

            if not question:
                # No question yet — show role greeting and wait
                from engines.shared.consultation_tools import ROLE_TRANSITION
                transition = ROLE_TRANSITION.get(force_role, {})
                greeting = transition.get(lang, transition.get("ru", ""))
                if greeting:
                    await self.send(user, greeting, parse_mode="Markdown")
                role_hint = {
                    'navigator': {
                        'ru': "Задай вопрос, и я помогу выбрать путь развития. Например:\n• _С чего начать?_\n• _Какую программу выбрать?_\n• _Как спланировать неделю?_",
                        'en': "Ask a question and I'll help you choose a learning path. For example:\n• _Where to start?_\n• _Which program to choose?_\n• _How to plan my week?_",
                    },
                    'diagnostician': {
                        'ru': "Я помогу определить твою ступень. Задай вопрос или скажи:\n• _Какая у меня ступень?_\n• _Протестируй меня_",
                        'en': "I'll help determine your level. Ask a question or say:\n• _What's my level?_\n• _Test me_",
                    },
                }
                hint = role_hint.get(force_role, {}).get(lang, role_hint.get(force_role, {}).get('ru', ''))
                if hint:
                    await self.send(user, hint, parse_mode="Markdown")
                return None  # Stay — waiting for question

        if not question:
            await self.send(user, t('consultation.no_question', lang))
            return None  # Остаёмся — ждём вопрос

        # Лента передаёт темы недели (РП-498 Ф17): они живут до конца сессии, чтобы и реплики после первого
        # ответа знали тему. Запоминаем до быстрых путей (ответ о боте, FAQ), иначе первый такой ответ их терял.
        if context.get('context_topic'):
            session_ctx['consultation_topic'] = context['context_topic']

        # session_ctx уже загружен выше (до платёжного барьера, Ф13).
        _answer_for_history = ""  # Трекинг ответа для записи в history

        # РП-262 Ф4: каждому, кто прошёл проверку подписки выше, отвечает агент платформы (бот только
        # окно); бесплатные роли (без проверки подписки) остаются на прежнем пути. Любой сбой агента
        # возвращает False, и ниже идёт прежний путь. Стоит до быстрых ответов: они перехватывали вопросы.
        _agent_notes: dict = {}
        if not is_refinement and await self._answer_via_interlocutor(
            user, chat_id, question, session_ctx, lang, paid_access=not _paywall_exempt,
            turn_ref=context.get('turn_ref'), notes=_agent_notes,
        ):
            return None

        # --- Meta-question fast path: "кто ты?", "что умеешь?" → instant rich response ---
        if not is_refinement:
            meta_answer = _match_meta_question(question, lang)
            if meta_answer:
                logger.info(f"[Consultation] Meta-question match: len={len(question)} → instant response")
                reply_markup = None
                chat_id_meta = self._get_chat_id(user)
                if chat_id_meta:
                    try:
                        qa_id = await save_qa(
                            chat_id=chat_id_meta,
                            mode=self._get_mode(user),
                            context_topic='',
                            question=question,
                            answer=meta_answer,
                        )
                        if qa_id:
                            reply_markup = _build_feedback_keyboard(qa_id, 1, lang)
                    except Exception as e:
                        logger.warning(f"Meta FAQ save_qa error: {e}")
                parts = prepare_html_parts(meta_answer)
                for i, part in enumerate(parts):
                    is_last = (i == len(parts) - 1)
                    kb = reply_markup if is_last else None
                    await self.send(user, part, parse_mode="HTML", reply_markup=kb)
                # Сохраняем в history + остаёмся в стейте
                self._append_history(session_ctx, question, meta_answer)
                await self._save_session_context(chat_id, session_ctx)
                logger.info(f"[Consultation] Persistent session: staying after meta-answer")
                return None

        # --- Триггер глубокого поиска: "ИИ ..." / "AI ..." → пропустить FAQ, сразу L3 ---
        deep_search = is_refinement
        if not is_refinement:
            _DEEP_PREFIXES = ("ии ", "аи ", "ai ")
            q_check = question.lower()
            for prefix in _DEEP_PREFIXES:
                if q_check.startswith(prefix):
                    question = question[len(prefix):].strip()
                    deep_search = True
                    break

        # DP.D.044: Early role detection — перед FAQ и structured lookup
        # Если вопрос для Навигатора/Диагноста → пропустить FAQ, идти в L3
        _early_role = _detect_role(question) if not is_refinement else None
        _skip_faq = bool(_early_role)  # Отдельный флаг, не перегружаем deep_search
        # A question about the person's own WP list must reach the registry (L3), not a canned
        # FAQ reply that only points to /rp (WP-262, acceptance 02.12). The structured lookup
        # stays: it only adds marathon data to the model context.
        _own_wp_list = is_wp_query(question)

        typing_task = None
        try:
            # --- L0: Structured Lookup (YAML данные марафона из RAM, ~0ms) ---
            # Проверяем ДО FAQ: если есть точные данные марафона — FAQ не нужен
            structured_hit = None if (deep_search or _skip_faq) else structured_lookup(question, lang)
            structured_context = format_structured_context(structured_hit, lang) if structured_hit else ""

            # --- L1: FAQ-матч (только если L0 не нашёл структурированных данных) ---
            faq_answer = None if (deep_search or structured_hit or is_refinement or _skip_faq or _own_wp_list) else match_faq(question, lang)
            if faq_answer:
                _answer_for_history = faq_answer
                response = self._format_response(faq_answer, [], lang)
                # Hint + кнопка «Подробнее» для глубокого поиска через ИИ
                hint = t('consultation.faq_hint', lang)
                response += f"\n\n{hint}"
                # Сохраняем FAQ в qa_log для кнопки refine
                reply_markup = None
                chat_id_faq = self._get_chat_id(user)
                if chat_id_faq:
                    try:
                        qa_id = await save_qa(
                            chat_id=chat_id_faq,
                            mode=self._get_mode(user),
                            context_topic='',
                            question=question,
                            answer=faq_answer,
                        )
                        if qa_id:
                            reply_markup = InlineKeyboardMarkup(inline_keyboard=[[
                                InlineKeyboardButton(
                                    text=t('consultation.btn_refine', lang),
                                    callback_data=f"qa_refine_{qa_id}"
                                )
                            ]])
                    except Exception as e:
                        logger.warning(f"FAQ save_qa error: {e}")
                parts = prepare_html_parts(response)
                for i, part in enumerate(parts):
                    is_last = (i == len(parts) - 1)
                    kb = reply_markup if is_last else None
                    await self.send(user, part, parse_mode="HTML", reply_markup=kb)
            else:
                # Показываем индикатор обработки
                if is_refinement:
                    await self.send(user, t('consultation.refine_thinking', lang))
                else:
                    await self.send(user, t('consultation.thinking', lang))

                # Продлеваем typing на время тяжёлой операции (>5 сек)
                typing_task = self._keep_typing(chat_id)

                # --- L3: единый путь → tool_use для ВСЕХ вопросов (T1-T4) ---
                # LLM сам решает через tools: искать в knowledge base или в bot_info
                # Темы недели Ленты, запомненные в сессии; иначе - текущая тема марафона
                context_topic = session_ctx.get('consultation_topic') or self._get_current_topic(user)
                intern_dict = self._user_to_dict(user)
                bot_context = get_self_knowledge(lang)

                # L1 structured data → prepend to bot_context
                if structured_context:
                    bot_context = structured_context + "\n\n" + bot_context

                # Refinement: inject previous answer
                if is_refinement and previous_answer:
                    # Ответ уже последним сообщением бота в истории диалога (она идёт в messages
                    # ниже): второй раз его текст не цитируем, оставляем только указание «подробнее».
                    if self._is_last_answer_in_history(session_ctx, previous_answer):
                        quoted_answer = {
                            'ru': "(он выше в диалоге, последним сообщением бота)",
                            'en': "(it is above in the dialog, the last bot message)",
                        }.get(lang, "(see above in the dialog)")
                    else:
                        quoted_answer = _head_tail(previous_answer, *PREVIOUS_ANSWER_QUOTE)
                    # Short previous_answer (< 400 chars) means it was a FAQ hit —
                    # it may not be related to the question. Use direct instruction
                    # instead of "expand aspects" which is meaningless in that case.
                    if len(previous_answer) < 400:
                        refinement_instruction = {
                            'ru': f"\n\nПРЕДЫДУЩИЙ ОТВЕТ БОТА:\n{quoted_answer}\n\nПользователь хочет узнать подробнее. Дай конкретный практический ответ на его вопрос, используя найденную информацию. Если предыдущий ответ не отвечал на вопрос напрямую — сосредоточься на точном ответе.",
                            'en': f"\n\nPREVIOUS BOT ANSWER:\n{quoted_answer}\n\nThe user wants more detail. Give a concrete practical answer to their question using found information. If the previous answer did not directly address the question — focus on answering it precisely.",
                        }.get(lang, f"\n\nPREVIOUS ANSWER:\n{quoted_answer}\n\nGive a precise practical answer to the user's question.")
                    else:
                        refinement_instruction = {
                            'ru': f"\n\nПРЕДЫДУЩИЙ ОТВЕТ (пользователь хочет подробнее):\n{quoted_answer}\n\nДай более детальный, глубокий ответ. Раскрой аспекты, которые не были затронуты выше.",
                            'en': f"\n\nPREVIOUS ANSWER (user wants more detail):\n{quoted_answer}\n\nGive a more detailed answer. Cover aspects not addressed above.",
                        }.get(lang, f"\n\nPREVIOUS ANSWER:\n{quoted_answer}\n\nGive more detail.")
                    bot_context += refinement_instruction
                elif deep_search:
                    depth_instruction = {
                        'ru': "\n\nИНСТРУКЦИЯ ГЛУБИНЫ: Дай развёрнутый ответ, используя ВСЕ доступные фрагменты из контекста. Если в контексте есть связи между темами — покажи их. Если есть примеры — приведи. НО НЕ выдумывай то, чего в контексте нет.",
                        'en': "\n\nDEPTH INSTRUCTION: Give a comprehensive answer using ALL available context fragments. Show connections between topics if present. Cite examples from context. But DO NOT invent what is not in the context.",
                    }.get(lang, "\n\nDEPTH INSTRUCTION: Use ALL context fragments. Do not invent.")
                    bot_context += depth_instruction

                # L1 structured data for deep search
                if deep_search and not is_refinement and not structured_context:
                    hit = structured_lookup(question, lang)
                    if hit:
                        sc = format_structured_context(hit, lang)
                        if sc:
                            bot_context = sc + "\n\n" + bot_context

                # Определяем тир (DP.ARCH.002)
                user_chat_id = self._get_chat_id(user)
                tier, _, has_dt = await self._detect_tier(user_chat_id)

                # UITier для контекста (anti-hallucination: Claude должен знать точный тир)
                from core.tier_detector import detect_ui_tier
                ui_tier = await detect_ui_tier(user_chat_id) if user_chat_id else -1

                # Proactive DT injection: detect personal query → fetch DT data
                if has_dt:
                    from engines.shared.personal_detector import detect_personal_query, fetch_dt_context
                    dt_paths = detect_personal_query(question)
                    if dt_paths:
                        dt_context = await fetch_dt_context(user_chat_id, dt_paths)
                        if dt_context:
                            bot_context = dt_context + "\n\n" + bot_context

                # C6: Goal → Program matching (DP.ARCH.002 § 12.8)
                user_goals = intern_dict.get('goals', '') or ''
                user_interests = intern_dict.get('interests', '') or ''
                if user_goals or user_interests:
                    from config.conversion import match_goals_to_program, PROGRAM_NAMES
                    from config.settings import PLATFORM_URLS
                    matched_program = match_goals_to_program(user_goals, user_interests)
                    if matched_program:
                        pname = PROGRAM_NAMES[matched_program].get(lang, PROGRAM_NAMES[matched_program]["ru"])
                        purl = PLATFORM_URLS[matched_program]
                        goal_hint = {
                            'ru': f"\n\nПЕРСОНАЛЬНАЯ РЕКОМЕНДАЦИЯ: На основе целей пользователя лучше всего подходит программа «{pname}»: {purl}. Упомяни это, если вопрос про развитие или «что дальше».",
                            'en': f"\n\nPERSONAL RECOMMENDATION: Based on user goals, the best-fit program is «{pname}»: {purl}. Mention this if the question is about development, learning, or 'what's next'.",
                        }.get(lang, '')
                        if goal_hint:
                            bot_context += goal_hint

                from engines.shared import handle_question_with_tools
                from engines.shared.consultation_tools import (
                    load_role_prompt,
                    get_role_footer,
                    ROLE_TRANSITION,
                )

                # WP-262 wave 0: the personal CLAUDE.md is no longer read from GitHub with the
                # bot's token; the platform agent path does not use it either.

                # DP.D.044: Role routing — detect if question needs Navigator or Diagnostician
                # WP-156: force_role applies to the FIRST question in /navigator session,
                # then clears. Subsequent questions use _detect_role() only.
                _session_force_role = session_ctx.get('force_role')
                if _session_force_role:
                    detected_role = _session_force_role
                    # Clear force_role after first use — subsequent questions route normally
                    del session_ctx['force_role']
                else:
                    detected_role = _detect_role(question) if not is_refinement else None
                role_prompt = None
                role_context_extra = None
                mentor_intent = None
                mentor_trace_requested = False
                if detected_role:
                    role_prompt = load_role_prompt(detected_role)
                    if role_prompt:
                        # L2 Role Attribution: transition message
                        transition = ROLE_TRANSITION.get(detected_role, {})
                        transition_msg = transition.get(lang, transition.get("ru", ""))
                        if transition_msg:
                            await self.send(user, transition_msg, parse_mode="Markdown")
                        logger.info(f"Consultation: role switch → {detected_role} for user {user_chat_id}")

                        # WP-498 Ф5.1 (DP.M.386): mentor context-sufficiency gate,
                        # шаг 1 — детерминированный RAG-поиск PD.METHOD.* ДО
                        # генерации. Результат идёт ВНУТРЬ диспетчер-промпта
                        # (role_context_extra), не проверяется post-hoc.
                        if detected_role == "mentor":
                            from engines.shared.mentor_grounding import (
                                mentor_grounding_search,
                                format_grounding_section,
                            )
                            from engines.shared.mentor_concept_naming import (
                                format_concept_naming_section,
                            )
                            from engines.shared.mentor_trace import format_trace_section
                            from engines.shared.mentor_recommendation_context import fetch_context_section
                            mentor_intent = detect_mentor_intent(question)
                            if mentor_intent == MENTOR_INTENT_CONCEPT_NAMING:
                                # WP-498 Ф11: понятие IWE, не метод практикума —
                                # словарь понятий вместо RAG-поиска PD.METHOD.*.
                                role_context_extra = format_concept_naming_section(lang)
                            else:
                                grounding = await mentor_grounding_search(question, user_chat_id)
                                # WP-498 Ф19: служебная строка основания и шага — для машинной
                                # проверки диагноза и рекомендации (снимается до показа).
                                role_context_extra = (
                                    format_grounding_section(grounding, lang)
                                    + await fetch_context_section(user_chat_id)
                                    + format_trace_section(lang)
                                )
                                mentor_trace_requested = True

                # Conversation history → multi-turn messages
                history_messages = self._build_history_messages(session_ctx, question) if session_ctx.get('consultation_history') else None

                _t0 = time.time()
                answer, sources = await handle_question_with_tools(
                    question=question,
                    intern=intern_dict,
                    context_topic=context_topic,
                    bot_context=bot_context,
                    has_digital_twin=has_dt,
                    tier=tier,
                    is_refinement=is_refinement,
                    conversation_messages=history_messages,
                    ui_tier=ui_tier,
                    role_prompt_override=role_prompt,
                    role_context_extra=role_context_extra,
                )
                logger.info("[Consultation] handle_question_with_tools done in %dms user=%s", int((time.time() - _t0) * 1000), user_chat_id)

                # WP-498 Ф11: служебный маркер CONCEPT_NAMED снимается ДО показа
                # участнику; событие — только после трёх детерминированных проверок.
                if mentor_intent == MENTOR_INTENT_CONCEPT_NAMING:
                    from engines.shared.mentor_concept_naming import (
                        emit_concept_named,
                        extract_concept_marker,
                        resolve_session_type,
                        validate_named_concept,
                    )
                    answer, named_concept_id = extract_concept_marker(answer)
                    named_entry = validate_named_concept(named_concept_id, answer)
                    if named_entry:
                        await emit_concept_named(
                            user_chat_id, named_concept_id, named_entry,
                            resolve_session_type(session_ctx),
                        )

                # WP-498 Ф19: служебная строка снимается до показа; в журнал — только коды.
                if mentor_trace_requested:
                    from engines.shared.mentor_trace import process_mentor_answer
                    answer = process_mentor_answer(answer, user_chat_id)

                # В историю - ответ без подписи роли: подпись и «Источники» нужны читателю, а модели
                # в хвосте ответа нужна последняя фраза (встречное предложение), не подпись.
                _answer_for_history = answer

                # L1 Role Attribution: footer with role signature
                if detected_role and role_prompt:
                    footer = get_role_footer(detected_role, lang)
                    if footer:
                        answer = answer.rstrip() + f"\n\n_{footer}_"

                _sticky_role = session_ctx.get('active_free_role')
                logger.info(
                    f"Consultation: T{tier}{' role=' + detected_role if detected_role else ''}"
                    f"{' sticky_role=' + _sticky_role if _sticky_role else ''} for user {user_chat_id}"
                )

                response = self._format_response(answer, sources, lang)

                typing_task.cancel()

                # Добавляем deep link если вопрос относится к сервису
                # (пропускаем если LLM уже упомянул команду в ответе)
                if response:
                    service_id = self._detect_service_intent(question)
                    if service_id:
                        service = registry.get(service_id)
                        if service and service.command and service.command not in response:
                            response += f"\n\n{service.icon} {t('consultation.try_service', lang)}: {service.command}"

                # Отправляем ответ с кнопками feedback
                chat_id = self._get_chat_id(user)
                qa_id = await get_latest_qa_id(chat_id) if chat_id else None

                reply_markup = None
                if qa_id:
                    reply_markup = _build_feedback_keyboard(qa_id, refinement_round, lang)

                parts = prepare_html_parts(response)
                for i, part in enumerate(parts):
                    is_last = (i == len(parts) - 1)
                    kb = reply_markup if is_last else None
                    await self.send(user, part, parse_mode="HTML", reply_markup=kb)
                if _agent_notes.get('login_invite'):
                    # F10: the person has no pass, so the agent could not answer; invite to sign in.
                    await self.send(user, t('consultation.login_invite', lang))

        except Exception as e:
            if typing_task:
                typing_task.cancel()
            logger.error(f"Consultation error: {e}", exc_info=True)
            await self.send(user, t('consultation.error', lang))
            return None

        # Сохраняем ответ в conversation history + записываем активный день
        try:
            if question and _answer_for_history:
                self._append_history(session_ctx, question, _answer_for_history)
                await self._save_session_context(chat_id, session_ctx)
                logger.info(f"[Consultation] History saved, {len(session_ctx.get('consultation_history', []))} pairs")
                # Записываем активный день (fire-and-forget)
                if chat_id:
                    from db.queries.activity import record_active_day
                    _in_background(record_active_day(chat_id, 'question_asked', mode=self._get_mode(user)), "active day")
        except Exception as e:
            logger.warning(f"Consultation history save error: {e}")

        # Persistent session: остаёмся в стейте
        return None

    async def _answer_via_interlocutor(
        self, user, chat_id, question: str, session_ctx: dict, lang: str, *, paid_access: bool,
        turn_ref: Optional[str] = None, notes: Optional[dict] = None,
    ) -> bool:
        """Ответ агента платформы (РП-262 Ф4). True - ответ показан, False - работает прежний путь.

        paid_access: человек прошёл проверку подписки (не бесплатная роль).
        turn_ref / notes: выпуск А (Ф10); turn_ref даёт стабильный ключ повтора, notes получает метку
        «нет пропуска: показать приглашение войти».
        """
        from engines.shared import interlocutor_client

        if not chat_id or not paid_access or not interlocutor_client.is_enabled():
            return False
        if interlocutor_client.thread_mode_enabled():
            return await self._answer_in_thread_mode(
                user, chat_id, question, session_ctx, lang, turn_ref=turn_ref, notes=notes
            )
        await self.send(user, t('consultation.thinking', lang))
        typing_task = self._keep_typing(chat_id)
        try:
            result = await interlocutor_client.ask(
                chat_id, question, session_ctx.get('consultation_history'), lang
            )
        finally:
            typing_task.cancel()
        if not result:
            return False
        if result.get("outcome") == "need_confirmation":
            # Gateway text goes out as plain text: no markdown/HTML conversion, so foreign markup stays literal.
            await self.send(user, interlocutor_client.confirmation_text(result))
            return True
        answer = result["text"].strip()
        response = self._format_response(answer, interlocutor_client.source_labels(result.get("sources")), lang)
        for part in prepare_html_parts(response):
            await self.send(user, part, parse_mode="HTML")
        if result.get("outcome") != "answer":
            # A status from the agent (e.g. own model key refused) is shown, not remembered.
            return True
        try:
            self._append_history(session_ctx, question, answer)
            await self._save_session_context(chat_id, session_ctx)
            from db.queries.activity import record_active_day
            _in_background(record_active_day(chat_id, 'question_asked', mode=self._get_mode(user)), "active day")
        except Exception as e:
            logger.warning(f"[Consultation] interlocutor history save error: {type(e).__name__}")
        return True

    @staticmethod
    def _count(kind: str, elapsed_ms: int = 0) -> None:
        """Fire-and-forget counter of release A (F10); a failure never reaches the person."""
        from db.queries import interlocutor_stats

        _in_background(interlocutor_stats.bump(kind, elapsed_ms), "interlocutor counter")

    async def _answer_in_thread_mode(
        self, user, chat_id, question: str, session_ctx: dict, lang: str, *,
        turn_ref: Optional[str], notes: Optional[dict],
    ) -> bool:
        """Release A (WP-262 F10): the agent keeps the thread, the bot sends no history.

        answer / agent_message -> shown; no pass -> old path (with history) plus an invitation to sign in;
        a temporary failure -> one retry with the same turn_id, then "unavailable", the bot does not answer.
        """
        from engines.shared import interlocutor_client as ic

        turn_id = ic.make_turn_id(chat_id, turn_ref)
        await self.send(user, t('consultation.thinking', lang))
        typing_task = self._keep_typing(chat_id)
        try:
            async with ic.chat_lock(chat_id):
                if session_ctx.get('agent_thread_dirty') and await ic.forget(chat_id) == "forgotten":
                    # An earlier "forget" failed: the old thread is gone now, the new question starts clean.
                    session_ctx.pop('agent_thread_dirty', None)
                result = await ic.turn(chat_id, question, None, lang, turn_id, send_history=False)
                if result.kind == ic.KIND_RETRIABLE:
                    self._count("retry")
                    await asyncio.sleep(ic.RETRY_PAUSE_S)
                    result = await ic.turn(chat_id, question, None, lang, turn_id, send_history=False)
                if result.kind == ic.KIND_ANSWER:
                    await self._mark_thread_live(chat_id, session_ctx)
        finally:
            typing_task.cancel()
        self._count("turn", result.ms)

        if result.kind == ic.KIND_DISABLED:
            return False
        if result.kind == ic.KIND_NO_PASS:
            self._count("no_pass")
            if notes is not None:
                notes['login_invite'] = True
            return False
        if result.kind == ic.KIND_NEED_CONFIRMATION:
            self._count(result.kind)
            # Plain text, no markdown/HTML conversion: foreign markup stays literal; no forget keyboard.
            await self.send(user, ic.confirmation_text(result.data))
            return True
        if result.kind in (ic.KIND_ANSWER, ic.KIND_AGENT_MESSAGE):
            self._count(result.kind)
            answer = result.data["text"].strip()
            response = self._format_response(answer, ic.source_labels(result.data.get("sources")), lang)
            parts = prepare_html_parts(response)
            keyboard = _build_forget_keyboard(lang) if result.kind == ic.KIND_ANSWER else None
            for i, part in enumerate(parts):
                await self.send(
                    user, part, parse_mode="HTML",
                    reply_markup=keyboard if i == len(parts) - 1 else None,
                )
            if result.kind == ic.KIND_ANSWER:
                from db.queries.activity import record_active_day
                _in_background(record_active_day(chat_id, 'question_asked', mode=self._get_mode(user)), "active day")
            return True
        # temporary failure after the retry, or an unexpected answer: the bot does not answer itself
        self._count("unavailable" if result.kind == ic.KIND_RETRIABLE else "error")
        await self.send(user, t('consultation.agent_unavailable', lang))
        return True

    async def _mark_thread_live(self, chat_id, session_ctx: dict) -> None:
        """Release B1 (WP-262 F10): the agent holds the thread, the bot keeps no copy of the answer.

        Only the markers of a live conversation are stored, in one write: the flag and the activity
        time (the 15-minute window and short replies depend on them). The caller holds the chat lock,
        so a "Forget" pressed meanwhile runs after this write and clears it.
        """
        session_ctx['agent_thread_live'] = True
        session_ctx['consultation_last_activity'] = time.time()
        try:
            await self._save_session_context(chat_id, session_ctx)
        except Exception as e:
            logger.warning(f"[Consultation] thread live marker save error: {type(e).__name__}")

    async def _forget_agent_thread(self, chat_id, ctx: dict, reason: str) -> None:
        """Release A: erase the agent's thread when the conversation ends (exit, timeout, "End").

        Only when the bot saw an answered turn (a thread can exist) and the mode is on. A failure is
        counted and never blocks leaving; the agent's 30-minute lifetime is the upper bound then.
        """
        from engines.shared import interlocutor_client as ic

        if not chat_id or not ic.thread_mode_enabled():
            return
        if not (ctx.get('agent_thread_live') or ctx.get('agent_thread_dirty')):
            return  # the agent never answered this person here (old path, free role): nothing to erase
        try:
            async with ic.chat_lock(chat_id):
                outcome = await ic.forget(chat_id)
        except Exception as e:
            logger.warning(f"[Consultation] forget error ({reason}): {type(e).__name__}")
            outcome = "failed"
        logger.info(f"[Consultation] forget reason={reason} outcome={outcome}")
        _mark_thread_after_forget(ctx, outcome)
        if outcome != "skipped":
            self._count(f"forget_{outcome}")

    def _format_response(self, answer: str, sources: list, lang: str) -> str:
        """Форматируем ответ с источниками."""
        response = answer

        if sources:
            sources_text = ", ".join(sources[:2])
            response += f"\n\n📚 _{t('consultation.sources', lang)}: {sources_text}_"

        return response

    async def handle(self, user, message: Message) -> Optional[str]:
        """
        Обрабатываем followup вопросы и замечания.

        Returns:
        - "followup" → обрабатываем ещё один вопрос (→ _same)
        - "done" → возврат в предыдущий стейт (→ _previous)
        - None → остаёмся (ожидаем текст замечания)
        """
        text = (message.text or "").strip()
        lang = self._get_lang(user)
        chat_id = self._get_chat_id(user)

        # --- Проверяем: ожидаем ли замечание? ---
        ctx = await self._load_session_context(user)
        qa_comment_id = ctx.get('qa_comment_id')

        if qa_comment_id and text and not text.startswith('?'):
            # Сохраняем замечание
            from db.queries.qa import update_qa_comment
            try:
                await update_qa_comment(qa_comment_id, text)
                # Auto-triage (fire-and-forget)
                from core.feedback_triage import triage_feedback
                _in_background(triage_feedback(qa_comment_id, "comment"), "feedback triage")
                # Очищаем флаг
                del ctx['qa_comment_id']
                ctx['consultation_last_activity'] = time.time()
                if chat_id:
                    await self._save_session_context(chat_id, ctx)
                # Подтверждение + подсказка с кнопкой "Завершить"
                end_kb = InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(
                        text=t('consultation.btn_end_session', lang),
                        callback_data="qa_end_session"
                    )
                ]])
                msg = t('consultation.comment_saved', lang) + "\n\n" + t('consultation.session_hint', lang)
                await self.send(user, msg, reply_markup=end_kb)
            except Exception as e:
                logger.error(f"Comment save error: {e}")
                await self.send(user, t('consultation.error', lang))
            return None  # Остаёмся в сессии после замечания

        # --- Проверка таймаута (15 мин неактивности, SESSION_TIMEOUT_SEC) ---
        last_activity = ctx.get('consultation_last_activity', 0)
        timed_out = last_activity and (time.time() - last_activity) > SESSION_TIMEOUT_SEC

        # WP-156: Preserve force_role from session context for follow-up questions
        _session_role = ctx.get('force_role')

        # --- Вопрос с "?" → явный новый вопрос ---
        if text.startswith('?'):
            question = text[1:].strip()
            if question:
                if timed_out:
                    logger.info(f"[Consultation] Session timeout for chat {chat_id}, but new question received — restarting")
                    await self._expire_session(ctx, chat_id)
                await self.enter(user, context=_question_context(question, message))
                return "followup"

        # --- Текст без "?" → follow-up вопрос ---
        # Пока диалог жив, любая непустая реплика продолжает его: «да», «ок», «опиши» отвечают на
        # предложение в конце прошлого ответа. В пустой сессии порог 3 символа остаётся: короткий
        # текст там случаен. Реплика без единой буквы или цифры («.», «👍», одинокий «?») вопросом не считается.
        live_dialog = self._dialog_is_live(ctx) and not timed_out
        if len(text) >= 3 or (live_dialog and any(ch.isalnum() for ch in text)):
            if timed_out:
                logger.info(f"[Consultation] Session timeout for chat {chat_id}, but new question received — restarting")
                await self._expire_session(ctx, chat_id)
            await self.enter(user, context=_question_context(text, message))
            return "followup"

        # Таймаут без содержательного текста → завершить
        if timed_out:
            logger.info(f"[Consultation] Session timeout for chat {chat_id}")
            await self._end_session(user, ctx, lang)
            return "done"

        # Слишком короткий текст — подсказка
        await self.send(user, t('consultation.session_hint', lang))
        return None

    async def _expire_session(self, ctx: dict, chat_id) -> None:
        """Таймаут при новом вопросе: очистить историю и сохранить это явно.

        force_role из /navigator переживает таймаут: _clear_session его не снимает.
        Раньше очистка жила только в общем объекте контекста и сохранялась побочно,
        при раннем выходе enter() терялась.
        """
        await self._forget_agent_thread(chat_id, ctx, "timeout")
        self._clear_session(ctx, reason="timeout")
        if chat_id:
            try:
                await self._save_session_context(chat_id, ctx)
            except Exception:
                # State Machine глушит исключение стейта: без перехвата реплика читателя пропала бы молча.
                # Очистка уйдёт в базу вместе с записью после ответа.
                logger.warning("[Consultation] timeout cleanup save failed, answering anyway", exc_info=True)

    async def _end_session(self, user, ctx: dict, lang: str):
        """Завершить consultation session: очистка history, прощание."""
        chat_id = self._get_chat_id(user)
        await self._forget_agent_thread(chat_id, ctx, "end_session")
        self._clear_session(ctx, reason="end_session")
        if chat_id:
            await self._save_session_context(chat_id, ctx)
        await self.send(user, t('consultation.session_ended', lang))
        logger.info(f"[Consultation] Session ended for chat {chat_id}")

    async def exit(self, user) -> dict:
        """Передаём контекст обратно + очищаем session history."""
        chat_id = self._get_chat_id(user)
        if chat_id:
            try:
                ctx = await self._load_session_context(user)
                await self._forget_agent_thread(chat_id, ctx, "exit")
                self._clear_session(ctx, reason="exit")
                await self._save_session_context(chat_id, ctx)
            except Exception as e:
                logger.warning(f"Consultation exit cleanup error: {e}")
        return {
            "consultation_complete": True
        }
