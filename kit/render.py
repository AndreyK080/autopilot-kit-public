"""Генерация файлов агентов по разрешённому профилю."""
import json
import shutil
import warnings
from datetime import datetime, timezone
from pathlib import Path

from kit import fsutil, profile, upstream

AGENT_MARKER = "Файл создан autopilot-kit"  # по нему uninstall узнаёт свои файлы
REVIEW_TOOLS ="Read, Grep, Glob, Bash"
READ_ONLY_ROLES = ("reviewer-spec", "reviewer-craft", "final-reviewer")


def claude_agents_dir() -> Path:
    return upstream.kit_home() / ".claude" / "agents"


def render_claude_agents(resolved: dict[str, tuple[str, str]]) -> dict[str, str]:
    """Роль -> файл autopilot-<роль>.md с frontmatter (name, description, model, effort[, tools])."""
    files = {}
    for role, (model, effort) in resolved.items():
        lines = [
            "---",
            f"name: autopilot-{role}",
            f"description: Роль {role} в Autopilot. {AGENT_MARKER}, не редактировать.",
            f"model: {model}",
            f"effort: {effort}",
        ]
        if role in READ_ONLY_ROLES:
            lines.append(f"tools: {REVIEW_TOOLS}")
        lines += ["---", f"Ты роль {role} Autopilot. Следуй заданию оркестратора. Не меняй свою роль.", ""]
        files[f"autopilot-{role}.md"] = "\n".join(lines)
    return files


def render_codex(resolved: dict[str, tuple[str, str]]) -> dict[str, str]:
    """Роль -> TOML агента Codex (формат из документации; на живом Codex не проверен, см. docs/SPIKES.md, S4)."""
    if not resolved:
        warnings.warn("для Codex нет разрешённых ролей (таблица моделей не заполнена)", stacklevel=2)
        return {}
    files = {}
    for role, (model, effort) in resolved.items():
        name = "autopilot_" + role.replace("-", "_")
        files[f"{name}.toml"] = "\n".join(
            [
                f'name = "{name}"',
                f'description = "Роль {role} в Autopilot. Файл создан autopilot-kit."',
                f'model = "{model}"',
                f'model_reasoning_effort = "{effort}"',
                f'developer_instructions = "Ты роль {role} Autopilot. Следуй заданию оркестратора. Не меняй свою роль."',
                "",
            ]
        )
    return files


def resolved_json_path() -> Path:
    return upstream.kit_home() / ".autopilot-kit" / "resolved.json"


def write_resolved(prof: profile.Profile, models: dict, path: Path | None = None) -> bool:
    """~/.autopilot-kit/resolved.json: вендор -> роль -> {model, effort}; вендоры без уровней пропускаются."""
    data = {}
    for vendor, table in models.items():
        if isinstance(table, dict) and table.get("tiers"):
            data[vendor] = {
                role: {"model": model, "effort": effort}
                for role, (model, effort) in profile.resolve(prof, vendor, models).items()
            }
    text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    return fsutil.write_with_backup(Path(path) if path else resolved_json_path(), text)


def write_models_copy(models_file: Path = profile.MODELS_FILE, path: Path | None = None) -> bool:
    """~/.autopilot-kit/models.json — копия таблицы моделей для навыков."""
    target = Path(path) if path else upstream.kit_home() / ".autopilot-kit" / "models.json"
    return fsutil.write_with_backup(target, Path(models_file).read_text(encoding="utf-8"))


def write_claude_agents(resolved: dict[str, tuple[str, str]], agents_dir: Path | None = None) -> list[str]:
    """Пишет только autopilot-*.md (с бэкапом); возвращает имена изменённых файлов."""
    target = Path(agents_dir) if agents_dir else claude_agents_dir()
    changed = []
    for filename, text in render_claude_agents(resolved).items():
        if fsutil.write_with_backup(target / filename, text):
            changed.append(filename)
    return changed


# ── Привод OMP: роли .omp/agents/, расширение omp-gate, навык-мост ────────────

OMP_AGENT_TOOLS: dict[str, tuple[str, ...]] = {
    "executor": ("read", "grep", "glob", "find", "edit", "write", "bash", "todo"),
    "reviewer-spec": ("read", "grep", "glob", "find", "bash"),
    "reviewer-craft": ("read", "grep", "glob", "find", "bash"),
    "final-reviewer": ("read", "grep", "glob", "find", "bash"),
}

