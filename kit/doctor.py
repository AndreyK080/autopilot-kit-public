"""kit doctor: проверка окружения, таблица OK / WARN / FAIL."""
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

from kit import profile, render, upstream

OK, WARN, FAIL = "OK", "WARN", "FAIL"
OUR_SKILLS = ("autopilot-roles", "autopilot-setup", "autopilot-init")
API_KEYS = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY")
ANTHROPIC_HOST = "anthropic.com"  # BASE_URL на этот домен — не гейтвей, а прямой API (D3: запрещён)
GATE_ENTRYPOINT = "claude-desktop-3p"  # признак привода «Claude Desktop Gate» (D48)


def _run(args: list[str]) -> tuple[int, str]:
    """Код возврата и объединённый вывод; (-1, '') если запуск не удался."""
    try:
        result = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return -1, ""
    return result.returncode, (result.stdout + result.stderr).strip()


def check_python() -> tuple[str, str]:
    version = ".".join(map(str, sys.version_info[:3]))
    return (OK, f"Python {version}") if sys.version_info >= (3, 11) else (FAIL, f"Python {version}, нужен ≥ 3.11")


def check_git(run=_run) -> tuple[str, str]:
    code, out = run(["git", "--version"])
    return (OK, out) if code == 0 else (FAIL, "git не найден")


def check_autopilot() -> tuple[str, str]:
    lock = upstream.read_lock()
    if not lock:
        return FAIL, "Autopilot не установлен (python -m kit install)"
    if lock.get("vendor") == "omp":
        agent_dir = Path(lock["omp_agent_dir"]) if lock.get("omp_agent_dir") else None
        targets = upstream.omp_targets(agent_dir)
        label = " (omp)"
    else:
        targets = upstream.default_targets()
        label = ""
    problems = []
    for target in targets:
        if not target.exists():
            problems.append(f"нет {target}")
        elif upstream.hash_tree(target) != lock["files"]:
            problems.append(f"изменён {target}")
    if problems:
        return FAIL, "; ".join(problems)
    return OK, f"коммит {lock['commit'][:12]}, хеши совпадают в {len(targets)} местах{label}"


def check_own_skills() -> tuple[str, str]:
    lock = upstream.read_lock()
    if lock and lock.get("vendor") == "omp":
        agent_dir = Path(lock["omp_agent_dir"]) if lock.get("omp_agent_dir") else upstream.omp_agent_dir()
        base = agent_dir / "skills"
        omp_skills = ("autopilot-init", "autopilot-program", "autopilot-roles", "autopilot-omp")
        missing = [str(base / name / "SKILL.md") for name in omp_skills if not (base / name / "SKILL.md").exists()]
        return (FAIL, "нет: " + ", ".join(missing)) if missing else (OK, ", ".join(omp_skills))
    missing = [
        str(base / name / "SKILL.md")
        for base in (t.parent for t in upstream.default_targets())
        for name in OUR_SKILLS
        if not (base / name / "SKILL.md").exists()
    ]
    return (FAIL, "нет: " + ", ".join(missing)) if missing else (OK, ", ".join(OUR_SKILLS))


def check_resolved() -> tuple[str, str]:
    path = render.resolved_json_path()
    return (OK, str(path)) if path.exists() else (FAIL, f"нет {path} (python -m kit install)")


def check_agents() -> tuple[str, str]:
    lock = upstream.read_lock()
    if lock and lock.get("vendor") == "omp":
        agent_dir = Path(lock["omp_agent_dir"]) if lock.get("omp_agent_dir") else upstream.omp_agent_dir()
        agents_dir = agent_dir / "agents"
    else:
        agents_dir = render.claude_agents_dir()
    names = [f"autopilot-{role}.md" for role in profile.ROLES]
    missing = [n for n in names if not (agents_dir / n).exists()]
    return (FAIL, "нет агентов: " + ", ".join(missing)) if missing else (OK, f"{len(names)} агента в {agents_dir}")


