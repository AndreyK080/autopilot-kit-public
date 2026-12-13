"""Самодостаточный stdlib-мост гейта качества между расширением OMP `omp-gate` и `gate.py`."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import tomllib
from typing import Any

LOOP_LIMIT = 2
DEFAULT_REWORK_LIMIT = 3
MAX_REASON_CHARS = 3500
DEFAULT_GATE_TIMEOUT_SECONDS = 24.0

_IN_FLIGHT_STATUSES = frozenset({"in-progress", "repair"})
_SAFE_TOKEN_RE = re.compile(r"[^A-Za-z0-9._-]+")
_HOOK_LOOP_RELEASE_TEXT = "ГЕЙТ НЕ ПРОЙДЕН"
_BEARER_RE = re.compile(r"\b(Bearer\s+)[A-Za-z0-9._\-+/=]{8,}", re.IGNORECASE)
_SECRET_KEY_RE = re.compile(r"\b(sk-(?:proj-|ant-)?[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9]{16,})\b")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _redact_text(text: str) -> str:
    cleaned = _BEARER_RE.sub(r"\1[REDACTED]", text)
    return _SECRET_KEY_RE.sub("[REDACTED]", cleaned)


def _redact_data(value: Any) -> Any:
    if isinstance(value, str):
        return _redact_text(value)
    if isinstance(value, list):
        return [_redact_data(item) for item in value]
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for key, item in value.items():
            k = str(key)
            if any(tok in k.lower() for tok in ("token", "secret", "password", "api_key")):
                out[k] = "[REDACTED]" if item else item
            else:
                out[k] = _redact_data(item)
        return out
    return value


def _safe_token(value: Any, *, default: str) -> str:
    raw = str(value).strip() if value is not None else ""
    if not raw:
        return default
    cleaned = _SAFE_TOKEN_RE.sub("_", raw).strip("_")
    return cleaned or default


def _parse_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        norm = value.strip().lower()
        if norm in {"1", "true", "yes", "on"}:
            return True
        if norm in {"0", "false", "no", "off", ""}:
            return False
    return bool(value)


def _truncate_reason(text: str, limit: int = MAX_REASON_CHARS) -> str:
    cleaned = _redact_text(text).strip()
    if len(cleaned) <= limit:
        return cleaned
    if limit <= 4:
        return cleaned[-limit:]
    prefix = "...\n"
    return prefix + cleaned[-(limit - len(prefix)) :]


def _write_json_atomic(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    body = json.dumps(dict(payload), ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(body)
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def _find_project_root(start: Path) -> Path:
    abs_start = Path(os.path.abspath(start))
    markers = ((".autopilot-kit", "project.toml"), (".autopilot-kit", "gate.py"), (".autopilot", "state.js"))
    for folder in (abs_start, *abs_start.parents):
        for marker in markers:
            if folder.joinpath(*marker).is_file():
                return folder
    return abs_start


def _bridge_base_dir(pilot_root: Path | str | None = None) -> tuple[Path, bool]:
    if pilot_root is not None and str(pilot_root).strip():
        return Path(pilot_root).expanduser(), True
    env_pilot = os.environ.get("OMP_PILOT_ROOT", "").strip()
    if env_pilot:
        return Path(env_pilot).expanduser(), True
    kit_home = os.environ.get("AUTOPILOT_KIT_HOME", "").strip()
    base = Path(kit_home).expanduser() if kit_home else Path.home()
    return base / ".autopilot-kit" / "omp-gate", False


def gate_counter_path(
    program_id: str | None,
    stage_id: str | None,
    attempt: int | str | None,
    *,
    pilot_root: Path | str | None = None,
) -> Path:
    prog = _safe_token(program_id, default="default")
    stage = _safe_token(stage_id, default="unknown")
    att = _safe_token(attempt, default="1")
    base, is_pilot = _bridge_base_dir(pilot_root)
    folder = (base / "state" / "gate") if is_pilot else (base / "state")
    return folder / f"{prog}-{stage}-{att}.json"


def gate_log_path(*, pilot_root: Path | str | None = None) -> Path:
    base, is_pilot = _bridge_base_dir(pilot_root)
    return (base / "logs" / "omp-gate.jsonl") if is_pilot else (base / "omp-gate.jsonl")


def log_gate_event(
    entry: Mapping[str, Any],
    *,
    pilot_root: Path | str | None = None,
    log_path: Path | str | None = None,
) -> Path:
    target = Path(log_path) if log_path is not None else gate_log_path(pilot_root=pilot_root)
    target.parent.mkdir(parents=True, exist_ok=True)
    cleaned = _redact_data(dict(entry))
    payload = dict(cleaned) if isinstance(cleaned, dict) else dict(entry)
    payload.setdefault("at", _utc_now_iso())
    with target.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(payload, ensure_ascii=False) + "\n")
    return target


def _log_safe(
    entry: Mapping[str, Any],
    *,
    pilot_root: Path | str | None = None,
    log_path: Path | str | None = None,
) -> None:
    try:
        log_gate_event(entry, pilot_root=pilot_root, log_path=log_path)
    except OSError:
        pass


def _parse_autopilot_state_js(project_dir: Path) -> dict[str, Any] | None:
    state_js = project_dir / ".autopilot" / "state.js"
    if not state_js.is_file():
        return None
    try:
        raw = state_js.read_text(encoding="utf-8", errors="replace")
        head = raw.split("\n", 1)[0]
        body = raw.split("=", 1)[1] if "=" in head else raw
        parsed = json.loads(body.strip().rstrip(";"))
    except (OSError, ValueError, IndexError):
        return None
    return parsed if isinstance(parsed, dict) else None


def read_autopilot_run_flags(project_dir: Path | str) -> dict[str, Any]:
    """Читает `waiting`, `in_flight_tickets` и `active_ticket` из `.autopilot/state.js`."""
    state = _parse_autopilot_state_js(Path(project_dir)) or {}
    finished = bool(state.get("finishedAt"))

    waiting: str | None = None
    if not finished:
        raw_waiting = state.get("waiting")
        if isinstance(raw_waiting, Mapping):
            kind = raw_waiting.get("kind")
            if isinstance(kind, str) and kind.strip():
                waiting = kind.strip()
        elif isinstance(raw_waiting, str) and raw_waiting.strip():
            waiting = raw_waiting.strip()

    tickets = state.get("tickets")
    ticket_dicts = [t for t in tickets if isinstance(t, Mapping)] if isinstance(tickets, list) else []

    in_flight: list[str] = []
    if not finished:
        for ticket in ticket_dicts:
            if ticket.get("status") in _IN_FLIGHT_STATUSES and ticket.get("id") is not None:
                in_flight.append(str(ticket["id"]))

    active_ticket: str | None = None
    for key in ("active_ticket", "activeTicket", "currentTicket"):
        val = state.get(key)
        if val is not None and str(val).strip():
            active_ticket = str(val).strip()
            break

    if active_ticket is None and ticket_dicts:
        if in_flight:
            active_ticket = in_flight[0]
        else:
            for status_name in ("review", "checking", "active"):
                matched = next(
                    (
                        str(t["id"])
                        for t in ticket_dicts
                        if t.get("status") == status_name and t.get("id") is not None
                    ),
                    None,
                )
                if matched is not None:
                    active_ticket = matched
                    break
        if active_ticket is None:
            done_ids = [str(t["id"]) for t in ticket_dicts if t.get("status") == "done" and t.get("id") is not None]
            if done_ids:
                active_ticket = done_ids[-1]

    return {
        "waiting": waiting,
        "in_flight_tickets": in_flight,
        "active_ticket": active_ticket,
        "finished": finished,
    }


def _load_counter(
    counter_path: Path,
    *,
    program_id: str,
    stage_id: str,
    attempt: str,
    active_ticket: str | None,
) -> dict[str, Any]:
    data: dict[str, Any] = {}
    if counter_path.is_file():
        try:
            loaded = json.loads(counter_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            data = {}

    if not data or data.get("active_ticket") != active_ticket:
        return {
            "program": program_id,
            "stage": stage_id,
            "attempt": attempt,
            "active_ticket": active_ticket,
            "consecutive_failures": 0,
            "total_returns": 0,
            "last_status": "reset" if data else "init",
            "updatedAt": _utc_now_iso(),
        }

    consec = data.get("consecutive_failures")
    total = data.get("total_returns")
    return {
        "program": program_id,
        "stage": stage_id,
        "attempt": attempt,
        "active_ticket": active_ticket,
        "consecutive_failures": int(consec) if isinstance(consec, int) and not isinstance(consec, bool) and consec >= 0 else 0,
        "total_returns": int(total) if isinstance(total, int) and not isinstance(total, bool) and total >= 0 else 0,
        "last_status": str(data.get("last_status") or "init"),
        "updatedAt": str(data.get("updatedAt") or _utc_now_iso()),
    }


def _save_counter(counter_path: Path, counter: dict[str, Any]) -> dict[str, Any]:
    counter["updatedAt"] = _utc_now_iso()
    _write_json_atomic(counter_path, counter)
    return counter


def _read_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        return loaded if isinstance(loaded, dict) else {}
    except (OSError, UnicodeDecodeError, ValueError):
        return {}


def _resolve_ids(
    event: Mapping[str, Any],
    *,
    attempt_dir: Path | None,
    program_id: str | None,
    stage_id: str | None,
    attempt: int | str | None,
) -> tuple[str, str, str]:
    meta = _read_json_dict(attempt_dir / "attempt.json") if attempt_dir is not None else {}
    prog = (
        program_id
        or event.get("program_id")
        or event.get("programId")
        or event.get("program")
        or os.environ.get("OMP_PILOT_PROGRAM")
        or meta.get("programId")
        or "default"
    )
    stage = (
        stage_id
        or event.get("stage_id")
        or event.get("stageId")
        or event.get("stage")
        or os.environ.get("OMP_PILOT_STAGE")
        or meta.get("stageId")
        or "unknown"
    )
    att = (
        attempt
        if attempt is not None
        else (
            event.get("attempt")
            if event.get("attempt") is not None
            else (os.environ.get("OMP_PILOT_ATTEMPT") or meta.get("attempt") or "1")
        )
    )
    return (
        _safe_token(prog, default="default"),
        _safe_token(stage, default="unknown"),
        _safe_token(att, default="1"),
    )


def _resolve_gate_script(project_dir: Path) -> Path:
    local_gate = project_dir / ".autopilot-kit" / "gate.py"
    if local_gate.is_file():
        return local_gate
    kit_home = os.environ.get("AUTOPILOT_KIT_HOME", "").strip()
    if kit_home:
        home_base = Path(kit_home).expanduser()
        for candidate in (home_base / ".autopilot-kit" / "bin" / "gate.py", home_base / "bin" / "gate.py"):
            if candidate.is_file():
                return candidate
    sibling_gate = Path(__file__).resolve().parent / "gate.py"
    if sibling_gate.is_file():
        return sibling_gate
    return local_gate


def _positive_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
    elif isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            num = float(raw)
        except ValueError:
            return None
    else:
        return None
    return num if math.isfinite(num) and num > 0.0 else None


def _read_toml_timeout(path: Path, section_keys: tuple[tuple[str, tuple[str, ...]], ...]) -> float | None:
    if not path.is_file():
        return None
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    for section_name, keys in section_keys:
        sec = data.get(section_name)
        if not isinstance(sec, dict):
            continue
        for key in keys:
            timeout_val = _positive_float(sec.get(key))
            if timeout_val is not None:
                return timeout_val
    return None


def resolve_gate_timeout(project_dir: Path | str | None = None) -> float:
    env_timeout = _positive_float(os.environ.get("OMP_GATE_TIMEOUT"))
    if env_timeout is not None:
        return env_timeout
    if project_dir is not None:
        root = _find_project_root(Path(project_dir))
        proj_timeout = _read_toml_timeout(
            root / ".autopilot-kit" / "project.toml",
            (("gate", ("hook_timeout_seconds", "timeout_seconds")),),
        )
        if proj_timeout is not None:
            return proj_timeout
    return DEFAULT_GATE_TIMEOUT_SECONDS


def _default_gate_runner(
    argv: list[str],
    *,
    cwd: Path,
    input_text: str,
    timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    resolved_timeout = _positive_float(timeout)
    if resolved_timeout is None:
        resolved_timeout = resolve_gate_timeout(cwd)
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    kwargs: dict[str, Any] = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.run(
        argv,
        cwd=str(cwd),
        env=env,
        input=input_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=resolved_timeout,
        check=False,
        **kwargs,
    )


def _run_gate_with_fallback(
    gate_script: Path,
    *,
    project_dir: Path,
    payload_text: str,
    gate_runner: Callable[..., Any],
) -> tuple[str, int | None, str, str]:
    hook_name = "omp-stop"
    argv = [sys.executable, str(gate_script), "--hook", hook_name]
    res = gate_runner(argv, cwd=project_dir, input_text=payload_text)
    rc = getattr(res, "returncode", None)
    stdout = str(getattr(res, "stdout", "") or "")
    stderr = str(getattr(res, "stderr", "") or "")

    if rc == 2 and "invalid choice" in (stderr + "\n" + stdout).lower():
        hook_name = "claude-stop"
        argv = [sys.executable, str(gate_script), "--hook", hook_name]
        res = gate_runner(argv, cwd=project_dir, input_text=payload_text)
        rc = getattr(res, "returncode", None)
        stdout = str(getattr(res, "stdout", "") or "")
        stderr = str(getattr(res, "stderr", "") or "")

    return hook_name, (int(rc) if isinstance(rc, int) and not isinstance(rc, bool) else None), stdout, stderr


def _extract_kit_loop_release_message(stdout: str) -> str | None:
    stripped = stdout.strip()
    if not stripped:
        return None
    try:
        parsed = json.loads(stripped)
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    msg = parsed.get("systemMessage")
    if isinstance(msg, str) and _HOOK_LOOP_RELEASE_TEXT in msg:
        return msg
    return None


def _block_attempt_state(attempt_dir: Path | None, reason: str, active_ticket: str | None) -> bool:
    if attempt_dir is None:
        return False
    state_file = attempt_dir / "state.json"
    cur = _read_json_dict(state_file)
    if cur.get("state") == "accepted":
        return False
    cur.update(
        {
            "state": "blocked",
            "reason": reason,
            "blockedByGate": True,
            "activeTicket": active_ticket,
            "updatedAt": _utc_now_iso(),
        }
    )
    try:
        _write_json_atomic(state_file, cur)
        return True
    except OSError:
        return False


def _record_gate_failure(
    *,
    counter: dict[str, Any],
    counter_path: Path,
    rework_limit: int,
    attempt_dir: Path | None,
    failure_text: str,
    hook_result: dict[str, Any],
    base_log: dict[str, Any],
    pilot_root: Path | str | None,
    log_path: Path | str | None,
) -> dict[str, Any]:
    counter["consecutive_failures"] = int(counter.get("consecutive_failures", 0)) + 1
    counter["total_returns"] = int(counter.get("total_returns", 0)) + 1

    truncated = _truncate_reason(failure_text or "Гейт качества не пройден.")
    if counter["total_returns"] >= rework_limit:
        counter["consecutive_failures"] = 0
        counter["last_status"] = "rework_limit"
        _save_counter(counter_path, counter)
        block_msg = (
            f"{_HOOK_LOOP_RELEASE_TEXT}: достигнут лимит доработок (rework_limit={rework_limit}).\n"
            f"{truncated}"
        )
        blocked_attempt = _block_attempt_state(attempt_dir, block_msg, counter.get("active_ticket"))
        _log_safe(
            {
                **base_log,
                "event": "gate_stop",
                "status": "rework-limit-blocked",
                "decision": "allow",
                "message": block_msg,
                "consecutive_failures": counter["consecutive_failures"],
                "total_returns": counter["total_returns"],
                "blocked_attempt": blocked_attempt,
            },
            pilot_root=pilot_root,
            log_path=log_path,
        )
        return {
            "decision": "allow",
            "reason": block_msg,
            "status": "rework-limit-blocked",
            "hook_result": hook_result,
            "counter": counter,
            "blocked_attempt": blocked_attempt,
        }

    if counter["consecutive_failures"] >= LOOP_LIMIT:
        counter["consecutive_failures"] = 0
        counter["last_status"] = "loop_release"
        _save_counter(counter_path, counter)
        release_msg = (
            f"{_HOOK_LOOP_RELEASE_TEXT}: повторный провал ({LOOP_LIMIT} подряд), "
            f"остановка разрешена для выхода из цикла.\n{truncated}"
        )
        _log_safe(
            {
                **base_log,
                "event": "gate_stop",
                "status": "loop-release",
                "decision": "allow",
                "message": release_msg,
                "consecutive_failures": counter["consecutive_failures"],
                "total_returns": counter["total_returns"],
            },
            pilot_root=pilot_root,
            log_path=log_path,
        )
        return {
            "decision": "allow",
            "reason": release_msg,
            "status": "loop-release",
            "hook_result": hook_result,
            "counter": counter,
            "blocked_attempt": False,
        }

    counter["last_status"] = "block"
    _save_counter(counter_path, counter)
    _log_safe(
        {
            **base_log,
            "event": "gate_stop",
            "status": "block",
            "decision": "block",
            "reason": truncated,
            "consecutive_failures": counter["consecutive_failures"],
            "total_returns": counter["total_returns"],
        },
        pilot_root=pilot_root,
        log_path=log_path,
    )
    return {
        "decision": "block",
        "reason": truncated,
        "status": "block",
        "hook_result": hook_result,
        "counter": counter,
        "blocked_attempt": False,
    }


def _record_gate_error(
    *,
    counter: dict[str, Any],
    counter_path: Path,
    reason: str,
    hook_result: dict[str, Any],
    base_log: dict[str, Any],
    pilot_root: Path | str | None,
    log_path: Path | str | None,
    log_error: str | None = None,
    log_extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    if counter.get("last_status") == "pass":
        counter["last_status"] = "gate_error"
        _save_counter(counter_path, counter)
    log_entry: dict[str, Any] = {
        **base_log,
        "event": "gate_error",
        "status": "gate_error",
        "decision": "allow",
        "error": log_error if log_error is not None else reason,
    }
    if log_extra:
        log_entry.update(log_extra)
    _log_safe(log_entry, pilot_root=pilot_root, log_path=log_path)
    return {
        "decision": "allow",
        "reason": reason,
        "status": "gate_error",
        "hook_result": hook_result,
        "counter": counter,
        "blocked_attempt": False,
    }


def evaluate_stop_event(
    event: Mapping[str, Any],
    *,
    pilot_root: Path | str | None = None,
    attempt_dir: Path | str | None = None,
    program_id: str | None = None,
    stage_id: str | None = None,
    attempt: int | str | None = None,
    rework_limit: int | None = None,
    gate_runner: Callable[..., Any] | None = None,
    log_path: Path | str | None = None,
) -> dict[str, Any]:
    """Оценивает событие `session_stop` через `gate.py --hook omp-stop`, счётчик и `.autopilot/state.js`."""
    raw_cwd = str(event.get("cwd") or os.getcwd())
    project_dir = _find_project_root(Path(raw_cwd))

    raw_attempt_dir = (
        attempt_dir
        or event.get("attempt_dir")
        or event.get("attemptDir")
        or os.environ.get("OMP_PILOT_ATTEMPT_DIR")
        or None
    )
    resolved_attempt_dir = Path(raw_attempt_dir) if raw_attempt_dir else None

    resolved_prog, resolved_stage, resolved_att = _resolve_ids(
        event,
        attempt_dir=resolved_attempt_dir,
        program_id=program_id,
        stage_id=stage_id,
        attempt=attempt,
    )
    session_id = str(event.get("session_id") or event.get("sessionId") or "")
    turn_id = str(event.get("turn_id") or event.get("turnId") or "")
    agent_kind = str(event.get("agent_kind") or event.get("agentKind") or "main").strip() or "main"
    stop_hook_active = _parse_bool(event.get("stop_hook_active"))

    flags = read_autopilot_run_flags(project_dir)
    active_ticket = flags["active_ticket"]
    counter_path = gate_counter_path(resolved_prog, resolved_stage, resolved_att, pilot_root=pilot_root)
    counter = _load_counter(
        counter_path,
        program_id=resolved_prog,
        stage_id=resolved_stage,
        attempt=resolved_att,
        active_ticket=active_ticket,
    )
    resolved_limit = int(rework_limit) if rework_limit is not None and rework_limit >= 1 else DEFAULT_REWORK_LIMIT

    base_log = {
        "program": resolved_prog,
        "stage": resolved_stage,
        "attempt": resolved_att,
        "sessionId": session_id,
        "turnId": turn_id,
        "agentKind": agent_kind,
        "activeTicket": active_ticket,
        "projectDir": str(project_dir),
    }

    if agent_kind.lower() == "sub":
        _log_safe(
            {**base_log, "event": "gate_stop", "status": "skip-subagent", "decision": "allow"},
            pilot_root=pilot_root,
            log_path=log_path,
        )
        return {
            "decision": "allow",
            "reason": "skip-subagent",
            "status": "skip-subagent",
            "hook_result": {},
            "counter": counter,
            "blocked_attempt": False,
        }

    if flags["waiting"]:
        _log_safe(
            {
                **base_log,
                "event": "gate_stop",
                "status": "skip-waiting",
                "decision": "allow",
                "waiting": flags["waiting"],
            },
            pilot_root=pilot_root,
            log_path=log_path,
        )
        return {
            "decision": "allow",
            "reason": f"Autopilot ждёт владельца ({flags['waiting']}).",
            "status": "skip-waiting",
            "hook_result": {},
            "counter": counter,
            "blocked_attempt": False,
        }

    if flags["in_flight_tickets"]:
        _log_safe(
            {
                **base_log,
                "event": "gate_stop",
                "status": "skip-in-flight",
                "decision": "allow",
                "tickets": flags["in_flight_tickets"],
            },
            pilot_root=pilot_root,
            log_path=log_path,
        )
        return {
            "decision": "allow",
            "reason": f"Таски в работе ({', '.join(flags['in_flight_tickets'])}).",
            "status": "skip-in-flight",
            "hook_result": {},
            "counter": counter,
            "blocked_attempt": False,
        }

    gate_script = _resolve_gate_script(project_dir)
    if gate_runner is None and not gate_script.is_file():
        err_msg = f"gate_error: missing gate script at {gate_script}"
        return _record_gate_error(
            counter=counter,
            counter_path=counter_path,
            reason=err_msg,
            hook_result={"returncode": None, "error": err_msg},
            base_log=base_log,
            pilot_root=pilot_root,
            log_path=log_path,
        )

    hook_payload = json.dumps(
        {
            "cwd": str(project_dir),
            "session_id": session_id,
            "turn_id": turn_id,
            "stop_hook_active": stop_hook_active,
        },
        ensure_ascii=False,
    )
    runner = gate_runner or _default_gate_runner

    try:
        hook_used, rc, stdout, stderr = _run_gate_with_fallback(
            gate_script,
            project_dir=project_dir,
            payload_text=hook_payload,
            gate_runner=runner,
        )
    except Exception as exc:
        err_msg = _redact_text(f"gate_error: {type(exc).__name__}: {exc}")
        return _record_gate_error(
            counter=counter,
            counter_path=counter_path,
            reason=err_msg,
            hook_result={"returncode": None, "error": err_msg},
            base_log=base_log,
            pilot_root=pilot_root,
            log_path=log_path,
        )

    hook_result = {
        "hook": hook_used,
        "returncode": rc,
        "stdout": _redact_text(stdout[-2000:] if stdout else ""),
        "stderr": _redact_text(stderr[-2000:] if stderr else ""),
    }

    if rc == 5:
        _log_safe(
            {**base_log, "event": "gate_stop", "status": "skip-no-tests", "decision": "allow", "hook": hook_used},
            pilot_root=pilot_root,
            log_path=log_path,
        )
        return {
            "decision": "allow",
            "reason": "skip-no-tests",
            "status": "skip-no-tests",
            "hook_result": hook_result,
            "counter": counter,
            "blocked_attempt": False,
        }

    if rc == 0:
        loop_msg = _extract_kit_loop_release_message(stdout)
        if loop_msg is not None:
            return _record_gate_failure(
                counter=counter,
                counter_path=counter_path,
                rework_limit=resolved_limit,
                attempt_dir=resolved_attempt_dir,
                failure_text=loop_msg or stderr,
                hook_result=hook_result,
                base_log={**base_log, "hook": hook_used},
                pilot_root=pilot_root,
                log_path=log_path,
            )

        counter["consecutive_failures"] = 0
        counter["last_status"] = "pass"
        _save_counter(counter_path, counter)
        _log_safe(
            {**base_log, "event": "gate_stop", "status": "pass", "decision": "allow", "hook": hook_used},
            pilot_root=pilot_root,
            log_path=log_path,
        )
        return {
            "decision": "allow",
            "reason": _redact_text((stderr or stdout).strip()),
            "status": "pass",
            "hook_result": hook_result,
            "counter": counter,
            "blocked_attempt": False,
        }

    if rc == 2:
        return _record_gate_failure(
            counter=counter,
            counter_path=counter_path,
            rework_limit=resolved_limit,
            attempt_dir=resolved_attempt_dir,
            failure_text=stderr or stdout,
            hook_result=hook_result,
            base_log={**base_log, "hook": hook_used},
            pilot_root=pilot_root,
            log_path=log_path,
        )

    err_detail = _redact_text((stderr or stdout or f"unexpected returncode={rc}").strip())
    return _record_gate_error(
        counter=counter,
        counter_path=counter_path,
        reason=f"gate_error: {err_detail}",
        hook_result=hook_result,
        base_log=base_log,
        pilot_root=pilot_root,
        log_path=log_path,
        log_error=err_detail,
        log_extra={"hook": hook_used, "returncode": rc},
    )


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Мост гейта качества для расширения OMP `omp-gate`.")
    p.add_argument("--cwd", default=None)
    p.add_argument("--session-id", default=None)
    p.add_argument("--stop-hook-active", nargs="?", const="true", default=None)
    p.add_argument("--turn-id", default=None)
    p.add_argument("--agent-kind", default=None)
    p.add_argument("--attempt-dir", default=None)
    p.add_argument("--program", default=None)
    p.add_argument("--stage", default=None)
    p.add_argument("--attempt", default=None)
    p.add_argument("--pilot-root", default=None)
    p.add_argument("--json", action="store_true")
    return p


def _read_stdin_event() -> dict[str, Any]:
    if sys.stdin is None:
        return {}
    try:
        if sys.stdin.isatty():
            return {}
        raw = sys.stdin.read()
    except OSError:
        return {}
    stripped = raw.strip()
    if not stripped:
        return {}
    parsed = json.loads(stripped)
    if not isinstance(parsed, dict):
        raise ValueError("stdin JSON must be an object")
    return parsed


def _configure_utf8_stdio() -> None:
    """Переводит `stdin`/`stdout`/`stderr` в UTF-8, чтобы Windows cp1251 не ломал JSON-вывод хука."""
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def main(argv: list[str] | None = None) -> int:
    _configure_utf8_stdio()
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        event = _read_stdin_event()
    except (ValueError, json.JSONDecodeError) as exc:
        err = _redact_text(f"gate_error: invalid stdin JSON: {exc}")
        _log_safe(
            {"event": "gate_error", "status": "gate_error", "decision": "allow", "error": err},
            pilot_root=args.pilot_root,
        )
        print(err, file=sys.stderr)
        return 1

    if args.cwd is not None:
        event["cwd"] = args.cwd
    if args.session_id is not None:
        event["session_id"] = args.session_id
    if args.stop_hook_active is not None:
        event["stop_hook_active"] = _parse_bool(args.stop_hook_active)
    if args.turn_id is not None:
        event["turn_id"] = args.turn_id
    if args.agent_kind is not None:
        event["agent_kind"] = args.agent_kind

    try:
        result = evaluate_stop_event(
            event,
            pilot_root=args.pilot_root,
            attempt_dir=args.attempt_dir,
            program_id=args.program,
            stage_id=args.stage,
            attempt=args.attempt,
        )
    except Exception as exc:
        err = _redact_text(f"gate_error: {type(exc).__name__}: {exc}")
        _log_safe(
            {"event": "gate_error", "status": "gate_error", "decision": "allow", "error": err},
            pilot_root=args.pilot_root,
        )
        print(err, file=sys.stderr)
        return 1

    if result.get("status") == "gate_error":
        print(result.get("reason") or "gate_error", file=sys.stderr)
        return 1

    if args.json:
        out_payload: dict[str, Any] = (
            {"decision": "block", "reason": result["reason"]}
            if result.get("decision") == "block"
            else {}
        )
        print(json.dumps(out_payload, ensure_ascii=False))
        return 0

    if result.get("decision") == "block":
        print(result.get("reason") or "Гейт качества не пройден.", file=sys.stderr)
        return 2

    print(result.get("status") or "allow")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
