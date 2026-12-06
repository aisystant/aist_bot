# Процесс 13 — Инжекция реестра РП в ответ бота (WP-411 Ф7)

> **Категория:** Процесс (внутренняя логика, наблюдаема как поведение, не экран).
> **Зачем:** на вопрос «какие мои РП?» бот сочинял несуществующие рабочие
> продукты. Реестр (`docs/WP-REGISTRY.md`) не попадал в контекст модели.

## Проблема

`assemble_context` (контекст-пайплайн консультации) реестр РП не загружает.
`personal_search` его не находит: файл помечен `<!-- index-health: skip -->` и
намеренно исключён из семантического индекса (каталог 263+ строк растёт
линейно). При пустом контексте Claude Sonnet падает в параметрическую память и
выдумывает правдоподобные названия проектов.

## Решение (вариант В — детерминированный fetch по пути)

Не семантический поиск, а прямое чтение файла из репозитория пользователя.

### Поток

0. На прежнем пути консультации (`states/common/consultation.py::enter`) такой вопрос не перехватывается заготовкой FAQ: тот же `is_wp_query` её пропускает (структурный поиск по марафону остаётся, он только добавляет данные в контекст модели) (РП-262, 02.12.2026; раньше «мои РП» отвечал ссылкой на /rp до обращения к реестру).
1. `engines/shared/wp_query_detector.is_wp_query(question)` — классифицирует
   вопрос как «про мои РП»:
   - **Strong** («мои рп», «мой реестр», «wp-registry»…) → всегда да;
   - **Negation** (тематическое «что такое рп», «как устроена»…) → нет;
   - **Weak** (слово-РП + маркер списка «активные/сколько») → да ТОЛЬКО при
     личном сигнале («мои», «у меня»…).
2. `question_handler._wp_registry_prompt_for(telegram_user_id)` (in
   `handle_question_with_tools`, after `get_tools_for_tier`, before the Claude call,
   under `asyncio.wait_for(5s)`) — WP-262 wave 0: the bot no longer reads GitHub
   with its own OAuth token. It calls the platform tool `personal_wp_list` through
   the gateway with the person's own pass (`gateway_mcp.personal_wp_list`,
   best-effort read). The platform finds the governance repository and parses
   `docs/WP-REGISTRY.md` itself; rows are `{wp, status, priority, title, progress?}`.
3. `wp_registry_prompt(outcome, rows)` adds one block to `system_prompt`:
   - rows present → «РЕЕСТР РАБОЧИХ ПРОДУКТОВ … отвечай ТОЛЬКО из списка»
     (`wp_query_detector.format_wp_rows`: number + priority + status + title);
   - registry read, no active rows → `<wp_registry_empty/>`;
   - no valid platform access (not signed in, pass expired, `auth` error, or
     the gateway's plain-text refusal for a missing subscription or a too low
     tier) → `<no_wp_data reason="no_access"/>`: sign in again or check the
     subscription;
   - signed in, but no connected source holds the registry →
     `<no_wp_data reason="no_registry"/>`;
   - the registry is in more than one connected source (`source_ambiguous`) →
     `<no_wp_data reason="ambiguous_source"/>`: ask the person which
     repository is the main one;
   - gateway error / timeout / unexpected answer →
     `<no_wp_data reason="temporarily_unavailable"/>`.
   Every `<no_wp_data …/>` block keeps the hard rule «do not invent WPs».

### Access axis — the platform pass, not GitHub

Before WP-262 wave 0 the gate was the bot's GitHub OAuth connection
(`strategy_repo`). Now it is the person's platform pass: a T3 user with a bot
GitHub OAuth connection but without a platform sign-in honestly gets
"no access" instead of a list read with the bot's token.

## Граница знаний

`<no_wp_data/>` — частный случай правила #1 «ГРАНИЦА ЗНАНИЙ» (см. CLAUDE.md §10
Anti-hallucination): нет реальных данных → честный отказ, не домысел.

## Тесты

`tests/test_wp_query_detector.py` — Strong / Weak / Negation / PERSONAL_SIGNALS +
`format_wp_rows`. `tests/test_wp_registry_gateway.py` — the outcomes of
`personal_wp_list` and their distinct prompt markers; the question path does not
use the bot's GitHub token.