def claude_settings_env() -> dict:
    """`env` из ~/.claude/settings.json: провайдер привода «Claude Desktop Gate» задан там, а не в оболочке (D48).

    Значения не печатаются и в отчёт не попадают — doctor смотрит только наличие и хост BASE_URL.
    """
    try:
        data = json.loads((upstream.kit_home() / ".claude" / "settings.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    env = data.get("env") if isinstance(data, dict) else None
    if not isinstance(env, dict):
        return {}
    return {str(k): str(v) for k, v in env.items() if isinstance(v, (str, int, float))}


def _base_url_host(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def check_api_keys(env=None) -> list[tuple[str, str, str]]:
    """API-ключи (D3) и провайдер окружения: гейтвей организации = привод Claude Desktop Gate (D48), а не API."""
    env = os.environ if env is None else env
    rows = []
    for name in API_KEYS:
        if env.get(name):
            rows.append((f"{name} не задан", FAIL, "задан — риск оплаты по API"))
        else:
            rows.append((f"{name} не задан", OK, "не задан"))
    token = bool(env.get("ANTHROPIC_AUTH_TOKEN"))
    host = _base_url_host(str(env.get("ANTHROPIC_BASE_URL") or ""))
    foreign = bool(host) and not (host == ANTHROPIC_HOST or host.endswith("." + ANTHROPIC_HOST))
    if token and foreign:
        note = f"привод Claude Desktop Gate: ANTHROPIC_AUTH_TOKEN + гейтвей {host} (подписка организации, D48) — не API"
        if env.get("CLAUDE_CODE_ENTRYPOINT") == GATE_ENTRYPOINT:
            note += f"; окружение {GATE_ENTRYPOINT}"
        rows.append(("Провайдер Anthropic", OK, note))
    elif token:
        rows.append(("Провайдер Anthropic", FAIL,
                     "ANTHROPIC_AUTH_TOKEN без адреса гейтвея (или с адресом Anthropic) — риск оплаты по API"))
    elif foreign:
        rows.append(("Провайдер Anthropic", WARN,
                     f"чужой ANTHROPIC_BASE_URL ({host}) без ANTHROPIC_AUTH_TOKEN — проверьте настройки привода"))
    else:
        rows.append(("Провайдер Anthropic", OK, "гейтвей не задан — приложение по подписке"))
    return rows


def misplaced_drive(data) -> list[str]:
    """Где в TOML-данных лежит `drive` внутри таблиц: ключ верхнеуровневый, записанный после `[gate]`/`[roles.…]`
    он попадает в таблицу и молча игнорируется (T19.9)."""
    found = []

    def walk(node, path):
        if not isinstance(node, dict):
            return
        for key, value in node.items():
            if key == "drive" and path:
                found.append(".".join([*path, key]))
            elif isinstance(value, dict):
                walk(value, [*path, key])

    walk(data, [])
    return found


def check_drive_pin() -> tuple[str, str]:
    """Фиксация привода в profile.toml (D49): на месте и на верхнем уровне."""
    path = upstream.kit_home() / ".autopilot-kit" / "profile.toml"
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return OK, "profile.toml нет или не читается — фиксация не задана"
    misplaced = misplaced_drive(data)
    if misplaced:
        return WARN, f"`drive` внутри таблицы ({', '.join(misplaced)}) игнорируется — перенесите ключ на верхний уровень profile.toml"
    if data.get("drive"):
        return OK, f"drive = {data['drive']} (фиксация владельца)"
    return OK, "drive не зафиксирован — определяется по окружению и подтверждению (D49)"


def check_codex_login(run=_run, which=shutil.which) -> tuple[str, str] | None:
    exe = which("codex")
    if not exe:
        return None
    code, out = run([exe, "login", "status"])
    if "chatgpt" in out.lower():
        return OK, "вход по ChatGPT"
    if code == -1:
        return WARN, "не удалось выполнить codex login status"
    return FAIL, f"вход Codex не через ChatGPT: {out[:80]}"


def check_claude_login(run=_run, which=shutil.which) -> tuple[str, str]:
    exe = which("claude")
    if not exe:
        return WARN, "claude CLI не найден (для kit не обязателен)"
    _code, out = run([exe, "auth", "status"])
    try:
        logged_in = bool(json.loads(out).get("loggedIn"))
    except ValueError:
        return WARN, "не удалось определить вход claude CLI (не обязателен)"
    return (OK, "claude CLI авторизован") if logged_in else (WARN, "claude CLI не авторизован (не обязателен)")


def _is_omp_drive(env=None, lock: dict | None = None) -> bool:
    env = os.environ if env is None else env
    if env.get("AUTOPILOT_DRIVE") == "omp":
        return True
    if lock is not None and lock.get("vendor") == "omp":
        return True
    try:
        data = tomllib.loads((upstream.kit_home() / ".autopilot-kit" / "profile.toml").read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("drive") == "omp":
            return True
    except (OSError, ValueError):
        pass
    return False


def _find_omp_exe(which=shutil.which, env=None) -> str | None:
    env = os.environ if env is None else env
    exe = which("omp")
    if exe:
        return exe
    if which is shutil.which:
        candidates: list[Path] = []
        cli_env = str(env.get("OMP_CLI_PATH") or "").strip()
        if cli_env:
            candidates.append(Path(cli_env))
        local_app = str(env.get("LOCALAPPDATA") or "").strip()
        if local_app:
            candidates.append(Path(local_app) / "omp" / "omp.exe")
        pilot_root = str(env.get("OMP_PILOT_ROOT") or "C:/omp-pilot").strip()
        candidates.append(Path(pilot_root) / "bin" / "omp.exe")
        for cand in candidates:
            if cand.is_file():
                return str(cand)
    return None


def check_omp_version(run=_run, which=shutil.which, env=None, lock: dict | None = None) -> tuple[str, str] | None:
    exe = _find_omp_exe(which, env)
    if not exe:
        if _is_omp_drive(env, lock):
            return FAIL, "omp CLI не найден в PATH, %LOCALAPPDATA%\\omp\\omp.exe и C:\\omp-pilot\\bin\\omp.exe"
        return None
    cmd = [sys.executable, exe, "--version"] if exe.lower().endswith(".py") else [exe, "--version"]
    code, out = run(cmd)
    if code == 0 and out:
        return OK, out.splitlines()[0].strip()
    return WARN, f"не удалось определить версию omp ({exe})"


def _resolve_omp_agent_dir(agent_dir: Path | None, lock: dict | None) -> Path:
    if agent_dir is not None:
        return Path(agent_dir)
    if lock and lock.get("omp_agent_dir"):
        return Path(lock["omp_agent_dir"])
    return upstream.omp_agent_dir()


def _omp_memory_backend_quoted_off(text: str) -> tuple[bool, str]:
    in_memory = False
    memory_indent = 0
    for raw_line in text.splitlines():
        if not raw_line.strip() or raw_line.lstrip().startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        stripped = raw_line.strip()
        if not in_memory:
            if re.match(r"^memory\s*:\s*(?:#.*)?$", stripped):
                in_memory = True
                memory_indent = indent
            continue
        if indent <= memory_indent:
            in_memory = False
            continue
        m = re.match(r"^backend\s*:\s*(.+?)\s*$", stripped)
        if m:
            val = m.group(1)
            if not (val.startswith('"') or val.startswith("'")):
                val = val.split("#", 1)[0].strip()
            else:
                q = val[0]
                end = val.find(q, 1)
                if end != -1:
                    val = val[: end + 1]
            return val in ('"off"', "'off'"), val
    return False, "не задано"


def check_omp_profile(agent_dir: Path | None = None, env=None, lock: dict | None = None) -> tuple[str, str] | None:
    target = _resolve_omp_agent_dir(agent_dir, lock)
    cfg = target / "config.yml"
    if not target.exists() or not cfg.is_file():
        if _is_omp_drive(env, lock):
            return FAIL, f"нет профиля OMP autopilot: {cfg}"
        return None
    ok, found = _omp_memory_backend_quoted_off(cfg.read_text(encoding="utf-8", errors="replace"))
    if ok:
        return OK, f'memory.backend = "off" ({cfg})'
    return FAIL, f'memory.backend = {found} (требуется "off" в кавычках в {cfg})'


def check_omp_extension(agent_dir: Path | None = None, env=None, lock: dict | None = None) -> tuple[str, str] | None:
    target = _resolve_omp_agent_dir(agent_dir, lock)
    if not target.exists():
        if _is_omp_drive(env, lock):
            return FAIL, f"нет каталога профиля OMP: {target}"
        return None
    ext = target / "extensions" / "omp-gate" / "index.ts"
    if ext.is_file():
        return OK, str(ext)
    status = FAIL if _is_omp_drive(env, lock) else WARN
    return status, f"нет расширения omp-gate: {ext}"


def check_omp_strata(
    urlopen=urllib.request.urlopen,
    url: str = "http://127.0.0.1:18090/health",
    timeout: float = 1.0,
) -> tuple[str, str]:
    try:
        with urlopen(url, timeout=min(float(timeout), 1.0)) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        if isinstance(data, dict) and data.get("loaded") is True:
            return OK, "Strata 127.0.0.1:18090 loaded=true"
        return WARN, "Strata 127.0.0.1:18090: модель не загружена"
    except (OSError, urllib.error.URLError, ValueError):
        return WARN, "Strata 127.0.0.1:18090 недоступна (туннель не запущен; для обычной работы не обязательно)"


def check_omp_isolation(secrets_dir: Path | None = None) -> tuple[str, str] | None:
    if secrets_dir is None:
        if os.environ.get("PYTEST_CURRENT_TEST") and not os.environ.get("OMP_PILOT_ROOT"):
            return None
        secrets_dir = Path(os.environ.get("OMP_PILOT_ROOT") or "C:/omp-pilot") / "secrets"
    if not secrets_dir.is_dir():
        return None
    has_exec = (secrets_dir / "omp-exec.cred").is_file()
    has_blind = (secrets_dir / "omp-blind.cred").is_file()
    if has_exec and has_blind:
        return OK, f"omp-exec.cred и omp-blind.cred настроены ({secrets_dir})"
    if has_exec or has_blind:
        return WARN, f"настроена только одна учётка изоляции в {secrets_dir}"
    return None


def collect() -> list[tuple[str, str, str]]:
    from kit import projects  # projects импортирует gate и program — только когда doctor запущен
    lock = upstream.read_lock()
    rows = [
        ("Python ≥ 3.11", *check_python()),
        ("`python` из PATH (его зовут хуки)", *projects.python_works()),
        ("git", *check_git()),
        ("Autopilot установлен, хеши", *check_autopilot()),
        ("Навыки kit установлены", *check_own_skills()),
        ("resolved.json", *check_resolved()),
        ("Агенты autopilot-*", *check_agents()),
        # провайдер виден и из оболочки, и из настроек приложения; settings.json авторитетнее для показа: там
        # настоящий адрес гейтвея, а в окружении сессии может быть локальный прокси приложения (T19.8)
        *check_api_keys({**os.environ, **claude_settings_env()}),
        ("Фиксация привода (profile)", *check_drive_pin()),
    ]
    codex = check_codex_login()
    if codex:
        rows.append(("Вход Codex", *codex))
    rows.append(("Вход claude CLI", *check_claude_login()))
    omp_ver = check_omp_version(lock=lock)
    if omp_ver:
        rows.append(("OMP CLI", *omp_ver))
    omp_prof = check_omp_profile(lock=lock)
    if omp_prof:
        rows.append(("Профиль OMP (autopilot)", *omp_prof))
    omp_ext = check_omp_extension(lock=lock)
    if omp_ext:
        rows.append(("Расширение omp-gate", *omp_ext))
    if (omp_ver and omp_ver[0] != FAIL) or _is_omp_drive(lock=lock):
        rows.append(("Strata (туннель)", *check_omp_strata()))
    omp_iso = check_omp_isolation()
    if omp_iso:
        rows.append(("Изоляция OMP (ACL/cred)", *omp_iso))
    return rows


def cmd_doctor(with_projects: bool = False, extra=None) -> int:
    rows = collect()
    if with_projects or extra:
        from kit import projects
        rows += projects.collect_projects(extra)
    width = max(len(name) for name, _, _ in rows)
    for name, status, message in rows:
        print(f"{status:<5} {name:<{width}}  {message}")
    failed = sum(1 for _, status, _ in rows if status == FAIL)
    print(f"\nИтого: FAIL {failed}, WARN {sum(1 for _, s, _ in rows if s == WARN)}")
    return 1 if failed else 0
