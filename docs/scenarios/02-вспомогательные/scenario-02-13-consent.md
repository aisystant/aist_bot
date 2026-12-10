---
family: B
type: scenario
commands: [consent]
tier_access: T1+
status: active
wp: WP-188 (Ф17 + Ф17.10)
---

# 02.13 `/consent` — согласие на трекинг развития (end-to-end)

> Управление opt-in для расчёта ступени мастерства (Случайный → Проактивный).
> Без opt_in=TRUE worker `stage_evaluator` (WP-253 Блок 2) пропускает пользователя при ежедневном пересчёте 04:35 МСК.

---

## Обзор

| Параметр | Значение |
|----------|----------|
| Команда | `/consent`, `/consent opt-in`, `/consent opt-out`, `/consent revoke` |
| Вид | Вспомогательная (B) — inline callbacks через `edit_text`, без FSM |
| Файлы | [`handlers/consent.py`](../../../handlers/consent.py), [`db/queries/consent.py`](../../../db/queries/consent.py) |
| БД | Neon `learning.tracking_consent` (миграция 109+113, writer-pool через роль `consent_writer`, `CONSENT_URL` env) и `learning.consent_grant` (data_analysis пишет learning-context-service через шлюз, text_analysis и отзывы — бот). Чтение: строка `tracking_consent` решает, без неё — активное `data_analysis` в `consent_grant` (WP-578 Ф29, 30.11.2026) |
| Privacy | B8.0 v1.0, https://system-school.ru/iwe/privacy (WP-212) |
| Доступ | T1+ (требуется привязка LMS-аккаунта `aisystant_suser_id`, иначе нет `account_id`) |

---

## 1. End-to-end flow (для wave-rollout)

```
1. TG-рассылка пилоту → пользователь открывает бот
2. /start → онбординг → /link (если ещё нет) → resolve account_id (Ory UUID из persona.ory_identity)
3. /consent (или кнопка «📊 Согласие на трекинг» в /start) → status экран
4. /consent opt-in (или кнопка «Дать согласие») → privacy-экран + кнопка [✅ Принять]
5. callback consent_accept → шлюз grant_consent(data_analysis) → consent_grant; бот пишет text_analysis в consent_grant и зеркалит opt_in=TRUE в learning.tracking_consent
   - нет токена входа (или шлюз ответил «не авторизован») → сообщение «🔑 Сначала войди в аккаунт — без входа согласие не сохранить.» с кнопкой входа; молчаливого отказа нет (WP-554 Ф17)
   ↓
6. Подтверждение пользователю: «✅ Согласие зафиксировано. Следующий пересчёт ступени — 04:35 МСК.»
7. Ночью 04:35 МСК — systemd-timer `iwe-stage-evaluator` на tsekh-1:
   ↓
8. stage_evaluator (FORM.089 §5):
     a. Согласившиеся: data_analysis в learning.consent_grant решает; tracking_consent.opt_in — только у кого строк нового нет (activity-hub CONSENTED_ACCOUNTS_SQL, WP-578 Ф29)
     b. Читает M1/M2/M4/W метрики из public.domain_event + learning.w_reflections за окно
     c. Вычисляет stage_raw (рубрики PD.FORM.089 §4)
     d. INSERT INTO learning.stage_transitions (UNIQUE на account_id+to_stage, ON CONFLICT DO NOTHING)
   ↓
9. /me показывает текущий stage; /points показывает балансы.
```

---

## 2. Команды и UI-элементы

