"""Cold Library registry (`registry.json`) indexing units, skills, and stack triggers."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

from pydantic import BaseModel, Field

from forge.config import ForgeConfig, write_json_utf8_lf
from forge.gate.validator import parse_frontmatter
from forge.units.models import UnitManifest

TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9_-]{1,40}")

STACK_ALIASES: dict[str, set[str]] = {
    "react": {"ui", "frontend", "menu", "sidebar", "popover", "ux", "web-fullstack-qa"},
    "nextjs-react": {"ui", "frontend", "menu", "sidebar", "web", "react"},
    "typescript": {"ui", "frontend", "react", "web"},
    "playwright-qa": {"ui", "qa", "playwright", "browser", "web-fullstack-qa"},
    "python-uv": {"python", "cli", "uv", "pytest"},
    "tauri": {"ui", "desktop", "rust", "frontend"},
}


class RegistryUnitEntry(BaseModel):
    """Single Cold Library unit entry in `registry.json`."""

    domain: str
    description: str = ""
    skills: list[str] = Field(default_factory=list)
    rules: list[str] = Field(default_factory=list)
    keywords: list[str] = Field(default_factory=list)
    stack_triggers: list[str] = Field(default_factory=list)
    tier1_tokens: int = 0
    sha256: str = ""
    path: str = ""


class ColdRegistry(BaseModel):
    """0-USD Cold Library index linking domain units to stack triggers and token budgets."""

    version: str = "1.0"
    units: list[RegistryUnitEntry] = Field(default_factory=list)


def estimate_skill_tier1_tokens(skill_md: Path) -> int:
    """Estimate Tier-1 prompt footprint (`- name (path): description`) for a `SKILL.md`."""
    if not skill_md.is_file():
        return 0
    text = skill_md.read_text(encoding="utf-8", errors="replace")
    fm, _ = parse_frontmatter(text)
    name = str(fm.get("name") or skill_md.parent.name).strip()
    desc = str(fm.get("description") or "").strip()
    prompt_line = f"- {name} ({skill_md.as_posix()}): {desc}"
    return max(1, len(prompt_line) // 4)


def _sha256_dir(root: Path) -> str:
    hasher = hashlib.sha256()
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        if path.name in {"GATE_REPORT.json", "BENCHMARK.json"}:
            continue
        rel = path.relative_to(root).as_posix()
        hasher.update(rel.encode("utf-8"))
        hasher.update(b"\x00")
        hasher.update(path.read_bytes())
    return hasher.hexdigest()


def discover_unit_roots(config: ForgeConfig) -> dict[str, Path]:
    """Resolve all deduplicated unit directories across workspace, home, and bundled assets."""
    by_slug: dict[str, Path] = {}
    for base in (
        config.units_dir,
        config.home_dir / "library" / "units",
        config.home_dir / "units",
        config.assets_dir / "units",
    ):
        if base.is_dir():
            for child in sorted(base.iterdir()):
                if child.is_dir() and (child / "unit.yaml").is_file():
                    by_slug.setdefault(child.name, child)
    return by_slug


def build_cold_registry(config: ForgeConfig, *, write: bool = True) -> ColdRegistry:
    """Index all available Cold Library units and optionally persist `library/registry.json`."""
    unit_roots = discover_unit_roots(config)
    entries: list[RegistryUnitEntry] = []

    for slug in sorted(unit_roots):
        udir = unit_roots[slug]
        manifest = UnitManifest.load(udir)
        skills_dir = udir / "skills"
        skill_names: list[str] = []
        tier1_tokens = 0
        if skills_dir.is_dir():
            for sdir in sorted(skills_dir.iterdir()):
                smd = sdir / "SKILL.md"
                if sdir.is_dir() and smd.is_file():
                    skill_names.append(sdir.name)
                    tier1_tokens += estimate_skill_tier1_tokens(smd)

        rules_dir = udir / "rules"
        rule_names = (
            sorted(p.name for p in rules_dir.glob("*.md") if p.is_file())
            if rules_dir.is_dir()
            else []
        )

        kw_set: set[str] = set()
        if manifest.synergies and manifest.synergies.keywords:
            for k in manifest.synergies.keywords:
                kw_set.add(k.strip().lower())
        for tok in TOKEN_RE.findall(f"{manifest.domain} {manifest.description}".lower()):
            if len(tok) >= 2:
                kw_set.add(tok)

        triggers = sorted(kw_set)
        syn_kw = manifest.synergies.keywords if manifest.synergies else []
        entries.append(
            RegistryUnitEntry(
                domain=manifest.domain,
                description=manifest.description,
                skills=skill_names,
                rules=rule_names,
                keywords=sorted({k.strip().lower() for k in syn_kw if k.strip()}),
                stack_triggers=triggers,
                tier1_tokens=tier1_tokens,
                sha256=_sha256_dir(udir),
                path=str(udir),
            )
        )

    registry = ColdRegistry(units=entries)
    if write:
        target_reg = config.home_dir / "library" / "registry.json"
        target_reg.parent.mkdir(parents=True, exist_ok=True)
        write_json_utf8_lf(target_reg, registry.model_dump())
    return registry


def match_units_for_stack(
    registry: ColdRegistry,
    detected_stack: list[str],
    *,
    extra_keywords: list[str] | None = None,
    limit: int = 3,
) -> list[RegistryUnitEntry]:
    """Return top `<= limit` Cold Library units matching `detected_stack` and `extra_keywords`."""
    query_tokens: set[str] = set()
    for item in [*detected_stack, *(extra_keywords or [])]:
        low = item.strip().lower()
        if not low:
            continue
        query_tokens.add(low)
        query_tokens.update(TOKEN_RE.findall(low))
        query_tokens.update(STACK_ALIASES.get(low, set()))

    if not query_tokens:
        return []

    scored: list[tuple[int, str, RegistryUnitEntry]] = []
    for entry in registry.units:
        entry_tokens = set(entry.stack_triggers) | set(entry.keywords)
        entry_tokens.update(TOKEN_RE.findall(entry.domain.lower()))
        overlap = len(query_tokens & entry_tokens)
        if overlap > 0:
            scored.append((-overlap, entry.domain, entry))

    scored.sort(key=lambda item: (item[0], item[1]))
    return [entry for _, _, entry in scored[:limit]]
