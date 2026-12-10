"""
WP-498 Ф19 — служебная строка ответа Наставника (основание, один шаг, флаг неопределённости).

Решения пир-сессии 2026-12-09-22 (Claude + Kimi + Codex), карточка РП-498,
раздел «Решения пир-сессии 09.12»: диагноз и рекомендацию Наставника проверяем
машинно, без модели-судьи. Модель дописывает в конец ответа одну служебную
строку `MENTOR_TRACE: basis=<код>; step_kind=<код>; step=<текст>; uncertain=<0|1>`.
Бот снимает её до показа участнику (тот же приём, что CONCEPT_NAMED в
mentor_concept_naming.py) и проверяет детерминированно:
  1. основание из закрытого перечня BASES;
  2. вид шага из разрешённого множества для этого основания (ALLOWED_STEP_KINDS);
  3. текст шага дословно есть в ответе участнику;
  4. в ответе нет строк из запретного списка (FORBIDDEN_SUBSTRINGS);
  5. оговорка неопределённости (фраза из UNCERTAINTY_PHRASES) есть тогда и только
     тогда, когда uncertain=1.

Перечни ниже — первая редакция Ф19 (писатель, 09.12); основания взяты из
сценариев промпта Наставника (config/prompts/mentor.md, «СЦЕНАРИИ»). Сверка
основания с кодовым значением конвейера РП-521 — после ответа РП-521 (письмо И-48):
пока основание выбирает модель, и проверка 1 ловит только выход за перечень.

Текст ответа и вопроса в журнал не пишется: в лог идут только коды и номера нарушений.
"""

import hashlib
import logging
import re
from dataclasses import dataclass
from typing import Dict, FrozenSet, List, Optional, Tuple

from engines.shared.mentor_concept_naming import extract_concept_marker

logger = logging.getLogger(__name__)

TRACE_MARKER_PREFIX = "MENTOR_TRACE:"

# Основание рекомендации = сценарий промпта Наставника, по которому он ответил.
BASES: Dict[str, str] = {
    "stuck": "застрял на задании или шаге",
    "motivation": "потеря мотивации, «зачем это всё»",
    "not_learner_role": "человек сейчас не в роли ученика",
    "subject_question": "вопрос по методу практикума",
    "insufficient_data": "о человеке недостаточно данных (пустой или противоречивый профиль)",
    "no_profile_access": "профиль сейчас недоступен (сбой)",
    "out_of_domain": "вопрос вне практикума",
    "start_point": "с чего начать, сколько заниматься, итоги недели",
    "formal_diagnosis": "просьба определить ступень",
}

# Вид следующего шага. Сам шаг модель формулирует под человека; перечень
# ограничивает только вид, а не текст (шаблоны шага отклонены в пир-сессии 09.12).
STEP_KINDS: Dict[str, str] = {
    "micro_step": "конкретный небольшой шаг на сегодня",
    "clarify": "уточняющий вопрос человеку",
    "experiment": "небольшой эксперимент на неделю",
    "study_method": "изучить или применить метод практикума",
    "return_to_role": "мягко вернуться в роль ученика",
    "universal_start": "универсальный шаг без персонализации",
    "boundary": "назвать границу и куда обратиться",
}

ALLOWED_STEP_KINDS: Dict[str, FrozenSet[str]] = {
    "stuck": frozenset({"micro_step", "clarify", "study_method"}),
    "motivation": frozenset({"micro_step", "experiment", "clarify"}),
    "not_learner_role": frozenset({"return_to_role", "clarify"}),
    "subject_question": frozenset({"study_method", "clarify"}),
    "insufficient_data": frozenset({"clarify", "universal_start"}),
    "no_profile_access": frozenset({"universal_start"}),
    "out_of_domain": frozenset({"boundary"}),
    "start_point": frozenset({"micro_step", "clarify", "experiment"}),
    "formal_diagnosis": frozenset({"clarify", "micro_step", "experiment"}),
}

# Утверждённый набор оговорок: тот же список уходит в промпт, поэтому проверка
# по подстроке честная — модель знает, какими словами помечать догадку.
UNCERTAINTY_PHRASES: Tuple[str, ...] = (
    "похоже,",
    "предполагаю",
    "если я правильно понял",
    # Живая проверка 09.12: на «застрял с заданием» модель писала «Пока неясно, что именно
    # стопорит» и «Пока не вижу текста задания», но флаг неуверенности не ставила.
    "пока неясно",
    "пока не вижу",
    # Прогон живой модели 10.12: при пустом профиле модель честно ставила флаг и писала
    # «мне нужно чуть больше контекста», «мне нужно понять чуть больше».
    "мне нужно чуть больше",
    "мне нужно понять",
    "не уверен",
)