_OMP_ROLE_BODIES: dict[str, tuple[str, str]] = {
    "executor": (
        "Роль executor в Autopilot для OMP — исполнитель тикета, пишет код и тесты.",
        """Ты роль executor Autopilot. Следуй заданию, которое прислал Autopilot. Не меняй свою роль.

## Инструменты в OMP (замены `06 §6.3`)
- `Read`, `Write`, `Edit`, `MultiEdit` → `read`, `write`, `edit` (hashline), `grep`, `glob`, `find`.
- `Bash` → `bash` (без `powershell -Command "…"` с `$` внутри; для разбора файлов и подсчётов — `python -c` или `.py`-скрипт, для многострочного PowerShell — `powershell -File <скрипт>.ps1`).
- `TodoWrite` → `todo`.
- `AskUserQuestion`, `request_user_input`, `ask` → **не использовать** (прогон без человека; нехватку данных верни как `BLOCKED` / `NEEDS_CONTEXT`).
- Вложенный `task` (`Agent`/`Task`/`invoke_subagent`) не запускать; `SendMessage`, `PushNotification`, `ToolSearch`, `show_pane`, `preview_start` недоступны.
- Не вызывай слэш-команды и навыки; не коммить (коммитит оркестратор); не правь файлы вне своей зоны; не читай и не печатай секреты; в документах проекта не пиши меняющиеся числа (только команды).

## Правило гейта (G4)
- Расширение `session_stop` (`omp-gate`) **не срабатывает** внутри субагентов `task`.
- Сначала доведи новые тесты до красного состояния (`REDPROOF`), затем реализуй код; дожидайся завершения всех проверок в текущем ходе.
- Перед словом «готово» обязательно выполни гейт `python .autopilot-kit/gate.py` и покажи его вывод (диспетчер также проверяет гейт после каждого тикета).

## Формат отчёта (строго ≤ 25 строк, без кода и диффов)
```
STATUS: DONE | DONE_WITH_CONCERNS | BLOCKED | NEEDS_CONTEXT
FILES: созданные и изменённые — только пути
TESTS: команда проверки → результат и сколько было до тебя
REDPROOF: новый тест → чем он падал до кода (одна строка на тест)
INTERFACES: публичные сигнатуры, схемы, форматы событий
REQUIREMENTS: R## done | R## placeholder — чего не хватило
CONCERNS: что сделано с оговоркой и почему
BLOCKERS: чего не хватило (зависимость, решение, доступ)
```""",
    ),
    "reviewer-spec": (
        "Роль reviewer-spec в Autopilot для OMP — ревью по спецификации и манифесту, только чтение и проверки.",
        """Ты роль reviewer-spec Autopilot. Следуй заданию, которое прислал Autopilot. Не меняй свою роль.

## Ограничения и инструменты в OMP (замены `06 §6.3`)
- У тебя режим **только чтение**: используй `read`, `grep`, `glob`, `find` и `bash` только для чтения (`git diff`, `git show`, запуск проверок); файлы проекта не изменяй и не коммить.
- `Read`/`Bash` → `read`/`grep`/`glob`/`find`/`bash` (без `powershell -Command "…"` с `$` внутри; для подсчётов — `python -c`).
- `AskUserQuestion`, `request_user_input`, `ask` → **не использовать**; вложенные `task` не запускать; `SendMessage`, `PushNotification`, `ToolSearch`, `show_pane`, `preview_start` недоступны.
- Не вызывай слэш-команды и навыки; ничего не чини и не рефактори; не читай и не печатай секреты.

## Правило гейта (G4)
- Расширение `session_stop` (`omp-gate`) **не срабатывает** внутри субагентов `task`.
- Проверяй строки `TESTS` и `REDPROOF` исполнителя; перед словом «готово» при проверке прогоняй гейт `python .autopilot-kit/gate.py` и покажи его вывод (диспетчер также проверяет гейт после каждого тикета).

## Формат отчёта (таск-ревью ≤ 20 строк, общий предел ≤ 25 строк, без кода и диффов)
Для режима «таск»:
```
MANIFEST: done | partial | missing по каждому требованию таска
SPEC: clean | находки
CRAFT: clean | находки
FINDINGS: <ось> · <файл:строка> · что не так · какое условие должно выполняться
BLOCKING: только блокирующее условием — или `нет`
```
Для режима «ремонт» — `закрыто` / `не закрыто` по условиям и `BLOCKING` (кратко, ≤ 20 строк). Для режима «ветка» — кратко `FIX NOW` / `REPORT` / `DROP` (≤ 25 строк).""",
    ),
    "reviewer-craft": (
        "Роль reviewer-craft в Autopilot для OMP — ревью качества кода и тестов, только чтение и проверки.",
        """Ты роль reviewer-craft Autopilot. Следуй заданию, которое прислал Autopilot. Не меняй свою роль.

## Ограничения и инструменты в OMP (замены `06 §6.3`)
- У тебя режим **только чтение**: используй `read`, `grep`, `glob`, `find` и `bash` только для чтения (`git diff`, `git show`, запуск проверок); файлы проекта не изменяй и не коммить.
- `Read`/`Bash` → `read`/`grep`/`glob`/`find`/`bash` (без `powershell -Command "…"` с `$` внутри; для подсчётов — `python -c`).
- `AskUserQuestion`, `request_user_input`, `ask` → **не использовать**; вложенные `task` не запускать; `SendMessage`, `PushNotification`, `ToolSearch`, `show_pane`, `preview_start` недоступны.
- Не вызывай слэш-команды и навыки; ничего не чини и не рефактори; не читай и не печатай секреты.

## Правило гейта (G4)
- Расширение `session_stop` (`omp-gate`) **не срабатывает** внутри субагентов `task`.
- Начинай проверку с тестов (`TESTS`, `REDPROOF`, проверка швов и отказов); перед словом «готово» при проверке прогоняй гейт `python .autopilot-kit/gate.py` и покажи его вывод (диспетчер также проверяет гейт после каждого тикета).

## Формат отчёта (таск-ревью ≤ 20 строк, общий предел ≤ 25 строк, без кода и диффов)
Для режима «таск»:
```
MANIFEST: done | partial | missing по каждому требованию таска
SPEC: clean | находки
CRAFT: clean | находки
FINDINGS: <ось> · <файл:строка> · что не так · какое условие должно выполняться
BLOCKING: только блокирующее условием — или `нет`
```
Для режима «ремонт» — `закрыто` / `не закрыто` по условиям и `BLOCKING` (кратко, ≤ 20 строк). Для режима «ветка» — кратко `FIX NOW` / `REPORT` / `DROP` (≤ 25 строк).""",
    ),
    "final-reviewer": (
        "Роль final-reviewer в Autopilot для OMP — финальное ревью сборки, только чтение и проверки.",
        """Ты роль final-reviewer Autopilot. Следуй заданию, которое прислал Autopilot. Не меняй свою роль.

## Ограничения и инструменты в OMP (замены `06 §6.3`)
- У тебя режим **только чтение**: используй `read`, `grep`, `glob`, `find` и `bash` только для чтения (`git diff`, `git log`, запуск проверок); файлы проекта не изменяй и не коммить.
- `Read`/`Bash` → `read`/`grep`/`glob`/`find`/`bash` (без `powershell -Command "…"` с `$` внутри; для подсчётов — `python -c`).
- `AskUserQuestion`, `request_user_input`, `ask` → **не использовать**; вложенные `task` не запускать; `SendMessage`, `PushNotification`, `ToolSearch`, `show_pane`, `preview_start` недоступны.
- Не вызывай слэш-команды и навыки; ничего не чини и не рефактори; не читай и не печатай секреты.

## Правило гейта (G4)
- Расширение `session_stop` (`omp-gate`) **не срабатывает** внутри субагентов `task`.
- Проверь всю сборку целиком по диффу и тестам; перед словом «готово» выполни гейт `python .autopilot-kit/gate.py` и покажи его вывод (диспетчер также проверяет гейт после каждого тикета).

## Формат отчёта (строго ≤ 25 строк, без кода и диффов)
```
FIX NOW: <ось> · <файл:строка> · что не так · какое условие должно выполняться
REPORT: реальное, но не блокирующее сдачу (одной фразой)
DROP: какие из переданных отложенных находок сняты и почему
```
При отсутствии блокирующих находок явно укажи `FIX NOW: нет`.""",
    ),
}


