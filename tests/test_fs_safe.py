"""Regression and unit tests for deterministic path, vault, and FS safety (Sektion 2)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from forge.config import ForgeConfig
from forge.fs_safe import (
    PathSafetyError,
    assert_contained,
    assert_no_overlap,
    reject_symlinks_in_tree,
    safe_copytree,
    safe_replace_tree,
    safe_rmtree,
    validate_single_segment,
)
from forge.sync import CloudExporter, LockfileManager, WorkspaceSyncer
from forge.units.manager import UnitManager


def test_fs_safe_primitives(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert validate_single_segment("my-skill") == "my-skill"
    for bad in ("", ".", "..", "a/b", "a\\b", "C:foo", "x\x00y"):
        with pytest.raises(PathSafetyError):
            validate_single_segment(bad)

    root = tmp_path / "root"
    child = root / "sub"
    child.mkdir(parents=True)
    assert assert_contained(child, root) == child.resolve()
    with pytest.raises(PathSafetyError):
        assert_contained(root, root, allow_equal=False)
    with pytest.raises(PathSafetyError):
        assert_contained(tmp_path / "outside", root)

    with pytest.raises(PathSafetyError):
        assert_no_overlap(root, child)
    with pytest.raises(PathSafetyError):
        assert_no_overlap(child, root)

    secret = child / "secret.txt"
    secret.write_text("x", encoding="utf-8", newline="\n")
    orig_is_symlink = Path.is_symlink
    monkeypatch.setattr(
        Path,
        "is_symlink",
        lambda self: True if self.name == "secret.txt" else orig_is_symlink(self),
    )
    with pytest.raises(PathSafetyError):
        reject_symlinks_in_tree(root)
    monkeypatch.undo()

    dst = tmp_path / "copied"
    safe_copytree(root, dst, allowed_dst_root=tmp_path)
    assert (dst / "sub" / "secret.txt").is_file()

    (root / "sub" / "new.txt").write_text("y", encoding="utf-8", newline="\n")
    safe_replace_tree(root, dst, allowed_dst_root=tmp_path)
    assert (dst / "sub" / "new.txt").is_file()

    safe_rmtree(dst, allowed_root=tmp_path)
    assert not dst.exists()


def _make_minimal_unit(unit_root: Path, domain: str = "demo-unit") -> None:
    (unit_root / "corpus").mkdir(parents=True, exist_ok=True)
    skill_dir = unit_root / "skills" / f"{domain}-skill"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        f"---\nname: {domain}-skill\ndescription: Use when testing. Do not use otherwise.\n---\n",
        encoding="utf-8",
        newline="\n",
    )
    (unit_root / "unit.yaml").write_text(
        f"domain: {domain}\nversion: '1.0.0'\nprofile: core-minimal\ncorpus_dir: corpus\n",
        encoding="utf-8",
        newline="\n",
    )


def test_d01_unit_install_self_delete_blocked(tmp_path: Path) -> None:
    cfg = ForgeConfig(root=tmp_path, home_dir=tmp_path / "home")
    udir = cfg.units_dir / "demo-unit"
    _make_minimal_unit(udir, "demo-unit")

    with pytest.raises(PathSafetyError):
        UnitManager(cfg).install_unit(str(udir))
    assert (udir / "unit.yaml").is_file()


def test_d02_unit_corpus_dir_traversal_blocked(tmp_path: Path) -> None:
    cfg = ForgeConfig(root=tmp_path, home_dir=tmp_path / "home")
    src_unit = tmp_path / "src-unit"
    _make_minimal_unit(src_unit, "evil-unit")
    (src_unit / "unit.yaml").write_text(
        "domain: evil-unit\nversion: '1.0.0'\nprofile: core-minimal\ncorpus_dir: ../../outside\n",
        encoding="utf-8",
        newline="\n",
    )
    with pytest.raises(PathSafetyError):
        UnitManager(cfg).install_unit(str(src_unit))


def test_d03_lockfile_rollback_containment(tmp_path: Path) -> None:
    cfg = ForgeConfig(root=tmp_path)
    outside = tmp_path.parent / f"outside-{tmp_path.name}"
    outside.mkdir(parents=True, exist_ok=True)
    marker = outside / "keep.txt"
    marker.write_text("do-not-delete", encoding="utf-8", newline="\n")

    snap = tmp_path / ".agents" / "state" / "snapshots" / "x" / "0.1.0-deadbeef"
    snap.mkdir(parents=True)
    (snap / "SKILL.md").write_text("---\nname: x\ndescription: d\n---\n", encoding="utf-8")

    lock_data = {
        "skills": {
            f"../{outside.name}": {
                "name": "x",
                "path": f"../{outside.name}",
                "version": "0.1.1",
                "sha256": "new",
                "history": [
                    {
                        "version": "0.1.0",
                        "sha256": "old",
                        "status": "promoted",
                        "snapshot_dir": str(snap),
                    }
                ],
            }
        }
    }
    cfg.lockfile_path.write_text(json.dumps(lock_data), encoding="utf-8", newline="\n")
    with pytest.raises(PathSafetyError):
        LockfileManager(cfg).rollback("x")
    assert marker.is_file()


def test_d12_unit_dir_resolves_home_library_units(tmp_path: Path) -> None:
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    home = tmp_path / "home"
    installed = home / "library" / "units" / "vault-unit"
    _make_minimal_unit(installed, "vault-unit")

    cfg = ForgeConfig(root=checkout, home_dir=home)
    resolved = UnitManager(cfg).unit_dir("vault-unit", writable=False)
    assert resolved == installed


def test_d13_sync_self_target_and_profile_traversal_blocked(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    (tmp_path / "src" / "forge").mkdir(parents=True)
    (tmp_path / "src" / "forge" / "__init__.py").write_text("", encoding="utf-8")
    cfg = ForgeConfig(root=tmp_path, home_dir=tmp_path / "home")
    cfg.profiles_dir.mkdir(parents=True, exist_ok=True)
    (cfg.profiles_dir / "bad.yaml").write_text(
        "name: bad\nskills:\n  - ../evil\ninclude_hooks: false\n",
        encoding="utf-8",
        newline="\n",
    )

    syncer = WorkspaceSyncer(cfg)
    with pytest.raises(PathSafetyError):
        syncer.sync("core-minimal", tmp_path)
    with pytest.raises(PathSafetyError):
        syncer.sync("core-minimal", cfg.home_dir)
    with pytest.raises(PathSafetyError):
        syncer.sync("bad", tmp_path / "target-ws")


def test_cloud_obsidian_traversal_and_non_git_push_blocked(tmp_path: Path) -> None:
    cfg = ForgeConfig(root=tmp_path)
    cfg.lockfile_path.write_text(
        json.dumps(
            {
                "skills": {
                    "library/skills/s": {
                        "name": "../../evil",
                        "path": "library/skills/s",
                        "version": "0.1.0",
                        "sha256": "abc",
                    }
                }
            }
        ),
        encoding="utf-8",
        newline="\n",
    )
    exporter = CloudExporter(cfg)
    with pytest.raises(PathSafetyError):
        exporter.export_obsidian(dry_run=True)

    with pytest.raises(RuntimeError):
        exporter.prepare_github_push(dry_run=True)
