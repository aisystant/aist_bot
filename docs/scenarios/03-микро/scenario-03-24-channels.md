# 03.24 `/channels`

> Список отслеживаемых каналов (SC.118 Channel Mentions Assistant). Управление мониторами: вкл/выкл, настройка детекции.

---

## Обзор

| Параметр | Значение |
|----------|----------|
| Команда | `/channels` |
| Вид | Микро (C) |
| Файл | [`handlers/channels.py:68`](../../../handlers/channels.py) |
| Таблицы | `channel_monitors`, `channel_mentions_log` |
| Tier gate | T2+ (подписка или trial) + `onboarding_completed=TRUE` |
| Связанное | [`P-06 § SC.118`](../../processes/process-06-observability.md) |

---

## 1. Триггер и ветки

| Состояние | Что видит user |
|-----------|----------------|
| T2+, есть мониторы | Список каналов с статусами (активный / пауза) + кнопки управления |
| T2+, нет мониторов | Инструкция «Добавь бота в канал как админа» |
| T0-T1 | Paywall «Требуется подписка или триал» |
| Не онбординг | Перенаправление на `/start` |

## 2. Auto-discovery каналов

**§10.30 CLAUDE.md:** при первом сообщении из канала без мониторов → `getChatMember` для всех пользователей бота → создание мониторов для найденных админов. Кэш `_discovered_channels` предотвращает повторный перебор.

## 3. Настройки монитора

Для каждого `channel_monitors` можно включить/выключить:
- `track_username` — детект по `@username`
- `track_reply` — детект по reply к сообщениям пользователя
- `track_name` — детект по имени (из профиля)

## 4. Mention flow (§10.30)

1. `channel_post` / `message` из канала → `detect_mentions()`
2. Обслуживается только владелец: `CHANNEL_MENTIONS_OWNER_CHAT_ID` (его Telegram как пользователя). Не задан → никому, без подстановки `DEVELOPER_CHAT_ID` (это адрес служебных тревог, с 08.12 другой человек; WP-568 Ф30).
3. Cooldown 30 сек между уведомлениями
4. `log_before_send` в `channel_mentions_log` + UNIQUE(channel_id, message_id, mentioned_chat_id)
5. **Уведомление идёт только через центр уведомлений** (директива 05.12): выпуск вида `channel_mention` от отдельного отправителя-платформы (`core/channel_mention_delivery.py`), ключ `channel-mention:<канал>:<сообщение>:<получатель>`, получатель — учётная запись МИМ, привязанная к Telegram владельца. Центр доставляет обратно через бота обычным текстом. Прямой отправки нет: центр выключен, нет привязанной учётной записи или центр отказал (вид выключен, нет подписки, нет канала) → запись в журнал, сообщение не уходит.
6. Настройки: `NC_CHANNEL_MENTION_ENABLED=true`, `NC_CENTER_BASE_URL`, `NC_CHANNEL_MENTION_KEY_ID`, `NC_CHANNEL_MENTION_SECRET`.

Черновик ответа через Opus (раздел 5) в текущем коде не отправляется: шлётся только простое уведомление.

## 5. Контекст черновика (для админа)

Три источника (см. §10.30):
1. **Владелец** — профиль из ЦД (`1_declarative`) через Gateway MCP
2. **Канал** — `config/channel_contexts.yaml` (title pattern → описание/аудитория/тон)
3. **Knowledge** — расширенный поиск через `knowledge-mcp` (до 5 результатов × 500 символов)

## 6. Ключевые файлы

| Файл | Назначение |
|------|-----------|
| `handlers/channels.py` | `cmd_channels` |
| `core/mention_detector.py` | `detect_mentions()` |
| `db/queries/channels.py` | CRUD monitors |
| `config/channel_contexts.yaml` | Config каналов (tone, audience) |

---

## История изменений

| Дата | Изменение |
|------|-----------|
| 2026-04-11 | Создание документа (DOC1.C batch) |