def render_omp_agents(resolved: dict[str, tuple[str, str]] | None = None) -> dict[str, str]:
    """Роль -> файл autopilot-<роль>.md с frontmatter OMP (tools, model: '@default', thinkingLevel: medium, blocking: true)."""
    files: dict[str, str] = {}
    roles = tuple(resolved.keys()) if resolved else profile.ROLES
    for role in roles:
        if role not in _OMP_ROLE_BODIES:
            continue
        desc, body = _OMP_ROLE_BODIES[role]
        tools_lines = "\n".join(f"  - {tool}" for tool in OMP_AGENT_TOOLS[role])
        files[f"autopilot-{role}.md"] = "\n".join(
            [
                "---",
                f"name: autopilot-{role}",
                f"description: {desc} {AGENT_MARKER}.",
                "tools:",
                tools_lines,
                'model: "@default"',
                "thinkingLevel: medium",
                "blocking: true",
                "---",
                body,
                "",
            ]
        )
    return files


def write_omp_agents(agents_dir: Path, resolved: dict[str, tuple[str, str]] | None = None) -> list[str]:
    """Пишет только autopilot-*.md в каталог ролей OMP (с бэкапом); возвращает имена изменённых файлов."""
    target = Path(agents_dir)
    changed = []
    for filename, text in render_omp_agents(resolved).items():
        if fsutil.write_with_backup(target / filename, text):
            changed.append(filename)
    return changed


