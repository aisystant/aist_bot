# 02.06 `/connect` — подключение внешних AI клиентов

> Wizard для подключения внешних AI клиентов (claude.ai, Cursor, ChatGPT, Claude Code) к боту через Gateway MCP.

---

## Обзор

| Параметр | Значение |
|----------|----------|
| Команда | `/connect` |
| Вид | Вспомогательная (B) — inline callback wizard |
| Файл | [`handlers/connect.py:52`](../../../handlers/connect.py) |
| FSM | Нет (inline callbacks, несколько экранов через `edit_text`) |
| Конфигурация | `GATEWAY_MCP_URL` из env |

---

## 1. Flow

```
/connect
  ↓
T0 gate (проверка Ory-аккаунта)
  ├─ нет аккаунта (ни C, ни B) → "Войти или зарегистрироваться" [кнопка → вход Ory]
  └─ T1+ (есть Ory) ↓
Menu (выбор клиента)
  ├─ claude.ai
  ├─ Cursor
  ├─ ChatGPT
  └─ Claude Code
  ↓
Instructions (screen per client)
  ├─ Copy Gateway URL
  ├─ Paste в settings клиента
  └─ Buttons: [Back] [Close]
```

## 2. Что показывает

Для каждого клиента — инструкция (i18n `connect.*`) с:
- Gateway MCP URL (`GATEWAY_MCP_URL`)
- Путь в настройках клиента
- Скриншот/описание как подключить MCP сервер

## 3. Источники

| Что | Откуда |
|-----|--------|
| URL | `GATEWAY_MCP_URL` (env) |
| Инструкции | i18n `connect.menu`, `connect.claude_ai`, `connect.cursor`, `connect.chatgpt`, `connect.claude_code` |

## 4. Связанное

- [P-10 Gateway MCP](../../processes/process-10-gateway-mcp.md) — архитектура Gateway
- WP-187 — OAuth flow для подключения клиентов (Ory)
- WP-210 — доработка E2E onboarding нового клиента

## 5. Ключевые файлы

| Файл | Назначение |
|------|-----------|
| `handlers/connect.py` | `cmd_connect` + callbacks |

---

## 6. Предусловие доступа

| Условие | Поведение |
|---------|-----------|
| `intern = None` (ни разу не было `/start`) | «Сначала нажми /start» |
| `intern` есть, аккаунта нет (ни persona, ни `public.users.ory_id`) | «Войди в аккаунт Aisystant или зарегистрируйся» + кнопка «Войти или зарегистрироваться» |
| Аккаунт есть (persona или `public.users.ory_id`) | Сразу инструкции подключения |
| `intern` есть, Ory-аккаунт есть (T1+) | Показывает меню клиентов |

T0 gate реализован через `resolve_ory_id_from_chat` (persona) с запасной проверкой `public.users.ory_id` + `ory_oauth.get_authorization_url` (WP-554 Ф17: владельцу аккаунта больше не предлагают «создать аккаунт»).
Срабатывает в `/connect` и в callback `iwe_connect_start` (точка входа из онбординга).

## История изменений

| Дата | Изменение |
|------|-----------|
| 2026-04-11 | Создание документа (DOC1.C batch) |
| 2026-06-06 | Gate упрощён: убрано требование `onboarding_completed` (WP-7 QAR5 fix, commit c3ff15b) |
| 2026-06-13 | T0 gate: пользователи без Ory-аккаунта перенаправляются на регистрацию (commit 4c7307e) |
| 2026-12-10 | WP-554 Ф17: у кого есть аккаунт — сразу инструкции; остальным «войди или зарегистрируйся» |
| 2026-12-03 | WP-262: одноразовые коды закрыты. `/connect_external` и `/connect external` сообщают об этом и открывают меню клиентов; `POST /internal/auth/exchange` отвечает 410. Выданные пропуска проверяются, обновляются и отзываются (`/my_clients`) как прежде |
