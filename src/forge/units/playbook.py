"""Team & Playbook Memory (`PLAYBOOK.md` per unit and global `library/playbooks/INDEX.md`)."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from forge.config import ForgeConfig, estimate_tokens, write_text_utf8_lf
from forge.units.models import TeamPlaybookSpec, UnitManifest

MAX_PLAYBOOK_TOKENS = 600
TARGET_PLAYBOOK_TOKENS = 560
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,48}$")


class PlaybookIndexEntry(BaseModel):
    """Single row stored in `library/playbooks/INDEX.md`."""

    domain: str
    problem_class: str
    skills: list[str] = Field(default_factory=list)
    team_roles: dict[str, str] = Field(default_factory=dict)
    synergies_summary: str = ""
    blind_spots_summary: str = ""
    evidence_ref: str = ""
    keywords: list[str] = Field(default_factory=list)
    updated_at: str = ""
    playbook_path: str = ""


class TeamPlaybookRecord(BaseModel):
    """Result returned by `record_team_playbook`."""

    domain: str
    playbook_path: str
    index_path: str
    token_estimate: int
    unit_manifest_updated: bool = False
    entry: PlaybookIndexEntry


def _sanitize_cell(text: str) -> str:
    return " ".join(text.replace("|", "/").splitlines()).strip()


def _truncate_text(text: str, max_chars: int) -> str:
    clean = " ".join(text.split())
    if len(clean) <= max_chars:
        return clean
    return clean[: max(0, max_chars - 3)].rstrip() + "..."


def extract_benchmark_evidence(benchmark_path: Path) -> tuple[str, list[str]]:
    """Extract compact summary & winning skill names from a `BENCHMARK.json` file."""
    if not benchmark_path.is_file():
        return "", []
    try:
        raw = json.loads(benchmark_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return "", []
    if not isinstance(raw, dict):
        return "", []

    suite_id = str(raw.get("suite_id") or benchmark_path.parent.name or "benchmark")
    date_part = str(raw.get("timestamp") or raw.get("created_at") or "")[:10]
    raw_arms = raw.get("arms")
    arms: dict[str, Any] = raw_arms if isinstance(raw_arms, dict) else {}

    best_arm_text = ""
    skill_names: list[str] = []
    for arm_name in ("underdog", "hype", "vanilla"):
        arm_data = arms.get(arm_name)
        if not isinstance(arm_data, dict):
            continue
        sname = str(arm_data.get("skill_name") or "").strip()
        if sname and sname not in {"vanilla", "none"} and sname not in skill_names:
            skill_names.append(sname)
        if arm_name == "underdog":
            p3 = arm_data.get("pass_pow_k")
            vs = arm_data.get("value_score")
            passes = arm_data.get("passes")
            trials = arm_data.get("trials")
            bits = []
            if passes is not None and trials is not None:
                bits.append(f"{passes}/{trials}")
            if isinstance(p3, (int, float)):
                bits.append(f"pass^k={p3:.3f}")
            if isinstance(vs, (int, float)):
                bits.append(f"ValueScore={vs:.3f}")
            if bits:
                best_arm_text = " ".join(bits)

    raw_judge = raw.get("judge")
    judge: dict[str, Any] = raw_judge if isinstance(raw_judge, dict) else {}
    winner = str(judge.get("winner") or "").strip()
    parts = [f"BENCHMARK.json (suite={suite_id}"]
    if date_part:
        parts[0] += f", {date_part}"
    parts[0] += ")"
    if best_arm_text:
        parts.append(best_arm_text)
    if winner:
        parts.append(f"judge={winner}")
    return "; ".join(parts), skill_names


def render_unit_playbook(
    domain: str,
    spec: TeamPlaybookSpec,
    *,
    max_tokens: int = MAX_PLAYBOOK_TOKENS,
) -> str:
    """Render a compact `PLAYBOOK.md` guaranteed to stay under `max_tokens`."""
    problem = _truncate_text(spec.problem_class or f"Domain workflow for {domain}", 140)
    updated = spec.updated_at or datetime.now(UTC).strftime("%Y-%m-%d")
    evidence = _truncate_text(spec.evidence_ref or "Recorded via team retro", 160)
    kw_str = ", ".join(_truncate_text(k, 32) for k in spec.keywords[:10]) or domain

    def _build(
        roles_limit: int,
        item_limit: int,
        char_cap: int,
    ) -> str:
        role_lines = [
            f"- `{k}`: {_truncate_text(v, char_cap)}"
            for k, v in list(spec.team_roles.items())[:roles_limit]
        ] or [f"- `{domain}`: Primary domain skill pack"]
        syn_lines = [
            f"- {_truncate_text(s, char_cap)}" for s in spec.synergies[:item_limit] if s.strip()
        ] or ["- Document verified cross-skill handoffs here."]
        blind_lines = [
            f"- {_truncate_text(b, char_cap)}" for b in spec.blind_spots[:item_limit] if b.strip()
        ] or ["- Validate runtime/platform assumptions with Stage 2 gate & live tests."]

        lines = [
            f"# Team Playbook: {domain}",
            "",
            f"- **Problemklasse:** {problem}",
            f"- **Evidenz:** {evidence} ({updated})",
            f"- **Keywords:** {kw_str}",
            "",
            "## Team-Rollenverteilung",
            *role_lines,
            "",
            "## Erwiesene Synergien",
            *syn_lines,
            "",
            "## Bekannte Blind Spots & Guardrails",
            *blind_lines,
            "",
        ]
        return "\n".join(lines)

    for roles_n, items_n, cap in (
        (8, 6, 160),
        (6, 4, 120),
        (5, 3, 90),
        (4, 2, 70),
        (3, 2, 50),
    ):
        candidate = _build(roles_n, items_n, cap)
        if estimate_tokens(candidate) < min(max_tokens, TARGET_PLAYBOOK_TOKENS):
            return candidate
    return _build(2, 1, 40)


def parse_playbook_index(index_path: Path) -> list[PlaybookIndexEntry]:
    """Parse markdown table entries from `library/playbooks/INDEX.md`."""
    if not index_path.is_file():
        return []
    entries: list[PlaybookIndexEntry] = []
    for raw_line in index_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line.startswith("|") or line.startswith("| Domain") or line.startswith("| :---"):
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if len(cells) < 7:
            continue
        domain, problem_cls, skills_raw, syn_raw, blind_raw, ev_raw, kw_raw = cells[:7]
        domain_clean = domain.strip("` ")
        if not domain_clean or domain_clean.startswith("-"):
            continue
        skills: list[str] = []
        roles: dict[str, str] = {}
        for part in [p.strip() for p in skills_raw.split(",") if p.strip()]:
            if ":" in part:
                k, v = part.split(":", 1)
                sk = k.strip("` ")
                skills.append(sk)
                roles[sk] = v.strip()
            else:
                sk = part.strip("` ")
                skills.append(sk)
        keywords = [k.strip("` ") for k in kw_raw.split(",") if k.strip()]
        entries.append(
            PlaybookIndexEntry(
                domain=domain_clean,
                problem_class=problem_cls,
                skills=skills,
                team_roles=roles,
                synergies_summary=syn_raw,
                blind_spots_summary=blind_raw,
                evidence_ref=ev_raw,
                keywords=keywords,
                playbook_path=str(
                    index_path.parent.parent / "units" / domain_clean / "PLAYBOOK.md"
                ),
            )
        )
    return entries


def upsert_playbook_index(config: ForgeConfig, entry: PlaybookIndexEntry) -> Path:
    """Create or update a domain row inside `library/playbooks/INDEX.md`."""
    index_path = config.playbooks_dir / "INDEX.md"
    existing = {e.domain: e for e in parse_playbook_index(index_path)}
    existing[entry.domain] = entry

    lines = [
        "# Team Playbook Index",
        "",
        "Curated map of proven multi-skill combinations, synergies, and known blind spots.",
        "",
        "| Domain | Problemklasse | Skill-Team | Synergien | Blind Spots | Evidenz | Keywords |",
        "| :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
    ]
    for dom in sorted(existing):
        e = existing[dom]
        if e.team_roles:
            team_str = ", ".join(f"{k}: {_truncate_text(v, 36)}" for k, v in e.team_roles.items())
        else:
            team_str = ", ".join(e.skills)
        kw_str = ", ".join(e.keywords)
        lines.append(
            "| "
            + " | ".join(
                _sanitize_cell(x)
                for x in (
                    f"`{e.domain}`",
                    _truncate_text(e.problem_class, 90),
                    team_str,
                    _truncate_text(e.synergies_summary, 110),
                    _truncate_text(e.blind_spots_summary, 90),
                    _truncate_text(e.evidence_ref, 80),
                    _truncate_text(kw_str, 80),
                )
            )
            + " |"
        )
    lines.append("")
    return write_text_utf8_lf(index_path, "\n".join(lines))


def lookup_team_playbooks(
    config: ForgeConfig,
    query_terms: list[str] | tuple[str, ...],
    *,
    limit: int = 5,
) -> list[PlaybookIndexEntry]:
    """Return proven skill-team playbooks matching `query_terms` (domains, stack, keywords)."""
    normalized_terms = [t.strip().lower() for t in query_terms if t and t.strip()]
    by_domain: dict[str, PlaybookIndexEntry] = {}
    for index_path in config.resolve_playbook_indexes():
        for entry in parse_playbook_index(index_path):
            by_domain.setdefault(entry.domain, entry)

    if not by_domain:
        return []

    if not normalized_terms:
        return sorted(by_domain.values(), key=lambda item: item.domain)[:limit]

    scored: list[tuple[int, PlaybookIndexEntry]] = []
    for entry in by_domain.values():
        haystack = " ".join(
            [
                entry.domain,
                entry.problem_class,
                " ".join(entry.skills),
                " ".join(entry.keywords),
                entry.synergies_summary,
            ]
        ).lower()
        score = 0
        for term in normalized_terms:
            if term in haystack:
                score += 2 if term in {k.lower() for k in entry.keywords} else 1
            else:
                for token in re.split(r"[\s,/._-]+", term):
                    if len(token) >= 3 and token in haystack:
                        score += 1
        if score > 0:
            scored.append((score, entry))

    scored.sort(key=lambda pair: (-pair[0], pair[1].domain))
    return [entry for _, entry in scored[:limit]]


def summarize_unit_playbook(unit_dir: Path) -> str:
    """Return concise one-line team rationale for `unit list` and `unit sync`."""
    try:
        manifest = UnitManifest.load(unit_dir)
    except (FileNotFoundError, ValueError):
        manifest = None

    if manifest and manifest.synergies and manifest.synergies.problem_class:
        syn = manifest.synergies
        roles = ", ".join(syn.team_roles.keys()) if syn.team_roles else ", ".join(manifest.skills)
        return (
            f"{_truncate_text(syn.problem_class, 80)} "
            f"(Team: {roles}; +{len(syn.synergies)} synergies, {len(syn.blind_spots)} blind spots)"
        )

    pb_path = unit_dir / "PLAYBOOK.md"
    if not pb_path.is_file():
        return ""
    prob = ""
    for line in pb_path.read_text(encoding="utf-8", errors="replace").splitlines():
        if "**Problemklasse:**" in line:
            prob = line.split("**Problemklasse:**", 1)[1].strip()
            break
    if prob:
        return _truncate_text(prob, 110)
    return ""


def init_unit_playbook(
    unit_dir: Path,
    manifest: UnitManifest,
    *,
    problem_class: str = "",
) -> Path:
    """Create initial compact `PLAYBOOK.md` scaffold inside `library/units/<domain>/`."""
    pb_path = unit_dir / "PLAYBOOK.md"
    if pb_path.is_file():
        return pb_path
    default_problem = (
        problem_class or manifest.description or f"Domain workflow for {manifest.domain}"
    )
    spec = manifest.synergies or TeamPlaybookSpec(
        problem_class=default_problem,
        team_roles={s: "Domain specialist skill" for s in manifest.skills[:4]},
        synergies=[
            "Combines curated base conventions with domain-specific guardrails.",
        ],
        blind_spots=[
            "Project-specific runtime infrastructure must be validated on live target.",
        ],
        evidence_ref=f"unit:{manifest.domain} v{manifest.version}",
        keywords=[manifest.domain, *manifest.skills[:3]],
        updated_at=datetime.now(UTC).strftime("%Y-%m-%d"),
    )
    rendered = render_unit_playbook(manifest.domain, spec)
    return write_text_utf8_lf(pb_path, rendered)


def record_team_playbook(
    config: ForgeConfig,
    *,
    domain: str,
    problem_class: str,
    team_roles: dict[str, str] | None = None,
    synergies: list[str] | None = None,
    blind_spots: list[str] | None = None,
    benchmark_path: Path | None = None,
    evidence_ref: str = "",
    keywords: list[str] | None = None,
    unit_dir: Path | None = None,
) -> TeamPlaybookRecord:
    """Record a proven skill team into `<unit>/PLAYBOOK.md`, `unit.yaml`, and `INDEX.md`."""
    slug = domain.strip().lower()
    if not _SLUG_RE.match(slug):
        raise ValueError(f"Invalid domain slug {domain!r}; expected lowercase slug (2-49 chars).")

    resolved_unit_dir = (unit_dir or (config.units_dir / slug)).resolve()
    resolved_unit_dir.mkdir(parents=True, exist_ok=True)

    candidate_bench = benchmark_path
    if candidate_bench is None and (resolved_unit_dir / "BENCHMARK.json").is_file():
        candidate_bench = resolved_unit_dir / "BENCHMARK.json"

    bench_ev, bench_skills = (
        extract_benchmark_evidence(candidate_bench) if candidate_bench else ("", [])
    )
    eff_evidence = evidence_ref.strip() or bench_ev or "Live trial synthesis"

    roles_dict = dict(team_roles or {})
    if not roles_dict:
        for sname in bench_skills:
            roles_dict[sname] = "Benchmark-verified skill component"
    if not roles_dict and (resolved_unit_dir / "unit.yaml").is_file():
        loaded_m = UnitManifest.load(resolved_unit_dir)
        for sname in loaded_m.skills:
            roles_dict[sname] = "Unit specialist skill"

    eff_synergies = [s.strip() for s in (synergies or []) if s.strip()]
    eff_blind_spots = [b.strip() for b in (blind_spots or []) if b.strip()]
    today = datetime.now(UTC).strftime("%Y-%m-%d")
    eff_keywords = list(
        dict.fromkeys(
            [
                *(k.strip().lower() for k in (keywords or []) if k.strip()),
                slug,
                *roles_dict.keys(),
            ]
        )
    )

    spec = TeamPlaybookSpec(
        problem_class=problem_class.strip(),
        team_roles=roles_dict,
        synergies=eff_synergies,
        blind_spots=eff_blind_spots,
        evidence_ref=eff_evidence,
        keywords=eff_keywords,
        updated_at=today,
    )

    pb_path = resolved_unit_dir / "PLAYBOOK.md"
    rendered = render_unit_playbook(slug, spec)
    tok = estimate_tokens(rendered)
    if tok >= MAX_PLAYBOOK_TOKENS:
        raise ValueError(
            f"PLAYBOOK.md exceeds token ceiling ({tok} >= {MAX_PLAYBOOK_TOKENS})"
        )
    write_text_utf8_lf(pb_path, rendered)

    if (resolved_unit_dir / "unit.yaml").is_file():
        manifest = UnitManifest.load(resolved_unit_dir)
        manifest = manifest.model_copy(update={"synergies": spec})
    else:
        manifest = UnitManifest(
            domain=slug,
            description=spec.problem_class or f"Domain specialist unit for {slug}.",
            sanitized_verified=True,
            synergies=spec,
        )
    manifest.save(resolved_unit_dir)
    manifest_updated = True

    entry = PlaybookIndexEntry(
        domain=slug,
        problem_class=spec.problem_class,
        skills=list(roles_dict.keys()),
        team_roles=roles_dict,
        synergies_summary="; ".join(eff_synergies) or "Documented in unit PLAYBOOK.md",
        blind_spots_summary="; ".join(eff_blind_spots) or "None logged",
        evidence_ref=eff_evidence,
        keywords=eff_keywords,
        updated_at=today,
        playbook_path=str(pb_path),
    )
    index_path = upsert_playbook_index(config, entry)

    return TeamPlaybookRecord(
        domain=slug,
        playbook_path=str(pb_path),
        index_path=str(index_path),
        token_estimate=estimate_tokens(rendered),
        unit_manifest_updated=manifest_updated,
        entry=entry,
    )


def collect_playbook_files(config: ForgeConfig) -> list[Path]:
    """Collect `library/playbooks/*.md` and unit `PLAYBOOK.md` files for Cloud-Sync."""
    found: list[Path] = []
    seen: set[Path] = set()
    for base in (config.playbooks_dir,):
        if base.is_dir():
            for p in sorted(base.glob("*.md")):
                if p.resolve() not in seen:
                    seen.add(p.resolve())
                    found.append(p)
    if config.units_dir.is_dir():
        for udir in sorted(config.units_dir.iterdir()):
            pb = udir / "PLAYBOOK.md"
            if pb.is_file() and pb.resolve() not in seen:
                seen.add(pb.resolve())
                found.append(pb)
    return found


def _safe_any(val: Any) -> str:
    return str(val or "").strip()
