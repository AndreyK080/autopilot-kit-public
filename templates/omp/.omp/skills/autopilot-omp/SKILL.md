---
name: autopilot-omp
description: Навык-мост для исполнения неизменённых навыков Autopilot (autopilot, autopilot-stage, autopilot-init, autopilot-program) в среде OMP: таблица замен инструментов, инструкции для недоступных инструментов, правило гейта G4 и переходники kit.
---

# Autopilot OMP Bridge (`/skill:autopilot-omp`)

Этот навык-мост адаптирует инструкции оригинальных навыков Autopilot (`autopilot`, `autopilot-stage`, `autopilot-init`, `autopilot-program`) к инструментам и ограничениям OMP **без правки оригинального Autopilot**.

Роли субагентов уже заданы в `.omp/agents/` (и в профиле `autopilot` OMP), поэтому отдельный вызов `autopilot-roles` в OMP не нужен.

## 1. Таблица замен инструментов (`06 §6.3`)

| Оригинальный навык ссылается на (Claude / Antigravity) | Используй в OMP |
|---|---|
| `Agent` / `Task` с `subagent_type` / `invoke_subagent` с `TypeName` | инструмент `task` с параметром `agent`: `autopilot-executor`, `autopilot-reviewer-spec`, `autopilot-reviewer-craft`, `autopilot-final-reviewer` |
| `Read`, `Write`, `Edit`, `MultiEdit` (`view_file`, `write_to_file`, `replace_file_content`, `multi_replace_file_content`) | `read`, `write`, `edit` (hashline); поиск: `grep`, `glob`, `find` |
| `Bash` (`run_command`) | `bash` (встроенный bash; для многострочного PowerShell — `powershell -File скрипт.ps1`, для разбора файлов и подсчётов — `python -c` или скрипт; не вкладывать `powershell -Command "…"` с `$` внутри) |
| `AskUserQuestion`, `request_user_input`, `ask` | **не использовать**; задай вопрос текстом последним сообщением хода и заверши ход |
| `TodoWrite` | `todo` |
| `WebFetch` / `WebSearch` | `read <url>` / `web_search` |
| `SendMessage`, `PushNotification`, `ToolSearch`, `show_pane`, `preview_start` | в OMP недоступны (действуй по правилам ниже) |
| «хук Stop» (`.claude/settings.json`, `.codex/hooks.json`, `.agents/hooks.json`) | расширение `omp-gate` (`session_stop` + `tool_call` + `omp_gate_bridge.py`) |

## 2. Что делать, когда в навыке инструмент без прямого эквивалента

- **`AskUserQuestion` / `request_user_input` / `ask`:** в RPC-прогоне человека нет. Зафиксируй ожидание (`ap.py ask`, если предусмотрено фазой), выведи вопрос дословно с вариантами и рекомендацией **последним сообщением хода** и закончи ход. После ответа владельца первой строкой напиши «Ответ владельца получен через оркестратора: <ответ>» и выполни `python .autopilot/ap.py answered`.
- **`SendMessage`:** межагентный обмен сообщениями в OMP не нужен — субагент `task` возвращает результат напрямую родителю в своём итоговом ответе (с соблюдением лимита отчёта).
- **`PushNotification`:** не вызывай; уведомления владельцу (Windows-уведомление и статус `waiting_owner`) отправляет контроллер/оркестратор снаружи.
- **`ToolSearch`:** не вызывай; встроенные инструменты OMP (`read`, `edit`, `write`, `bash`, `grep`, `glob`, `find`, `task`, `todo`, `web_search`) и роли `autopilot-*` доступны сразу.
- **`show_pane` / `preview_start`:** не запускай фоновые UI-серверы и предпросмотры из сессии; дашборд и ссылки на артефакты ведёт контроллер (`program.py`).

## 3. Порядок запуска субагентов `task`

- Strata обслуживает один слот: запускай субагентов `task` **строго последовательно** (по одному вызову за раз, без параллельного `task`).
- Изоляция worktree (`isolated`) выключена: изменения по тикетам идут в общем рабочем дереве проекта по путям разрешённой зоны.
- Ревьюерам (`autopilot-reviewer-spec`, `autopilot-reviewer-craft`, `autopilot-final-reviewer`) передавай только пути, описание режима и контекст по правилам фазы — они работают только на чтение.

## 4. Правило гейта (G4) и расширение `omp-gate`

- Расширение `omp-gate` перехватывает `session_stop` **только в главной сессии** и **не срабатывает** внутри `task`-субагентов.
- **Правило G4:**
  1. Перед словом «готово» (и в каждом субагенте, и в главной сессии) обязательно выполни `python .autopilot-kit/gate.py` и покажи вывод.
  2. Диспетчер (главная сессия Autopilot) обязательно запускает `python .autopilot-kit/gate.py` после завершения каждого тикета до перехода к следующему или финалу.
- `tool_call` расширения `omp-gate` блокирует запись в защищённые зоны (`state`, `secrets`, `artifacts`, `.autopilot-kit/gate_state.json`, файл политики проверок) — не обращайся к ним из агента.

## 5. Вызов скриптов kit и дисциплина хода

- Скрипты kit вызывай только через переходники в проекте: `python .autopilot-kit/gate.py` и `python .autopilot-kit/program.py` (не из `~/.autopilot-kit` и не из продового репозитория kit).
- Не оставляй долгие команды работать после конца хода — дожидайся завершения в том же ходе.
- Не пиши в документы проекта (`AGENTS.md`, `CLAUDE.md`, `README.md`, `docs/`) меняющиеся числа (число тестов, секунды, размеры, номера строк) — указывай только команды проверки.
