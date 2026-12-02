"""
Детектор запросов «про мои РП» + парсер реестра рабочих продуктов.

WP-411 Ф7. Чистые функции (без сети/БД) → полностью покрываются unit-тестами.

Зачем:
    Свободный вопрос «какие мои РП?» уходил в Claude без реестра в контексте →
    модель сочиняла правдоподобные названия (галлюцинация). Реестр
    (docs/WP-REGISTRY.md) помечен `index-health: skip` и НЕ попадает в
    семантический индекс — personal_search его не находит. Поэтому бот тянет
    реестр детерминированно по пути (вариант В), но сначала надо понять, что
    вопрос именно про личный реестр РП, а не про устройство системы РП вообще.
    WP-262 wave 0: the registry is read by the platform tool personal_wp_list with the
    person's own pass; the bot no longer reads GitHub for it.

Две функции:
    is_wp_query(question)        — классификатор вопроса (личный реестр vs тема)
    format_wp_rows(rows)         — rows of personal_wp_list -> compact list of active WPs
"""

import re

# Сильные паттерны: личное местоимение прямо в ключевой фразе про РП.
# Всегда считаем личным запросом — перевешивают тематические негации.
_STRONG_PATTERNS = (
    "мои рп",
    "мой реестр",
    "мои рабочие продукты",
    "мои рабочие пакеты",
    "мои задачи",
    "мой план работ",
    "wp-registry",
    "реестр рп",
    "реестр моих",
)

# Слова-маркеры «списка/перечня». Личным делают только в паре с личным сигналом.
_LIST_STEMS = (
    "активн",
    "текущ",
    "список",
    "списка",
    "открыт",
    "сколько",
    "какие",
    "перечисл",
    "всех",
    "все мои",
)

# Личный сигнал — указывает, что речь о данных самого пользователя.
_PERSONAL_SIGNALS = (
    "мои",
    "мой",
    "моя",
    "моих",
    "у меня",
    "мне ",
    "меня",
)

# Тематические негации: вопрос об устройстве системы/метода РП, не о личных данных.
# ВАЖНО: только тематические фразы. Форматные глаголы «расскажи»/«объясни» сюда
# НЕ входят (peer-сессия 2026-06-14-07: «расскажи мои активные РП» — законный
# личный запрос). Слово «платформа» тоже исключено — слишком широкое, давало
# ложное отрицание для «мои РП на платформе».
_NEGATIONS = (
    "что такое wp",
    "что такое рп",
    "что значит рп",
    "что значит wp",
    "как работает wp",
    "как работают рп",
    "как устроен",
    "как устроена",
    "объясни систему",
    "архитектура системы",
    "зачем нужны рп",
    "зачем нужен рп",
)

# «рп»/«wp» как отдельное слово (а не подстрока в «корпус», «перпендикуляр»).
_RP_WORD = re.compile(r"\bрп\b|\bwp\b|wp-\d|рабоч\w*\s+(продукт|пакет)", re.IGNORECASE)


def _has_rp_word(q: str) -> bool:
    return bool(_RP_WORD.search(q))


def is_wp_query(question: str) -> bool:
    """True, если вопрос — про личный реестр РП пользователя.

    Порядок проверок (важен):
    1. Сильный паттерн («мои рп», «мой реестр»…) → личный запрос всегда.
    2. Тематическая негация («что такое рп», «как устроена»…) → НЕ личный.
    3. Слабый паттерн (слово-РП + маркер списка) → личный ТОЛЬКО при личном сигнале.
    """
    if not question:
        return False
    q = question.lower().strip()

    if any(p in q for p in _STRONG_PATTERNS):
        return True

    if any(n in q for n in _NEGATIONS):
        return False

    if (
        _has_rp_word(q)
        and any(stem in q for stem in _LIST_STEMS)
        and any(sig in q for sig in _PERSONAL_SIGNALS)
    ):
        return True

    return False


_STATUS_MARK = {"in_progress": "🔄", "pending": "⏳", "blocked": "🚧"}


def format_wp_rows(rows: list, max_rows: int = 80) -> str:
    """Rows of the platform tool personal_wp_list -> compact list of active WPs for the prompt.

    A row is {wp, status, priority, title, progress?}; only number, priority, status and title
    are kept (budgets, links and history raise the risk of confabulation and cost tokens).

    Returns:
        «Активных рабочих продуктов: N\\nРП419 (P3, ⏳): …» or "" when there are no usable rows.
    """
    active = []
    for row in rows:
        wp, title = row.get("wp"), str(row.get("title") or "").strip()
        if wp in (None, "") or not title:
            continue
        status = str(row.get("status") or "")
        mark = _STATUS_MARK.get(status, status)
        priority = str(row.get("priority") or "—")
        active.append(f"РП{wp} ({priority}, {mark}): {title}")

    if not active:
        return ""

    header = f"Активных рабочих продуктов: {len(active)}\n"
    return header + "\n".join(active[:max_rows])
