# Таблицы базы данных

> Полный реестр таблиц и VIEW. Source-of-truth: `db/models.py`.
>
> ⚠️ **Миграция WP-82 Ф3 (2026-03-17, применена):** таблица `interns` полностью **удалена**. Профиль и state пользователя теперь живут в двух отдельных таблицах: `public.users` (identity + профиль) и `development.user_state` (bot state, прогресс, streaks). Миграция автоматическая, запускается при первом старте после обновления (`db/models.py:1213-1333`).

---

## Обзор

**41 таблица + 4 VIEW** распределены по двум схемам:

| Схема | Назначение | Таблицы |
|-------|-----------|---------|
| **public** (явно) | Identity + bot state backbone | `public.users` |
| **development** (явно) | Bot state + engagement stream | `development.user_state`, `development.user_events`, VIEW `development.engagement`, VIEW `development.notification_engagement` |
| **default (public implied)** | Всё остальное | 36 таблиц: answers, reminders, feed_weeks, feed_sessions, marathon_content, notification_log, notification_queue, activity_log, qa_history, assessments, feedback_reports, feedback_triage, service_usage, subscriptions, event_outbox, fsm_states, error_logs, pending_fixes, content_cache, user_sessions, conversion_events, ory_tokens, dt_tokens, tier_events, training_settings, training_progress, training_attempts, training_children, channel_monitors, channel_mentions_log, github_connections, google_calendar_connections, discourse_accounts, published_posts, scheduled_publications, oauth_pending_states + VIEW `user_knowledge_profile` (`request_traces` — с WP-562 живёт только в health-БД, см. §5.2) |

**Важно:** `digital_twins` НЕ в bot DB. Таблица живёт в shared Neon, writer — Profiler (WP-218 Ф2), бот читает через Gateway MCP (`dt_read`). См. [P-07 § 12b](../processes/process-07-dt-engagement-sync.md).

---

## 1. Identity & Profile

### 1.1. `public.users` (идентичность + профиль)

> Единая таблица идентичности. Ключ связывает Telegram ID → Ory UUID → DT user ID.

| Поле | Тип | Default | Описание |
|------|-----|---------|----------|
| `id` | UUID | `gen_random_uuid()` | **PK**, универсальный user ID |
| `ory_id` | UUID | — | UNIQUE, Ory auth identity (T1+) — единственный источник identity после IDCOL1 |
| `telegram_id` | BIGINT | — | UNIQUE NOT NULL, Telegram chat ID (T0+) |
| `email` | TEXT | — | опционально |
| `name` | TEXT | `''` | Имя пользователя |
| `occupation` | TEXT | `''` | Род деятельности |
| `role` | TEXT | `''` | Роль в работе |
| `domain` | TEXT | `''` | Область деятельности |
| `interests` | TEXT | `'[]'` | Интересы (JSON массив) |
| `motivation` | TEXT | `''` | Мотивация к обучению |
| `goals` | TEXT | `''` | Цели обучения |
| `language` | TEXT | `'ru'` | Язык интерфейса (ru/en/es/fr) |
| `timezone` | TEXT | `'Europe/Moscow'` | Таймзона |
| `experience_level` | TEXT | `''` | Уровень опыта |
| `difficulty_preference` | TEXT | `''` | Предпочитаемая сложность |
| `learning_style` | TEXT | `''` | Стиль обучения |
| `study_duration` | INTEGER | `15` | Длительность занятия (мин) |
| `current_problems` | TEXT | `''` | Текущие проблемы |
| `desires` | TEXT | `''` | Пожелания |
| `tg_username` | TEXT | — | Telegram username |
| `aisystant_id` | TEXT | — | Привязка к Aisystant LMS |
| `aisystant_linked_at` | TIMESTAMP | — | Когда привязан Aisystant; при пустом `aisystant_id` — когда человек сам отвязал (/unlink): тогда автопривязка при /start не срабатывает, привязывает только его /link (WP-554 Ф17, М9) |
| `dt_connected_at` | TIMESTAMP | — | Когда подключён ЦД |
| `tier` | TEXT | `'T0'` | UITier (T0-T4, см. CLAUDE.md §12) |
| `created_at`, `updated_at` | TIMESTAMP | `NOW()` | UTC, naive |

**Constraints:** PK(id), UNIQUE(ory_id), UNIQUE(telegram_id)