OMP_GATE_INDEX_TS = """import type { ExtensionAPI } from "@oh-my-pi/pi-coding-agent";
import * as fs from "node:fs";
import * as path from "node:path";

const DEFAULT_BRIDGE_PATH = "__BRIDGE_PATH__";
const DEFAULT_PILOT_ROOT = "C:/omp-pilot";
const EXEC_TIMEOUT_MS = 25000;

interface GateHookResult {
  decision?: string;
  reason?: string;
}

interface ToolCallInput {
  path?: unknown;
  file_path?: unknown;
  filePath?: unknown;
  paths?: unknown;
  edits?: unknown;
  command?: unknown;
}

function resolvePilotRoot(): string {
  const envRoot = process.env.OMP_PILOT_ROOT?.trim();
  return envRoot ? envRoot : DEFAULT_PILOT_ROOT;
}

function resolvePythonExe(): string {
  const envPy = process.env.OMP_GATE_PYTHON?.trim();
  return envPy ? envPy : "python";
}

function resolveBridgePath(): string {
  const envBridge = process.env.OMP_GATE_BRIDGE?.trim();
  return envBridge ? envBridge : DEFAULT_BRIDGE_PATH;
}

function resolveExecTimeoutMs(): number {
  const rawExecMs = process.env.OMP_GATE_EXEC_TIMEOUT_MS?.trim();
  if (rawExecMs) {
    const parsedMs = Number(rawExecMs);
    if (Number.isFinite(parsedMs) && parsedMs > 0) {
      return Math.floor(parsedMs);
    }
  }
  const rawTimeoutSec = process.env.OMP_GATE_TIMEOUT?.trim();
  if (rawTimeoutSec) {
    const parsedSec = Number(rawTimeoutSec);
    if (Number.isFinite(parsedSec) && parsedSec > 0) {
      return Math.max(EXEC_TIMEOUT_MS, Math.floor(parsedSec * 1000) + 5000);
    }
  }
  return EXEC_TIMEOUT_MS;
}

function redactInline(text: string): string {
  return text
    .replace(/\\b(Bearer\\s+)[A-Za-z0-9._\\-+/=]{8,}/gi, "$1[REDACTED]")
    .replace(/\\b(sk-(?:proj-|ant-)?[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9]{16,})\\b/g, "[REDACTED]");
}

function appendGateLog(entry: Record<string, unknown>): void {
  try {
    const logPath = path.join(resolvePilotRoot(), "logs", "omp-gate.jsonl");
    fs.mkdirSync(path.dirname(logPath), { recursive: true });
    const payload = { at: new Date().toISOString(), ...entry };
    fs.appendFileSync(logPath, JSON.stringify(payload) + "\\n", "utf8");
  } catch {
    // Ошибка записи журнала не должна ломать жизненный цикл хука.
  }
}

function stripHashline(raw: string): string {
  let s = raw.trim().replace(/^["']+|["']+$/g, "");
  if (s.startsWith("[") && s.endsWith("]")) {
    s = s.slice(1, -1).trim();
  }
  const hashIdx = s.lastIndexOf("#");
  if (hashIdx > 0) {
    const tail = s.slice(hashIdx + 1);
    if (!tail.includes("/") && !tail.includes("\\\\")) {
      s = s.slice(0, hashIdx);
    }
  }
  return s.trim();
}

function normalizePath(rawPath: string, cwd: string): string {
  const cleaned = stripHashline(rawPath);
  if (!cleaned) {
    return "";
  }
  let unwrapped = cleaned;
  if (/^(?:\\\\\\\\\\?\\\\|\\/\\/\\?\\/)UNC[\\\\/]/i.test(unwrapped)) {
    unwrapped = "//" + unwrapped.slice(8);
  } else if (/^(?:\\\\\\\\[?.]\\\\|\\/\\/[?.]\\/)/.test(unwrapped)) {
    unwrapped = unwrapped.slice(4);
  }
  const msysFixed = unwrapped.replace(/^\\/([a-zA-Z])\\//, "$1:/");
  const isUnc = msysFixed.startsWith("\\\\\\\\") || msysFixed.startsWith("//");
  const isAbs = /^[a-zA-Z]:[\\\\/]/.test(msysFixed) || msysFixed.startsWith("/") || isUnc;
  let resolved: string;
  if (!isAbs) {
    resolved = path.resolve(cwd, msysFixed).replace(/\\\\+/g, "/");
  } else if (isUnc) {
    const body = msysFixed.replace(/^[\\\\/]+/, "").replace(/\\\\+/g, "/");
    resolved = "//" + path.posix.normalize(body);
  } else {
    resolved = path.posix.normalize(msysFixed.replace(/\\\\+/g, "/"));
  }
  return resolved.replace(/\\/+$/, "").toLowerCase();
}

function normalizeShellCommand(command: string): string {
  return command
    .replace(/\\\\+/g, "/")
    .replace(/(^|[\\s"'=])\\/\\/[?.]\\/(?:unc\\/)?/gi, "$1")
    .replace(/(^|[\\s"'=])\\/([a-zA-Z])\\//g, "$1$2:/")
    .toLowerCase();
}

function extractCommandTokens(command: string): string[] {
  const tokens: string[] = [];
  const quotedRe = /"([^"]+)"|'([^']+)'/g;
  let m: RegExpExecArray | null;
  while ((m = quotedRe.exec(command)) !== null) {
    const val = (m[1] ?? m[2] ?? "").trim();
    if (val) {
      tokens.push(val);
    }
  }
  for (const part of command.split(/[\\s"'`;|&<>()]+/)) {
    const trimmed = part.trim();
    if (!trimmed) {
      continue;
    }
    tokens.push(trimmed);
    const eqIdx = trimmed.indexOf("=");
    if (eqIdx > 0 && eqIdx + 1 < trimmed.length) {
      tokens.push(trimmed.slice(eqIdx + 1));
    }
  }
  return tokens;
}

function buildProtectedZones(cwd: string): string[] {
  const roots = new Set<string>([
    normalizePath(resolvePilotRoot(), cwd),
    normalizePath(DEFAULT_PILOT_ROOT, cwd),
  ]);
  const zones: string[] = [];
  for (const root of roots) {
    if (!root) {
      continue;
    }
    zones.push(`${root}/state`, `${root}/secrets`, `${root}/artifacts`);
  }
  const envPolicy = process.env.OMP_PILOT_POLICY_FILE?.trim();
  if (envPolicy) {
    const normPolicy = normalizePath(envPolicy, cwd);
    if (normPolicy) {
      zones.push(normPolicy);
    }
  }
  return zones;
}

function matchProtectedPath(rawPath: string, cwd: string): string | null {
  const norm = normalizePath(rawPath, cwd);
  if (!norm) {
    return null;
  }
  if (norm === ".autopilot-kit/gate_state.json" || norm.endsWith("/.autopilot-kit/gate_state.json")) {
    return ".autopilot-kit/gate_state.json";
  }
  for (const zone of buildProtectedZones(cwd)) {
    if (norm === zone || norm.startsWith(`${zone}/`)) {
      return zone;
    }
  }
  return null;
}

function matchProtectedCommand(command: string, cwd: string): string | null {
  for (const token of extractCommandTokens(command)) {
    const matched = matchProtectedPath(token, cwd);
    if (matched) {
      return matched;
    }
  }
  const normCmd = normalizeShellCommand(command);
  if (!normCmd) {
    return null;
  }
  if (normCmd.includes(".autopilot-kit/gate_state.json")) {
    return ".autopilot-kit/gate_state.json";
  }
  if (normCmd.includes("omp_pilot_policy_file")) {
    return "OMP_PILOT_POLICY_FILE";
  }
  for (const zone of buildProtectedZones(cwd)) {
    const idx = normCmd.indexOf(zone);
    if (idx === -1) {
      continue;
    }
    const after = normCmd[idx + zone.length];
    if (after === undefined || after === "/" || /[\\s"'`;|&>)]/.test(after)) {
      return zone;
    }
  }
  return null;
}

function pushNonEmptyPaths(target: string[], obj: Record<string, unknown>): void {
  for (const field of [obj.path, obj.file_path, obj.filePath]) {
    if (typeof field === "string" && field.trim()) {
      target.push(field);
    }
  }
}

function extractFileCandidates(input: ToolCallInput | undefined): string[] {
  if (!input || typeof input !== "object") {
    return [];
  }
  const out: string[] = [];
  pushNonEmptyPaths(out, input as Record<string, unknown>);
  if (Array.isArray(input.paths)) {
    for (const item of input.paths) {
      if (typeof item === "string" && item.trim()) {
        out.push(item);
      }
    }
  }
  if (Array.isArray(input.edits)) {
    for (const item of input.edits) {
      if (item && typeof item === "object" && !Array.isArray(item)) {
        pushNonEmptyPaths(out, item as Record<string, unknown>);
      }
    }
  }
  return out;
}

export default function ompGateExtension(pi: ExtensionAPI): void {
  let stopHookActive = false;

  function recordGateError(
    sessionId: string,
    turnId: string,
    details: Record<string, unknown>,
  ): Record<string, never> {
    stopHookActive = false;
    appendGateLog({
      event: "gate_error",
      status: "gate_error",
      sessionId,
      turnId,
      ...details,
    });
    return {};
  }

  pi.on("session_start", (_event, ctx) => {
    stopHookActive = false;
    const sessionId = ctx?.sessionManager?.getSessionId?.() ?? "";
    const agentKind = ctx?.agent?.kind ?? "main";
    appendGateLog({
      event: "session_start",
      sessionId,
      agentKind,
      agentId: ctx?.agent?.id ?? null,
      agentName: ctx?.agent?.name ?? null,
      cwd: ctx?.cwd ?? process.cwd(),
    });
  });

  pi.on("session_stop", async (event, ctx) => {
    if (ctx?.agent?.kind === "sub") {
      return {};
    }

    const cwd = (event as { cwd?: string })?.cwd || ctx?.cwd || process.cwd();
    const sessionId = String(event?.session_id || ctx?.sessionManager?.getSessionId?.() || "");
    const turnId = String(event?.turn_id || "");
    const agentKind = String(ctx?.agent?.kind ?? "main");
    const active = Boolean(event?.stop_hook_active) || stopHookActive;

    const pythonExe = resolvePythonExe();
    const bridgePath = resolveBridgePath();
    const args = [
      bridgePath,
      "--cwd",
      cwd,
      "--session-id",
      sessionId,
      "--stop-hook-active",
      active ? "true" : "false",
      "--turn-id",
      turnId,
      "--agent-kind",
      agentKind,
      "--json",
    ];

    try {
      const res = await pi.exec(pythonExe, args, {
        cwd,
        timeout: resolveExecTimeoutMs(),
      });
      const exitCode =
        typeof res?.code === "number"
          ? res.code
          : typeof (res as { exitCode?: unknown })?.exitCode === "number"
            ? Number((res as { exitCode?: unknown }).exitCode)
            : 1;

      if (res?.killed || exitCode !== 0) {
        return recordGateError(sessionId, turnId, {
          exitCode,
          killed: Boolean(res?.killed),
          stderr: redactInline(String(res?.stderr ?? "").slice(0, 500)),
        });
      }

      const rawOut = String(res?.stdout ?? "").trim();
      let parsed: GateHookResult | null = null;
      try {
        const candidate = rawOut ? JSON.parse(rawOut) : {};
        if (candidate && typeof candidate === "object" && !Array.isArray(candidate)) {
          parsed = candidate as GateHookResult;
        }
      } catch {
        parsed = null;
      }

      if (!parsed) {
        return recordGateError(sessionId, turnId, {
          error: "invalid_json_from_bridge",
          stdout: redactInline(rawOut.slice(0, 500)),
        });
      }

      if (parsed.decision === "block") {
        stopHookActive = true;
        const reason =
          typeof parsed.reason === "string" && parsed.reason.trim()
            ? parsed.reason
            : "Гейт качества не пройден. Исправь ошибки и повтори проверку.";
        return { decision: "block", reason };
      }

      stopHookActive = false;
      return {};
    } catch (err) {
      return recordGateError(sessionId, turnId, {
        error: redactInline(err instanceof Error ? err.message : String(err)),
      });
    }
  });

  pi.on("tool_call", (event, ctx) => {
    const cwd = ctx?.cwd || process.cwd();
    const toolName = String(event?.toolName ?? "").toLowerCase();
    const input = event?.input as ToolCallInput | undefined;

    if (toolName === "edit" || toolName === "write" || toolName === "ast_edit") {
      for (const candidate of extractFileCandidates(input)) {
        const matched = matchProtectedPath(candidate, cwd);
        if (matched) {
          appendGateLog({
            event: "tool_call_blocked",
            toolName,
            zone: matched,
            sessionId: ctx?.sessionManager?.getSessionId?.() ?? "",
          });
          return {
            block: true,
            reason: `Доступ запрещён: изменение защищённой зоны (${matched}) заблокировано omp-gate.`,
          };
        }
      }
      return undefined;
    }

    if (toolName === "bash") {
      const command = typeof input?.command === "string" ? input.command : "";
      const matched = matchProtectedCommand(command, cwd);
      if (matched) {
        appendGateLog({
          event: "tool_call_blocked",
          toolName,
          zone: matched,
          sessionId: ctx?.sessionManager?.getSessionId?.() ?? "",
        });
        return {
          block: true,
          reason: `Доступ запрещён: команда bash затрагивает защищённую зону (${matched}).`,
        };
      }
    }

    return undefined;
  });
}
"""

