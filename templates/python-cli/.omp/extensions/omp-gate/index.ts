import type { ExtensionAPI } from "@oh-my-pi/pi-coding-agent";
import * as fs from "node:fs";
import * as path from "node:path";

const DEFAULT_BRIDGE_PATH = "<~>/.autopilot-kit/bin/omp_gate_bridge.py";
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
    .replace(/\b(Bearer\s+)[A-Za-z0-9._\-+/=]{8,}/gi, "$1[REDACTED]")
    .replace(/\b(sk-(?:proj-|ant-)?[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9]{16,})\b/g, "[REDACTED]");
}

function appendGateLog(entry: Record<string, unknown>): void {
  try {
    const logPath = path.join(resolvePilotRoot(), "logs", "omp-gate.jsonl");
    fs.mkdirSync(path.dirname(logPath), { recursive: true });
    const payload = { at: new Date().toISOString(), ...entry };
    fs.appendFileSync(logPath, JSON.stringify(payload) + "\n", "utf8");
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
    if (!tail.includes("/") && !tail.includes("\\")) {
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
  if (/^(?:\\\\\?\\|\/\/\?\/)UNC[\\/]/i.test(unwrapped)) {
    unwrapped = "//" + unwrapped.slice(8);
  } else if (/^(?:\\\\[?.]\\|\/\/[?.]\/)/.test(unwrapped)) {
    unwrapped = unwrapped.slice(4);
  }
  const msysFixed = unwrapped.replace(/^\/([a-zA-Z])\//, "$1:/");
  const isUnc = msysFixed.startsWith("\\\\") || msysFixed.startsWith("//");
  const isAbs = /^[a-zA-Z]:[\\/]/.test(msysFixed) || msysFixed.startsWith("/") || isUnc;
  let resolved: string;
  if (!isAbs) {
    resolved = path.resolve(cwd, msysFixed).replace(/\\+/g, "/");
  } else if (isUnc) {
    const body = msysFixed.replace(/^[\\/]+/, "").replace(/\\+/g, "/");
    resolved = "//" + path.posix.normalize(body);
  } else {
    resolved = path.posix.normalize(msysFixed.replace(/\\+/g, "/"));
  }
  return resolved.replace(/\/+$/, "").toLowerCase();
}

function normalizeShellCommand(command: string): string {
  return command
    .replace(/\\+/g, "/")
    .replace(/(^|[\s"'=])\/\/[?.]\/(?:unc\/)?/gi, "$1")
    .replace(/(^|[\s"'=])\/([a-zA-Z])\//g, "$1$2:/")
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
  for (const part of command.split(/[\s"'`;|&<>()]+/)) {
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
    if (after === undefined || after === "/" || /[\s"'`;|&>)]/.test(after)) {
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
