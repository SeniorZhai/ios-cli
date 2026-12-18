"""Unit tests for the multi-target SKILL.md installer (tmp_path only, zero global side effects)."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from ios_cli.models import ExitCode, IosCliError
from ios_cli.skill.installer import install_skills, read_skill_markdown


def test_skill_install_dry_run_makes_no_changes(tmp_path: Path) -> None:
    res = install_skills(target="all", dry_run=True, home=tmp_path)
    assert res["dry_run"] is True
    assert len(res["targets"]) == 5  # canonical + claude, codex, agents, gemini
    assert list(tmp_path.iterdir()) == []


def test_skill_install_all_creates_canonical_and_directory_symlinks(tmp_path: Path) -> None:
    res = install_skills(target="all", home=tmp_path)
    canonical_dir = Path(res["canonical_dir"])
    skill_file = canonical_dir / "SKILL.md"

    assert skill_file.is_file()
    assert skill_file.read_text(encoding="utf-8") == read_skill_markdown()
    assert stat.S_IMODE(skill_file.stat().st_mode) == 0o644

    for rel in (
        ".claude/skills/ios-cli",
        ".codex/skills/ios-cli",
        ".agents/skills/ios-cli",
        ".gemini/config/skills/ios-cli",
    ):
        link = tmp_path / rel
        assert link.is_symlink()
        assert Path(os.readlink(link)) == canonical_dir

    # Second run is idempotent
    res2 = install_skills(target="all", home=tmp_path)
    assert all(t["action"] == "unchanged" for t in res2["targets"])


def test_skill_install_copy_custom_dir_and_agy_alias(tmp_path: Path) -> None:
    custom_dir = tmp_path / "custom-agent" / "skills" / "ios-cli"
    res = install_skills(
        target="agy",
        copy=True,
        custom_dirs=[custom_dir],
        home=tmp_path,
    )
    gemini_skill = tmp_path / ".gemini" / "config" / "skills" / "ios-cli" / "SKILL.md"
    assert gemini_skill.is_file()
    assert not gemini_skill.parent.is_symlink()
    assert (custom_dir / "SKILL.md").is_file()
    assert len(res["targets"]) == 2


def test_skill_install_refuses_unexpected_dir_without_force_and_blocks_traversal(tmp_path: Path) -> None:
    existing_dir = tmp_path / ".claude" / "skills" / "ios-cli"
    existing_dir.mkdir(parents=True)
    (existing_dir / "unrelated.txt").write_text("keep", encoding="utf-8")

    with pytest.raises(IosCliError) as exc_dir:
        install_skills(target="claude", home=tmp_path, force=False)
    assert exc_dir.value.exit_code == ExitCode.SECURITY_BLOCKED

    # Traversal blocked in --canonical-dir and --dir
    with pytest.raises(IosCliError) as exc_trav:
        install_skills(target="canonical", canonical_dir=Path("../escape"), home=tmp_path)
    assert exc_trav.value.exit_code == ExitCode.SECURITY_BLOCKED

    with pytest.raises(IosCliError) as exc_custom_trav:
        install_skills(target="canonical", custom_dirs=[Path("../escape")], home=tmp_path)
    assert exc_custom_trav.value.exit_code == ExitCode.SECURITY_BLOCKED
