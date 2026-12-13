"""Юнит-тесты привода `omp` (O8): gate, omp_gate_bridge, models, profile, install, templates, doctor, docs, program."""
import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from kit import gate, program


@pytest.fixture(autouse=True)
def isolated_omp_env(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOPILOT_KIT_HOME", str(tmp_path / "kit-home"))
    for name in (
        "AUTOPILOT_DRIVE",
        "ANTIGRAVITY_CONVERSATION_ID",
        "ANTIGRAVITY_AGENT",
        "CLAUDECODE",
        "CLAUDE_CODE_ENTRYPOINT",
        "CODEX_THREAD_ID",
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_AUTH_TOKEN",
        "OMP_CLI_PATH",
        "OMP_PILOT_ROOT",
        "OMP_PILOT_VERIFY",
        "OMP_PILOT_VERIFY_CMD",
        "OMP_PILOT_PROGRAM",
        "OMP_PILOT_STAGE",
        "OMP_PILOT_ATTEMPT",
        "OMP_PILOT_ATTEMPT_DIR",
        "OMP_PILOT_CRASH_AFTER_SPAWN",
        "OMP_GATE_BRIDGE",
        "OMP_GATE_TIMEOUT",
        "HINDSIGHT_API_TOKEN",
    ):
        monkeypatch.delenv(name, raising=False)


def _py_cmd(code: str, tmp_path: Path, name: str = "chk.py") -> str:
    script = tmp_path / name
    script.write_text(code, encoding="utf-8")
    return f'"{sys.executable}" "{script}"'


def _configure_gate(project: Path, commands: list[str], top: str = "") -> None:
    folder = project / ".autopilot-kit"
    folder.mkdir(parents=True, exist_ok=True)
    body = (top + "\n" if top else "") + f"[gate]\ncommands = {json.dumps(commands)}\ntimeout_seconds = 60\n"
    (folder / "project.toml").write_text(body, encoding="utf-8")


# ── Increment 1: gate.py + omp_gate_bridge.py ─────────────────────────────────


def test_gate_drive_detection_and_pin(tmp_path, monkeypatch):
    assert "omp" in gate.DRIVES
    assert gate.drive_of({"AUTOPILOT_DRIVE": "omp"}) == "omp"
    # AUTOPILOT_DRIVE=omp распознаётся раньше прочих переменных окружения
    assert gate.drive_of({"AUTOPILOT_DRIVE": "omp", "CLAUDECODE": "1", "CODEX_THREAD_ID": "t1"}) == "omp"

    proj = tmp_path / "proj"
    _configure_gate(proj, [], top='drive = "omp"')
    assert gate.pinned_drive(proj) == "omp"

    # Ручной запуск с AUTOPILOT_DRIVE=omp пишет host="omp" даже при другой фиксации в profile.toml
    home = tmp_path / "kit-home"
    (home / ".autopilot-kit").mkdir(parents=True, exist_ok=True)
    (home / ".autopilot-kit" / "profile.toml").write_text('preset = "quality"\ndrive = "claude"\n', encoding="utf-8")
    proj2 = tmp_path / "proj2"
    _configure_gate(proj2, [])
    monkeypatch.setenv("AUTOPILOT_DRIVE", "omp")
    assert gate.main(["--project", str(proj2)]) == 0
    entry = json.loads((proj2 / ".autopilot-kit" / "gate_log.jsonl").read_text(encoding="utf-8").strip())
    assert entry["host"] == "omp" and entry["mode"] == "manual"


def test_omp_stop_hook_block_loop_limit_and_pass(tmp_path):
    proj = tmp_path / "proj"
    _configure_gate(proj, [_py_cmd("print('red'); raise SystemExit(1)", tmp_path, "fail.py")])
    gate_script = Path(gate.__file__)

    first = subprocess.run(
        [sys.executable, str(gate_script), "--hook", "omp-stop"],
        input=json.dumps({"cwd": str(proj), "stop_hook_active": False}).encode("utf-8"),
        capture_output=True,
    )
    assert first.returncode == 2
    assert "ГЕЙТ НЕ ПРОЙДЕН" in first.stderr.decode("utf-8")

    second = subprocess.run(
        [sys.executable, str(gate_script), "--hook", "omp-stop"],
        input=json.dumps({"cwd": str(proj), "stop_hook_active": True}).encode("utf-8"),
        capture_output=True,
    )
    assert second.returncode == 0
    payload = json.loads(second.stdout.decode("utf-8"))
    assert "ГЕЙТ НЕ ПРОЙДЕН" in payload["systemMessage"]

    _configure_gate(proj, [_py_cmd("print('green')", tmp_path, "ok.py")])
    passed = subprocess.run(
        [sys.executable, str(gate_script), "--hook", "omp-stop"],
        input=json.dumps({"cwd": str(proj), "stop_hook_active": False}).encode("utf-8"),
        capture_output=True,
    )
    assert passed.returncode == 0
    rows = [json.loads(line) for line in (proj / ".autopilot-kit" / "gate_log.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [r["result"] for r in rows] == ["block", "loop-release", "pass"]
    assert all(r["host"] == "omp" for r in rows)


def test_omp_gate_bridge_standalone(tmp_path, monkeypatch):
    from kit import omp_gate_bridge

    bridge_script = Path(omp_gate_bridge.__file__)
    assert bridge_script.is_file()

    # Создаём локальный .autopilot-kit/gate.py (копия из kit/gate.py) внутри проекта
    proj = tmp_path / "proj"
    _configure_gate(proj, [_py_cmd("print('boom'); raise SystemExit(1)", tmp_path, "bad.py")])
    (proj / ".autopilot-kit" / "gate.py").write_text(Path(gate.__file__).read_text(encoding="utf-8"), encoding="utf-8")
    pilot_root = tmp_path / "pilot"
    env = {**os.environ, "OMP_PILOT_ROOT": str(pilot_root)}

    # subagent пропускается без запуска гейта
    sub = subprocess.run(
        [sys.executable, str(bridge_script), "--cwd", str(proj), "--agent-kind", "sub", "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
    )
    assert sub.returncode == 0 and json.loads(sub.stdout) == {}

    # waiting / in-flight пропускаются без блокировки
    (proj / ".autopilot").mkdir(parents=True, exist_ok=True)
    state_js = proj / ".autopilot" / "state.js"
    state_js.write_text('window.STATE = {"waiting": {"kind": "briefing"}, "tickets": []}\n', encoding="utf-8")
    waiting = subprocess.run(
        [sys.executable, str(bridge_script), "--cwd", str(proj), "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
    )
    assert waiting.returncode == 0 and json.loads(waiting.stdout) == {}

    state_js.write_text(
        'window.STATE = {"waiting": null, "tickets": [{"id": "01", "status": "in-progress"}]}\n',
        encoding="utf-8",
    )
    in_flight = subprocess.run(
        [sys.executable, str(bridge_script), "--cwd", str(proj), "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
    )
    assert in_flight.returncode == 0 and json.loads(in_flight.stdout) == {}

    # Обычный ход на красном гейте: 1-й раз block, 2-й раз (LOOP_LIMIT=2) отпускает {}
    state_js.unlink()
    blk1 = subprocess.run(
        [sys.executable, str(bridge_script), "--cwd", str(proj), "--session-id", "s1", "--program", "p", "--stage", "S1", "--attempt", "1", "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
    )
    assert blk1.returncode == 0
    out1 = json.loads(blk1.stdout)
    assert out1["decision"] == "block" and "boom" in out1["reason"]

    blk2 = subprocess.run(
        [sys.executable, str(bridge_script), "--cwd", str(proj), "--session-id", "s1", "--program", "p", "--stage", "S1", "--attempt", "1", "--stop-hook-active", "true", "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
    )
    assert blk2.returncode == 0 and json.loads(blk2.stdout) == {}

    # pytest код 5 (нет тестов) -> {}
    (proj / "test_empty.py").write_text("", encoding="utf-8")
    _configure_gate(proj, [f'"{sys.executable}" -m pytest -q -p no:cacheprovider test_empty.py'])
    no_tests = subprocess.run(
        [sys.executable, str(bridge_script), "--cwd", str(proj), "--session-id", "s2", "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
    )
    assert no_tests.returncode == 0 and json.loads(no_tests.stdout) == {}


# ── Increment 2: models.json + profile.py + setup_cli.py ──────────────────────


def test_omp_models_profile_and_setup_table(tmp_path):
    from kit import __main__ as cli
    from kit import profile, render, setup_cli

    assert "omp" in profile.DRIVES
    assert profile.EFFORT_ORDER[0] == "minimal"

    models = profile.load_models()
    assert "omp" in models
    assert models["omp"]["tiers"] == {
        "strong": "strata/qwen3.8-flash-next-iq3_s",
        "balanced": "strata/qwen3.8-flash-next-iq3_s",
        "fast": "strata/qwen3.8-flash-next-iq3_s",
    }
    assert models["omp"]["efforts"] == ["minimal", "low", "medium", "high"]

    prof = profile.preset_profile("quality")
    resolved = profile.resolve(prof, "omp", models)
    assert resolved["executor"] == ("strata/qwen3.8-flash-next-iq3_s", "medium")
    assert resolved["final-reviewer"] == ("strata/qwen3.8-flash-next-iq3_s", "high")

    # minimal разрешено, max понижается до high с предупреждением
    prof_min = profile.preset_profile("quality")
    prof_min.roles["executor"] = ("balanced", "minimal")
    prof_min.roles["final-reviewer"] = ("strong", "max")
    with pytest.warns(UserWarning, match="max"):
        res2 = profile.resolve(prof_min, "omp", models)
    assert res2["executor"] == ("strata/qwen3.8-flash-next-iq3_s", "minimal")
    assert res2["final-reviewer"] == ("strata/qwen3.8-flash-next-iq3_s", "high")

    # render_table и write_resolved включают omp
    table = setup_cli.render_table(prof, models)
    assert "omp: strata/qwen3.8-flash-next-iq3_s / medium" in table
    out_resolved = tmp_path / "resolved.json"
    render.write_resolved(prof, models, out_resolved)
    data = json.loads(out_resolved.read_text(encoding="utf-8"))
    assert data["omp"]["executor"] == {"model": "strata/qwen3.8-flash-next-iq3_s", "effort": "medium"}

    assert cli.main(["profile", "set", "--preset", "quality", "--drive", "omp"]) == 0
    assert profile.load().drive == "omp"


# ── Increment 3: render.py + upstream.py + commands.py + __main__.py + uninstall.py ─


def test_omp_agents_and_extension_render(tmp_path, monkeypatch):
    from kit import profile, render

    home = tmp_path / "home"
    monkeypatch.setenv("AUTOPILOT_KIT_HOME", str(home))
    resolved = profile.resolve(profile.preset_profile("quality"), "omp", profile.load_models())
    files = render.render_omp_agents(resolved)
    assert sorted(files) == [
        "autopilot-executor.md",
        "autopilot-final-reviewer.md",
        "autopilot-reviewer-craft.md",
        "autopilot-reviewer-spec.md",
    ]
    for name, body in files.items():
        assert 'model: "@default"' in body
        assert "thinkingLevel: medium" in body
        assert "blocking: true" in body
        assert render.AGENT_MARKER in body
    assert "edit" in files["autopilot-executor.md"]
    assert "edit" not in files["autopilot-reviewer-spec.md"].split("---", 2)[1]

    agents_dir = tmp_path / "omp-agent" / "agents"
    changed = render.write_omp_agents(agents_dir, resolved)
    assert len(changed) == 4
    assert render.write_omp_agents(agents_dir, resolved) == []

    # Существующий непустой index.ts бэкапится в <kit_home>/.autopilot-kit/backups/, а не рядом в extensions/
    ext_dir = tmp_path / "omp-agent" / "extensions"
    custom_index = ext_dir / "omp-gate" / "index.ts"
    custom_index.parent.mkdir(parents=True, exist_ok=True)
    custom_index.write_text('const DEFAULT_BRIDGE_PATH = "custom/bridge.py";\n', encoding="utf-8")

    render.install_omp_extension(ext_dir, home)
    installed = custom_index.read_text(encoding="utf-8")
    assert f'const DEFAULT_BRIDGE_PATH = "{home.as_posix()}/.autopilot-kit/bin/omp_gate_bridge.py";' in installed
    assert 'process.env.OMP_GATE_BRIDGE' in installed
    assert not list((ext_dir / "omp-gate").glob("*.bak-*"))
    backups = list((home / ".autopilot-kit" / "backups").glob("omp-gate-index.ts.bak-*"))
    assert len(backups) == 1
    assert "custom/bridge.py" in backups[0].read_text(encoding="utf-8")


def test_omp_install_vendor_only_touches_omp_and_kit_home(tmp_path, monkeypatch, capsys):
    from kit import __main__ as cli
    from kit import commands, uninstall, upstream

    outer_home = tmp_path / "outer-home"
    outer_home.mkdir()
    monkeypatch.setenv("AUTOPILOT_KIT_HOME", str(outer_home))

    kit_home_dir = tmp_path / "omp-kit-home"
    omp_agent_dir = tmp_path / "omp-profile-agent"

    rc = cli.main([
        "install",
        "--vendor", "omp",
        "--home", str(kit_home_dir),
        "--omp-agent-dir", str(omp_agent_dir),
    ])
    assert rc == 0
    # --home не утёк в окружение процесса
    assert os.environ.get("AUTOPILOT_KIT_HOME") == str(outer_home)

    # Внешний дом и запрещённые каталоги не затронуты
    for forbidden in (".claude", ".gemini", ".agents", ".codex"):
        assert not (outer_home / forbidden).exists()
        assert not (kit_home_dir / forbidden).exists()
    assert not (outer_home / ".autopilot-kit").exists()

    # kit-home содержит lock с vendor="omp" и omp_agent_dir, bin/*, resolved.json, models.json, kit_path
    lock = upstream.read_lock(kit_home_dir / ".autopilot-kit" / "upstream.lock.json")
    assert lock["vendor"] == "omp"
    assert lock["omp_agent_dir"] == omp_agent_dir.as_posix()
    for bin_name in ("gate.py", "program.py", "program_page.html", "program_plan.md", "omp_gate_bridge.py"):
        assert (kit_home_dir / ".autopilot-kit" / "bin" / bin_name).is_file(), bin_name
    assert (kit_home_dir / ".autopilot-kit" / "resolved.json").is_file()
    assert (kit_home_dir / ".autopilot-kit" / "models.json").is_file()
    assert (kit_home_dir / ".autopilot-kit" / "kit_path").is_file()

    # Профиль OMP содержит все 6 навыков, 4 роли и расширение omp-gate
    for skill in ("autopilot", "autopilot-stage", "autopilot-init", "autopilot-program", "autopilot-roles", "autopilot-omp"):
        assert (omp_agent_dir / "skills" / skill / "SKILL.md").is_file(), skill
    assert not (omp_agent_dir / "skills" / "autopilot-setup").exists()
    for role in ("executor", "reviewer-spec", "reviewer-craft", "final-reviewer"):
        assert (omp_agent_dir / "agents" / f"autopilot-{role}.md").is_file(), role
    assert (omp_agent_dir / "extensions" / "omp-gate" / "index.ts").is_file()

    # status проверяет стенд omp
    monkeypatch.setenv("AUTOPILOT_KIT_HOME", str(kit_home_dir))
    capsys.readouterr()
    assert commands.cmd_status() == 0
    out = capsys.readouterr().out
    assert "OK:" in out

    # Изменение файла ловит status, uninstall очищает стенд
    (omp_agent_dir / "skills" / "autopilot" / "SKILL.md").write_text("edited", encoding="utf-8")
    assert commands.cmd_status() == 1
    assert uninstall.cmd_uninstall(assume_yes=True) == 0
    assert not (kit_home_dir / ".autopilot-kit" / "upstream.lock.json").exists()
    assert not (omp_agent_dir / "agents" / "autopilot-executor.md").exists()
    assert not (omp_agent_dir / "extensions" / "omp-gate" / "index.ts").exists()


# ── Increment 4: templates/{generic,python-cli,small-web}/.omp/ + templates/omp/ ─


@pytest.mark.parametrize("template", ["generic", "python-cli", "small-web"])
def test_existing_templates_include_omp_assets_without_pinning_drive(template, tmp_path):
    import tomllib
    from kit import project

    target = tmp_path / "proj"
    report = project.init_project(template, target)
    assert all(line.startswith("создан") for line in report)
    for role in ("executor", "reviewer-spec", "reviewer-craft", "final-reviewer"):
        agent_file = target / ".omp" / "agents" / f"autopilot-{role}.md"
        assert agent_file.is_file()
        assert 'model: "@default"' in agent_file.read_text(encoding="utf-8")
    ext_file = target / ".omp" / "extensions" / "omp-gate" / "index.ts"
    assert ext_file.is_file()
    ext_text = ext_file.read_text(encoding="utf-8")
    assert "<~>" not in ext_text
    assert "/.autopilot-kit/bin/omp_gate_bridge.py" in ext_text
    cfg = tomllib.loads((target / ".autopilot-kit" / "project.toml").read_text(encoding="utf-8"))
    assert "drive" not in cfg


def test_omp_template_init_and_gitignore(tmp_path):
    import tomllib
    from kit import project

    assert "omp" in project.available_templates()
    target = tmp_path / "omp-proj"
    report = project.init_project("omp", target)
    assert all(line.startswith("создан") for line in report)

    for rel in (
        "AGENTS.md",
        "CLAUDE.md",
        ".gitignore",
        ".autopilot-kit/project.toml",
        ".omp/extensions/omp-gate/index.ts",
        ".omp/skills/autopilot-omp/SKILL.md",
    ):
        assert (target / rel).is_file(), rel

    assert ".claude/launch.json" in (target / ".gitignore").read_text(encoding="utf-8")
    assert ".autopilot/program-runs/" in (target / ".gitignore").read_text(encoding="utf-8")
    assert "/skill:autopilot-omp" in (target / "AGENTS.md").read_text(encoding="utf-8")

    cfg = tomllib.loads((target / ".autopilot-kit" / "project.toml").read_text(encoding="utf-8"))
    assert cfg.get("drive") == "omp"
    assert gate.pinned_drive(target) == "omp"
    assert "<~>" not in (target / ".omp" / "extensions" / "omp-gate" / "index.ts").read_text(encoding="utf-8")


# ── Increment 5: kit/doctor.py ────────────────────────────────────────────────


def test_omp_doctor_checks_and_isolation(tmp_path, monkeypatch):
    from kit import __main__ as cli
    from kit import doctor

    # check_omp_version
    assert doctor.check_omp_version(lambda args: (0, "omp/18.22.2"), lambda _n: "omp.exe", env={}, lock=None) == (
        doctor.OK,
        "omp/18.22.2",
    )
    assert doctor.check_omp_version(lambda args: (-1, ""), lambda _n: "omp.exe", env={}, lock=None)[0] == doctor.WARN
    assert doctor.check_omp_version(lambda args: (0, ""), lambda _n: None, env={}, lock=None) is None
    assert (
        doctor.check_omp_version(lambda args: (0, ""), lambda _n: None, env={"AUTOPILOT_DRIVE": "omp"}, lock=None)[0]
        == doctor.FAIL
    )

    # check_omp_profile (кавычки у "off" обязательны)
    agent_dir = tmp_path / "omp-agent"
    assert doctor.check_omp_profile(agent_dir, env={}, lock=None) is None
    assert doctor.check_omp_profile(agent_dir, env={"AUTOPILOT_DRIVE": "omp"}, lock=None)[0] == doctor.FAIL

    agent_dir.mkdir(parents=True)
    cfg = agent_dir / "config.yml"
    cfg.write_text('memory:\n  backend: "off"\ntools:\n  approvalMode: yolo\n', encoding="utf-8")
    assert doctor.check_omp_profile(agent_dir, env={}, lock=None)[0] == doctor.OK

    cfg.write_text("memory:\n  backend: off\n", encoding="utf-8")
    assert doctor.check_omp_profile(agent_dir, env={}, lock=None)[0] == doctor.FAIL

    cfg.write_text('memory:\n  backend: hindsight\n', encoding="utf-8")
    assert doctor.check_omp_profile(agent_dir, env={}, lock=None)[0] == doctor.FAIL

    # check_omp_extension
    assert doctor.check_omp_extension(agent_dir, env={}, lock=None)[0] == doctor.WARN
    assert doctor.check_omp_extension(agent_dir, env={"AUTOPILOT_DRIVE": "omp"}, lock=None)[0] == doctor.FAIL
    ext = agent_dir / "extensions" / "omp-gate" / "index.ts"
    ext.parent.mkdir(parents=True)
    ext.write_text("// ext\n", encoding="utf-8")
    assert doctor.check_omp_extension(agent_dir, env={"AUTOPILOT_DRIVE": "omp"}, lock=None)[0] == doctor.OK

    # check_omp_strata (никогда не FAIL)
    class _Resp:
        def __init__(self, body: bytes):
            self._body = body

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return self._body

    assert doctor.check_omp_strata(urlopen=lambda url, timeout=1.0: _Resp(b'{"loaded": true}'))[0] == doctor.OK
    assert doctor.check_omp_strata(urlopen=lambda url, timeout=1.0: _Resp(b'{"loaded": false}'))[0] == doctor.WARN

    def _boom(url, timeout=1.0):
        raise OSError("connection refused")

    assert doctor.check_omp_strata(urlopen=_boom)[0] == doctor.WARN

    # check_omp_isolation
    secrets_dir = tmp_path / "secrets"
    assert doctor.check_omp_isolation(secrets_dir) is None
    secrets_dir.mkdir()
    assert doctor.check_omp_isolation(secrets_dir) is None
    (secrets_dir / "omp-exec.cred").write_text("x", encoding="utf-8")
    assert doctor.check_omp_isolation(secrets_dir)[0] == doctor.WARN
    (secrets_dir / "omp-blind.cred").write_text("y", encoding="utf-8")
    assert doctor.check_omp_isolation(secrets_dir)[0] == doctor.OK

    # doctor на стенде --vendor omp (без .claude/)
    kit_home_dir = tmp_path / "kit-home-omp"
    omp_dir = tmp_path / "omp-stand"
    assert cli.main(["install", "--vendor", "omp", "--home", str(kit_home_dir), "--omp-agent-dir", str(omp_dir)]) == 0
    (omp_dir / "config.yml").write_text('memory:\n  backend: "off"\n', encoding="utf-8")
    monkeypatch.setenv("AUTOPILOT_KIT_HOME", str(kit_home_dir))
    rows = {name: status for name, status, _ in doctor.collect()}
    assert rows["Autopilot установлен, хеши"] == doctor.OK
    assert rows["Навыки kit установлены"] == doctor.OK
    assert rows["Агенты autopilot-*"] == doctor.OK
    assert rows["Профиль OMP (autopilot)"] == doctor.OK
    assert rows["Расширение omp-gate"] == doctor.OK


# ── Increment 6: docs/DRIVES.md, PARITY.md, HARNESS_REQUIREMENTS.md, DECISIONS.md ─


def test_omp_docs_updated():
    from kit import commands

    docs = commands.KIT_ROOT / "docs"
    drives = (docs / "DRIVES.md").read_text(encoding="utf-8")
    assert "Привод 4. OMP" in drives
    assert "AUTOPILOT_DRIVE=omp" in drives
    assert "--vendor omp" in drives
    english_section = drives.split("### For an AI agent (English summary)", 1)[1].split("\n## ", 1)[0]
    assert 'three "drives"' not in english_section
    assert 'four "drives"' in english_section
    assert "`omp`" in english_section
    assert "--vendor omp" in english_section

    parity = (docs / "PARITY.md").read_text(encoding="utf-8")
    assert "## Привод «OMP»" in parity
    assert "| Возможность | Claude Code | omp | Статус |" in parity

    harness = (docs / "HARNESS_REQUIREMENTS.md").read_text(encoding="utf-8")
    assert "`omp`" in harness
    assert "AUTOPILOT_DRIVE=omp" in harness
    assert "| OMP |" in harness or " OMP |" in harness

    decisions = (docs / "DECISIONS.md").read_text(encoding="utf-8")
    assert "| D71 |" in decisions
    assert "OP-D06" in decisions
    assert "memory.backend: off" in decisions


# ── Ticket 02: program.py (`omp-*`, D4a/D4b, limits, watch, verify) ──────────


FAKE_OMP_SCRIPT = r'''
import json
import os
import pathlib
import sys
import threading
import time

for _s in (sys.stdin, sys.stdout, sys.stderr):
    _rec = getattr(_s, "reconfigure", None)
    if callable(_rec):
        try:
            _rec(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            pass

argv = sys.argv[1:]
calls_file = pathlib.Path(__file__).with_name("omp_calls.jsonl")
calls_file.open("a", encoding="utf-8").write(
    json.dumps(
        {
            "argv": argv,
            "env": {
                "AUTOPILOT_DRIVE": os.environ.get("AUTOPILOT_DRIVE"),
                "OMP_PILOT_PROGRAM": os.environ.get("OMP_PILOT_PROGRAM"),
                "OMP_PILOT_STAGE": os.environ.get("OMP_PILOT_STAGE"),
                "OMP_PILOT_ATTEMPT": os.environ.get("OMP_PILOT_ATTEMPT"),
                "HINDSIGHT_API_TOKEN": os.environ.get("HINDSIGHT_API_TOKEN"),
                "HINDSIGHT_API_KEY": os.environ.get("HINDSIGHT_API_KEY"),
            },
        },
        ensure_ascii=False,
    ) + "\n"
)

if "--version" in argv:
    print("omp/18.22.2", flush=True)
    raise SystemExit(0)

if "session" in argv and "lease" in argv:
    mode = os.environ.get("FAKE_OMP_LEASE_MODE", "free")
    ids = argv[argv.index("--") + 1:] if "--" in argv else []
    if mode == "fail":
        print("lease query failed", file=sys.stderr, flush=True)
        raise SystemExit(1)
    held = list(ids) if mode == "held" else []
    unknown = list(ids) if mode == "unknown" else []
    print(json.dumps({"held": held, "unknown": unknown}), flush=True)
    raise SystemExit(0)

if "--mode" in argv and argv[argv.index("--mode") + 1] == "rpc":
    resume_id = argv[argv.index("--resume") + 1] if "--resume" in argv else None
    session_dir = pathlib.Path(argv[argv.index("--session-dir") + 1]) if "--session-dir" in argv else pathlib.Path.cwd()
    session_dir.mkdir(parents=True, exist_ok=True)
    sid = resume_id or os.environ.get("FAKE_OMP_SESSION_ID", "omp-sess-001")
    if resume_id and os.environ.get("FAKE_OMP_MISMATCH_SESSION") == "1":
        sid = "wrong-session-999"
    sfile = session_dir / f"{sid}.jsonl"
    sfile.write_text(json.dumps({"sessionId": sid, "resume": bool(resume_id)}) + "\n", encoding="utf-8")

    last_text = os.environ.get("FAKE_OMP_LAST_TEXT", "Этап M1 завершён" if not resume_id else "Продолжил после ответа")
    abort_event = threading.Event()

    def _emit(obj):
        print(json.dumps(obj, ensure_ascii=False), flush=True)

    _emit({"type": "ready", "protocolVersion": 1})

    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        cmd = json.loads(line)
        ctype = cmd.get("type")
        cid = cmd.get("id")
        if ctype == "negotiate_protocol":
            _emit({"type": "response", "command": "negotiate_protocol", "id": cid, "success": True, "data": {"protocolVersion": 2}})
        elif ctype == "get_state":
            _emit({"type": "response", "command": "get_state", "id": cid, "success": True, "data": {"sessionId": sid, "sessionFile": str(sfile), "isSettled": False}})
        elif ctype == "get_session_lease":
            ids = cmd.get("sessionIds") or []
            if os.environ.get("FAKE_OMP_RPC_FAIL_LEASE") == "1":
                _emit({"type": "response", "command": "get_session_lease", "id": cid, "success": False, "error": "lease rpc error"})
            else:
                mode = os.environ.get("FAKE_OMP_LEASE_MODE", "free")
                _emit({"type": "response", "command": "get_session_lease", "id": cid, "success": True, "data": {"held": list(ids) if mode == "held" else [], "unknown": list(ids) if mode == "unknown" else []}})
        elif ctype == "prompt":
            _emit({"type": "response", "command": "prompt", "id": cid, "success": True})
            _emit({"type": "message_update", "sessionId": sid, "text": "working..."})
            _emit({"type": "tool_execution_start", "tool": "bash"})
            if os.environ.get("FAKE_OMP_HANG") == "1":
                def _run_hang():
                    waited = abort_event.wait(timeout=30.0)
                    if waited and os.environ.get("FAKE_OMP_IGNORE_ABORT") != "1":
                        _emit({"type": "prompt_result", "status": "aborted", "sessionSettled": True})
                        _emit({"type": "session_settled"})
                threading.Thread(target=_run_hang, daemon=True).start()
            else:
                _emit({"type": "prompt_result", "status": "completed", "sessionSettled": True})
                _emit({"type": "session_settled"})
        elif ctype == "abort":
            _emit({"type": "response", "command": "abort", "id": cid, "success": True})
            if os.environ.get("FAKE_OMP_IGNORE_ABORT") != "1":
                abort_event.set()
        elif ctype == "get_last_assistant_text":
            _emit({"type": "response", "command": "get_last_assistant_text", "id": cid, "success": True, "data": {"text": last_text}})
'''


@pytest.fixture
def fake_omp(tmp_path, monkeypatch):
    bin_dir = tmp_path / "fake-omp-bin"
    bin_dir.mkdir()
    script = bin_dir / "omp.py"
    script.write_text(FAKE_OMP_SCRIPT, encoding="utf-8")
    monkeypatch.setenv("OMP_CLI_PATH", str(script))
    return bin_dir / "omp_calls.jsonl"


@pytest.fixture
def omp_proj(tmp_path):
    from tests.conftest import git

    root = tmp_path / "omp-proj"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    (root / "app.py").write_text("print('ok')\n", encoding="utf-8")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "init")
    (root / ".autopilot-kit").mkdir()
    (root / ".autopilot-kit" / "project.toml").write_text('drive = "omp"\n[gate]\ncommands = []\n', encoding="utf-8")
    program.cmd_init(root, "ОМП пилот", None, "full")
    program.cmd_stage_add(root, "M1", "Этап 1", "M1: подсчёт строк", "M1", [])
    program.cmd_stage_add(root, "M2", "Этап 2", "M2: фильтр", "M2", [])
    return root


def _wait_omp_exit(proj: Path, sid: str = "M1", timeout: float = 15.0) -> dict:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = program.cmd_omp_status(proj, sid)
        if last["process"] in ("exited", "blocked"):
            return last
        time.sleep(0.05)
    raise AssertionError(f"omp supervisor did not finish in time; last={last}")


def test_omp_stop_hook(tmp_path):
    proj = tmp_path / "proj-hook"
    _configure_gate(proj, [_py_cmd("print('err'); raise SystemExit(1)", tmp_path, "hfail.py")])
    res = subprocess.run(
        [sys.executable, str(Path(gate.__file__)), "--hook", "omp-stop"],
        input=json.dumps({"cwd": str(proj), "stop_hook_active": False}).encode("utf-8"),
        capture_output=True,
    )
    assert res.returncode == 2
    assert "ГЕЙТ НЕ ПРОЙДЕН" in res.stderr.decode("utf-8")


def test_drive_detection_and_pin(tmp_path, monkeypatch):
    assert "omp" in program.DRIVES
    assert program.drive_id({"AUTOPILOT_DRIVE": "omp"}) == "omp"
    # AUTOPILOT_DRIVE=omp сильнее CODEX_THREAD_ID / ANTIGRAVITY_CONVERSATION_ID / pinned_drive
    assert program.drive_id({"AUTOPILOT_DRIVE": "omp", "CODEX_THREAD_ID": "t1", "ANTIGRAVITY_CONVERSATION_ID": "a1"}) == "omp"

    proj = tmp_path / "pinned"
    _configure_gate(proj, [], top='drive = "omp"')
    assert program.pinned_drive(proj) == "omp"
    assert program.drive_id({}, root=proj) == "omp"

    home = tmp_path / "kit-home"
    (home / ".autopilot-kit").mkdir(parents=True, exist_ok=True)
    (home / ".autopilot-kit" / "profile.toml").write_text('preset = "quality"\ndrive = "omp"\n', encoding="utf-8")
    assert program.pinned_drive() == "omp"


def test_omp_command_resolution_and_missing(tmp_path, monkeypatch):
    monkeypatch.delenv("OMP_CLI_PATH", raising=False)
    monkeypatch.setattr("shutil.which", lambda _name: None)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "no-local"))
    monkeypatch.setenv("OMP_PILOT_ROOT", str(tmp_path / "no-pilot"))
    with pytest.raises(program.ProgramError, match="omp не найден"):
        program.omp_command()

    fake_py = tmp_path / "omp.py"
    fake_py.write_text("print('ok')\n", encoding="utf-8")
    monkeypatch.setenv("OMP_CLI_PATH", str(fake_py))
    assert program.omp_command() == [sys.executable, str(fake_py)]


def test_omp_stage_prompt_adopted_and_answer_and_rules(omp_proj):
    program.cmd_start(omp_proj, "M1", adopt=False)
    data = program.load(omp_proj)
    stage = data["stages"][0]

    prompt_new = program.omp_stage_prompt(data, stage)
    assert "/skill:autopilot " in prompt_new
    assert "M1: подсчёт строк" in prompt_new
    assert "python .autopilot-kit/gate.py" in prompt_new
    assert "program.json" in prompt_new and "PROGRAM.md" in prompt_new
    assert "не должны содержать чисел" in prompt_new
    assert "Этап M1 сдан" in prompt_new
    assert "интерактивный вопрос" in prompt_new or "ask` не использовать" in prompt_new

    stage_adopted = {**stage, "adopted": True}
    prompt_adopted = program.omp_stage_prompt(data, stage_adopted)
    assert "/skill:autopilot-stage" in prompt_adopted

    prompt_ans = program.omp_stage_prompt(data, stage, answer="Вариант Б")
    assert "ap.py answered" in prompt_ans
    assert "Ответ владельца получен через оркестратора" in prompt_ans
    assert "Вариант Б" in prompt_ans

    assert "{stage}" not in prompt_new and "{program_py}" not in prompt_new
    assert "task" in program.OMP_RULES and "autopilot-omp" in program.OMP_RULES


def test_omp_run_start_and_collect(omp_proj, fake_omp, monkeypatch):
    with pytest.raises(program.ProgramError, match="не начат"):
        program.cmd_omp_run(omp_proj, "M1")

    monkeypatch.setenv("HINDSIGHT_API_TOKEN", "secret-token-value")
    program.cmd_start(omp_proj, "M1", adopt=False)
    msg = program.cmd_omp_run(omp_proj, "M1", omp_args=["--thinking", "medium"])
    assert "M1" in msg

    data = program.load(omp_proj)
    stage = data["stages"][0]
    assert stage["sessionId"].startswith("omp-")
    assert "omp" in stage and len(stage["omp"]["attempts"]) == 1
    assert stage["omp"]["ompArgs"] == ["--thinking", "medium"]
    assert "program-runs/" in (omp_proj / ".autopilot" / ".gitignore").read_text(encoding="utf-8")

    status = _wait_omp_exit(omp_proj, "M1")
    assert status["process"] == "exited"
    assert status["sessionId"] == "omp-sess-001"
    assert status["lastMessage"] == "Этап M1 завершён"
    assert status["check"]["verdict"] == "not_started"

    att_dir = omp_proj / stage["omp"]["attempts"][0]["attemptDir"]
    assert (att_dir / "attempt.json").is_file()
    assert (att_dir / "state.json").is_file()
    assert (att_dir / "events.jsonl").is_file()
    assert (att_dir / "last.txt").is_file()
    assert (att_dir / "OMP_RULES.md").is_file()
    assert not (att_dir / "attempt.lock").exists()

    calls = [json.loads(line) for line in fake_omp.read_text(encoding="utf-8").splitlines()]
    assert calls[0]["env"]["AUTOPILOT_DRIVE"] == "omp"
    assert calls[0]["env"]["HINDSIGHT_API_TOKEN"] is None
    assert "--mode" in calls[0]["argv"] and "rpc" in calls[0]["argv"]
    assert "--no-ui" in calls[0]["argv"]
    assert "--thinking" in calls[0]["argv"] and "medium" in calls[0]["argv"]


def test_omp_status_and_prompt(omp_proj, fake_omp, capsys):
    program.cmd_start(omp_proj, "M1", adopt=False)
    assert program.main(["--project", str(omp_proj), "omp-prompt", "M1"]) == 0
    prompt_out = capsys.readouterr().out
    assert "/skill:autopilot" in prompt_out and "M1: подсчёт строк" in prompt_out

    assert program.main(["--project", str(omp_proj), "omp-prompt", "M1", "--answer", "Ответ 42"]) == 0
    ans_prompt_out = capsys.readouterr().out
    assert "Ответ 42" in ans_prompt_out and "ap.py answered" in ans_prompt_out

    program.cmd_omp_run(omp_proj, "M1")
    status = _wait_omp_exit(omp_proj, "M1")
    assert "jobs" in status and isinstance(status["jobs"], list)
    assert status["lastEvent"] in ("session_settled", "prompt_result")
    assert program.main(["--project", str(omp_proj), "omp-status", "M1"]) == 0
    cli_status = json.loads(capsys.readouterr().out)
    assert cli_status["stage"] == "M1" and cli_status["sessionId"] == "omp-sess-001"


def test_omp_answer_resume_and_d4a_dedup(omp_proj, fake_omp, monkeypatch):
    program.cmd_start(omp_proj, "M1", adopt=False)
    program.cmd_omp_run(omp_proj, "M1")
    _wait_omp_exit(omp_proj, "M1")

    monkeypatch.setenv("FAKE_OMP_LAST_TEXT", "Продолжил с ответом")
    res1 = program.cmd_omp_answer(omp_proj, "M1", "Выбираю вариант Б", answer_id="ans-001")
    assert res1["duplicate"] is False
    status = _wait_omp_exit(omp_proj, "M1")
    assert status["lastMessage"] == "Продолжил с ответом"

    calls = [json.loads(line) for line in fake_omp.read_text(encoding="utf-8").splitlines()]
    assert len(calls) == 2
    assert "--resume" in calls[1]["argv"] and "omp-sess-001" in calls[1]["argv"]

    # D4a: повтор того же answerId не запускает второй процесс
    dup = program.cmd_omp_answer(omp_proj, "M1", "Выбираю вариант Б", answer_id="ans-001")
    assert dup["duplicate"] is True
    calls_after = [json.loads(line) for line in fake_omp.read_text(encoding="utf-8").splitlines()]
    assert len(calls_after) == 2

    att_dir = omp_proj / program.load(omp_proj)["stages"][0]["omp"]["attempts"][0]["attemptDir"]
    answers = [json.loads(l) for l in (att_dir / "answers.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    assert len(answers) == 1 and answers[0]["answerId"] == "ans-001"


def test_omp_attempt_lock_blocks_concurrent_supervisor(omp_proj, fake_omp):
    program.cmd_start(omp_proj, "M1", adopt=False)
    program.cmd_omp_run(omp_proj, "M1")
    _wait_omp_exit(omp_proj, "M1")

    att_dir = omp_proj / program.load(omp_proj)["stages"][0]["omp"]["attempts"][0]["attemptDir"]
    (att_dir / "attempt.lock").write_text(json.dumps({"pid": os.getpid(), "acquiredAt": "2026-12-02T00:00:00Z"}), encoding="utf-8")
    with pytest.raises(program.ProgramError, match="уже идёт|attempt.lock"):
        program.cmd_omp_answer(omp_proj, "M1", "попытка дубля", answer_id="ans-lock")


def test_omp_d4b_reconcile_lease_held_free_unknown_and_missing_session(omp_proj, fake_omp, monkeypatch):
    from datetime import datetime, timedelta, timezone

    program.cmd_start(omp_proj, "M1", adopt=False)
    spawned_at = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    att_dir = omp_proj / ".autopilot" / "program-runs" / "M1-01"
    (att_dir / "sessions").mkdir(parents=True, exist_ok=True)
    (att_dir / "commands").mkdir(parents=True, exist_ok=True)
    (att_dir / "attempt.json").write_text(
        json.dumps({"spawnedAt": spawned_at, "supervisorPid": 999999, "mode": "start"}),
        encoding="utf-8",
    )
    (att_dir / "state.json").write_text(
        json.dumps({"state": "running", "supervisorPid": 999999, "isSettled": False}),
        encoding="utf-8",
    )
    data = program.load(omp_proj)
    data["stages"][0]["omp"] = {
        "attempts": [{"attempt": 1, "attemptDir": ".autopilot/program-runs/M1-01", "spawnedAt": spawned_at, "supervisorPid": 999999, "sessionId": None, "sessionFile": None, "mode": "start"}],
        "sessionId": None,
        "ompArgs": [],
    }
    program.save(omp_proj, data)
    monkeypatch.setattr(program, "pid_alive", lambda _pid: False)

    # 1. Нет sessionId нигде -> blocked без автоперезапуска
    res_no_sess = program.cmd_omp_status(omp_proj, "M1")
    assert res_no_sess["process"] == "blocked"
    assert "не удалось установить, жив ли предыдущий запуск" in (res_no_sess["reason"] or "")
    assert not fake_omp.exists()

    # 2. Есть файл в sessions/ после spawnedAt -> подбирается sessionId и проверяется lease
    (att_dir / "state.json").write_text(json.dumps({"state": "running", "supervisorPid": 999999, "isSettled": False}), encoding="utf-8")
    sfile = att_dir / "sessions" / "sess-d4b.jsonl"
    sfile.write_text(json.dumps({"sessionId": "sess-d4b"}) + "\n", encoding="utf-8")

    monkeypatch.setenv("FAKE_OMP_LEASE_MODE", "held")
    res_held = program.cmd_omp_status(omp_proj, "M1")
    assert res_held["process"] == "running" and res_held["sessionId"] == "sess-d4b"

    monkeypatch.setenv("FAKE_OMP_LEASE_MODE", "unknown")
    res_unk = program.cmd_omp_status(omp_proj, "M1")
    assert res_unk["process"] == "blocked"
    assert "не удалось установить, жив ли предыдущий запуск" in (res_unk["reason"] or "")

    # Сброс в running, проверяем free + fallback CLI при сбое RPC
    (att_dir / "state.json").write_text(json.dumps({"state": "running", "supervisorPid": 999999, "sessionId": "sess-d4b", "isSettled": False}), encoding="utf-8")
    monkeypatch.setenv("FAKE_OMP_RPC_FAIL_LEASE", "1")
    monkeypatch.setenv("FAKE_OMP_LEASE_MODE", "free")
    res_free = program.cmd_omp_status(omp_proj, "M1")
    assert res_free["process"] == "exited"
    assert res_free["check"]["verdict"] == "not_started"


def test_omp_cancel_graceful_and_forced_kill(omp_proj, fake_omp, monkeypatch):
    program.cmd_start(omp_proj, "M1", adopt=False)
    monkeypatch.setenv("FAKE_OMP_HANG", "1")
    program.cmd_omp_run(omp_proj, "M1")
    time.sleep(0.4)
    res_grace = program.cmd_omp_cancel(omp_proj, "M1", timeout=5.0)
    assert res_grace["cancelled"] is True
    assert res_grace["method"] == "graceful" and res_grace["degraded"] is False

    # Принудительное убийство дерева процессов по таймауту -> degraded=True
    monkeypatch.setenv("FAKE_OMP_IGNORE_ABORT", "1")
    program.cmd_omp_run(omp_proj, "M1")
    time.sleep(0.4)
    res_kill = program.cmd_omp_cancel(omp_proj, "M1", timeout=0.3)
    assert res_kill["cancelled"] is True
    assert res_kill["method"] == "killed" and res_kill["degraded"] is True


def test_omp_cancel_waits_for_distinct_wrapper_and_child_pids(omp_proj):
    program.cmd_start(omp_proj, "M1", adopt=False)
    att_rel = ".autopilot/program-runs/M1-01"
    att_dir = omp_proj / att_rel
    att_dir.mkdir(parents=True, exist_ok=True)
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0

    # Случай 1: state.json["supervisorPid"] уже мёртв, а обёртка att["supervisorPid"] завершается с задержкой -> graceful после ожидания
    short_wrapper = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(0.25)"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=flags,
    )
    try:
        data = program.load(omp_proj)
        st = program.stage_of(data, "M1")
        st["omp"] = {
            "attempts": [{"attempt": 1, "attemptDir": att_rel, "spawnedAt": program.now(), "supervisorPid": short_wrapper.pid}],
            "sessionId": "s-wrap-1",
            "ompArgs": [],
        }
        program.save(omp_proj, data)
        (att_dir / "state.json").write_text(
            json.dumps({"state": "running", "supervisorPid": 999999, "ompPid": None, "isSettled": False}),
            encoding="utf-8",
        )
        res_wait = program.cmd_omp_cancel(omp_proj, "M1", timeout=3.0)
        assert res_wait["method"] == "graceful" and res_wait["degraded"] is False
        assert not program.pid_alive(short_wrapper.pid)
    finally:
        short_wrapper.kill()
        short_wrapper.wait(timeout=5)

    # Случай 2: state.json["supervisorPid"] мёртв, но живы att["supervisorPid"] и ompPid -> убиваются оба по таймауту
    hang_wrapper = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=flags,
    )
    hang_omp = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=flags,
    )
    try:
        data = program.load(omp_proj)
        st = program.stage_of(data, "M1")
        st["omp"]["attempts"][0]["supervisorPid"] = hang_wrapper.pid
        program.save(omp_proj, data)
        (att_dir / "state.json").write_text(
            json.dumps({"state": "running", "supervisorPid": 999999, "ompPid": hang_omp.pid, "isSettled": False}),
            encoding="utf-8",
        )
        res_forced = program.cmd_omp_cancel(omp_proj, "M1", timeout=0.2)
        assert res_forced["method"] == "killed" and res_forced["degraded"] is True
        assert not program.pid_alive(hang_wrapper.pid)
        assert not program.pid_alive(hang_omp.pid)
    finally:
        for p in (hang_wrapper, hang_omp):
            p.kill()
            p.wait(timeout=5)


def test_omp_watch_and_limits_not_applicable(omp_proj, fake_omp, capsys):
    from datetime import datetime, timedelta, timezone

    # limits --omp и limits для drive=omp -> not_applicable
    assert program.main(["--project", str(omp_proj), "limits", "--phase", "start", "--omp"]) == 0
    lim = json.loads(capsys.readouterr().out)
    assert lim["decision"] == "go" and lim["limits"] == "not_applicable" and lim["drive"] == "omp"

    data = program.load(omp_proj)
    assert program.reserve_empty({**data, "drive": "omp"}) is False

    # watch_program для активного этапа omp читает статус и jobs, не ставит passed и не зовёт Claude wake_stage
    program.cmd_start(omp_proj, "M1", adopt=False)
    program.cmd_omp_run(omp_proj, "M1")
    _wait_omp_exit(omp_proj, "M1")
    watched = program.watch_program(omp_proj, {})
    assert watched["stage"] == "M1"
    assert watched["action"] == "none"
    assert "program.py check M1" in watched["note"]
    assert program.load(omp_proj)["stages"][0]["status"] == "running"

    att_dir = omp_proj / program.load(omp_proj)["stages"][0]["omp"]["attempts"][0]["attemptDir"]
    state_path = att_dir / "state.json"
    base_state = json.loads(state_path.read_text(encoding="utf-8"))

    # Ветка notify_owner: blocked
    state_path.write_text(
        json.dumps({**base_state, "state": "blocked", "reason": "нужен фикс", "isSettled": True}),
        encoding="utf-8",
    )
    w_blocked = program.watch_program(omp_proj, {})
    assert w_blocked["action"] == "notify_owner"
    assert "заблокирован" in w_blocked["message"] and "нужен фикс" in w_blocked["message"]
    assert "blocked" in w_blocked["note"]

    # Ветка notify_owner: waiting_owner
    state_path.write_text(
        json.dumps({**base_state, "state": "waiting_owner", "reason": "жду решения владельца", "isSettled": True}),
        encoding="utf-8",
    )
    w_wait = program.watch_program(omp_proj, {})
    assert w_wait["action"] == "notify_owner"
    assert "ждёт владельца" in w_wait["message"] and "жду решения владельца" in w_wait["message"]
    assert "waiting_owner" in w_wait["note"]

    # Ветка notify_owner: idle (живой supervisor без свежего heartbeat >= OMP_IDLE_WATCH_SEC)
    now_dt = datetime.now(timezone.utc)
    old_iso = (now_dt - timedelta(minutes=20)).isoformat(timespec="seconds")
    state_path.write_text(
        json.dumps({
            **base_state,
            "supervisorPid": os.getpid(),
            "state": "running",
            "reason": None,
            "isSettled": False,
            "heartbeatAt": old_iso,
            "updatedAt": old_iso,
        }),
        encoding="utf-8",
    )
    w_idle = program.watch_program(omp_proj, {})
    assert w_idle["action"] == "notify_owner"
    assert "простаивает" in w_idle["message"]
    assert "idle/job" in w_idle["note"]

    # Ветка notify_owner: dead_jobs при свежем heartbeat
    fresh_iso = now_dt.isoformat(timespec="seconds")
    state_path.write_text(
        json.dumps({
            **base_state,
            "supervisorPid": os.getpid(),
            "state": "running",
            "reason": None,
            "isSettled": False,
            "heartbeatAt": fresh_iso,
            "updatedAt": fresh_iso,
        }),
        encoding="utf-8",
    )
    assert program.watch_program(omp_proj, {})["action"] == "none"

    future_iso = (now_dt + timedelta(hours=1)).isoformat(timespec="seconds")
    program.cmd_job(
        omp_proj,
        "set",
        label="bg-task",
        probe=f'"{sys.executable}" -c "raise SystemExit(1)"',
        until=future_iso,
        check=False,
    )
    w_dead = program.watch_program(omp_proj, {})
    assert w_dead["action"] == "notify_owner"
    assert "простаивает или долгая работа остановилась" in w_dead["message"]
    assert "idle/job" in w_dead["note"]
    assert any(j["label"] == "bg-task" and j["state"] == "dead" for j in w_dead["jobs"])


def test_omp_links_and_dashboard_compat(omp_proj):
    program.register_program(omp_proj, "ОМП пилот")
    out = program.cmd_links()
    assert "omp-proj:" in out
    assert f":{program.page_port(omp_proj)}/program.html" in out
    line = program.links_line(omp_proj)
    assert "program.html" in line and "dashboard.html" in line


def test_omp_resume_prints_omp_answer(omp_proj):
    program.cmd_start(omp_proj, "M1", adopt=False)
    program.cmd_bind(omp_proj, "M1", "omp-rpc:12345")
    program.cmd_pause(omp_proj, None, None, None, "owner", "пауза")
    out = program.cmd_resume(omp_proj)
    assert "program.py omp-answer M1" in out


def test_omp_check_verify_integration_and_fallback(omp_proj, tmp_path, monkeypatch):
    from tests.conftest import git

    kit_bin = tmp_path / "kit-home" / ".autopilot-kit" / "bin"
    kit_bin.mkdir(parents=True, exist_ok=True)
    (kit_bin / "gate.py").write_text(Path(gate.__file__).read_text(encoding="utf-8"), encoding="utf-8")

    program.cmd_start(omp_proj, "M1", adopt=False)
    started_at = program.load(omp_proj)["stages"][0]["startedAt"]
    (omp_proj / ".autopilot").mkdir(exist_ok=True)
    (omp_proj / ".autopilot" / "state.js").write_text(
        'window.STATE = ' + json.dumps({
            "dir": "run-1",
            "startedAt": started_at,
            "finishedAt": started_at,
            "stages": [{"id": "s1", "status": "done"}],
            "tickets": [{"id": "01", "status": "done"}],
            "gates": {"G2": {"ok": True}, "G3": {"ok": True}, "G4": {"ok": True}},
        }) + ";\n",
        encoding="utf-8",
    )
    (omp_proj / ".autopilot" / "PROGRESS.md").write_text("## Следующий шаг\nM2\n", encoding="utf-8")
    git(omp_proj, "add", "-A")
    git(omp_proj, "commit", "-q", "-m", program.LANDING_SUBJECT)

    # 1. Без внешней политики/verify -> fallback на штатный gate.py (passed)
    data = program.load(omp_proj)
    stage = data["stages"][0]
    verdict_fb = program.evaluate(omp_proj, data, stage, with_gate=True)
    assert verdict_fb["verdict"] == "passed"

    # 2. С внешней политикой (OMP_PILOT_VERIFY_CMD): красный вердикт -> failed
    verify_stub = tmp_path / "verify_stub.py"
    verify_stub.write_text(
        "import json, os, sys\n"
        "mode = os.environ.get('STUB_VERIFY_MODE', 'accept')\n"
        "head = os.environ.get('STUB_VERIFY_SHA', '')\n"
        "if mode == 'accept':\n"
        "    print(json.dumps({'accepted': True, 'sha': head, 'reason': 'ok'}))\n"
        "    raise SystemExit(0)\n"
        "if mode == 'wrong_sha':\n"
        "    print(json.dumps({'accepted': True, 'sha': '0'*40, 'reason': 'stale sha'}))\n"
        "    raise SystemExit(0)\n"
        "print(json.dumps({'accepted': False, 'sha': head, 'reason': 'red verdict'}))\n"
        "raise SystemExit(1)\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("OMP_PILOT_VERIFY_CMD", str(verify_stub))
    head = program.head_commit(omp_proj)
    monkeypatch.setenv("STUB_VERIFY_SHA", head)

    monkeypatch.setenv("STUB_VERIFY_MODE", "red")
    assert program.evaluate(omp_proj, data, stage, with_gate=True)["verdict"] == "failed"

    monkeypatch.setenv("STUB_VERIFY_MODE", "wrong_sha")
    assert program.evaluate(omp_proj, data, stage, with_gate=True)["verdict"] == "failed"

    monkeypatch.setenv("STUB_VERIFY_MODE", "accept")
    assert program.evaluate(omp_proj, data, stage, with_gate=True)["verdict"] == "passed"


def test_omp_verify_empty_sha_head_and_direct_branches(omp_proj, tmp_path, monkeypatch):
    import types
    from tests.conftest import git

    kit_bin = tmp_path / "kit-home" / ".autopilot-kit" / "bin"
    kit_bin.mkdir(parents=True, exist_ok=True)
    (kit_bin / "gate.py").write_text(Path(gate.__file__).read_text(encoding="utf-8"), encoding="utf-8")

    program.cmd_start(omp_proj, "M1", adopt=False)
    started_at = program.load(omp_proj)["stages"][0]["startedAt"]
    (omp_proj / ".autopilot").mkdir(exist_ok=True)
    (omp_proj / ".autopilot" / "state.js").write_text(
        "window.STATE = " + json.dumps({
            "dir": "run-1",
            "startedAt": started_at,
            "finishedAt": started_at,
            "stages": [{"id": "s1", "status": "done"}],
            "tickets": [{"id": "01", "status": "done"}],
            "gates": {"G2": {"ok": True}, "G3": {"ok": True}, "G4": {"ok": True}},
        }) + ";\n",
        encoding="utf-8",
    )
    (omp_proj / ".autopilot" / "PROGRESS.md").write_text("## Следующий шаг\nM2\n", encoding="utf-8")
    git(omp_proj, "add", "-A")
    git(omp_proj, "commit", "-q", "-m", program.LANDING_SUBJECT)

    data = program.load(omp_proj)
    stage = data["stages"][0]
    head = program.head_commit(omp_proj)
    assert head

    # 1. OMP_PILOT_VERIFY_CMD: пустой sha, пустой head, некорректный JSON, не-dict JSON -> failed / False
    bad_cmd = tmp_path / "verify_bad_cmd.py"
    bad_cmd.write_text(
        "import json, os\n"
        "mode = os.environ.get('BAD_CMD_MODE', 'empty_sha')\n"
        "if mode == 'bad_json':\n"
        "    print('not json {')\n"
        "elif mode == 'null_json':\n"
        "    print('null')\n"
        "elif mode == 'list_json':\n"
        "    print('[]')\n"
        "elif mode == 'num_json':\n"
        "    print('42')\n"
        "elif mode == 'empty_sha':\n"
        "    print(json.dumps({'accepted': True, 'sha': '', 'reason': 'ok'}))\n"
        "else:\n"
        "    print(json.dumps({'accepted': True, 'sha': os.environ.get('HEAD_SHA', ''), 'reason': 'ok'}))\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("OMP_PILOT_VERIFY_CMD", str(bad_cmd))
    monkeypatch.setenv("HEAD_SHA", head)

    monkeypatch.setenv("BAD_CMD_MODE", "empty_sha")
    assert program.evaluate(omp_proj, data, stage, with_gate=True)["verdict"] == "failed"

    monkeypatch.setenv("BAD_CMD_MODE", "bad_json")
    assert program.evaluate(omp_proj, data, stage, with_gate=True)["verdict"] == "failed"

    for non_dict_mode in ("null_json", "list_json", "num_json"):
        monkeypatch.setenv("BAD_CMD_MODE", non_dict_mode)
        ok_nd, msg_nd = program.verify_omp_stage(omp_proj, data, stage)
        assert ok_nd is False
        assert msg_nd
        assert program.evaluate(omp_proj, data, stage, with_gate=True)["verdict"] == "failed"

    monkeypatch.setenv("BAD_CMD_MODE", "match_head")
    monkeypatch.setattr(program, "head_commit", lambda _root: "")
    ok_empty_head, _ = program.verify_omp_stage(omp_proj, data, stage)
    assert ok_empty_head is False

    # 2. Прямая ветка (без OMP_PILOT_VERIFY_CMD, с OMP_PILOT_VERIFY=1)
    monkeypatch.delenv("OMP_PILOT_VERIFY_CMD", raising=False)
    monkeypatch.setenv("OMP_PILOT_VERIFY", "1")
    monkeypatch.setattr(program, "head_commit", lambda _root: head)

    # 2a. ImportError -> False / failed
    monkeypatch.setitem(sys.modules, "omp_pilot.verify.verdict", None)
    assert program.evaluate(omp_proj, data, stage, with_gate=True)["verdict"] == "failed"

    # 2b. Подменённый модуль omp_pilot.verify.verdict
    class _VerdictError(RuntimeError):
        pass

    show_resp: dict = {"accepted": False, "verdict": None}
    run_resp: dict = {"accepted": False, "sha": head, "reason": "not run"}
    run_calls: list[str] = []

    def _fake_show(root_arg, prog, sid, att, *, project=None, root=None):
        return dict(show_resp)

    def _fake_run(root_arg, prog, sid, att, *, project=None, attempt_dir=None, root=None):
        run_calls.append(sid)
        return dict(run_resp)

    fake_verdict_mod = types.ModuleType("omp_pilot.verify.verdict")
    fake_verdict_mod.VerdictError = _VerdictError
    fake_verdict_mod.verify_show = _fake_show
    fake_verdict_mod.verify_run = _fake_run
    fake_verify_pkg = types.ModuleType("omp_pilot.verify")
    fake_verify_pkg.verdict = fake_verdict_mod
    fake_omp_pkg = types.ModuleType("omp_pilot")
    fake_omp_pkg.verify = fake_verify_pkg
    monkeypatch.setitem(sys.modules, "omp_pilot", fake_omp_pkg)
    monkeypatch.setitem(sys.modules, "omp_pilot.verify", fake_verify_pkg)
    monkeypatch.setitem(sys.modules, "omp_pilot.verify.verdict", fake_verdict_mod)

    # verify_show: пустой sha при accepted=True (в том числе без ключа verdict) -> False (без перехода в verify_run)
    show_resp = {"accepted": True, "sha": "", "reason": "empty sha"}
    assert program.verify_omp_stage(omp_proj, data, stage)[0] is False
    assert run_calls == []

    # verify_show: красный вердикт -> False (без перехода в verify_run)
    show_resp = {"accepted": False, "sha": head, "verdict": {"accepted": False}, "reason": "red"}
    assert program.verify_omp_stage(omp_proj, data, stage)[0] is False
    assert run_calls == []

    # verify_show: пустой head при accepted=True -> False
    show_resp = {"accepted": True, "sha": head, "verdict": {"accepted": True}, "reason": "ok"}
    monkeypatch.setattr(program, "head_commit", lambda _root: "")
    assert program.verify_omp_stage(omp_proj, data, stage)[0] is False
    monkeypatch.setattr(program, "head_commit", lambda _root: head)

    # verify_show: валидный принятый вердикт -> True
    assert program.verify_omp_stage(omp_proj, data, stage)[0] is True
    assert run_calls == []

    # verify_show: нет вердикта (verdict=None) -> переход в verify_run
    show_resp = {"accepted": False, "verdict": None, "reason": "no verdict"}
    run_resp = {"accepted": True, "sha": "", "reason": "empty sha"}
    assert program.verify_omp_stage(omp_proj, data, stage)[0] is False
    assert len(run_calls) == 1

    run_resp = {"accepted": True, "sha": head, "reason": "ok"}
    monkeypatch.setattr(program, "head_commit", lambda _root: "")
    assert program.verify_omp_stage(omp_proj, data, stage)[0] is False
    monkeypatch.setattr(program, "head_commit", lambda _root: head)

    assert program.evaluate(omp_proj, data, stage, with_gate=True)["verdict"] == "passed"
    assert len(run_calls) == 3


def test_omp_gate_bridge_counter_stop_hook_active_false(tmp_path):
    from kit import omp_gate_bridge

    bridge_script = Path(omp_gate_bridge.__file__)
    proj = tmp_path / "proj-bridge-false"
    _configure_gate(proj, [_py_cmd("print('red'); raise SystemExit(1)", tmp_path, "red.py")])
    (proj / ".autopilot-kit" / "gate.py").write_text(Path(gate.__file__).read_text(encoding="utf-8"), encoding="utf-8")

    attempt_dir = tmp_path / "attempt-1"
    attempt_dir.mkdir(parents=True, exist_ok=True)
    (attempt_dir / "state.json").write_text(json.dumps({"state": "running"}), encoding="utf-8")

    pilot_root = tmp_path / "pilot"
    env = {**os.environ, "OMP_PILOT_ROOT": str(pilot_root)}

    def _invoke():
        return subprocess.run(
            [
                sys.executable,
                str(bridge_script),
                "--cwd",
                str(proj),
                "--session-id",
                "sess-false",
                "--program",
                "prog-f",
                "--stage",
                "S1",
                "--attempt",
                "1",
                "--attempt-dir",
                str(attempt_dir),
                "--stop-hook-active",
                "false",
                "--json",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
        )

    # 1-й провал -> block
    r1 = _invoke()
    assert r1.returncode == 0
    assert json.loads(r1.stdout)["decision"] == "block"

    # 2-й провал с --stop-hook-active false -> loop-release (LOOP_LIMIT=2)
    r2 = _invoke()
    assert r2.returncode == 0
    assert json.loads(r2.stdout) == {}

    # 3-й провал с --stop-hook-active false -> rework-limit-blocked (DEFAULT_REWORK_LIMIT=3)
    r3 = _invoke()
    assert r3.returncode == 0
    assert json.loads(r3.stdout) == {}

    log_rows = [
        json.loads(line)
        for line in (pilot_root / "logs" / "omp-gate.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert [row["status"] for row in log_rows] == ["block", "loop-release", "rework-limit-blocked"]
    att_state = json.loads((attempt_dir / "state.json").read_text(encoding="utf-8"))
    assert att_state["state"] == "blocked"
    assert att_state["blockedByGate"] is True


def test_omp_watch_notify_flag(omp_proj, fake_omp, tmp_path, monkeypatch, capsys):
    import types

    monkeypatch.setenv("AUTOPILOT_KIT_NO_SERVE", "1")
    program.register_program(omp_proj, "ОМП пилот")
    program.cmd_start(omp_proj, "M1", adopt=False)
    program.cmd_omp_run(omp_proj, "M1")
    _wait_omp_exit(omp_proj, "M1")

    att_dir = omp_proj / program.load(omp_proj)["stages"][0]["omp"]["attempts"][0]["attemptDir"]
    state_path = att_dir / "state.json"
    base_state = json.loads(state_path.read_text(encoding="utf-8"))
    state_path.write_text(
        json.dumps({**base_state, "state": "waiting_owner", "reason": "нужно решение владельца", "isSettled": True}),
        encoding="utf-8",
    )

    sent: list[dict] = []
    fake_notify = types.ModuleType("omp_pilot.notify")

    def _fake_build(event, stage_id, reason, program_id=""):
        return {
            "title": f"OMP [{stage_id}] {event}",
            "body": f"{stage_id}: {reason}",
            "stage_id": stage_id,
            "event": event,
            "program_id": program_id,
        }

    def _fake_send(title, body, *, stage_id="", event="", dry_run=False, runner=None, timeout=15.0):
        sent.append({"title": title, "body": body, "stage_id": stage_id, "event": event})
        return types.SimpleNamespace(delivered=True, method="winrt-toast", stage_id=stage_id, event=event, returncode=0, error=None)

    fake_notify.build_notification_payload = _fake_build
    fake_notify.send_windows_notification = _fake_send
    monkeypatch.setitem(sys.modules, "omp_pilot.notify", fake_notify)

    # Без --notify уведомления не отправляются
    res_quiet = program.cmd_watch()
    assert any(r.get("action") == "notify_owner" for r in res_quiet)
    assert sent == []

    # Сброс памяти сторожа, чтобы notify_owner сработал снова на новом проходе с --notify
    program.watch_memory_path().unlink(missing_ok=True)
    assert program.main(["watch", "--notify", "--json"]) == 0
    out_rows = json.loads(capsys.readouterr().out)
    assert any(r.get("action") == "notify_owner" and r.get("stage") == "M1" for r in out_rows)
    assert len(sent) == 1
    assert sent[0]["stage_id"] == "M1"
    assert sent[0]["event"] == "waiting_owner"
    assert any(r.get("notified") is True for r in out_rows)

    # Ошибка отправки уведомления не роняет watch --notify
    def _boom_send(*args, **kwargs):
        raise RuntimeError("toast error")

    fake_notify.send_windows_notification = _boom_send
    program.watch_memory_path().unlink(missing_ok=True)
    res_err = program.cmd_watch(notify=True)
    row_err = next(r for r in res_err if r.get("action") == "notify_owner")
    assert row_err["notified"] is False
    assert "toast error" in row_err["notifyError"]

    # ImportError на omp_pilot.notify -> subprocess fallback `python -m omp_pilot.notify`
    monkeypatch.setitem(sys.modules, "omp_pilot.notify", None)
    sub_calls: list[list[str]] = []

    def _fake_sub_run(cmd, **kwargs):
        sub_calls.append(list(cmd))
        return types.SimpleNamespace(returncode=0, stdout="{}", stderr="")

    monkeypatch.setattr(program.subprocess, "run", _fake_sub_run)
    program.watch_memory_path().unlink(missing_ok=True)
    res_fb = program.cmd_watch(notify=True)
    assert any(r.get("notified") is True for r in res_fb)
    assert len(sub_calls) == 1
    assert "omp_pilot.notify" in sub_calls[0]
    assert "--stage" in sub_calls[0] and "M1" in sub_calls[0]


def test_omp_watch_notify_fallback_real_subprocess_foreign_root(omp_proj, fake_omp, tmp_path, monkeypatch):
    """Реальный subprocess fallback `python -m omp_pilot.notify` без подмены subprocess.run для стороннего root_dir."""
    monkeypatch.setenv("AUTOPILOT_KIT_NO_SERVE", "1")
    program.register_program(omp_proj, "ОМП пилот fallback")
    program.cmd_start(omp_proj, "M1", adopt=False)
    program.cmd_omp_run(omp_proj, "M1")
    _wait_omp_exit(omp_proj, "M1")

    att_dir = omp_proj / program.load(omp_proj)["stages"][0]["omp"]["attempts"][0]["attemptDir"]
    state_path = att_dir / "state.json"
    base_state = json.loads(state_path.read_text(encoding="utf-8"))
    state_path.write_text(
        json.dumps({**base_state, "state": "waiting_owner", "reason": "нужно решение владельца", "isSettled": True}),
        encoding="utf-8",
    )

    # Сторонний root_dir (`omp_proj`) не содержит `omp_pilot/notify.py`
    assert not (omp_proj / "omp_pilot" / "notify.py").exists()

    notify_repo = tmp_path / "external_omp_repo"
    pkg_dir = notify_repo / "omp_pilot"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    marker_file = tmp_path / "notify_marker.json"
    (pkg_dir / "notify.py").write_text(
        "import json, os, sys\n"
        "from pathlib import Path\n"
        f"Path({repr(str(marker_file))}).write_text(json.dumps({{'argv': sys.argv[1:], 'pp': os.environ.get('PYTHONPATH', '')}}), encoding='utf-8')\n"
        "print(json.dumps({'delivered': True}))\n",
        encoding="utf-8",
    )

    monkeypatch.delenv("PYTHONPATH", raising=False)
    monkeypatch.setenv("OMP_PILOT_REPO", str(notify_repo))
    monkeypatch.setitem(sys.modules, "omp_pilot.notify", None)
    program.watch_memory_path().unlink(missing_ok=True)

    res = program.cmd_watch(notify=True)
    row = next(r for r in res if r.get("action") == "notify_owner")
    assert row.get("notified") is True, row
    assert marker_file.is_file()
    marker = json.loads(marker_file.read_text(encoding="utf-8"))
    assert "--stage" in marker["argv"] and "M1" in marker["argv"]
    assert str(notify_repo) in marker["pp"]
