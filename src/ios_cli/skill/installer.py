"""Multi-target SKILL.md installer with atomic writes, symlink safety, and --dry-run."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Any, Optional

from ios_cli.models import ExitCode, IosCliError

SKILL_SOURCE_PATH = Path(__file__).with_name("SKILL.md")
SKILL_NAME = "ios-cli"

AGENT_TARGETS: dict[str, tuple[str, ...]] = {
    "claude": (".claude", "skills", SKILL_NAME),
    "codex": (".codex", "skills", SKILL_NAME),
    "agents": (".agents", "skills", SKILL_NAME),
    "gemini": (".gemini", "config", "skills", SKILL_NAME),
}

TARGET_ALIASES: dict[str, str] = {
    "agy": "gemini",
}


def read_skill_markdown() -> str:
    return SKILL_SOURCE_PATH.read_text(encoding="utf-8")


def default_canonical_dir(home: Optional[Path] = None) -> Path:
    base = home or Path.home()
    return base / ".local" / "share" / "ios-cli" / "skills" / SKILL_NAME


def _validate_safe_dir_path(raw_path: Path) -> Path:
    raw_str = str(raw_path)
    if "\x00" in raw_str:
        raise IosCliError(ExitCode.SECURITY_BLOCKED, "INVALID_SKILL_PATH", "Skill path contains NUL byte.")
    if ".." in raw_path.parts:
        raise IosCliError(
            ExitCode.SECURITY_BLOCKED,
            "PATH_TRAVERSAL_BLOCKED",
            f"Path traversal ('..') is not allowed in skill path: {raw_path}",
        )
    return raw_path.expanduser()


def _check_no_unsafe_symlink_ancestors(target_file: Path) -> None:
    """Reject writing through a symlinked SKILL.md file."""
    if target_file.is_symlink():
        raise IosCliError(
            ExitCode.SECURITY_BLOCKED,
            "UNSAFE_SYMLINK_TARGET",
            f"Refusing to overwrite symlinked file: {target_file}",
            hint="Remove the symlink or pass a regular directory target.",
        )


def _atomic_write_skill_file(target_dir: Path, content: str, *, dry_run: bool) -> dict[str, Any]:
    skill_file = target_dir / "SKILL.md"
    _check_no_unsafe_symlink_ancestors(skill_file)

    if skill_file.is_file():
        try:
            existing = skill_file.read_text(encoding="utf-8")
            if existing == content:
                return {"path": str(skill_file), "mode": "file", "action": "unchanged"}
        except OSError:
            pass
        action = "updated"
    else:
        action = "created"

    if dry_run:
        return {"path": str(skill_file), "mode": "file", "action": f"would_{action}"}

    target_dir.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".SKILL.", suffix=".tmp", dir=str(target_dir))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, skill_file)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return {"path": str(skill_file), "mode": "file", "action": action}


def _install_agent_target(
    link_dir: Path,
    canonical_dir: Path,
    content: str,
    *,
    copy: bool,
    force: bool,
    dry_run: bool,
) -> dict[str, Any]:
    if copy:
        if link_dir.is_symlink():
            if not force:
                raise IosCliError(
                    ExitCode.SECURITY_BLOCKED,
                    "EXISTING_SYMLINK_BLOCKED",
                    f"Target '{link_dir}' is already a symlink; pass --force to replace with a copied directory.",
                )
            if not dry_run:
                link_dir.unlink()
        res = _atomic_write_skill_file(link_dir, content, dry_run=dry_run)
        res["mode"] = "copy"
        return res

    # Symlink entire skill directory: <link_dir> -> <canonical_dir>
    if link_dir.is_symlink():
        current_target = Path(os.readlink(link_dir))
        if current_target == canonical_dir:
            return {
                "path": str(link_dir),
                "target": str(canonical_dir),
                "mode": "symlink",
                "action": "unchanged",
            }
        if not force:
            raise IosCliError(
                ExitCode.SECURITY_BLOCKED,
                "EXISTING_SYMLINK_BLOCKED",
                f"Symlink '{link_dir}' points to '{current_target}' instead of '{canonical_dir}'.",
                hint="Pass --force to update the symlink.",
            )
        if dry_run:
            return {
                "path": str(link_dir),
                "target": str(canonical_dir),
                "mode": "symlink",
                "action": "would_updated",
            }
        link_dir.unlink()
        os.symlink(canonical_dir, link_dir)
        return {
            "path": str(link_dir),
            "target": str(canonical_dir),
            "mode": "symlink",
            "action": "updated",
        }

    if link_dir.exists():
        if not force:
            raise IosCliError(
                ExitCode.SECURITY_BLOCKED,
                "EXISTING_DIR_BLOCKED",
                f"Refusing to replace existing real directory/file at '{link_dir}' without --force.",
                hint="Pass --copy to write SKILL.md into the directory, or --force to replace it.",
            )
        if dry_run:
            return {
                "path": str(link_dir),
                "target": str(canonical_dir),
                "mode": "symlink",
                "action": "would_replaced",
            }
        if link_dir.is_dir():
            import shutil

            shutil.rmtree(link_dir)
        else:
            link_dir.unlink()
        os.symlink(canonical_dir, link_dir)
        return {
            "path": str(link_dir),
            "target": str(canonical_dir),
            "mode": "symlink",
            "action": "replaced",
        }

    if dry_run:
        return {
            "path": str(link_dir),
            "target": str(canonical_dir),
            "mode": "symlink",
            "action": "would_created",
        }

    link_dir.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(canonical_dir, link_dir)
    return {
        "path": str(link_dir),
        "target": str(canonical_dir),
        "mode": "symlink",
        "action": "created",
    }


def install_skills(
    *,
    target: str = "all",
    canonical_dir: Optional[Path] = None,
    custom_dirs: Optional[list[Path]] = None,
    copy: bool = False,
    force: bool = False,
    dry_run: bool = False,
    home: Optional[Path] = None,
) -> dict[str, Any]:
    """Install bundled SKILL.md to canonical dir, agent targets, and optional custom --dir paths."""
    base_home = home or Path.home()
    norm_target = TARGET_ALIASES.get(target.lower(), target.lower())
    valid_targets = {"all", "canonical", *AGENT_TARGETS.keys()}
    if norm_target not in valid_targets:
        raise IosCliError(
            ExitCode.VALIDATION_ERROR,
            "INVALID_SKILL_TARGET",
            f"Unknown skill target '{target}'. Valid targets: {', '.join(sorted(valid_targets))} (alias: agy).",
        )

    eff_canonical = _validate_safe_dir_path(canonical_dir) if canonical_dir else default_canonical_dir(base_home)
    content = read_skill_markdown()
    results: list[dict[str, Any]] = []

    needs_canonical = norm_target in ("all", "canonical") or (not copy and norm_target in AGENT_TARGETS)
    if needs_canonical:
        canonical_res = _atomic_write_skill_file(eff_canonical, content, dry_run=dry_run)
        canonical_res["name"] = "canonical"
        results.append(canonical_res)

    selected_agents: list[str] = []
    if norm_target == "all":
        selected_agents = list(AGENT_TARGETS.keys())
    elif norm_target in AGENT_TARGETS:
        selected_agents = [norm_target]

    for agent_name in selected_agents:
        rel_parts = AGENT_TARGETS[agent_name]
        link_dir = base_home.joinpath(*rel_parts)
        res = _install_agent_target(
            link_dir,
            eff_canonical,
            content,
            copy=copy,
            force=force,
            dry_run=dry_run,
        )
        res["name"] = agent_name
        results.append(res)

    for raw_custom in custom_dirs or []:
        safe_dir = _validate_safe_dir_path(raw_custom)
        if safe_dir.is_symlink():
            raise IosCliError(
                ExitCode.SECURITY_BLOCKED,
                "UNSAFE_SYMLINK_TARGET",
                f"Refusing to write into symlinked custom directory: {safe_dir}",
            )
        res = _atomic_write_skill_file(safe_dir, content, dry_run=dry_run)
        res["name"] = "custom"
        results.append(res)

    return {
        "dry_run": dry_run,
        "canonical_dir": str(eff_canonical),
        "copy": copy,
        "force": force,
        "targets": results,
    }