**Правило identity (HD #29):** `telegram_id` — основной ключ для T0 (анонимных). При OAuth через Ory → появляется `ory_id`, становится стабильным ключом для T1+ — единственный источник identity, ничего больше не дублирует.

**IDCOL1 — консолидация колонок (WP-7, 2026-07-06 → 2026-07-23, завершена).** `ory_id` (uuid) и `dt_user_id` (text) исторически хранили один и тот же Ory UUID в двух местах — дублирование источника истины, устранённое ранее durable-фиксом (at-source sync + daily reconcile, коммит `0235687`, 25 июня). Этап 1 (06.07-09.07, на проде 14+ дней без регресса): `db/queries/users.py` `_SELECT_JOINED` переключён на `u.ory_id::text AS dt_user_id` — весь код (`points.py`, `referral.py`, `progress.py`, `simulator.py`, `diagnose.py`, `schedule.py` и др.) получил канонический `ory_id` через прежний ключ словаря `intern['dt_user_id']`, без правки каждого потребителя. Этап 2 (23.07): физическая колонка `dt_user_id`, `link_ory`/`_sync_dt_user_id_from_uuid`/`reconcile_dt_user_id`, `scripts/verify_identity_consolidation.py`/`scripts/backfill_dt_user_id.py` удалены; два независимых писателя (`aisystant.py`, `oauth_server.py`), раньше синкавших найденный Ory UUID только в `dt_user_id`, переключены на `ory_id`. Код задеплоен на `pilot`; сама миграция `ALTER TABLE ... DROP COLUMN` (`db/migrations/039_idcol1_drop_dt_user_id.py`) на момент этой правки документации **ещё не выполнена** — физическая колонка на диске может отставать от этой таблицы до её запуска.

### 1.2. `development.user_state` (bot state, прогресс)

> Per-user настройки бота, режим, прогресс марафона/ленты, streaks. FSM writes.

**Профиль обучения (перенесены из interns):**

| Поле | Тип | Default | Описание |
|------|-----|---------|----------|
| `user_id` | UUID | — | **PK**, FK → `public.users.id` |
| `chat_id` | BIGINT | — | UNIQUE NOT NULL, денормализация для скорости |
| `mode` | TEXT | `'marathon'` | `marathon` / `feed` / `training` |
| `current_context` | TEXT | `'{}'` | FSM context (JSON) |
| `current_state` | TEXT | `NULL` | Текущий стейт State Machine |
| `topic_order` | TEXT | `'default'` | Порядок тем |
| `schedule_time` | TEXT | `'09:00'` | HH:MM (zero-padded, см. §13 CLAUDE.md) |
| `schedule_time_2` | TEXT | `NULL` | Второе время занятия |
| `feed_schedule_time` | TEXT | `NULL` | Время дайджестов Ленты |

**Марафон:**

| Поле | Тип | Default | Описание |
|------|-----|---------|----------|
| `marathon_status` | TEXT | `'not_started'` | `not_started` / `active` / `paused` / `completed` |
| `marathon_start_date` | DATE | `NULL` | Дата начала (связана с `marathon_status`, см. §13) |
| `marathon_paused_at` | DATE | `NULL` | Дата паузы |
| `current_topic_index` | INTEGER | `0` | Текущий индекс темы |
| `completed_topics` | TEXT | `'[]'` | Пройденные темы (JSON array) |
| `topics_today` | INTEGER | `0` | Тем пройдено сегодня |
| `last_topic_date` | DATE | `NULL` | Дата последней темы |
| `complexity_level` | INTEGER | `1` | Bloom 1-3 |
| `topics_at_current_complexity` | INTEGER | `0` | Тем на уровне |

**Лента:**

| Поле | Тип | Default | Описание |
|------|-----|---------|----------|
| `feed_status` | TEXT | `'not_started'` | `not_started` / `active` / `paused` / `completed` |
| `feed_started_at` | DATE | `NULL` | Дата начала |

**Активность (для streak):**

| Поле | Тип | Default | Описание |
|------|-----|---------|----------|
| `active_days_total` | INTEGER | `0` | Всего активных дней |
| `active_days_streak` | INTEGER | `0` | Текущая серия |
| `longest_streak` | INTEGER | `0` | Рекорд серии |
| `last_active_date` | DATE | `NULL` | Последний активный день |

**Статусы и блокировки:**

| Поле | Тип | Default | Описание |
|------|-----|---------|----------|
| `onboarding_completed` | BOOLEAN | `FALSE` | Онбординг завершён |
| `bot_blocked` | BOOLEAN | `FALSE` | Пользователь заблокировал бота |
| `bot_blocked_at` | TIMESTAMP | `NULL` | Когда заблокировано |
| `trial_started_at` | TIMESTAMP | `NULL` | Старт триала |
| `x2_completed_at` | TIMESTAMP | `NULL` | Онбордер Х2: понял сообщество (WP-406 Ф5, миграция 030) |
| `x3_completed_at` | TIMESTAMP | `NULL` | Онбордер Х3: выбрал траекторию (WP-406 Ф5, миграция 030) |
| `assessment_state` | TEXT | `NULL` | State assessment-flow |
| `assessment_date` | DATE | `NULL` | Дата прохождения |
| `stats_reset_date` | DATE | `NULL` | Дата сброса статистики. Пишут обе ветки сброса (`/progress` → `reset_user_stats()`, `/mydata` → `_reset_stats()`) — с WP-7 Ф48; до этого `/mydata`-ветка не писала это поле |
| `notify_template_updates` | BOOLEAN | `FALSE` | Подписка на обновления |
| `notify_nudges` | BOOLEAN | `TRUE` | Подписка на nudges |
| `created_at`, `updated_at` | TIMESTAMP | `NOW()` | |

**Constraints:** PK(user_id), UNIQUE(chat_id), FK(user_id → public.users.id)

---

## 2. Контент и ответы

### 2.1. `answers` (ответы пользователей)

| Поле | Тип | Default | Описание |
|------|-----|---------|----------|
| `id` | SERIAL | — | PK |
| `chat_id` | BIGINT | — | NOT NULL |
| `mode` | TEXT | `'marathon'` | marathon / feed |
| `topic_index` | INTEGER | — | Индекс темы |
| `topic_id` | TEXT | — | ID темы |
| `feed_session_id` | INTEGER | — | FK → feed_sessions |
| `answer_type` | TEXT | `'theory_answer'` | См. ниже |
| `answer` | TEXT | — | Текст ответа |
| `work_product_category` | TEXT | — | Категория РП |
| `complexity_level` | INTEGER | — | Bloom level |
| `feedback` | TEXT | — | LLM оценка (опционально) |
| `created_at` | TIMESTAMP | `NOW()` | |

**Типы ответов (`answer_type`):**

| Значение | Термин онтологии | Режим |
|----------|-----------------|-------|
| `theory_answer` | Ответ на урок | Марафон |
| `work_product` | Ответ на задание (РП) | Марафон |
| `bonus_answer` | Ответ на бонус | Марафон |
| `fixation` | Фиксация | Лента |

### 2.2. `marathon_content` (pre-generated контент)

> Кэш сгенерированных уроков/вопросов/практик. Writer: scheduler (pre-gen), reader: FSM (lesson/task states). Детали: [P-11 Pre-generation](../processes/process-11-pre-generation.md).

| Поле | Тип | Default | Описание |
|------|-----|---------|----------|
| `id` | SERIAL | — | PK |
| `chat_id` | BIGINT | — | NOT NULL |
| `topic_index` | INTEGER | — | NOT NULL |
| `lesson_content` | TEXT | — | Сгенерированный урок |
| `question_content` | TEXT | — | Сгенерированный вопрос |
| `practice_content` | TEXT | — | Сгенерированная практика |
| `bloom_level` | INTEGER | — | На каком уровне генерировалось |
| `status` | TEXT | `'pending'` | `pending` (не открыт) / `delivered` (открыт) |
| `created_at` | TIMESTAMP | — | Когда сгенерирован |
| `delivered_at` | TIMESTAMP | — | Когда открыт |
| `notification_sent_at` | TIMESTAMP | — | Когда отправлено уведомление (idempotency guard) |

**Constraints:** UNIQUE(chat_id, topic_index)

**Семантика status:** см. `CLAUDE.md §13 «marathon_content — семантика полей»`. Pre-gen пишет только `'pending'`, `'delivered'` ставится в `lesson.py` при открытии.

### 2.3. `content_cache` (TTL-кэш генерации)

> Кэш persistent-контента (practice intro, questions) с 7-дневным TTL. Писатель: scheduler pre-gen + on-the-fly Haiku. Читатель: FSM.

| Поле | Тип | Default | Описание |
|------|-----|---------|----------|
| `cache_key` | TEXT | — | PK, см. форматы ниже |
| `content_type` | TEXT | — | NOT NULL: `lesson_content` / `question_content` / `practice_intro` |
| `content` | TEXT | — | NOT NULL |
| `created_at`, `expires_at` | TIMESTAMPTZ | — | TZ-aware |

**Формат `cache_key`:**
- `practice:{topic_id}:{lang}:{chat_id}` — per-user (персонализированный)
- `question:{topic_id}:{bloom}:{lang}:{occupation}` — по профессии

**Индексы:** `idx_content_cache_expires` — для cleanup

**Правило §10.15:** персонализированный контент ОБЯЗАН кэшироваться per-user (`:{chat_id}`). Глобальный кэш — только без персонализации.

### 2.4. `feed_weeks` (недели Ленты)

| Поле | Тип | Default | Описание |
|------|-----|---------|----------|
| `id` | SERIAL | — | PK |
| `chat_id` | BIGINT | — | |
| `week_number` | INTEGER | — | Номер недели |
| `week_start` | DATE | — | Начало недели |
| `suggested_topics` | TEXT | `'[]'` | JSON |
| `accepted_topics` | TEXT | `'[]'` | JSON (выбор пользователя) |
| `current_day` | INTEGER | `0` | Текущий день (1-7) |
| `status` | TEXT | `'planning'` | `planning` / `active` / `completed` |
| `ended_at` | TIMESTAMP | — | |
| `created_at` | TIMESTAMP | `NOW()` | |

### 2.5. `feed_sessions` (дайджесты Ленты)

| Поле | Тип | Default | Описание |
|------|-----|---------|----------|
| `id` | SERIAL | — | PK |
| `week_id` | INTEGER | — | FK → feed_weeks |
| `day_number` | INTEGER | — | 1-7 |
| `topic_title` | TEXT | — | |
| `content` | TEXT | `'{}'` | JSON дайджеста |
| `session_date` | DATE | — | |
| `status` | TEXT | `'active'` | `active` (ждёт фиксации) / `completed` |
| `fixation_text` | TEXT | — | Фиксация пользователя |
| `completed_at`, `created_at` | TIMESTAMP | `NOW()` | |

**Constraints:** UNIQUE(week_id, session_date) → `uq_feed_sessions_week_date`

### 2.6. `qa_history` (Q&A консультации)

| Поле | Тип | Default | Описание |
|------|-----|---------|----------|
| `id` | SERIAL | — | PK |
| `chat_id` | BIGINT | — | |
| `mode` | TEXT | — | |
| `context_topic` | TEXT | — | |
| `question` | TEXT | — | |
| `answer` | TEXT | — | Ответ бота (консультация) |
| `mcp_sources` | TEXT | `'[]'` | JSON tool results |
| `helpful` | BOOLEAN | — | Оценка пользователя: 👍 пишет `true`. `false` с РП-498 Ф17 не пишет никто (кнопка «Подробнее» не оценка, явной 👎 нет); старые строки с `false` остались от прежней логики. Доля «полезных» среди новых оценок всегда 100% |
| `user_comment` | TEXT | — | Комментарий к оценке |
| `created_at` | TIMESTAMP | `NOW()` | |

**Индексы:** `idx_qa_history_chat_id`

---

## 3. Планирование и идемпотентность

### 3.1. `notification_log` (единая idempotency-шина)

> WP-152: заменяет 6 разрозненных guard'ов. См. [P-09 Notification Idempotency](../processes/process-09-notification-idempotency.md).

| Поле | Тип | Default | Описание |
|------|-----|---------|----------|
| `id` | SERIAL | — | PK |
| `chat_id` | BIGINT | — | NOT NULL |
| `notification_type` | TEXT | — | NOT NULL: `marathon_lesson` / `reminder` / `nudge` / `trial_expiry` / `milestone` / `feed_digest` / `event` |
| `idempotency_key` | TEXT | — | NOT NULL, формат `{type}:{chat_id}:{date}:{detail}` |
| `payload` | JSONB | `NULL` | Метаданные |
| `created_at` | TIMESTAMP | `NOW()` | Naive (§10.6) |

**Constraints:** UNIQUE(idempotency_key)

**Индексы:** `idx_notification_log_chat_type`, `idx_notification_log_created`

### 3.2. `reminders` (legacy очередь)

> Legacy (до WP-152). Сохраняется для backwards compat. Reminders используют `FOR UPDATE OF r SKIP LOCKED` (см. P-09 §6) + двойную защиту через `notification_log`.

| Поле | Тип | Default | Описание |
|------|-----|---------|----------|
| `id` | SERIAL | — | PK |
| `chat_id` | BIGINT | — | |
| `reminder_type` | TEXT | — | |
| `scheduled_for` | TIMESTAMP | — | naive UTC |
| `sent` | BOOLEAN | `FALSE` | |
| `fail_count` | INTEGER | `0` | retry guard (≥2 → give up) |
| `text` | TEXT | — | кастомный текст напоминания (WP-320, `reminder_type='custom'`) |
| `bot_id` | BIGINT | — | **NOT NULL** (миграция 024, WP-212): изоляция напоминаний по инстансу бота. Выборка `check_reminders` фильтрует строго `bot_id = own`; INSERT всегда с bot_id |
| `created_at` | TIMESTAMP | `NOW()` | |

### 3.3. `activity_log` (лог активности для streak)

| Поле | Тип | Default | Описание |
|------|-----|---------|----------|
| `id` | SERIAL | — | PK |
| `chat_id` | BIGINT | — | |
| `activity_date` | DATE | — | |
| `activity_type` | TEXT | — | `theory_answer` / `work_product` / `bonus_answer` / `feed_fixation` |
| `mode` | TEXT | — | |
| `reference_id` | INTEGER | — | ID связанной записи |
| `created_at` | TIMESTAMP | `NOW()` | |

**Constraints:** UNIQUE(chat_id, activity_date, activity_type) — одна запись типа в день

**Индексы:** `idx_activity_date ON (chat_id, activity_date)`

### 3.3b. `development.daily_activity_marker` (атомарный гейт счётчика, WP-7 Ф48)

> Служебная таблица для `record_active_day()` — см. [P-01 Отслеживание активности](../processes/process-01-activity-tracking.md). Живёт в dev БД (не learning, в отличие от `activity_log`) — именно поэтому запись маркера и обновление счётчиков `development.user_state` атомарны (одна транзакция, одна БД).

| Поле | Тип | Default | Описание |
|------|-----|---------|----------|
| `chat_id` | BIGINT | — | часть PK |
| `activity_date` | DATE | — | часть PK |
| `created_at` | TIMESTAMP | `NOW() AT TIME ZONE 'utc'` | |

**Constraints:** PRIMARY KEY(chat_id, activity_date) — без FK на `user_state` (не усиливает уникальность, лишняя связь с порядком create/delete пользователя).

**Пишет:** `record_active_day()` (INSERT); обе ветки сброса статистики — `_reset_stats()` (`states/utilities/mydata.py`, /mydata) и `reset_user_stats()` (`db/queries/answers.py`, /progress) — DELETE всех строк пользователя при сбросе.

### 3.4. `notification_queue` (приватная очередь Доставщика)

> WP-418 Ф3-Ф4: единый слой доставки. **Приватна** — raw SQL вне `core.notification_service` запрещён. См. [P-11 Delivery Layer](../processes/process-11-delivery-layer.md).

| Поле | Тип | Default | Описание |
|------|-----|---------|----------|
| `id` | SERIAL | — | PK |
| `chat_id` | BIGINT | — | NOT NULL |
| `notification_class` | TEXT | — | NOT NULL: `critical` / `must-deliver` / `transactional` / `capped` / `ops-alert` |
| `payload` | JSONB | — | NOT NULL, канало-нейтральный content_spec: `text`, `format`, `actions` |
| `priority` | INTEGER | — | NOT NULL, 1 = высший |
| `dedup_key` | TEXT | `NULL` | дедуп в окне класса (дата в ключе ⇒ дневной) |
| `journal_key` | TEXT | `NULL` | Ф4: семантический ключ журнала drain (контракт readers domain_event) |
| `journal_type` | TEXT | `NULL` | Ф4: прежний `notification_type` (`nudge`, `marathon_nudge`, …), fallback = класс |
| `status` | TEXT | `'queued'` | `queued` → `sent` / `suppressed` |
| `reason` | TEXT | `NULL` | для suppressed: `opt-out` / `duplicate` / `cap-exceeded` / `journal-dup` |
| `scheduled_at` | TIMESTAMP | `NOW()` | критерий доступности drain (и сторожа) |
| `locked_at` | TIMESTAMP | `NULL` | pgqueuer-ready (пока не используется) |
| `attempts` | INTEGER | `0` | pgqueuer-ready (пока не используется) |
| `created_at` | TIMESTAMP | `NOW()` | |
| `sent_at` | TIMESTAMP | `NULL` | |

**Индексы:** `idx_notif_queue_cap (chat_id, notification_class, created_at)` — потолок; `idx_notif_queue_drain (status, priority, scheduled_at)` — дренаж; `idx_notif_queue_dedup (dedup_key)`.

**Ретеншна нет** (рост навсегда). Constraint будущей чистки: retention ≥ max(dedup_hours) = 48 ч, иначе дедуп `capped` ослепнет.

### 3.5. `nudge_receipt` (однократные milestone-нуджи)

> WP-117 Ф-milestone-once. Receipt резервируется в одной транзакции с `notification_queue`; неоднозначная транспортная ошибка оставляет `reserved` терминальным (at-most-once, без автоматического reaper). Гарантия пока действует на Telegram-получателя, а не на каноническую личность — переход к account key относится к Ф-identity.

| Поле | Тип | Default | Описание |
|------|-----|---------|----------|
| `id` | BIGSERIAL | — | PK |
| `recipient_chat_id` | BIGINT | — | Текущий идентификатор получателя в Telegram |
| `nudge_key` | TEXT | — | Неизменяемая идентичность milestone-сообщения |
| `status` | TEXT | `reserved` | `reserved` → `delivered`; иных автоматических переходов нет |
| `queue_id` | INTEGER | `NULL` | Ссылка на строку `notification_queue` |
| `reserved_at` | TIMESTAMPTZ | `NOW()` | Момент атомарного claim |
| `delivered_at` | TIMESTAMPTZ | `NULL` | Заполняется только после успешного вызова транспорта |

**Constraints:** UNIQUE(`recipient_chat_id`, `nudge_key`); UNIQUE(`queue_id`) WHERE queue_id IS NOT NULL.

---

### 3.6. `development.nc_kind_state` (зеркало выключателей Центра уведомлений, WP-568 Ф19 Э4б)

> Одна строка на (чат, вид подсказки) для видов `engagement_reactivation`, `practice_rhythm`, `recognition_progress`, `onboarding_lifecycle` (подсказка «Освоиться»), `marathon_reminders` (напоминания марафона: пропущенная отметка, практика, урок старого марафона). Правду о выключателе держит Центр уведомлений; бот копирует сюда каждый его ответ и решает по этой строке, только когда бот не спрашивает центр: тот недоступен, проверка выключена или настроена неполно (`NC_KIND_STATE_ENABLED`) либо у человека нет привязанного аккаунта. Нажатие «Не присылать такое» пишется сюда первым (`pending_sync`) и досылается в центр со временем нажатия. Миграция 056, код — `core/nc_preferences.py`. Текстов сообщений и id аккаунта не хранит.

| Колонка | Тип | По умолчанию | Описание |
|---------|-----|-------------|----------|
| `chat_id` | BIGINT | — | Чат Telegram (PK вместе с `kind`) |
| `kind` | TEXT | — | Вид уведомления из каталога центра |
| `state` | TEXT | — | `allow` / `suppress` |
| `source` | TEXT | — | `center` (ответ центра) / `button` (нажатие) |
| `pending_sync` | BOOLEAN | `false` | Нажатие ещё не подтверждено центром |
| `pressed_at` | TIMESTAMPTZ | `NULL` | Время нажатия; ключ всех записей, закрывающих нажатие |
| `attempts` | INTEGER | `0` | Неудачные попытки досылки |
| `next_retry_at` | TIMESTAMPTZ | `NULL` | Следующая досылка (5 мин → 15 мин → 1 ч → 6 ч) |
| `last_attempt_at` | TIMESTAMPTZ | `NULL` | Последняя попытка (пауза 1 мин для немедленной досылки) |
| `alerted_at` | TIMESTAMPTZ | `NULL` | Когда записана ошибка «ждёт больше 7 дней» |
| `updated_at` | TIMESTAMPTZ | `NOW()` | Последнее изменение строки |

## 4. Аутентификация и интеграции

### 4.0. `development.link_transfer_requests` (перенос аккаунта в другой Telegram, WP-554 Ф17)

> Вход через Ory в Telegram T2 в аккаунт, который принадлежит Telegram T1, создаёт запрос; T1 подтверждает или отклоняет его кнопкой, через 24 часа без ответа запрос закрывается (планировщик раз в 15 минут). Только при `LINK_TRANSFER_ENABLED=true`; при выключенном флаге бот таблицу не трогает. Миграция 058, таблицу создаёт владелец БД. Почты и текстов не хранит; закрытые запросы удаляются через 30 дней. Код — `db/queries/link_transfer.py`, `handlers/link_transfer.py`.

| Колонка | Тип | По умолчанию | Описание |
|---------|-----|-------------|----------|
| `id` | UUID | `gen_random_uuid()` | PK; передаётся в кнопках «Да, перенести» / «Нет» |
| `account_id` | UUID | — | Аккаунт (Ory); не больше одного открытого запроса на аккаунт |
| `from_chat` | BIGINT | — | Telegram, которому аккаунт принадлежит сейчас (T1) |
| `to_chat` | BIGINT | — | Telegram, где выполнен вход (T2) |
| `created_at` | TIMESTAMPTZ | `NOW()` | Время входа в T2 |
| `decided_at` | TIMESTAMPTZ | `NULL` | Когда запрос закрыт |
| `decision` | TEXT | `NULL` | `yes` / `no` / `expired` / `superseded` |

### 4.1. `ory_tokens` (WP-209: Gateway auth)

> Per-user Ory Bearer token для Gateway MCP. Подробности: [P-10 Gateway MCP § 3](../processes/process-10-gateway-mcp.md).

| Поле | Тип | Default | Описание |
|------|-----|---------|----------|
| `chat_id` | BIGINT | — | PK |
| `access_token` | TEXT | — | NOT NULL |
| `refresh_token` | TEXT | — | NOT NULL |
| `expires_at` | TIMESTAMP | — | NOT NULL |
| `ory_id` | TEXT | — | Ory identity ID |
| `updated_at` | TIMESTAMP | `NOW()` | |

### 4.2. `dt_tokens` (Digital Twin access)

> Отдельный токен для digital-twin-mcp (исторически до Gateway). В процессе консолидации с `ory_tokens` через Gateway routing.

| Поле | Тип | Default | Описание |
|------|-----|---------|----------|
| `chat_id` | BIGINT | — | PK |
| `access_token` | TEXT | — | NOT NULL |
| `refresh_token` | TEXT | — | NOT NULL |
| `expires_at` | TIMESTAMP | — | NOT NULL |
| `dt_user_id` | TEXT | — | |
| `updated_at` | TIMESTAMP | `NOW()` | |

### 4.3. `oauth_pending_states` (transient OAuth state)

> Хранит `state` для OAuth redirect между start и callback. **Database-backed** (не memory) — переживает redeploy Railway (правило §10.35 — не хранить в fsm_states).

| Поле | Тип | Default | Описание |
|------|-----|---------|----------|
| `state` | TEXT | — | PK, random UUID |
| `provider` | TEXT | — | NOT NULL: `github` / `ory` / `linear` |
| `telegram_user_id` | BIGINT | — | NOT NULL |
| `created_at` | TIMESTAMP | `NOW()` | |

**Индексы:** `idx_oauth_states_created` — для cleanup

### 4.4. `github_connections` (GitHub OAuth + knowledge repo)

| Поле | Тип | Default | Описание |
|------|-----|---------|----------|
| `chat_id` | BIGINT | — | PK |
| `access_token` | TEXT | — | NOT NULL |
| `token_type` | TEXT | `'bearer'` | |
| `scope` | TEXT | — | |
| `github_username` | TEXT | — | |
| `target_repo` | TEXT | — | Knowledge repo (где сохранять заметки) |
| `notes_path` | TEXT | `'inbox/fleeting-notes.md'` | Путь для заметок |
| `strategy_repo` | TEXT | — | Опционально: strategy document repo |
| `knowledge_repo` | TEXT | — | Явно привязанный knowledge repo |
| `default_branch` | TEXT | `'main'` | Определяется через GitHub API (§10.5) |
| `strategy_default_branch` | TEXT | `'main'` | Для strategy repo |
| `created_at`, `updated_at` | TIMESTAMP | `NOW()` | |

### 4.5. `google_calendar_connections` (Google OAuth)

| Поле | Тип | Default | Описание |
|------|-----|---------|----------|
| `chat_id` | BIGINT | — | PK |
| `access_token` | TEXT | — | NOT NULL |
| `refresh_token` | TEXT | — | NOT NULL |
| `expires_at` | TIMESTAMP | — | |
| `email` | TEXT | — | |
| `created_at`, `updated_at` | TIMESTAMP | `NOW()` | |

### 4.6. `discourse_accounts` (Discourse публикации)

| Поле | Тип | Default | Описание |
|------|-----|---------|----------|
| `chat_id` | BIGINT | — | PK |
| `discourse_username` | TEXT | — | NOT NULL |
| `blog_category_id` | INTEGER | — | |
| `blog_category_slug` | TEXT | — | |
| `connected_at` | TIMESTAMP | `NOW()` | |

---

### 4.7. `learning.consent_grant` (versioned consent, WP-316 Ф9)

> Схема `learning` (Neon). Миграция 023 (peer-session 2026-06-05-02). Запросы: `db/queries/consent.py`.

| Поле | Тип | Default | Описание |
|------|-----|---------|----------|
| `id` | BIGINT | IDENTITY | PK (surrogate) |
| `account_id` | UUID | — | NOT NULL, Ory account |
| `scope` | TEXT | — | NOT NULL (`typing_tracking`, `text_analysis`) |
| `granted` | BOOLEAN | — | NOT NULL |
| `consent_version` | TEXT | `'v1.0'` | NOT NULL |
| `granted_at` | TIMESTAMPTZ | `NOW()` | NOT NULL |
| `revoked_at` | TIMESTAMPTZ | — | при `granted=false` |
| `interface` | TEXT | — | `bot` / прочее |

**Constraints:** UNIQUE(account_id, scope, consent_version) → таргет ON CONFLICT в `set_consent_grant`. INDEX `idx_consent_grant_account_scope`(account_id, scope). Проверяется в `_verify_schema` (db/connection.py).

### 4.8. `learning.marathon_progress` — поле `total_checkins`

> ⚠️ **Управляется триггером** — не обновлять вручную из кода (миграция 026, 2026-06-09).

`total_checkins INTEGER NOT NULL DEFAULT 0` - счётчик уникальных дней с чек-ином у участника.

**Источник истины:** `COUNT(DISTINCT day) FROM learning.marathon_state WHERE user_id = ...`

**Триггер:** `marathon_state_sync_total_checkins` (AFTER INSERT/UPDATE/DELETE ON marathon_state, FOR EACH ROW) вызывает `learning.sync_total_checkins()` и автоматически пересчитывает это поле. Любой ручной UPDATE колонки будет перезаписан при следующем чекине.

**VIEW:** `learning.marathon_stats` тоже вычисляет значение через COUNT — это корректно, но первичный источник для внешних читателей (Metabase, MCP) — колонка в `marathon_progress`, которую триггер держит актуальной.

---

## 5. Наблюдаемость и ошибки

### 5.1. `error_logs` (WP-45)

> Централизованный error monitoring с классификацией по 8 категориям. См. [P-06 Observability](../processes/process-06-observability.md).

| Поле | Тип | Default | Описание |
|------|-----|---------|----------|
| `id` | SERIAL | — | PK |
| `error_key` | TEXT | — | NOT NULL, `md5(message)` для дедупа |
| `level`, `logger_name` | TEXT | — | NOT NULL |
| `message` | TEXT | — | NOT NULL |
| `traceback` | TEXT | — | |
| `context` | JSONB | `'{}'` | user_id, state, command etc. |
| `occurrence_count` | INTEGER | `1` | Инкремент при повторе |
| `first_seen_at`, `last_seen_at` | TIMESTAMPTZ | `NOW()` | TZ-aware (исключение из §10.6) |
| `category` | TEXT | — | 8 категорий RUNBOOK: `fsm` / `db` / `claude_api` / `telegram_api` / `mcp` / `scheduler` / `deployment` / `dt` |
| `severity` | TEXT | — | `L4_critical` / `L3_high` / `L2_medium` / `L1_info` |
| `suggested_action` | TEXT | — | LLM-подсказка |
| `alerted` | BOOLEAN | `FALSE` | Legacy поле |
| `escalated` | BOOLEAN | `FALSE` | Актуальное поле для алертов |

**Индексы:** `idx_error_logs_last_seen`, `idx_error_logs_alerted`, `idx_error_logs_category`

**⚠️ Техдолг:** два поля `alerted` (legacy) + `escalated` (актуальное). Индекс построен на `alerted`. Нужна миграция: поменять индекс на `escalated`, удалить `alerted`.

### 5.2. `request_traces` (latency monitoring) — живёт в health-БД, не в main pool

> Трассировка запросов для Grafana (p50/p95/p99 latency). См. [P-06 § Performance](../processes/process-06-observability.md).
>
> **WP-253 G4 (8 мая 2026):** писатель и читатели переведены на отдельную health-БД. Legacy-копия в main pool удалена миграцией 045 (WP-562, 10.09.2026) — 4 месяца простаивала пустой после соскока. Схема ниже — актуальная схема **health**-БД, не main. Таблицы health-БД создаёт владелец базы: бот при старте их больше не создаёт (РП-544 Ф16, у ролей бота нет права на DDL; прежняя функция `create_tables_health()` удалена).

| Поле | Тип | Default | Описание |
|------|-----|---------|----------|
| `id` | SERIAL | — | PK |
| `trace_id` | TEXT | — | NOT NULL |
| `user_id` | BIGINT | — | NOT NULL. Для `/erase_me`, `/resume_me` и четырёх кнопок подтверждения пишется `0`: номера человека в этой строке нет (WP-612) |
| `command` | TEXT | — | |
| `state` | TEXT | — | FSM state |
| `total_ms` | REAL | — | NOT NULL |
| `spans` | JSONB | `'[]'` | Nested timing data |
| `created_at` | TIMESTAMPTZ | `NOW()` | TZ-aware (исключение из §10.6) |

**Индексы:** `idx_traces_created`, `idx_traces_user`

### 5.3. `pending_fixes` (WP-45 Phase 2: Auto-Fix)

> L2 автоматический fix workflow. LLM предлагает diff, админ approves → PR в GitHub.

| Поле | Тип | Default | Описание |
|------|-----|---------|----------|
| `id` | SERIAL | — | PK |
| `error_log_id` | INTEGER | — | NOT NULL |
| `error_key` | TEXT | — | NOT NULL |
| `status` | TEXT | `'pending'` | `pending` / `approved` / `merged` / `rejected` |
| `diagnosis` | TEXT | — | NOT NULL, LLM анализ причины |
| `archgate_eval` | TEXT | — | NOT NULL, архитектурная оценка |
| `proposed_diff` | TEXT | — | NOT NULL, unified diff |
| `file_path` | TEXT | — | NOT NULL |
| `pr_url` | TEXT | — | GitHub PR URL |
| `branch_name` | TEXT | — | |
| `tg_message_id` | BIGINT | — | Telegram message с кнопками approve/reject |
| `created_at`, `resolved_at` | TIMESTAMPTZ | — | |

**Constraints:** UNIQUE(error_key) WHERE status IN ('pending', 'approved')

**Индексы:** `idx_pf_error_key_active`

### 5.4. `feedback_reports` (пользовательские bug reports)

| Поле | Тип | Default | Описание |
|------|-----|---------|----------|
| `id` | SERIAL | — | PK |
| `chat_id` | BIGINT | — | NOT NULL |
| `category` | TEXT | `'bug'` | `bug` / `feature` / `other` |
| `scenario` | TEXT | `'other'` | |
| `severity` | TEXT | `'yellow'` | `red` / `yellow` / `green` |
| `message` | TEXT | — | NOT NULL |
| `status` | TEXT | `'new'` | `new` / `acknowledged` / `resolved` |
| `notified_at` | TIMESTAMP | — | |
| `created_at` | TIMESTAMP | `NOW()` | |

**Индексы:** `idx_feedback_reports_severity_status`

### 5.5. `feedback_triage` (авто-триаж Q&A)

> LLM классифицирует Q&A пары из `qa_history` по тем же 8 категориям что и `error_logs`. Позволяет найти problematic сценарии.

| Поле | Тип | Default | Описание |
|------|-----|---------|----------|
| `id` | SERIAL | — | PK |
| `qa_id` | INTEGER | — | NOT NULL, FK → qa_history |
| `chat_id` | BIGINT | — | NOT NULL |
| `question` | TEXT | — | NOT NULL |
| `answer_snippet` | TEXT | — | |
| `category` | TEXT | `'unknown'` | 8 категорий |
| `severity` | TEXT | `'low'` | `critical` / `high` / `medium` / `low` |
| `cluster` | TEXT | — | Группировка похожих |
| `reason` | TEXT | — | Почему классифицировано так |
| `has_comment` | BOOLEAN | `FALSE` | |
| `user_comment` | TEXT | — | |
| `status` | TEXT | `'new'` | |
| `created_at`, `notified_at` | TIMESTAMP | — | |

**Constraints:** UNIQUE(qa_id), FK(qa_id → qa_history.id)

**Индексы:** `idx_feedback_triage_severity_status`, `idx_feedback_triage_category`, `idx_feedback_triage_qa_id`

---

## 6. Аналитика и сессии

### 6.1. `user_sessions` (сессии для engagement)

| Поле | Тип | Default | Описание |
|------|-----|---------|----------|
| `id` | SERIAL | — | PK |
| `chat_id` | BIGINT | — | NOT NULL |
| `started_at` | TIMESTAMPTZ | `NOW()` | Первый запрос сессии |
| `ended_at` | TIMESTAMPTZ | — | Последний запрос сессии; обновляется на каждом запросе |
| `duration_seconds` | INTEGER | — | Интервал `ended_at - started_at`, без последующего времени бездействия |
| `request_count` | INTEGER | `1` | Количество запросов между первым и последним запросом сессии |
| `commands` | JSONB | `'[]'` | Команды в сессии. `/erase_me`, `/resume_me` и четыре кнопки подтверждения в список не входят (WP-612) |
| `entry_point` | TEXT | — | Первая команда. Команды удаления данных сюда не записываются (WP-612) |
| `exit_point` | TEXT | — | Последняя команда. Команды удаления данных сюда не записываются (WP-612) |

**Индексы:** `idx_sessions_chat_id`, `idx_sessions_started`

Новая сессия начинается после разрыва не менее 30 минут от `ended_at`
последней сессии. Новые строки сразу получают `ended_at = started_at` и
`duration_seconds = 0`; поэтому они не требуют фоновой финализации. Старые
строки с `ended_at IS NULL` закрываются с нулевой известной длительностью:
время последнего запроса для них восстановить нельзя.

### 6.2. `service_usage` (использование сервисов)

| Поле | Тип | Default | Описание |
|------|-----|---------|----------|
| `id` | SERIAL | — | PK |
| `user_id` | BIGINT | — | NOT NULL |
| `service_id` | TEXT | — | NOT NULL: `marathon` / `feed` / `training` |
| `action` | TEXT | `'enter'` | `enter` / `exit` |
| `created_at` | TIMESTAMP | `NOW()` | |

**Индексы:** `idx_service_usage_user`, `idx_service_usage_service`

### 6.3. `conversion_events` (funnel tracking)

| Поле | Тип | Default | Описание |
|------|-----|---------|----------|
| `id` | SERIAL | — | PK |
| `chat_id` | BIGINT | — | NOT NULL |
| `trigger_type` | TEXT | — | NOT NULL: `tier_upgrade_shown` / `dt_onboard_shown` / `subscription_renewal` / etc. |
| `milestone` | TEXT | — | Опционально |
| `shown_at` | TIMESTAMPTZ | `NOW()` | |
| `action` | TEXT | `'shown'` | `shown` / `clicked` / `dismissed` |

**Индексы:** `idx_conversion_chat_id`, `idx_conversion_trigger`

### 6.4. `tier_events` (audit log тиров)

> WP-52: лог переходов между UITier для analytics.

| Поле | Тип | Default | Описание |
|------|-----|---------|----------|
| `id` | SERIAL | — | PK |
| `chat_id` | BIGINT | — | NOT NULL |
| `from_tier`, `to_tier` | INTEGER | — | NOT NULL, 0-4 |
| `reason` | TEXT | — | NOT NULL: `subscription_active` / `trial_start` / `subscription_expired` / etc. |
| `created_at` | TIMESTAMP | `NOW()` | |

**Индексы:** `idx_tier_events_chat`

### 6.5. `subscriptions` (Telegram Stars)

| Поле | Тип | Default | Описание |
|------|-----|---------|----------|
| `id` | SERIAL | — | PK |
| `chat_id` | BIGINT | — | NOT NULL |
| `telegram_payment_charge_id` | TEXT | — | NOT NULL, UNIQUE (`subscriptions_charge_id_unique`, миграция 049, WP-567 Ф3в) |
| `status` | TEXT | `'active'` | `active` / `cancelled` / `expired` |
| `stars_amount` | INTEGER | — | NOT NULL |
| `started_at`, `expires_at` | TIMESTAMP | — | NOT NULL |
| `cancelled_at` | TIMESTAMP | `NULL` | |
| `is_first_recurring` | BOOLEAN | `FALSE` | |
| `created_at` | TIMESTAMP | `NOW()` | |

**Индексы:** `idx_subscriptions_chat_id`, `idx_subscriptions_active`

**Не FSM-маркер (WP-567, 12.09):** несмотря на более ранние комментарии в коде, это не одноразовый TTL-маркер — durable-запись, читаемая `get_active_subscription`/`cancel_subscription` (`core/access.py`, `states/common/settings.py`). UNIQUE-констрейнт на `telegram_payment_charge_id` защищает от дубля строки при Telegram-редоставке апдейта.

### 6.5a. `event_outbox` (транзакционный outbox, WP-567 Ф3в)

> **Код:** `db/queries/event_outbox.py`, миграция `db/migrations/049_wp567_event_outbox.py`, дренаж/сторож в `core/scheduler.py` (`_drain_event_outbox`, `_watch_event_outbox`). Подробности процесса → [P-12 «Надёжность Stars-платежей»](../processes/process-12-payment-events.md).

| Поле | Тип | Default | Описание |
|------|-----|---------|----------|
| `id` | BIGSERIAL | — | PK |
| `external_id` | TEXT | — | NOT NULL, UNIQUE — тот же ключ, что уходит в конверт event-gateway (`stars-sub-pay-{charge_id}` для `payment_received`, `sub-granted-{chat_id}-tg_stars-{charge_id}` для `subscription_granted`) |
| `event_type` | TEXT | — | NOT NULL: `payment_received` / `subscription_granted` |
| `account_id` | TEXT | — | |
| `payload` | JSONB | — | NOT NULL, тело события для event-gateway |
| `occurred_at` | TIMESTAMP | — | NOT NULL |
| `created_at` | TIMESTAMP | `NOW()` | |
| `delivered_at` | TIMESTAMP | `NULL` | `NULL` = ожидает дренажа |
| `attempts` | INTEGER | `0` | инкремент при неудачной доставке |
| `last_error` | TEXT | `NULL` | текст последней ошибки (обрезан до 500 симв.) |

**Индексы:** `idx_event_outbox_pending` (`created_at WHERE delivered_at IS NULL`)

**Гарантия:** строка вставляется в ТОЙ ЖЕ транзакции, что и бизнес-данные (`save_subscription_with_outbox`, `db/queries/subscription.py`) — существование строки и есть гарантия доставуемости, не последующий шаг, который сам может быть пропущен. Только два типа событий (не общая политика для всех событий бота) — сознательное сужение предложения Codex Кимой (пир-сессия `2026-09-12-09-wp567-stars-retry-parnaya-zapis`).

### 6.6. `assessments` (ответы assessment flow)

| Поле | Тип | Default | Описание |
|------|-----|---------|----------|
| `id` | SERIAL | — | PK |
| `chat_id` | BIGINT | — | |
| `assessment_id` | TEXT | — | NOT NULL |
| `answers` | TEXT | `'{}'` | JSON |
| `scores` | TEXT | `'{}'` | JSON |
| `dominant_state` | TEXT | — | Inferred learning state |
| `self_check` | TEXT | — | |
| `open_response` | TEXT | — | |
| `created_at` | TIMESTAMP | `NOW()` | |

**Индексы:** `idx_assessments_chat_id`

---

## 7. State Machine и публикации

### 7.1. `fsm_states` (aiogram FSM persistence)

> PostgreSQL backend для aiogram FSM storage. Не хранить персистентный контекст SM-стейтов здесь (см. §10.35) — используй `development.user_state.current_context`.

| Поле | Тип | Default | Описание |
|------|-----|---------|----------|
| `chat_id` | BIGINT | — | PK |
| `state` | TEXT | — | Текущий FSM state |
| `data` | TEXT | `'{}'` | FSM local context (JSON) |
| `updated_at` | TIMESTAMP | `NOW()` | |

### 7.2. `published_posts` (публикации в Discourse)

> WP-53. Tracking постов, опубликованных ботом в Discourse.

| Поле | Тип | Default | Описание |
|------|-----|---------|----------|
| `id` | SERIAL | — | PK |
| `chat_id` | BIGINT | — | NOT NULL |
| `discourse_topic_id` | INTEGER | — | NOT NULL |
| `discourse_post_id` | INTEGER | — | |
| `title` | TEXT | — | NOT NULL |
| `source_file` | TEXT | — | GitHub path |
| `category_id` | INTEGER | — | |
| `posts_count` | INTEGER | `1` | |
| `comment_check_failures` | INTEGER | `0` | Счётчик подтверждённых HTTP 404; временные ошибки и HTTP 429 его не меняют, успешная проверка сбрасывает в 0 |
| `last_checked_at`, `published_at` | TIMESTAMP | `NOW()` | |

**Constraints:** UNIQUE(discourse_topic_id)

**Индексы:** `idx_published_posts_topic`, `idx_published_posts_chat`

Планировщик проверяет до десяти давно не проверявшихся постов за запуск с
секундным интервалом между запросами. После трёх подтверждённых HTTP 404 пост
переходит в недельный режим проверки вместо вечного исключения. Временная
недоступность Discourse не считается отсутствием топика; любой терминальный
исход продвигает очередь, а успешная проверка сбрасывает счётчик.

### 7.3. `scheduled_publications` (очередь публикаций)

| Поле | Тип | Default | Описание |
|------|-----|---------|----------|
| `id` | SERIAL | — | PK |
| `chat_id` | BIGINT | — | NOT NULL |
| `title`, `raw` | TEXT | — | NOT NULL |
| `category_id` | INTEGER | — | NOT NULL |
| `tags` | TEXT | `'[]'` | JSON |
| `schedule_time` | TIMESTAMP | — | NOT NULL |
| `status` | TEXT | `'pending'` | `pending` / `published` / `cancelled` |
| `discourse_topic_id` | INTEGER | — | |
| `source_file` | TEXT | — | |
| `created_at` | TIMESTAMP | `NOW()` | |

**Индексы:** `idx_scheduled_pubs_pending` (partial, WHERE status='pending')

---

## 8. Тренировки (WP-55)

### 8.1. `training_settings`

| Поле | Тип | Default | Описание |
|------|-----|---------|----------|
| `chat_id` | BIGINT | — | PK |
| `cognitive_level` | TEXT | `'postformal'` | Уровень развития |
| `enabled_principles` | TEXT | `'["ZP.1",...,"ZP.6"]'` | JSON принципов |
| `training_mode` | TEXT | `'shuffle'` | `shuffle` / `sequential` |
| `single_principle` | TEXT | — | Опционально: фокус на одном |
| `created_at`, `updated_at` | TIMESTAMP | `NOW()` | |

### 8.2. `training_progress`

| Поле | Тип | Default | Описание |
|------|-----|---------|----------|
| `id` | SERIAL | — | PK |
| `chat_id` | BIGINT | — | NOT NULL |
| `principle_id` | TEXT | — | NOT NULL (например, `ZP.1`) |
| `child_id` | INTEGER | `NULL` | FK → training_children (family mode) |
| `current_depth` | INTEGER | `0` | 0-3 |
| `attempts_at_depth` | INTEGER | `0` | |
| `last_completed_at` | TIMESTAMP | — | |
| `created_at` | TIMESTAMP | `NOW()` | |

**Constraints:** UNIQUE(chat_id, principle_id, child_id) when child_id IS NOT NULL, ELSE UNIQUE(chat_id, principle_id)

**Индексы:** `idx_training_progress_chat`, `idx_training_progress_child`

### 8.3. `training_attempts`

| Поле | Тип | Default | Описание |
|------|-----|---------|----------|
| `id` | SERIAL | — | PK |
| `chat_id` | BIGINT | — | NOT NULL |
| `principle_id` | TEXT | — | NOT NULL |
| `child_id` | INTEGER | `NULL` | |
| `depth` | INTEGER | — | NOT NULL |
| `assignment_text` | TEXT | — | |
| `answer_text` | TEXT | — | |
| `passed` | BOOLEAN | `FALSE` | |
| `feedback` | TEXT | — | |
| `created_at` | TIMESTAMP | `NOW()` | |

**Индексы:** `idx_training_attempts_chat`

### 8.4. `training_children` (WP-55 Phase 2: family mode)

| Поле | Тип | Default | Описание |
|------|-----|---------|----------|
| `id` | SERIAL | — | PK |
| `chat_id` | BIGINT | — | NOT NULL |
| `name` | TEXT | — | NOT NULL |
| `cognitive_level` | TEXT | `'concrete_operational'` | |
| `created_at` | TIMESTAMP | `NOW()` | |

**Индексы:** `idx_training_children_chat`

---

## 9. Engagement stream и каналы

### 9.1. `development.user_events` (event stream для ЦД)

> WP-85 Phase 4. Один ряд = одно действие пользователя. Читается агрегатором `development.engagement` VIEW и синхронизируется в `digital_twins` через [P-07 DT Engagement Sync](../processes/process-07-dt-engagement-sync.md).

| Поле | Тип | Default | Описание |
|------|-----|---------|----------|
| `id` | BIGSERIAL | — | PK |
| `user_id` | BIGINT | — | NOT NULL, `telegram_id` (денормализация) |
| `user_uuid` | UUID | — | `public.users.id` (backfill, T1+) |
| `event_type` | TEXT | — | NOT NULL: `session_start` / `marathon_step` / `marathon_task` / `feed_completed` / `training_attempt` / `assessment_completed` / `onboarding_completed` / `mode_changed` / `error_shown` / etc. |
| `source` | TEXT | `'bot'` | `bot` / `iwe` / `lms` / `club` (WP-217 Ф8) |
| `payload` | JSONB | `'{}'` | Event-specific context |
| `confidence` | REAL | `1.0` | 0-1 confidence score |
| `skill_ids` | TEXT[] | `'{}'` | Skill identifiers (для training) |
| `created_at` | TIMESTAMPTZ | `NOW()` | |

**Индексы:** `idx_user_events_user_id`, `idx_user_events_type`

**Фильтр для DT sync:** `WHERE user_uuid IS NOT NULL` (T1+). T0 копит события по `user_id=telegram_id` — при появлении UUID sync подхватит автоматически.

### 9.2. `channel_monitors` (SC.118)

> Каналы, которые бот мониторит на упоминания пользователя.

| Поле | Тип | Default | Описание |
|------|-----|---------|----------|
| `id` | SERIAL | — | PK |
| `channel_id` | BIGINT | — | NOT NULL |
| `channel_title` | TEXT | — | |
| `user_id` | UUID | — | NOT NULL, FK → public.users.id |
| `chat_id` | BIGINT | — | NOT NULL |
| `is_admin` | BOOLEAN | `FALSE` | Пользователь — админ канала |
| `track_username` | BOOLEAN | `TRUE` | Детект по @username |
| `track_reply` | BOOLEAN | `TRUE` | Детект по reply |
| `track_name` | BOOLEAN | `TRUE` | Детект по имени |
| `active` | BOOLEAN | `TRUE` | |
| `created_at`, `updated_at` | TIMESTAMP | `NOW()` | |

**Constraints:** UNIQUE(channel_id, chat_id), FK(user_id → public.users.id)

**Индексы:** `idx_channel_monitors_channel` (partial, WHERE active=TRUE)

### 9.3. `channel_mentions_log` (SC.118)

| Поле | Тип | Default | Описание |
|------|-----|---------|----------|
| `id` | SERIAL | — | PK |
| `channel_id`, `message_id`, `mentioned_chat_id` | BIGINT | — | NOT NULL |
| `mention_type` | TEXT | — | NOT NULL: `username` / `reply` / `name` |
| `draft_sent` | BOOLEAN | `FALSE` | Был ли отправлен черновик админу |
| `created_at` | TIMESTAMP | `NOW()` | |

**Constraints:** UNIQUE(channel_id, message_id, mentioned_chat_id)

---

## 10. VIEW (агрегации)

### 10.1. `development.engagement`

> WP-85 Layer 2. Per-user агрегация 15+ engagement метрик из `development.user_events`. Читается синхронизатором DT (`sync_engagement_to_dt()`, cron 04:30 MSK).

**Источник:** `development.user_events` агрегируется по `(user_id, user_uuid)`.

**Колонки:** 20+ `COUNT FILTER` метрик:
- sessions, AI chats, marathon steps/tasks, training attempts
- assessments, onboarding, mode/settings changes
- reminders received, errors shown, help asked
- progress shown, completions
- MIN/MAX timestamps
- `active_days`, `events_last_7d`, `events_last_30d`

**Критично для:** P-07 DT sync. Без этой VIEW sync не работает.

**Правило DROP + CREATE (§10.22):** `CREATE OR REPLACE VIEW` запрещён в PostgreSQL — не позволяет менять порядок/имена колонок. Всегда `DROP VIEW IF EXISTS` + `CREATE VIEW`.

### 10.2. `development.notification_engagement` (WP-152 Ф4)

> Per-user агрегация метрик уведомлений. Мерджится в `2_5_notifications` секцию digital twin.

**Источник:** `notification_log JOIN public.users` (по `telegram_id`).

**Колонки:**
- `notifications_total`, `notifications_7d`, `notifications_30d`
- `notification_types` (array)
- `lesson_count`, `reminder_count`, `nudge_count`, `trial_count`, `feed_count`, `milestone_count`
- `first_notification_at`, `last_notification_at`

**Graceful fallback:** если VIEW не существует — `sync_engagement_to_dt()` логирует warning и продолжает без notifications (см. P-07 §12c).

### 10.3. `user_knowledge_profile` (default schema)

> Legacy-подобная агрегация: снапшот knowledge state пользователя (учёба + engagement).

**Источник:** `development.user_state` + `public.users` + подзапросы на `answers`, `qa_history`, `feed_sessions`.

**Колонки:** 29 — identity, learning state, профиль, агрегированные counts. Используется некоторыми queries как оптимизированный view.

### 10.4. `development.onboarding_funnel` (WP-406 Ф17 SQL-C1)

> Дневной срез воронки онбординга. Убирает класс ошибки «нет готового среза → ручной SQL → неверный счёт» (misread 23 июня «0 участников»). Миграция `037_onboarding_funnel_view.py`.

**Источник:** `development.user_events` по событиям `onboarding_started` / `x2_completed` / `x3_completed` / `onboarding_completed` (Ф17 PR-2).

**Колонки:** `day`, `entry_type`, `lang`, `started`, `x2_completed`, `x3_completed`, `completed`.

**Группировка:** `day + entry_type + lang` (эти ключи есть в payload started/x2/x3). `cohort_id` живёт только в started/completed — в группировку не входит, добавить когда x2/x3 тоже понесут cohort_id. Срез «за период» = SUM по строкам дней в диапазоне.

**Поле `source` в payload (WP-406 Ф16-B3):** события `registration_completed`, `onboarding_started`, `x2_completed`, `x3_completed` и `onboarding_completed` несут `payload->>'source'` — first-touch источник входа `site | stand | bot | guide-kit | mcp-claude | mcp-chatgpt | mcp-other | web` (дефолт `bot`, из deep-link `/start src_<value>`). В view пока не входит — добавить в группировку при следующем пересоздании, если нужен срез по каналам.

**Правило DROP + CREATE (§10.22):** view пересоздаётся, данные не теряются (stateless).

---

## 11. Связи между таблицами

```
public.users (id UUID)
    │
    ├── development.user_state (user_id FK)
    │       └── chat_id (UNIQUE денорм.)
    │
    ├── development.user_events (user_uuid, user_id=telegram_id денорм.)
    │       └── development.engagement VIEW
    │
    ├── channel_monitors (user_id FK)
    │
chat_id (BIGINT) ← используется повсеместно как вторичный ключ
    │
    ├── answers, activity_log, qa_history
    │
    ├── marathon_content (UNIQUE chat_id, topic_index)
    │
    ├── feed_weeks
    │       └── feed_sessions (week_id FK, UNIQUE week_id+session_date)
    │
    ├── reminders, notification_log
    │
    ├── ory_tokens, dt_tokens, github_connections,
    │   google_calendar_connections, discourse_accounts
    │
    ├── assessments, feedback_reports, user_sessions
    │
    ├── service_usage, conversion_events, tier_events, subscriptions
    │
    ├── training_settings
    │       ├── training_children (FK)
    │       ├── training_progress (FK на principle_id + optional child_id)
    │       └── training_attempts
    │
    ├── published_posts, scheduled_publications
    │
    ├── fsm_states (aiogram persistence)
    │
    └── error_logs (opt. chat_id в context JSONB)

qa_history (id) ←── feedback_triage (qa_id FK)

error_logs (id) ←── pending_fixes (error_log_id)

oauth_pending_states — standalone (transient OAuth state)

channel_mentions_log — standalone (по channel_id + message_id)
```

---

## 12. Инварианты и правила

### 12.1. Timestamp semantics (§10.6)

- **Naive TIMESTAMP** (без таймзоны): `public.users`, `development.user_state`, большинство таблиц. Пишем `datetime.utcnow()`, НЕ `datetime.now(timezone.utc)`. asyncpg с `statement_cache_size=0` падает на aware datetime.
- **TIMESTAMPTZ** (aware): `error_logs.first_seen_at/last_seen_at`, `request_traces.created_at`, `content_cache.expires_at`, `user_sessions.started_at`, `development.user_events.created_at`, `conversion_events.shown_at`. Исключение из правила — там нужна TZ.

### 12.2. Идентичность

- T0: только `telegram_id` → `public.users.id` UUID, `ory_id = NULL`
- T1+: есть `ory_id` = Ory UUID (единственный источник identity после IDCOL1, WP-7)
- Правило: всегда писать через `ensure_user_exists(telegram_id)` — создаёт запись если нет, возвращает `user_id`

### 12.3. VIEW pattern

`CREATE OR REPLACE VIEW` запрещён (§10.22) — PostgreSQL не меняет порядок/имена колонок через REPLACE, бот падает в crash loop при старте. Всегда `DROP VIEW IF EXISTS` + `CREATE VIEW`. VIEW stateless — данные не теряются.

### 12.4. Миграции

`db/models.py:init_db()` идемпотентен — `CREATE TABLE IF NOT EXISTS`, проверки до `ALTER TABLE`. Одноразовые миграции (WP-82 Ф3) используют `has_interns = await conn.fetchval(...)` перед запуском.

---

## Голосовые операции (РП-384)

В `development.voice_operation` хранится состояние обработки одного исходного Telegram-голосового. Схема задана в `db/voice_operations_schema.py`, используется при создании базы и миграцией `055_voice_operations.py`.

| Поля | Тип | Назначение |
|------|-----|------------|
| `operation_id` | UUID, PK | Постоянный номер операции |
| `bot_id`, `chat_id`, `original_message_id` | BIGINT, NOT NULL | Уникальная тройка исходного сообщения |
| `status` | TEXT | `processing`, `retryable`, `completed` |
| `lease_owner`, `lease_until` | UUID, TIMESTAMPTZ | Владелец и срок обработки; заполнены только при `processing` |
| `attempts` | INTEGER, default 1 | Число полученных прав обработки |
| `target` | JSONB | Единожды выбранные репозиторий, файл, ветка |
| `result` | JSONB | При обработке — вид и первый отпечаток полного блока; после завершения — вид, ссылка, ссылка отмены |
| `created_at`, `updated_at` | TIMESTAMPTZ | Исходное время операции и время обновления |

Аудио и расшифровка не записываются в эту таблицу. Повтор сохраняет исходные время, адрес и отпечаток; запись результата, адреса и отпечатка требует действующего права обработки. Владелец базы заранее запускает миграцию с `--grant-to` для настоящих ролей бота: нужны `USAGE` схемы и `SELECT/INSERT/UPDATE/DELETE` таблицы, без назначения владельцем и без права создавать объекты. Неподготовленное хранилище отключает распознавание голоса до скачивания и отправки аудио.

## История изменений

| Дата | Изменение |
|------|-----------|
| 2026-11-12 | **WP-612:** `/erase_me`, `/resume_me` и четыре кнопки подтверждения не попадают в `user_sessions.commands` / `entry_point` / `exit_point`. В `request_traces.user_id` для них пишется `0`. |
| 2026-09-12 | **Миграция 049 (WP-567 Ф3в):** `event_outbox` — транзакционный outbox для `payment_received`/`subscription_granted` Stars-оплат (защита от потери события между постановкой фоновой задачи и её выполнением). `subscriptions.telegram_payment_charge_id` получил UNIQUE-констрейнт (`subscriptions_charge_id_unique`) — защита от дубля строки при Telegram-редоставке. Применено на пилотном боте 12.09, детали → [P-12 «Надёжность Stars-платежей»](../processes/process-12-payment-events.md). |
| 2026-09-04 | **Миграция 043 (WP-117 Ф-milestone-once):** `development.nudge_receipt` — at-most-once claim для milestone-нуджей с атомарной постановкой в очередь и честным ограничением once-per-Telegram-recipient до завершения Ф-identity. (Перенумерована из 039 — номер был дважды занят.) |
| 2026-12-24 | **Миграция 059 (РП-7):** `learning.marathon_queue.content_type` принимает `lesson_practice`. Миграция 025 создавала таблицу без этого вида, рабочую базу расширили вне репозитория; на базе пилотного бота не записывалось расписание ни нового марафона, ни выхода из паузы. Применяется при старте бота, на уже расширенной базе ничего не меняет. |
| 2026-08-09 | **WP-46: исправлена семантика `user_sessions`:** `ended_at` теперь означает последний запрос и обновляется вместе с точным `duration_seconds`; разрыв ≥30 минут создаёт новую сессию. Удалена эвристика `30 секунд × request_count`, которая выдумывала длительность legacy-сессий. |
| 2026-07-17 | **Миграции 236+238 на Railway (WP-117 Ф-onboarding-gap):** `learning.onboarding_state` на Railway пилот-бота — было 29 колонок (только каноническая 233), не хватало 9 из `neon-migrations/mvp/236-wp349-onboarding-state-upgrade-markers.sql` и `238-wp349-onboarding-state-referral.sql` (`msg_f_sent_at`/`msg_g_sent_at`, `cp_stage`, `has_diagnosis`, `msg_b_low/b_high_sent_at`, `msg_c_sent_at`, `msg_e_sent_at`, `referral_source`). Batch-fetch F/G-маркеров (WP-349 Ф6/Ф7, `core/scheduler.py`) падал fail-open на каждый запуск 13:00. Миграции 236+238 применены напрямую к живой Railway-БД; сверка с Neon-прод — 38/38, diff пуст. Миграция 025 (bootstrap) дополнена теми же 9 колонками, чтобы дрейф не повторился при будущем пересоздании базы с нуля. |
| 2026-07-08 | **Миграция 038 (WP-117 Ф-onboarding-gap):** `learning.onboarding_state` на Railway пересоздана по канонической схеме (`neon-migrations/mvp/233-wp346-onboarding-state.sql`) — было 16 колонок вместо 29 (не хватало `last_nudge_at`, `has_subscription`, всех `first_use_*`, `slot_count` и др., блокировало PR #291). Причина: миграция 025 (2026-06-06) создавала таблицу своим устаревшим inline DDL, разошедшимся с 233. `marathon_queue` получил недостающую `bot_id` (канонический `240-wp7-mar5-marathon-queue-bot-id.sql`). Миграция 025 исправлена, чтобы будущий bootstrap с нуля не воспроизводил тот же дрейф. Пир-сессия `2026-07-08-01-wp117-railway-column-drift`. |
| 2026-06-12 | **§3.4 `notification_queue` (WP-418 Ф3-Ф4):** приватная очередь Доставщика (класс-модель, дедуп, потолок, журнал). Ф4 добавил `journal_key`/`journal_type` (семантический журнал drain — контракт readers domain_event) + idempotent ALTER. Peer-сессия 2026-06-12-06. |
| 2026-06-10 | **Миграции 027-028 (WP-406 Ф6):** `user_milestones` (flat таблица has_p1..has_p9 BOOLEAN — факты пережитых пользовательских польз P1-P9, пишет event-процессор, читает Онбордер в Фазе 2 DP.SC.170) + `user_milestone_offers` (история офферов пользы, partial UNIQUE index WHERE response IS NULL OR response = 'ignored' — защита от дублирующихся активных офферов). Роль Дорожник свёрнута в Фазу 2 Онбордера (коммит e10e30a). |
| 2026-06-09 | **Миграция 026 (WP-330 followup):** триггер `learning.sync_total_checkins()` на `marathon_state` — автоматически пересчитывает `marathon_progress.total_checkins` при INSERT/UPDATE/DELETE. Backfill для всех пользователей (IS DISTINCT FROM, все статусы). До исправления: 39/77 активных имели stale total_checkins=0. |
| 2026-06-06 | **Миграция 025 (WP-7 Ф-Pilot-LearningDB-Isolation):** learning-схема на Railway Postgres. Новые таблицы в `LEARNING_URL` pool: `domain_event`, `security_reject_log`, `bridge_2_cursors`, `content_cache`, `reminder`, `feed_sessions` (public schema); `learning.marathon_queue`, `learning.marathon_progress`, `learning.marathon_state`, `learning.marathon_activity`, `learning.tracking_consent`, `learning.stage_transitions`, `learning.cp_assessments`, `learning.onboarding_state` + views `learning.marathon_stats`, `learning.cp_invalidation_signals`. Пилот-бот переключён на Railway Postgres через reference var `LEARNING_URL = ${{Postgres.DATABASE_URL}}`. |
| 2026-04-11 | **Переписан полностью:** 38 таблиц + 3 VIEW вместо 7 из 2026-01-23. Отражена миграция WP-82 Ф3 (`interns` → `users` + `user_state`), добавлены P-09 `notification_log`, P-10 `ory_tokens`/`dt_tokens`, WP-45 `error_logs`/`pending_fixes`/`feedback_triage`, WP-55 training_*, SC.118 channel_*, WP-52 tier_events, P-11 marathon_content, content_cache, request_traces, user_sessions, conversion_events, feedback_reports. Digital twins убраны — они НЕ в bot DB. |
| 2026-02-03 | Добавлено поле `current_state` для State Machine |
| 2026-01-23 | Создание документа. Полный реестр из `db/models.py` |


## WP-5 F80: stage and subscription evidence for rewards

Manual migration `db/migrations/052_wp5_f80.py` updates the existing rewards
function without replaying events or changing recorded balances. It is not
registered in bot startup migrations. The SQL preserves the deployed owner,
caller privileges, event/account advisory locks, event-key deduplication,
semantic-key deduplication, qualification mapping, caps and streak rules.

For Student qualification, confirmed upward transitions take precedence. The
fallbacks are profile RCS, canonical qualification in the profile (then its
legacy location), and confirmed qualification in the digital twin. Canonical
stage identifiers precede numeric values because legacy numeric values can be
zero-based. Profiler/v5 estimates are excluded even when mirrored into a
confirmed key. No evidence means the initial stage 1, explicitly recorded as
`initial_no_evidence`; invalid-only evidence raises an error. Read failures are
never converted into an initial stage. Other qualifications retain their
qualification multiplier and do not depend on Student stage availability.
Stage and qualification remain current at processing time, as in the existing
calculation; this migration does not reconstruct historical multipliers.
Both nested and legacy flat profile qualification locations exist in stored
data. A missing location is skipped; a present invalid value is not absence.

Bonus eligibility is independent of stage. It uses a subscription interval
`[valid_from, valid_to)` covering the journal's `occurred_at`. With no lifecycle
history, both `active` and `expired` contracts can prove past entitlement;
other overlapping statuses are insufficient evidence and cause a retryable
failure. When lifecycle history exists, the latest complete snapshot at the
action time supplies status and interval. Known paused/cancelled/pending
snapshots deny entitlement; missing or malformed history remains unknown.
Any proven eligible overlapping contract is sufficient. Rule selection,
limits, streak and `applied_at` still use ingestion time. Both timestamps and
stage/subscription provenance are saved in `payload_snapshot`.
When the journal of a contract starts after the action, its opening `created`
snapshot supplies status and interval (`opening_snapshot`), provided the status
is `active` or `expired`; any other opening record remains unknown. The contract
sync began writing the journal on 2026-12-26 and dated the opening records at
that moment, so without this rule every earlier action of a running subscription
failed and stalled the rewards queue for all accounts. Contract intervals start
at midnight, so an action made on the purchase day before the purchase itself is
eligible, exactly as it was before the journal existed. This rule is installed by
`060_wp5_f80_backfilled_history.py` (run by the database owner: read-only
preflight by default, `--apply --rollback <file outside the repository>` to
replace the function). The helper still never substitutes today's contract
status for missing history.

Points start at Student stage 2 ("Practicing"). Below qualification level 5 the
stage decides, for levels 1-3 exactly as for Student (4): stage 1 or no stage
evidence earns nothing, a stage from 2 up earns by its own multiplier. Before,
numbers 1-3 selected the multipliers of Student stages 1-3 (0, 0.4, 0.6) and the
stage was ignored. A level missing from the profile is read from the latest
usable (`level_number` 1-11) `qualification_granted` record of the learning
platform journal; when both are silent the calculation assumes Student.
Installed by `061_wp5_f80_accrual_from_practicing.py` (same command-line options
as 060; the calculation is replaced under its own owner role, as in 052). It
patches the deployed body in place, because that body also carries WP-427 changes
made outside this repository. Points credited earlier are neither withdrawn nor
recalculated.

The same subscription policy covers the fixed referral amount. Ineligible
amounts still increase `earned_total`; the function returns zero so the worker
does not add spendable points. The worker's derived first-payment/referral
negative event IDs resolve to their source payment journal row, preserving
the existing synthetic-key deduplication. The trusted worker still resolves
the referrer from onboarding. New calls from the historical ETL negative-ID
namespace require a separate audited time/identity source and are refused;
replays of already applied IDs continue to return zero before any source read.
As before, all recorded effective amounts count towards the daily earned cap,
including actions that do not produce spendable bonuses. The function's UTC
setting governs day boundaries. Only a collision on the existing semantic-key
index is treated as a duplicate; unrelated uniqueness errors abort the call.

Deployment order (after peer review and deployment approval):

1. Run the explicit reader preparation from `052_wp5_f80_readers.py`. It exposes
   only confirmed stage and contract-history fields through dedicated views,
   and provisions a narrow subscription reader. No administrator mapping is
   substituted for the engine. Distributed access preparation can leave read
   objects after a later failure; inspect its documented rollback before retry.
2. Run `052_wp5_f80.py` with `REWARDS_URL` supplied securely. Default mode only
   checks the reviewed function fingerprints and dedicated mappings. The
   engine role must be able to read the new source views before applying.
3. Apply with `--apply --rollback /private/tmp/WP-5-F80-rollback.sql`. The file
   must be new and outside this repository; it is created with mode 0600.
   The runner creates the narrow foreign relations, compares actual source-row
   visibility as administrator and as the engine owner, and installs functions
   in one rewards transaction. It never calls the accrual function in production.
   The accrual definition is replaced under its existing owner role, including
   when the administrator's membership is NOINHERIT. Schema CREATE, if needed,
   is granted and revoked inside that transaction; no new runtime creation
   privilege remains. The saved rollback uses the same owner-role procedure.
4. Observe subsequent real events. The worker has a 30-second command deadline
   and finite retries followed by its dead-letter queue; a persistent source
   failure requires operator action, not an assumption of unlimited retries.

Rollback restores the prior two function definitions from the saved file.
It does not reverse any subsequent accruals and does not remove the separately
prepared read-only objects. Historical backfill, the 34 attribution pairs and
ownerless LMS events remain outside this forward calculation patch. Exact
backfill totals must be computed on a database copy and approved separately.

Validation: `tests/test_wp5_f80.py` starts a temporary PostgreSQL 16 cluster
on a Unix socket with synthetic data, installs the actual function SQL and
production earned-total trigger, and exercises the engine owner plus restricted
caller. It covers source precedence, malformed/estimated stage evidence,
subscription boundaries and lifecycle history, ordinary and referral balances,
derived payment IDs, rollback of failed calls and idempotency.
`tests/test_wp5_f80_readers.py` creates a separate local cluster with
password-authenticated FDW connections. It checks actual engine reads of all
required columns, minimal projections, access denial, repeated setup without
credential rotation and refusal to overwrite unknown objects. It also verifies
that a failed read restores the prior role and preserves the original error.

CI runs the F80 tests in the PostgreSQL 16 job with an explicit binary path
and rejects skipped cases. They are separate from the offline release smoke
profile, which forbids network connections.

### First payment gift (migration 062)

`062_wp5_f80_first_contract_gift.py` is manual, like 061: preflight by default,
`--apply --rollback <new file>` to install. It must run as the owner of the
rewards database and grants nothing by itself. It also reads `persona` and
`payment_registry` to write a `first_payment_guard` row (source `backfill-etl`, no
points) for everyone who paid for a learning platform subscription before the
contract table existed: a returning payer is not a first one. If 052 readers were
prepared before 062 existed, first run in the subscription database
`GRANT SELECT (activating_payment_ref) ON public.contract TO rewards_subscription_fdw_reader`;
the preflight reads a contract as the engine and refuses without it. It adds:

- `apply_first_contract_gifts_v1(since, limit)`: pays the amount of the
  `first_payment_detected` rule, without multiplier or caps, once per account,
  by its very first contract, if that one is paid, not cancelled and started at
  or after `since` (not before 2026-06-01). A guest pass is
  skipped: it neither earns the gift nor uses it up. The projection
  worker calls it when `FIRST_CONTRACT_GIFT_SINCE` is set. Gifts take event ids
  below -3000000000000 from `first_contract_gift_seq` and have no journal event;
  `payload_snapshot.contract_id` names the source.
- `first_contract_gift_candidates_v1(since)`: the accounts such a call would pay.
- `points_level_v1(account)`: the scale row that pays the account. `/points`
  reads the daily cap through it; until 062 is installed the cap is not shown.

The gift counts towards the daily total, as the referral bonus does, so on that
day it uses up part of the daily cap for other actions.

### Copies of a completed lesson (migration 063)

The learning platform stores one completion under the lesson number of every
version of the course: same account, course and `occurred_at`, different
`external_id`. `063_wp5_lesson_copies.py` (manual, same command-line options as
061, only `REWARDS_URL`) makes the calculation credit it once. A
`lesson_completed` event is a copy when such a sibling has a smaller id, even one
credited zero, or has already been credited. A copy is recorded with zero, names
the sibling in `payload_snapshot.copy_of_event_id` and takes no place in the daily
limit of lessons. Earlier credits are not changed; other event types and lessons
without `course_id` are credited as before.

A copy processed before its first record is still zero: the lesson is paid when the
first record is processed, so one stuck in the dead-letter queue must be replayed.
The check relies on the worker's READ COMMITTED transactions and the account lock.
After a rollback the recorded copies stay zero and count towards that day's limit.
