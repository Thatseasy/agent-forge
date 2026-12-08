"""Unit scaffold initialization and verified deployment sync (`forge.py unit init|sync`)."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from pydantic import BaseModel, Field

from forge.config import ForgeConfig, write_json_utf8_lf, write_text_utf8_lf
from forge.fs_safe import (
    PathSafetyError,
    assert_contained,
    assert_no_overlap,
    reject_symlinks_in_tree,
    safe_copytree,
    safe_replace_tree,
    validate_single_segment,
)
from forge.gate import GatePipeline
from forge.paths import find_forge_checkout
from forge.sanitize import assert_corpus_sanitized
from forge.sync.workspace import SyncReport, WorkspaceSyncer
from forge.units.models import UnitManifest
from forge.units.playbook import (
    TeamPlaybookRecord,
    init_unit_playbook,
    record_team_playbook,
    summarize_unit_playbook,
)
from forge.units.registry import build_cold_registry, discover_unit_roots

DOMAIN_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,48}$")


class UnitSyncReport(BaseModel):
    """Summary returned by `UnitManager.sync`."""

    domain: str
    target_dir: str
    dry_run: bool
    profile_report: SyncReport | None = None
    unit_skills: list[str] = Field(default_factory=list)
    planned_files: list[str] = Field(default_factory=list)
    gate_passed: bool = True
    playbook_synced: bool = False
    playbook_summary: str = ""
    export_targets: list[str] = Field(default_factory=lambda: [".agents"])
    overlays_applied: list[str] = Field(default_factory=list)


class InstalledUnitRecord(BaseModel):
    """Installed specialist unit record pinned with SHA-256 tree digest."""

    domain: str
    source: str
    sha256: str
    upstream_sha256: str = ""
    overlay_sha256: str = ""
    skills: list[str] = Field(default_factory=list)
    install_dir: str
    installed_at: str


class UnitInstallReport(BaseModel):
    """Summary returned by `UnitManager.install_unit`."""

    source: str
    dry_run: bool
    installed: list[InstalledUnitRecord] = Field(default_factory=list)
    lockfile_path: str


def _is_git_url(source: str) -> bool:
    clean = source.strip()
    return (
        clean.startswith(("git+", "http://", "https://", "ssh://", "git@", "file://"))
        or clean.endswith(".git")
    )


def _sha256_tree(root: Path) -> str:
    hasher = hashlib.sha256()
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        if path.name in {"GATE_REPORT.json", "BENCHMARK.json"}:
            continue
        rel = path.relative_to(root).as_posix()
        hasher.update(rel.encode("utf-8"))
        hasher.update(b"\x00")
        hasher.update(path.read_bytes())
    return hasher.hexdigest()


def _discover_unit_dirs(src_root: Path) -> list[Path]:
    if (src_root / "unit.yaml").is_file():
        return [src_root]
    found: list[Path] = []
    for base in (src_root / "library" / "units", src_root / "units"):
        if base.is_dir():
            for child in sorted(base.iterdir()):
                if child.is_dir() and (child / "unit.yaml").is_file():
                    found.append(child)
    return found


class UnitManager:
    """Initializes, validates, and deploys canonical specialist units."""

    def __init__(self, config: ForgeConfig) -> None:
        self.config = config

    def unit_dir(self, domain: str, *, writable: bool = False) -> Path:
        slug = domain.strip().lower()
        if not DOMAIN_SLUG_RE.match(slug):
            raise ValueError(
                f"Invalid domain slug {domain!r}; expected lowercase slug (2-49 chars)."
            )
        primary = self.config.units_dir / slug
        if writable:
            return primary
        if (primary / "unit.yaml").is_file():
            return primary
        home_lib = self.config.home_dir / "library" / "units" / slug
        if (home_lib / "unit.yaml").is_file():
            return home_lib
        alt_home = self.config.home_dir / "units" / slug
        if (alt_home / "unit.yaml").is_file():
            return alt_home
        bundled = self.config.assets_dir / "units" / slug
        if (bundled / "unit.yaml").is_file():
            return bundled
        return primary

    def init_unit(
        self,
        domain: str,
        *,
        description: str = "",
        profile: str = "superarchivist-boilerplate",
    ) -> Path:
        """Create canonical `library/units/<domain>/` directory structure."""
        udir = self.unit_dir(domain, writable=True)
        slug = udir.name
        (udir / "corpus").mkdir(parents=True, exist_ok=True)
        (udir / "skills").mkdir(parents=True, exist_ok=True)
        (udir / "evals").mkdir(parents=True, exist_ok=True)

        manifest_path = udir / "unit.yaml"
        if not manifest_path.exists():
            manifest = UnitManifest(
                domain=slug,
                description=description or f"Domain specialist unit for {slug}.",
                profile=profile,
                sanitized_verified=True,
                compliance_notes=[
                    "All corpus inputs must pass `forge.py sanitize` prior to tailoring or upload."
                ],
            )
            manifest.save(udir)
        else:
            manifest = UnitManifest.load(udir)

        init_unit_playbook(udir, manifest, problem_class=description)

        corpus_readme = udir / "corpus" / "README.md"
        if not corpus_readme.exists():
            write_text_utf8_lf(
                corpus_readme,
                f"# {slug} Sanitized Knowledge Corpus\n\n"
                "Place only sanitized domain materials here via `forge.py sanitize`.\n",
            )

        sources_yaml = udir / "sources.yaml"
        if not sources_yaml.exists():
            write_text_utf8_lf(
                sources_yaml,
                f"domain: {slug}\nsources: []\n",
            )
        return udir

    def sync_unit(
        self,
        domain: str,
        target_dir: Path,
        *,
        include_profile: bool = True,
        export_targets: list[str] | None = None,
        dry_run: bool = False,
    ) -> UnitSyncReport:
        """Gate-check unit skills, verify corpus hygiene, and sync into `target_dir`."""
        udir = self.unit_dir(domain)
        manifest = UnitManifest.load(udir)
        if not DOMAIN_SLUG_RE.match(manifest.domain):
            raise PathSafetyError(f"Invalid manifest domain slug: {manifest.domain!r}")
        safe_profile = validate_single_segment(manifest.profile, label="profile")

        corpus_dir = assert_contained(udir / manifest.corpus_dir, udir, allow_equal=False)
        if corpus_dir.exists():
            assert_corpus_sanitized(corpus_dir, self.config)

        resolved_target = target_dir.resolve()
        is_root_checkout = (
            resolved_target == self.config.root.resolve()
            and find_forge_checkout(self.config.root) == self.config.root.resolve()
        )
        if resolved_target == self.config.home_dir.resolve() or is_root_checkout:
            raise PathSafetyError(
                f"Refusing unit sync into active forge checkout or AGENT_FORGE_HOME "
                f"`{resolved_target}`."
            )

        skills_root = udir / "skills"
        skill_dirs = sorted(
            [p for p in skills_root.iterdir() if p.is_dir() and (p / "SKILL.md").is_file()]
        ) if skills_root.is_dir() else []

        gate = GatePipeline(self.config)
        gate_passed = True
        for sdir in skill_dirs:
            rep = gate.evaluate_skill(sdir, apply_fixes=False)
            if rep.status in {"failed_security", "failed_spec"}:
                gate_passed = False
                raise ValueError(
                    f"Unit skill `{sdir.name}` failed Stage 2 gate ({rep.status}): "
                    f"security={len(rep.security.findings)} spec={rep.spec.warnings}"
                )

        profile_report: SyncReport | None = None
        if include_profile and self.config.resolve_profile_path(safe_profile) is not None:
            profile_report = WorkspaceSyncer(self.config).sync(
                safe_profile, resolved_target, dry_run=dry_run
            )

        targets = [t.strip().lower() for t in (export_targets or [".agents"]) if t.strip()]
        if not targets:
            targets = [".agents"]

        planned: list[str] = list(profile_report.planned_files) if profile_report else []
        synced_names: list[str] = []
        overlays_applied: list[str] = []
        overlays_dir = udir / "overlays"

        for sdir in skill_dirs:
            reject_symlinks_in_tree(sdir)
            synced_names.append(sdir.name)
            overlay_file = overlays_dir / f"{sdir.name}.overlay.md"
            overlay_text = (
                overlay_file.read_text(encoding="utf-8", errors="replace").strip()
                if overlay_file.is_file()
                else ""
            )
            if overlay_text:
                overlays_applied.append(sdir.name)

            dest_skill_dir = resolved_target / ".agents" / "skills" / sdir.name
            assert_no_overlap(sdir, dest_skill_dir)
            for src_file in sorted(sdir.rglob("*")):
                if src_file.is_file() and src_file.name not in {
                    "BENCHMARK.json",
                    "GATE_REPORT.json",
                }:
                    rel = src_file.relative_to(sdir)
                    dst = dest_skill_dir / rel
                    planned.append(str(dst))
                    if not dry_run:
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        if src_file.name == "SKILL.md" and overlay_text:
                            base_txt = src_file.read_text(encoding="utf-8", errors="replace")
                            merged_txt = (
                                f"{base_txt.rstrip()}\n\n## Local Overlay\n\n{overlay_text}\n"
                            )
                            write_text_utf8_lf(dst, merged_txt)
                        else:
                            shutil.copy2(src_file, dst)

            if ".claude" in targets:
                claude_dst = resolved_target / ".claude" / "skills" / sdir.name / "SKILL.md"
                planned.append(str(claude_dst))
                if not dry_run:
                    claude_dst.parent.mkdir(parents=True, exist_ok=True)
                    base_txt = (sdir / "SKILL.md").read_text(encoding="utf-8", errors="replace")
                    if overlay_text:
                        base_txt = f"{base_txt.rstrip()}\n\n## Local Overlay\n\n{overlay_text}\n"
                    write_text_utf8_lf(claude_dst, base_txt)

            if ".cursor" in targets:
                cursor_dst = resolved_target / ".cursor" / "rules" / f"{sdir.name}.mdc"
                planned.append(str(cursor_dst))
                if not dry_run:
                    cursor_dst.parent.mkdir(parents=True, exist_ok=True)
                    base_txt = (sdir / "SKILL.md").read_text(encoding="utf-8", errors="replace")
                    if overlay_text:
                        base_txt = f"{base_txt.rstrip()}\n\n## Local Overlay\n\n{overlay_text}\n"
                    write_text_utf8_lf(cursor_dst, base_txt)

        rules_src_dir = udir / "rules"
        if rules_src_dir.is_dir():
            for rule_src in sorted(rules_src_dir.glob("*.md")):
                if rule_src.is_file():
                    rule_dst = resolved_target / ".agents" / "rules" / rule_src.name
                    planned.append(str(rule_dst))
                    if not dry_run:
                        rule_dst.parent.mkdir(parents=True, exist_ok=True)
                        write_text_utf8_lf(rule_dst, rule_src.read_text(encoding="utf-8"))

        unit_skill_rules = udir / "skill-rules.json"
        if unit_skill_rules.is_file():
            target_rules_path = resolved_target / "library" / "nudges" / "skill-rules.json"
            planned.append(str(target_rules_path))
            if not dry_run:
                incoming = json.loads(unit_skill_rules.read_text(encoding="utf-8")).get("rules", [])
                if target_rules_path.is_file():
                    existing_data = json.loads(target_rules_path.read_text(encoding="utf-8"))
                else:
                    existing_data = {"version": "1.0", "rules": []}
                existing_rules = list(existing_data.get("rules", []))
                incoming_ids = {x.get("id") for x in incoming if isinstance(x, dict)}
                seen_ids = {r.get("id") for r in existing_rules if isinstance(r, dict)}
                merged = [
                    r
                    for r in existing_rules
                    if not (isinstance(r, dict) and r.get("id") in incoming_ids)
                ]
                merged.extend([r for r in incoming if isinstance(r, dict)])
                if seen_ids or merged:
                    existing_data["rules"] = merged
                    target_rules_path.parent.mkdir(parents=True, exist_ok=True)
                    write_json_utf8_lf(target_rules_path, existing_data)

        manifest_dst = resolved_target / ".agents" / f"unit-{manifest.domain}.yaml"
        planned.append(str(manifest_dst))
        if not dry_run:
            write_text_utf8_lf(
                manifest_dst,
                (udir / "unit.yaml").read_text(encoding="utf-8"),
            )

        playbook_src = udir / "PLAYBOOK.md"
        playbook_synced = False
        playbook_summary = summarize_unit_playbook(udir)
        if playbook_src.is_file():
            playbook_dst = resolved_target / ".agents" / f"unit-{manifest.domain}-PLAYBOOK.md"
            planned.append(str(playbook_dst))
            playbook_synced = True
            if not dry_run:
                write_text_utf8_lf(
                    playbook_dst,
                    playbook_src.read_text(encoding="utf-8"),
                )

        if not dry_run:
            build_cold_registry(self.config)

        return UnitSyncReport(
            domain=manifest.domain,
            target_dir=str(resolved_target),
            dry_run=dry_run,
            profile_report=profile_report,
            unit_skills=synced_names,
            planned_files=planned,
            gate_passed=gate_passed,
            playbook_synced=playbook_synced,
            playbook_summary=playbook_summary,
            export_targets=targets,
            overlays_applied=overlays_applied,
        )

    def list_unit_details(self) -> list[tuple[str, str]]:
        """List installed/bundled unit slugs alongside concise `PLAYBOOK.md` rationales."""
        by_slug = discover_unit_roots(self.config)
        return [(slug, summarize_unit_playbook(by_slug[slug])) for slug in sorted(by_slug)]

    def record_playbook(
        self,
        domain: str,
        *,
        problem_class: str,
        team_roles: dict[str, str] | None = None,
        synergies: list[str] | None = None,
        blind_spots: list[str] | None = None,
        benchmark_path: Path | None = None,
        evidence_ref: str = "",
        keywords: list[str] | None = None,
    ) -> TeamPlaybookRecord:
        """Write/update a unit `PLAYBOOK.md`, `unit.yaml`, and global `playbooks/INDEX.md`."""
        udir = self.unit_dir(domain, writable=True)
        if not udir.exists() and not self.unit_dir(domain).exists():
            self.init_unit(domain, description=problem_class)
        rec = record_team_playbook(
            self.config,
            domain=domain,
            problem_class=problem_class,
            team_roles=team_roles,
            synergies=synergies,
            blind_spots=blind_spots,
            benchmark_path=benchmark_path,
            evidence_ref=evidence_ref,
            keywords=keywords,
            unit_dir=udir,
        )
        build_cold_registry(self.config)
        return rec

    def list_units(self) -> list[str]:
        """List installed domain unit slugs across workspace, home, and bundled assets."""
        return sorted(discover_unit_roots(self.config))

    def install_unit(
        self,
        source: str,
        *,
        unit: str = "",
        dry_run: bool = False,
        run_external: bool = True,
    ) -> UnitInstallReport:
        """Install one or more units from a local directory or Git URL with strict gating."""
        clean_src = source.strip()
        if not clean_src or clean_src.startswith("-"):
            raise ValueError(f"Invalid unit source: {source!r}")

        if _is_git_url(clean_src):
            clone_url = clean_src[4:] if clean_src.startswith("git+") else clean_src
            if clone_url.startswith("-"):
                raise ValueError(f"Refused unsafe Git URL: {clone_url!r}")
            with tempfile.TemporaryDirectory(prefix="forge-unit-install-") as tmp_dir:
                clone_dest = Path(tmp_dir) / "repo"
                proc = subprocess.run(
                    ["git", "clone", "--depth", "1", clone_url, str(clone_dest)],
                    capture_output=True,
                    text=True,
                    timeout=120,
                    check=False,
                )
                if proc.returncode != 0:
                    raise RuntimeError(
                        f"git clone failed ({proc.returncode}): {proc.stderr.strip()}"
                    )
                return self._install_from_local_root(
                    clone_dest,
                    source_label=clean_src,
                    unit=unit,
                    dry_run=dry_run,
                    run_external=run_external,
                )

        local_root = Path(clean_src).expanduser().resolve()
        if not local_root.exists():
            raise FileNotFoundError(f"Unit source path not found: {local_root}")
        return self._install_from_local_root(
            local_root,
            source_label=str(local_root),
            unit=unit,
            dry_run=dry_run,
            run_external=run_external,
        )

    def _install_from_local_root(
        self,
        src_root: Path,
        *,
        source_label: str,
        unit: str,
        dry_run: bool,
        run_external: bool,
    ) -> UnitInstallReport:
        candidates = _discover_unit_dirs(src_root)
        if not candidates:
            raise FileNotFoundError(f"No `unit.yaml` found under {src_root}")

        want = unit.strip().lower()
        if want:
            candidates = [c for c in candidates if UnitManifest.load(c).domain == want]
            if not candidates:
                raise FileNotFoundError(f"Unit `{want}` not found under {src_root}")

        gate = GatePipeline(self.config)
        records: list[InstalledUnitRecord] = []
        now_iso = datetime.now(UTC).isoformat()

        for udir in candidates:
            manifest = UnitManifest.load(udir)
            slug = manifest.domain
            if not DOMAIN_SLUG_RE.match(slug):
                raise ValueError(f"Invalid unit domain slug: {slug!r}")

            corpus_dir = assert_contained(udir / manifest.corpus_dir, udir, allow_equal=False)
            if corpus_dir.is_dir():
                assert_corpus_sanitized(corpus_dir, self.config)

            skills_dir = udir / "skills"
            skill_names: list[str] = []
            if skills_dir.is_dir():
                for sdir in sorted(skills_dir.iterdir()):
                    if sdir.is_dir() and (sdir / "SKILL.md").is_file():
                        rep = gate.evaluate_skill(
                            sdir,
                            apply_fixes=False,
                            move_rejected=False,
                            run_external=run_external,
                        )
                        if rep.status in {"failed_security", "failed_spec"}:
                            raise ValueError(
                                f"Refused unit `{slug}`: skill `{sdir.name}` failed Stage 2 gate "
                                f"({rep.status})"
                            )
                        skill_names.append(sdir.name)

            digest = _sha256_tree(udir)
            dest_dir = self.unit_dir(slug, writable=True)
            assert_no_overlap(udir, dest_dir)
            reject_symlinks_in_tree(udir)
            overlay_sha = ""
            if not dry_run:
                preserved_overlays: Path | None = None
                tmp_overlay_ctx: tempfile.TemporaryDirectory[str] | None = None
                existing_overlays = dest_dir / "overlays"
                if existing_overlays.is_dir():
                    tmp_overlay_ctx = tempfile.TemporaryDirectory(prefix="forge-overlays-")
                    preserved_overlays = Path(tmp_overlay_ctx.name) / "overlays"
                    safe_copytree(existing_overlays, preserved_overlays, reject_symlinks=True)
                safe_replace_tree(
                    udir,
                    dest_dir,
                    allowed_dst_root=self.config.units_dir,
                    reject_symlinks=True,
                )
                if preserved_overlays is not None and preserved_overlays.is_dir():
                    target_overlays = dest_dir / "overlays"
                    safe_replace_tree(
                        preserved_overlays,
                        target_overlays,
                        allowed_dst_root=dest_dir,
                        reject_symlinks=True,
                    )
                    overlay_sha = _sha256_tree(target_overlays)
                if tmp_overlay_ctx is not None:
                    tmp_overlay_ctx.cleanup()

            records.append(
                InstalledUnitRecord(
                    domain=slug,
                    source=source_label,
                    sha256=digest,
                    upstream_sha256=digest,
                    overlay_sha256=overlay_sha,
                    skills=skill_names,
                    install_dir=str(dest_dir),
                    installed_at=now_iso,
                )
            )

        lock_path = self.config.units_lockfile_path
        if not dry_run:
            existing: dict[str, object] = {}
            if lock_path.is_file():
                try:
                    loaded = json.loads(lock_path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict) and isinstance(loaded.get("units"), dict):
                        existing = dict(loaded["units"])
                except (OSError, json.JSONDecodeError):
                    existing = {}
            for rec in records:
                existing[rec.domain] = rec.model_dump()
            write_json_utf8_lf(lock_path, {"version": "1.0", "units": existing})
            build_cold_registry(self.config)

        return UnitInstallReport(
            source=source_label,
            dry_run=dry_run,
            installed=records,
            lockfile_path=str(lock_path),
        )

    def update_unit(
        self,
        domain: str,
        *,
        dry_run: bool = False,
        run_external: bool = True,
    ) -> UnitInstallReport:
        """Update an installed unit from its pinned `units-lock.json` source, keeping overlays."""
        lock_path = self.config.units_lockfile_path
        if not lock_path.is_file():
            raise FileNotFoundError(f"No units-lock.json found at {lock_path}")
        loaded = json.loads(lock_path.read_text(encoding="utf-8"))
        unit_entry = (loaded.get("units") or {}).get(domain.strip().lower())
        if not isinstance(unit_entry, dict) or not unit_entry.get("source"):
            raise FileNotFoundError(f"Unit `{domain}` has no pinned source in {lock_path}")
        return self.install_unit(
            str(unit_entry["source"]),
            unit=domain.strip().lower(),
            dry_run=dry_run,
            run_external=run_external,
        )