OMP_BRIDGE_SKILL_MD = """---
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
"""


def render_omp_extension(kit_home_path: Path | None = None) -> str:
    """Возвращает код расширения `omp-gate/index.ts` с путём к `omp_gate_bridge.py` в `<kit_home>/.autopilot-kit/bin/`."""
    home = Path(kit_home_path) if kit_home_path is not None else upstream.kit_home()
    bridge = (home / ".autopilot-kit" / "bin" / "omp_gate_bridge.py").as_posix()
    return OMP_GATE_INDEX_TS.replace("__BRIDGE_PATH__", bridge)


def install_omp_extension(ext_dir: Path, kit_home_path: Path | None = None) -> str:
    """Ставит `omp-gate/index.ts` в `ext_dir`; непустой прежний `index.ts` бэкапит в `<kit_home>/.autopilot-kit/backups/`."""
    home = Path(kit_home_path) if kit_home_path is not None else upstream.kit_home()
    ext_root = Path(ext_dir)
    target = (ext_root / "index.ts") if ext_root.name == "omp-gate" else (ext_root / "omp-gate" / "index.ts")
    new_text = render_omp_extension(home)
    if target.exists():
        existing = target.read_text(encoding="utf-8")
        if existing == new_text:
            return f"без изменений: {target}"
        if existing.strip():
            backups = home / ".autopilot-kit" / "backups"
            backups.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            shutil.move(str(target), str(backups / f"omp-gate-index.ts.bak-{stamp}"))
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(new_text, encoding="utf-8", newline="\n")
    return f"расширение omp-gate → {target}"

