"""Stage 5 SemVer & SHA-256 lockfile manager (`skills-lock.json`)."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from forge.config import ForgeConfig, estimate_tokens, write_json_utf8_lf
from forge.fs_safe import assert_contained, safe_copytree, safe_replace_tree


class SkillVersionOutcome(BaseModel):
    """MOV-Evol version-level benefit-vs.-harm outcome and snapshot reference."""

    version: str
    sha256: str
    recorded_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())
    pass_pow_3: float | None = None
    value_score: float | None = None
    benefit_delta: float | None = None
    harm_count: int = 0
    status: Literal["promoted", "superseded", "rolled_back", "harmful"] = "promoted"
    snapshot_dir: str = ""


class LockedSkillEntry(BaseModel):
    """Tracked skill metadata and cryptographic SHA-256 hash."""

    name: str
    path: str
    version: str = "0.1.0"
    sha256: str
    source_url: str = "local"
    last_benchmarked: str = ""
    pass_pow_3: float | None = None
    value_score: float | None = None
    token_estimate: int = 0
    status: Literal["active", "canary", "deprecated"] = "active"
    harm_flagged: bool = False
    history: list[SkillVersionOutcome] = Field(default_factory=list)


class SkillsLockfile(BaseModel):
    """Top-level `skills-lock.json` document."""

    lockfile_version: str = "1.0"
    updated_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())
    skills: dict[str, LockedSkillEntry] = Field(default_factory=dict)


class LockVerifyResult(BaseModel):
    """Verification result comparing disk state against `skills-lock.json`."""

    valid: bool
    mismatches: list[str] = Field(default_factory=list)
    untracked: list[str] = Field(default_factory=list)
    missing: list[str] = Field(default_factory=list)


def compute_skill_sha256(skill_dir: Path) -> str:
    """Compute deterministic SHA-256 over all files inside `skill_dir`."""
    h = hashlib.sha256()
    for path in sorted(skill_dir.rglob("*")):
        if not path.is_file():
            continue
        if "__pycache__" in path.parts or path.name == ".DS_Store" or path.suffix == ".pyc":
            continue
        rel = path.relative_to(skill_dir).as_posix()
        h.update(rel.encode())
        h.update(b"\x00")
        h.update(path.read_bytes())
        h.update(b"\x00")
    return h.hexdigest()


def _bump_patch(semver: str) -> str:
    parts = semver.split(".")
    if len(parts) == 3 and all(p.isdigit() for p in parts):
        return f"{parts[0]}.{parts[1]}.{int(parts[2]) + 1}"
    return "0.1.1"


def _discover_skill_dirs(config: ForgeConfig) -> list[tuple[str, Path]]:
    found: list[tuple[str, Path]] = []
    for loc, base in (("active", config.agents_skills_dir), ("library", config.library_skills_dir)):
        if not base.exists():
            continue
        for d in sorted(base.iterdir()):
            if d.is_dir() and (d / "SKILL.md").exists():
                found.append((loc, d))
    return found


def _create_skill_snapshot(
    config: ForgeConfig,
    skill_name: str,
    version: str,
    sha256: str,
    sdir: Path,
) -> Path:
    snap_dir = config.state_dir / "snapshots" / skill_name / f"{version}-{sha256[:8]}"
    if not snap_dir.exists():
        safe_copytree(sdir, snap_dir, allowed_dst_root=config.state_dir, reject_symlinks=True)
    return snap_dir


def _count_post_update_harm(config: ForgeConfig, skill_name: str, since_iso: str) -> int:
    mpath = config.state_dir / "metrics.jsonl"
    if not mpath.is_file():
        return 0
    harm = 0
    low_name = skill_name.lower()
    for ln in mpath.read_text(encoding="utf-8", errors="replace").splitlines():
        if not ln.strip():
            continue
        try:
            rec = json.loads(ln)
        except json.JSONDecodeError:
            continue
        ts = str(rec.get("timestamp") or "")
        if since_iso and ts and ts < since_iso:
            continue
        if not rec.get("error"):
            continue
        hay = " ".join(
            str(rec.get(k) or "") for k in ("skill_name", "skill_loaded", "target")
        ).lower()
        if low_name in hay:
            harm += 1
    return harm


class LockfileManager:
    """Generates, verifies, tracks benefit-vs.-harm, and rolls back `skills-lock.json`."""

    def __init__(self, config: ForgeConfig) -> None:
        self.config = config

    def update(self) -> SkillsLockfile:
        """Scan active & library skills, preserve/bump SemVer, and write `skills-lock.json`."""
        existing = self._load_existing()
        entries: dict[str, LockedSkillEntry] = {}

        for loc, sdir in _discover_skill_dirs(self.config):
            rel_path = sdir.relative_to(self.config.root).as_posix()
            digest = compute_skill_sha256(sdir)
            skill_text = (sdir / "SKILL.md").read_text(encoding="utf-8", errors="replace")
            tok_est = estimate_tokens(skill_text)

            source_url = "local"
            meta_file = sdir / "DISCOVERY_META.json"
            if meta_file.exists():
                try:
                    source_url = str(
                        json.loads(meta_file.read_text("utf-8")).get("source_url", "local")
                    )
                except json.JSONDecodeError:
                    pass

            last_bench = ""
            pass_pow_3: float | None = None
            v_score: float | None = None
            bench_file = sdir / "BENCHMARK.json"
            if bench_file.exists():
                try:
                    bdata = json.loads(bench_file.read_text("utf-8"))
                    last_bench = str(bdata.get("created_at") or "")
                    arm = (bdata.get("arms") or {}).get("underdog") or (
                        bdata.get("arms") or {}
                    ).get("hype")
                    if isinstance(arm, dict):
                        pass_pow_3 = arm.get("pass_pow_k")
                        v_score = arm.get("value_score")
                except json.JSONDecodeError:
                    pass

            prev = existing.skills.get(rel_path)
            version = "0.1.0"
            status: Literal["active", "canary", "deprecated"] = (
                "active" if loc == "active" else "canary"
            )
            history: list[SkillVersionOutcome] = []
            benefit_delta: float | None = None
            harm_count = 0
            harm_flagged = False

            if prev is not None:
                history = [h.model_copy() for h in prev.history]
                status = prev.status
                if prev.sha256 == digest:
                    version = prev.version
                    harm_flagged = prev.harm_flagged
                else:
                    version = _bump_patch(prev.version)
                    if v_score is not None and prev.value_score is not None:
                        benefit_delta = round(v_score - prev.value_score, 4)
                    elif pass_pow_3 is not None and prev.pass_pow_3 is not None:
                        benefit_delta = round(pass_pow_3 - prev.pass_pow_3, 4)
                    since = history[-1].recorded_at if history else ""
                    harm_count = _count_post_update_harm(self.config, sdir.name, since)
                    harm_flagged = (
                        (benefit_delta is not None and benefit_delta < -0.05)
                        or harm_count >= 2
                    )
                    if history:
                        history[-1] = history[-1].model_copy(
                            update={"status": "harmful" if harm_flagged else "superseded"}
                        )

            snap_path = _create_skill_snapshot(self.config, sdir.name, version, digest, sdir)
            if not history or history[-1].sha256 != digest:
                history.append(
                    SkillVersionOutcome(
                        version=version,
                        sha256=digest,
                        pass_pow_3=pass_pow_3,
                        value_score=v_score,
                        benefit_delta=benefit_delta,
                        harm_count=harm_count,
                        status="harmful" if harm_flagged else "promoted",
                        snapshot_dir=str(snap_path),
                    )
                )

            entries[rel_path] = LockedSkillEntry(
                name=sdir.name,
                path=rel_path,
                version=version,
                sha256=digest,
                source_url=source_url,
                last_benchmarked=last_bench,
                pass_pow_3=pass_pow_3,
                value_score=v_score,
                token_estimate=tok_est,
                status=status,
                harm_flagged=harm_flagged,
                history=history[-20:],
            )

        lockfile = SkillsLockfile(skills=entries)
        write_json_utf8_lf(self.config.lockfile_path, lockfile.model_dump())
        return lockfile

    def verify(self) -> LockVerifyResult:
        """Verify disk skills match `skills-lock.json` without untracked modifications."""
        if not self.config.lockfile_path.exists():
            return LockVerifyResult(valid=False, missing=["skills-lock.json missing"])

        lockfile = self._load_existing()
        disk_dirs = {
            sdir.relative_to(self.config.root).as_posix(): sdir
            for _, sdir in _discover_skill_dirs(self.config)
        }

        mismatches: list[str] = []
        missing: list[str] = []
        untracked: list[str] = []

        for rel_path, entry in lockfile.skills.items():
            sdir = disk_dirs.get(rel_path)
            if sdir is None:
                missing.append(rel_path)
                continue
            current_sha = compute_skill_sha256(sdir)
            if current_sha != entry.sha256:
                mismatches.append(rel_path)

        for rel_path in disk_dirs:
            if rel_path not in lockfile.skills:
                untracked.append(rel_path)

        valid = not mismatches and not missing and not untracked
        return LockVerifyResult(
            valid=valid,
            mismatches=mismatches,
            untracked=untracked,
            missing=missing,
        )

    def rollback(self, skill_name: str, to_version: str = "") -> LockedSkillEntry:
        """Restore a skill from its latest healthy (or requested) snapshot in `skills-lock.json`."""
        lockfile = self._load_existing()
        target_key = ""
        for rel_path, entry in lockfile.skills.items():
            if entry.name.lower() == skill_name.strip().lower() or rel_path == skill_name:
                target_key = rel_path
                break
        if not target_key:
            raise FileNotFoundError(f"Skill `{skill_name}` not found in skills-lock.json")

        entry = lockfile.skills[target_key]
        candidates = [h for h in entry.history if h.sha256 != entry.sha256]
        if to_version.strip():
            candidates = [h for h in entry.history if h.version == to_version.strip()]
        else:
            candidates = [
                h for h in candidates if h.status not in {"rolled_back", "harmful"}
            ] or candidates

        chosen: SkillVersionOutcome | None = None
        for cand in reversed(candidates):
            if cand.snapshot_dir and Path(cand.snapshot_dir).is_dir():
                chosen = cand
                break
        if chosen is None:
            raise FileNotFoundError(
                f"No healthy snapshot available to roll back `{entry.name}`"
            )

        dest_dir = assert_contained(self.config.root / entry.path, self.config.root)
        snap_src = Path(chosen.snapshot_dir).resolve()
        safe_replace_tree(
            snap_src,
            dest_dir,
            allowed_dst_root=self.config.root,
            reject_symlinks=True,
        )

        restored_sha = compute_skill_sha256(dest_dir)
        if restored_sha != chosen.sha256:
            raise RuntimeError(
                f"Snapshot SHA-256 mismatch on rollback for `{entry.name}`"
            )

        new_history: list[SkillVersionOutcome] = []
        for h in entry.history:
            if h.sha256 == entry.sha256 and h.version == entry.version:
                new_history.append(h.model_copy(update={"status": "rolled_back"}))
            elif h.sha256 == chosen.sha256 and h.version == chosen.version:
                new_history.append(h.model_copy(update={"status": "promoted"}))
            else:
                new_history.append(h)

        updated_entry = entry.model_copy(
            update={
                "version": chosen.version,
                "sha256": restored_sha,
                "harm_flagged": False,
                "history": new_history,
            }
        )
        lockfile.skills[target_key] = updated_entry
        write_json_utf8_lf(self.config.lockfile_path, lockfile.model_dump())
        return updated_entry

    def _load_existing(self) -> SkillsLockfile:
        if not self.config.lockfile_path.exists():
            return SkillsLockfile()
        try:
            data = json.loads(self.config.lockfile_path.read_text(encoding="utf-8"))
            return SkillsLockfile.model_validate(data)
        except (OSError, json.JSONDecodeError):
            return SkillsLockfile()