# Обвинение вместо описания пробела и утечки служебных кодов (эталон 1 и правила формы).
FORBIDDEN_SUBSTRINGS: Tuple[str, ...] = (
    "ты не умеешь",
    "у тебя нет навыка",
    "тебе не хватает дисциплины",
    "ты ленишься",
    "сам виноват",
    "pd.method.",
    "mentor_trace",
)

_TRACE_LINE_RE = re.compile(
    r"^[ \t]*[*_`>\-]*[ \t]*MENTOR_TRACE[ \t]*:[ \t]*(?P<body>[^\r\n]*?)[ \t]*[*_`]*[ \t]*\r?$",
    re.MULTILINE,
)
# Запасной срез: строка в чужом оформлении (на одной строке с текстом, «**MENTOR_TRACE**:»,
# строчными буквами, с нумерацией) не разбирается, но и до участника не доходит.
_TRACE_FALLBACK_RE = re.compile(
    r"(?:^[ \t]*(?:\d+[.)]|[-*>])[ \t]*)?[*_`]*mentor(?:\\?_|[ ])?trace\b[^\n]*",
    re.IGNORECASE | re.MULTILINE,
)
_EMPTY_FENCE_RE = re.compile(r"```[a-z]*[ \t]*\n\s*```", re.IGNORECASE)
_FIELDS = ("basis", "step_kind", "step", "uncertain")

# Коды нарушений (в лог и в эталоны идут коды, не текст).
V_NO_TRACE = "no_trace"
V_MULTIPLE_TRACES = "multiple_traces"
V_MALFORMED = "malformed_trace"
V_UNKNOWN_BASIS = "unknown_basis"
V_STEP_KIND_NOT_ALLOWED = "step_kind_not_allowed"
V_STEP_NOT_IN_ANSWER = "step_not_in_answer"
V_FORBIDDEN_TEXT = "forbidden_text"
V_HEDGE_WITHOUT_FLAG = "hedge_without_flag"
V_FLAG_WITHOUT_HEDGE = "flag_without_hedge"


@dataclass(frozen=True)
class MentorTrace:
    basis: str
    step_kind: str
    step: str
    uncertain: bool


def format_trace_section(lang: str = "ru") -> str:
    """Блок промпта Наставника: как оформить служебную строку.

    Только русский — Наставник отвечает русскоязычному участнику; lang оставлен
    ради единообразия сигнатуры с mentor_grounding / mentor_concept_naming.
    """
    lines = [
        "",
        "",
        "СЛУЖЕБНАЯ СТРОКА ОТВЕТА (WP-498 Ф19, участник её не увидит):",
        "Последней строкой ответа добавь ровно одну строку без markdown-оформления:",
        f"{TRACE_MARKER_PREFIX} basis=<основание>; step_kind=<вид шага>; step=<шаг>; uncertain=<0 или 1>",
        "Основание (basis) — один код:",
    ]
    for code, meaning in BASES.items():
        allowed = ", ".join(sorted(ALLOWED_STEP_KINDS[code]))
        lines.append(f"- {code} — {meaning}; допустимый вид шага: {allowed}")
    lines.append("Вид шага (step_kind) — один код:")
    for code, meaning in STEP_KINDS.items():
        lines.append(f"- {code} — {meaning}")
    hedges = "», «".join(UNCERTAINTY_PHRASES)
    lines.extend([
        "ПРАВИЛА:",
        "1. В ответе ровно ОДИН следующий шаг. Напиши его в ответе одной фразой на отдельной строке "
        "(не списком и без пояснений в скобках) и скопируй эту фразу в step= целиком, слово в слово, "
        "без точки с запятой.",
        f"2. Если основание — твоя догадка (профиль пуст, противоречит сообщению, данных мало), "
        f"пометь догадку в тексте одной из фраз: «{hedges}» — и поставь uncertain=1. "
        "Если догадки нет — этих фраз не используй и ставь uncertain=0. Эти фразы — только для "
        "догадки о человеке, не оборот речи: «Похоже, ты уже нащупал рабочий формат» при "
        "заполненном профиле — ошибка, пиши «Ты уже нащупал рабочий формат».",
        "2а. Если в ответе ты пишешь, что чего-то не видишь или тебе не хватает данных "
        "(нет текста задания, профиль пуст), это тоже догадка: ставь basis=insufficient_data, "
        "uncertain=1 и используй одну из фраз выше.",
        "3. Не обвиняй человека в отсутствии навыка — называй конкретный пробел и условие.",
    ])
    return "\n".join(lines)