| Команда / callback | Эффект | Файл |
|--------------------|--------|------|
| `/consent` | Status экран: opt-in/opt-out/нет, дата, scope, сводка событий 30d | `handlers/consent.py:186` |
| `/consent opt-in` | Privacy-текст + inline [✅ Принять] | там же |
| `/consent opt-out` | `opt_out_consent`: `tracking_consent.opt_in=FALSE` (история сохранена, `opted_at` не трогается) и отзыв `data_analysis` в `consent_grant` — иначе ночной пересчёт ступени продолжал бы считать (WP-578 Ф29). Отказ пишется и тогда, когда строки согласия ещё нет: подписчик считается согласившимся по условиям подписки, а ночная задача запишет его согласие только после первой ночи (WP-602 Ф16.4.5) | `db/queries/consent.py` (`opt_out_consent`), `handlers/consent.py` (`_already_refused`) |
| `/consent` у подписчика | Нет строки `tracking_consent`, но есть активное согласие `interface='subscription'` в `consent_grant`: экран «включён по условиям подписки» и кнопка «Отказаться от трекинга» (WP-602 Ф16.4.5) | `handlers/consent.py` (`_SUBSCRIPTION_STATUS_TEXT`), `db/queries/consent.py` (`has_subscription_consent`) |
| `/consent revoke` | Двухшаговое подтверждение → отзыв: `consent_grant` получает `granted=false, revoked_at`, в `tracking_consent` остаётся строка-отказ (`opt_in=false`, пустой scope) вместо удаления — WP-5 Ф74, 11.11.2026: удаление стирало единственный след отказа, и сборщик двойника, считающий подписчиков согласившимися, начинал учитывать человека снова | `handlers/consent.py` (`on_consent_revoke_confirm`), `db/queries/consent.py` (`revoke_consent`) |
| `consent_accept` | UPSERT с opt_in=TRUE через gateway; после подтверждения — ровно один следующий CTA: «🎓 Освоиться» (если открыт разрыв Х2/Х3, WP-406) или экран «С чего начнём?» (WP-349 Ф16б) — взаимоисключающе | `handlers/consent.py:498` |
| `consent_decline` | Без записи в БД; после отказа — «🎓 Освоиться», если открыт разрыв Х2/Х3 (WP-406) | `handlers/consent.py:589` |
| `consent_link_now` | Запуск `/link` flow, если LMS не привязан | `handlers/consent.py:344` |
| `consent_from_onboarding` | Точка входа из onboarding (после `/start` / `/link`) | `handlers/consent.py:414` |
| `consent_retry_status` | Повторный показ status (refresh после ETL). Экран «🔑 Войди в свой аккаунт Aisystant» (нет учётной записи на платформе при найденном аккаунте Aisystant; с 09.12 вместо «привязан, идёт синхронизация», которая у большинства без входа не наступала); после входа бот сам пишет «Готово! Привязан аккаунт …» с кнопкой «Продолжить» (тот же `consent_retry_status`) показывает кнопку «🔑 Войти через Aisystant» + «Я уже вошёл — проверить» | `handlers/consent.py:450` |
| `consent_mentor_view` (кнопка «👁 Показ наставнику потока» на экране `/consent`) → `consent_mentor_view_off` / `consent_mentor_view_on` | Один переключатель показа наставнику потока (WP-578 Ф29, решение пилота 04.12.2026, вариант Б′). Экран называет состояние; кнопка «🙈 Скрыть мои данные от наставника» (короткая подпись: прежнюю «…наставнику потока» Telegram обрезал на телефоне, живая проверка 05.12; полный перечень — в тексте экрана) пишет отказ по широкой области `mentor_stream_view` в `consent_grant` (закрывает открытые записи и всегда оставляет строку-отказ v1.0), «👁 Показывать мои данные наставнику» снова включает показ. По умолчанию показ включён (участие в чате потока — согласие). Скрываются данные с платформы: ступень, самооценка, Чек-лист, характеристики, баллы и активность на платформе; переписку в чате потока переключатель не скрывает. Пока функция наставника не умеет скрывать (часть G не применена), отказ не записывается и бот отвечает «Переключатель ещё не включён, попробуйте позже.»; если после записи не удалось обновить экран — «Записано, не удалось обновить экран»; если не удалось прочитать состояние при открытии экрана — «Не удалось прочитать состояние, откройте /consent позже.» (состояние без чтения не показывается). Узкий отказ `mentor_self_assessment`, данный раньше, не трогается и называется на экране. Читает отказ функция базы `mentor_read.participant_progress` (neon-migrations, часть G); наставник видит участника в списке с пометкой «участник скрыл свои данные от наставников». Событие `consent_granted` со scope `mentor_stream_view` | `handlers/consent.py` (`on_mentor_view`), `db/queries/consent.py` (`set_mentor_stream_view`, `get_mentor_view_state`) |
| `/me` (T3+ без согласия) | Consent-gap detect: T3 достигнут вне /link (claude.ai OAuth / `/test`) → показ opt-in вместо пустого дашборда (WP-406 Ф20). Fail-open. | `handlers/twin.py:900` |

---

## 3. Предусловия для opt-in

1. **Привязан LMS-аккаунт** (`persona.ory_identity.aisystant_suser_id`). Иначе `resolve_ory_id_from_chat()` вернёт None → UI ведёт на `/link`.
2. **Бот доступен** (`@aist_me_bot` prod / `@aist_pilot_bot` pilot). Tier T1+.
3. **`CONSENT_URL` env установлен** в Railway сервисе бота → роль `consent_writer` (миграция 113), BYPASSRLS защищён explicit `WHERE account_id` (LESSON: `lessons_bypassrls_gotcha.md`).

---

## 4. Что НЕ делает opt_in

> **Важно (выявлено 12 мая 2026, lesson: `lessons_consent_does_not_imply_activity.md`):** opt_in сам по себе НЕ даёт stage. Нужны practice/learning события (`lesson_completed`, `day_close`, `iwe_session`, `wp_completed`...).

Первый opt_in юзер `433fd7f9` (12 мая 08:25 UTC) имел 36 work events, но 0 practice/learning → stage_evaluator выдал stage=0. Это **не баг**. UX обязан это объяснять (`_activity_summary` в `_format_status`).

Реалистичная цепочка для нового пилота:
1. День 0: opt-in → stage=0
2. День 1–7: использует Day Open/Close, /learn, /train, фиксирует РП → 10+ practice/learning событий
3. День 7–14: первый stage_raw≥1 (Практикующий)

---

## 5. Массовая рассылка пилотам (wave-rollout)

Когда пилот рассылает первой когорте через `aist_me_bot`:

1. **Pre-flight (~5 мин):**
   - SELECT COUNT из `public.domain_event` за 7d сгруппированный по `account_id` — кто из 50 уже активен.
   - Подсчитать, у скольких есть `persona.ory_identity` (LMS-link) — без неё `/consent` упрётся в `consent_link_now`.
2. **Сообщение в TG** (текст готовится в `i18n/schema.yaml` под ключом, например, `consent.broadcast.invitation`):
   - Что трекаем (рубрики ст. 1–5)
   - Как (примерные действия)
   - Ссылка `https://t.me/aist_me_bot?start=consent`
3. **Старт-параметр `consent`** в боте: `cmd_start` распознаёт `?start=consent` → сразу переход на privacy-экран (минуя обычный /start onboarding для тех, кто уже привязан).
4. **Мониторинг:**
   - Прирост `learning.tracking_consent.opt_in=TRUE` (SQL probe)
   - Завтрашний журнал `iwe-stage-evaluator.service` — `processed: N` должен расти
   - `stage_transitions` за окно

> ✅ Пункт 3 (старт-параметр `consent`) — **реализован 12 мая 2026** (WP-188 Ф17). `handlers/onboarding.py:cmd_start` детектирует `args[1] == "consent"` → для онбордированных пользователей вызывает `handlers/consent.py:show_consent_optin()` напрямую (privacy-экран + кнопка [✅ Принять]). Новые пользователи проходят онбординг и видят кнопку «📊 Согласие на трекинг» после auto-link.

---

## 6. Источник истины и связанные документы

| Что | Где |
|-----|-----|
| Privacy текст | B8.0 v1.0 (`DS-ecosystem-development/.../legal/privacy.md`), URL https://system-school.ru/iwe/privacy |
| Алгоритм stage_evaluator | PD.FORM.089 §5 + WP-253 Блок 2 design (`DS-my-strategy/inbox/WP-253-block2-stage-evaluator-design.md`) |
| Worker | `DS-IT-systems/activity-hub/activity_hub/workers/stage_evaluator.py` + systemd `iwe-stage-evaluator.timer` (tsekh-1, 04:35 МСК) |
| Service Clause | DP.SC.044 (event-ingest) + DP.SC.012 (stage-evaluator), `PACK-digital-platform/.../08-service-clauses/` |
| Role | DP.ROLE.032 event-ingester, DP.ROLE.028 stage-evaluator |

---

## 7. Ключевые файлы

| Файл | Назначение |
|------|-----------|
| `handlers/consent.py` | `/consent` command + 7 callbacks |
| `db/queries/consent.py` | `get_consent`, `set_consent`, `revoke_consent`, `count_practice_events_30d` |
| `db/connection.py` | `_consent_pool` (writer-pool через `CONSENT_URL`); fallback на `LEARNING_URL` |
| `handlers/onboarding.py` | Кнопка «📊 Согласие на трекинг» вшита в onboarding-final |
| `handlers/link.py` | Follow-up consent-кнопка после успешной привязки LMS |

---

## История изменений

| Дата | Изменение |
|------|-----------|
| 2026-12-09 | WP-554 Ф17 (замечание пилота «сценарий непонятный»): экран «Аккаунт привязан, идёт синхронизация» заменён на «Войди в свой аккаунт Aisystant», после входа — «Готово! Привязан аккаунт …» с кнопкой «Продолжить»; кнопка «🔄 Попробовать снова» → «Я уже вошёл — проверить»; после проверки «Вход подтверждён» вместо «Идентификатор подтянулся». |
| 2026-12-04 | WP-578 Ф29 (решение пилота 04.12, вариант Б′): кнопка «👁 Показ наставнику потока» и экран с одним переключателем широкой области `mentor_stream_view`. |
| 2026-08-13 | WP-406 (пир-сессия 2026-08-13-01): показ «🎓 Освоиться» перенесён с Экрана B (`/start`, параллельно с согласием) в `consent_accept`/`consent_decline` — один интерактив за раз вместо двух одновременных. |
| 2026-07-09 | WP-7 ORY-RT1: экран «идёт синхронизация» (нет Ory-идентичности, есть Aisystant) получил кнопку «🔑 Войти через Aisystant» (переиспользует `ory_register`/`clients/ory_oauth.py` — реальный OAuth-вход вместо ожидания 4-часового батча). Убрано вводящее в заблуждение «1-2 минуты» + личный контакт в тексте. `_retry_keyboard()` стала `async def` (генерирует `auth_url`), все 7 вызовов обновлены на `await`. |
| 2026-05-23 | WP-349: После `consent_accept` нудж теперь ведёт на `/setup` (не `/diagnose`). |
| 2026-05-12 | WP-188 Ф17 — реализация `/consent`, writer-pool, GDPR fixes, activity-summary, /link follow-up |
| 2026-05-12 | WP-253 Блок 2 — пароли ролей (stage_evaluator, consent_writer, w_reflection_writer) rotated; `CONSENT_URL` Railway обновлён; smoke-test PASS |
| 2026-05-12 | Создание этого документа (end-to-end процесс) |
