"""kit uninstall: удаляет только то, что поставил kit; прежние файлы пользователя возвращает из .bak."""
import shutil
from pathlib import Path

from kit import commands, profile, render, upstream

KIT_FILES = ("upstream.lock.json", "resolved.json", "models.json", "kit_path")


def _prune_empty(path: Path) -> None:
    for folder in sorted((p for p in path.rglob("*") if p.is_dir()), key=lambda p: len(p.parts), reverse=True):
        if not any(folder.iterdir()):
            folder.rmdir()
    if path.exists() and not any(path.iterdir()):
        path.rmdir()


def _remove_autopilot(report: list[str], lock: dict | None = None) -> None:
    if not lock:
        report.append("Autopilot: нет upstream.lock.json — не трогаю")
        return
    if lock.get("vendor") == "omp":
        agent_dir = Path(lock["omp_agent_dir"]) if lock.get("omp_agent_dir") else None
        targets = upstream.omp_targets(agent_dir)
    else:
        targets = upstream.default_targets()
    for target in targets:
        if not target.exists():
            continue
        current = upstream.hash_tree(target)
        kept = []
        for rel, digest in current.items():
            if lock["files"].get(rel) == digest:
                (target / rel).unlink()
            else:
                kept.append(rel)
        _prune_empty(target)
        report.append(f"Autopilot удалён: {target}" + (f" (оставлены изменённые: {', '.join(kept)})" if kept else ""))


def _remove_own_skills(report: list[str], omp_agent_dir: Path | None = None) -> None:
    if omp_agent_dir is not None:
        skills_base = omp_agent_dir / "skills"
        for name in commands.OMP_OWN_SKILLS:
            src = commands.OWN_SKILLS_DIR / name
            target = skills_base / name
            if not target.exists() or not src.is_dir():
                continue
            if upstream.hash_tree(target) == upstream.hash_tree(src):
                shutil.rmtree(target)
                report.append(f"навык удалён: {target}")
            else:
                report.append(f"навык изменён, оставлен: {target}")
        bridge = skills_base / "autopilot-omp"
        bridge_md = bridge / "SKILL.md"
        if bridge_md.is_file() and bridge_md.read_text(encoding="utf-8") == render.OMP_BRIDGE_SKILL_MD:
            shutil.rmtree(bridge)
            report.append(f"навык удалён: {bridge}")
        elif bridge.exists():
            report.append(f"навык изменён, оставлен: {bridge}")
        return
    if not commands.OWN_SKILLS_DIR.is_dir():
        return
    for skill in sorted(p for p in commands.OWN_SKILLS_DIR.iterdir() if p.is_dir()):
        for base in (t.parent for t in upstream.default_targets()):
            target = base / skill.name
            if not target.exists():
                continue
            if upstream.hash_tree(target) == upstream.hash_tree(skill):
                shutil.rmtree(target)
                report.append(f"навык удалён: {target}")
            else:
                report.append(f"навык изменён, оставлен: {target}")


def _is_kit_file(path: Path) -> bool:
    return render.AGENT_MARKER in path.read_text(encoding="utf-8", errors="replace")


def _remove_agents(report: list[str], agents_dir: Path | None = None) -> None:
    agents = Path(agents_dir) if agents_dir is not None else render.claude_agents_dir()
    for role in profile.ROLES:
        path = agents / f"autopilot-{role}.md"
        backups = sorted(agents.glob(f"{path.name}.bak-*"))
        if path.exists() and _is_kit_file(path):
            path.unlink()
            report.append(f"агент удалён: {path}")
        elif path.exists():
            report.append(f"агент изменён, оставлен: {path}")
            continue
        for backup in [b for b in backups if _is_kit_file(b)]:
            backup.unlink()  # копии прежних версий самого kit
        own = [b for b in backups if b.exists()]
        if own and not path.exists():
            shutil.move(str(own[0]), str(path))  # самая старая копия — то, что было до kit
            report.append(f"восстановлено из копии: {path}")


def _remove_omp_extension(report: list[str], omp_agent_dir: Path) -> None:
    ext = omp_agent_dir / "extensions" / "omp-gate" / "index.ts"
    if not ext.exists():
        return
    if ext.read_text(encoding="utf-8") == render.render_omp_extension():
        ext.unlink()
        _prune_empty(omp_agent_dir / "extensions" / "omp-gate")
        report.append(f"расширение удалено: {ext}")
    else:
        report.append(f"расширение изменено, оставлено: {ext}")


def _remove_kit_home(report: list[str]) -> None:
    root = upstream.kit_home() / ".autopilot-kit"
    for name in KIT_FILES:
        if (root / name).exists():
            (root / name).unlink()
            report.append(f"удалён: {root / name}")
    for folder in ("bin", "backups", "trial"):
        if (root / folder).exists():
            shutil.rmtree(root / folder)
            report.append(f"удалена папка: {root / folder}")
    if root.exists() and not any(root.iterdir()):
        root.rmdir()
    elif root.exists():
        report.append(f"оставлено (ваши настройки): {', '.join(p.name for p in root.iterdir())} в {root}")


def uninstall() -> list[str]:
    report: list[str] = []
    lock = upstream.read_lock()
    _remove_autopilot(report, lock)
    if lock and lock.get("vendor") == "omp":
        agent_dir = Path(lock["omp_agent_dir"]) if lock.get("omp_agent_dir") else upstream.omp_agent_dir()
        stage = upstream.remove_stage_copy(agent_dir / "skills" / upstream.STAGE_NAME)
        if stage:
            report.append(stage)
        _remove_own_skills(report, omp_agent_dir=agent_dir)
        _remove_agents(report, agents_dir=agent_dir / "agents")
        _remove_omp_extension(report, agent_dir)
    else:
        stage = upstream.remove_stage_copy()
        if stage:
            report.append(stage)
        _remove_own_skills(report)
        _remove_agents(report)
    _remove_kit_home(report)
    return report


def cmd_uninstall(assume_yes: bool = False) -> int:
    if not assume_yes:
        answer = input("Удалить Autopilot, навыки kit, агентов autopilot-* и служебные файлы kit? [y/N] ")
        if answer.strip().lower() != "y":
            print("Отменено.")
            return 1
    print("\n".join(uninstall()) or "Нечего удалять.")
    return 0