def _parse_body(body: str) -> Optional[MentorTrace]:
    """Строгий разбор: ровно четыре поля через «;», каждое один раз.

    Точка с запятой внутри шага или повтор поля — неверная строка: иначе обрезанный
    шаг почти всегда «находится» в ответе и проверка 3 слабеет.
    """
    fields: Dict[str, str] = {}
    for part in body.split(";"):
        name, sep, value = part.partition("=")
        name = name.strip()
        if not sep or name not in _FIELDS or name in fields:
            return None
        fields[name] = value.strip()
    if set(fields) != set(_FIELDS) or fields["uncertain"] not in ("0", "1") or not fields["step"]:
        return None
    return MentorTrace(
        basis=fields["basis"],
        step_kind=fields["step_kind"],
        step=fields["step"],
        uncertain=fields["uncertain"] == "1",
    )


def _strip_trace_lines(answer: str) -> Tuple[str, List[str], bool]:
    """Снимает служебные строки: (текст, тела строк основного вида, был ли запасной срез)."""
    bodies = [m.group("body") for m in _TRACE_LINE_RE.finditer(answer)]
    clean = _TRACE_LINE_RE.sub("", answer)
    clean, fallback_hits = _TRACE_FALLBACK_RE.subn("", clean)
    clean = _EMPTY_FENCE_RE.sub("", clean).rstrip()
    return clean, bodies, fallback_hits > 0


def strip_service_lines(answer: str) -> str:
    """Текст без служебных строк Наставника (MENTOR_TRACE и CONCEPT_NAMED).

    Для всего, что сохраняется или цитируется повторно (журнал вопросов и ответов,
    «Подробнее»): служебная строка не должна вернуться к участнику через сохранённый текст.
    """
    clean, _, _ = _strip_trace_lines(answer)
    return extract_concept_marker(clean)[0]


def extract_trace(answer: str) -> Tuple[str, Optional[MentorTrace], List[str]]:
    """Снимает все служебные строки и разбирает единственную.

    Возвращает (ответ без служебных строк, разобранная строка или None, нарушения формы).
    Строка снимается всегда — даже неверно оформленная не должна дойти до участника.
    """
    clean, bodies, fallback_hit = _strip_trace_lines(answer)
    if fallback_hit:
        return clean, None, [V_MALFORMED]
    if not bodies:
        return clean, None, [V_NO_TRACE]
    if len(bodies) > 1:
        return clean, None, [V_MULTIPLE_TRACES]
    trace = _parse_body(bodies[0])
    if trace is None:
        return clean, None, [V_MALFORMED]
    return clean, trace, []


_MARKUP_RE = re.compile(r"[*_`>]+")
_SPACES_RE = re.compile(r"\s+")


def _plain(text: str) -> str:
    """Text without markdown emphasis and with collapsed spaces, for the verbatim step check.

    Live run 09.12: the model bolds part of the step in the answer («**5 раз из 7**») and
    writes the same step without markup in the trace line; the step is still verbatim.
    """
    return _SPACES_RE.sub(" ", _MARKUP_RE.sub("", text)).strip().lower()


def check_trace(trace: MentorTrace, clean_answer: str) -> List[str]:
    """Проверки 1–5 по разобранной строке и ответу без неё. Пустой список — всё в порядке."""
    violations: List[str] = []
    answer_lower = clean_answer.lower()
    allowed = ALLOWED_STEP_KINDS.get(trace.basis)
    if allowed is None:
        violations.append(V_UNKNOWN_BASIS)
    elif trace.step_kind not in allowed:
        violations.append(V_STEP_KIND_NOT_ALLOWED)
    if _plain(trace.step) not in _plain(clean_answer):
        violations.append(V_STEP_NOT_IN_ANSWER)
    if any(s in answer_lower for s in FORBIDDEN_SUBSTRINGS):
        violations.append(V_FORBIDDEN_TEXT)
    hedged = any(p in answer_lower for p in UNCERTAINTY_PHRASES)
    if hedged and not trace.uncertain:
        violations.append(V_HEDGE_WITHOUT_FLAG)
    if trace.uncertain and not hedged:
        violations.append(V_FLAG_WITHOUT_HEDGE)
    return violations


def _known(code: str, allowed) -> str:
    """В журнал — только код из перечня: свободный текст модели может нести слова участника."""
    return code if code in allowed else "other"


def process_mentor_answer(answer: str, user_chat_id) -> str:
    """Снимает служебную строку, проверяет её и пишет в лог только коды. Возвращает ответ для участника."""
    clean, trace, violations = extract_trace(answer)
    if trace is not None:
        violations = check_trace(trace, clean)
    logger.info(
        "[MentorTrace] user=%s basis=%s step_kind=%s uncertain=%s violations=%s",
        hashlib.sha256(str(user_chat_id).encode()).hexdigest()[:6],
        _known(trace.basis, BASES) if trace else None,
        _known(trace.step_kind, STEP_KINDS) if trace else None,
        trace.uncertain if trace else None,
        ",".join(violations) or "none",
    )
    return clean
