"""Phase A simultaneous Trigger-Eval measuring Recall and Precision across skills."""

from __future__ import annotations

import json
import re
from pathlib import Path

from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity

from forge.benchmark.models import EvalSuite, TriggerMetrics
from forge.benchmark.skill_pack import resolve_skill_dirs, skill_pack_name
from forge.config import ForgeConfig
from forge.gate.validator import parse_frontmatter


def _extract_skill_profile(skill_dir: Path) -> tuple[str, str, str]:
    skill_md = skill_dir / "SKILL.md"
    if not skill_md.exists():
        return skill_dir.name, "", ""
    raw = skill_md.read_text(encoding="utf-8", errors="replace")
    meta, body = parse_frontmatter(raw)
    name = str(meta.get("name") or skill_dir.name)
    desc = str(meta.get("description") or "")
    return name, desc, body


def _parse_do_not_use(description: str) -> list[str]:
    match = re.search(r"do not use(?:\s+for)?\s+([^.]+)", description, re.I)
    if not match:
        return []
    return [tok.strip().lower() for tok in re.split(r"[,;/]|\bor\b", match.group(1)) if tok.strip()]


def _score_trigger(prompt: str, name: str, description: str, body: str) -> float:
    """Return continuous routing score `[0.0, 1.0+]`, returning `0.0` on explicit negative match."""
    for neg in _parse_do_not_use(description):
        if neg and len(neg) >= 3 and neg in prompt.lower():
            return 0.0

    skill_text = f"{name} {description} {body[:400]}"
    vectorizer = TfidfVectorizer(stop_words="english", ngram_range=(1, 2))
    try:
        mat = vectorizer.fit_transform([prompt, skill_text])
        sim = float(cosine_similarity(mat[0:1], mat[1:2])[0][0])
    except ValueError:
        sim = 0.0

    prompt_words = set(re.findall(r"[a-z0-9]{3,}", prompt.lower()))
    desc_words = set(re.findall(r"[a-z0-9]{3,}", f"{name} {description}".lower()))
    overlap = len(prompt_words & desc_words)
    if sim < 0.08 and overlap < 2:
        return 0.0
    return round(sim + overlap * 0.04, 4)


def _should_trigger(prompt: str, name: str, description: str, body: str) -> bool:
    return _score_trigger(prompt, name, description, body) > 0.0


def sample_distractor_dirs(
    config: ForgeConfig,
    exclude_names: set[str] | None = None,
    limit: int = 10,
) -> list[Path]:
    """Deterministically sample up to `limit` competing skills from Cold Library & workspace."""
    if limit <= 0:
        return []
    excluded = {n.strip().lower() for n in (exclude_names or set()) if n.strip()}
    candidates: list[Path] = []
    seen_names: set[str] = set()

    def _collect(base: Path) -> None:
        if not base.is_dir():
            return
        for child in sorted(base.iterdir()):
            if child.is_dir() and (child / "SKILL.md").is_file():
                low = child.name.lower()
                if low not in excluded and low not in seen_names:
                    seen_names.add(low)
                    candidates.append(child)

    _collect(config.agents_skills_dir)
    _collect(config.library_skills_dir)
    for units_root in (config.units_dir, config.home_dir / "library" / "units"):
        if units_root.is_dir():
            for udir in sorted(units_root.iterdir()):
                if udir.is_dir():
                    _collect(udir / "skills")
    return candidates[:limit]


def evaluate_triggers(
    suite: EvalSuite,
    skill_dirs: list[Path],
    metrics_jsonl: Path | None = None,
    distractor_dirs: list[Path] | None = None,
) -> list[TriggerMetrics]:
    """Evaluate skills against positive, near-miss, and competing distractor prompts."""
    logged_skills: set[str] = set()
    if metrics_jsonl and metrics_jsonl.exists():
        for line in metrics_jsonl.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
                if rec.get("skill_loaded"):
                    logged_skills.add(Path(str(rec["skill_loaded"])).parent.name.lower())
            except json.JSONDecodeError:
                continue

    dist_profiles: list[tuple[str, str, str]] = []
    for ddir in distractor_dirs or []:
        for mod in resolve_skill_dirs(ddir) or [ddir]:
            if (mod / "SKILL.md").is_file():
                dist_profiles.append(_extract_skill_profile(mod))

    results: list[TriggerMetrics] = []
    for sdir in skill_dirs:
        modules = resolve_skill_dirs(sdir) or [sdir]
        profiles = [_extract_skill_profile(mod) for mod in modules]
        pack_name = (
            profiles[0][0]
            if len(modules) == 1 and (modules[0] / "SKILL.md").is_file()
            else skill_pack_name(sdir)
        )
        tp = fp = fn = tn = 0
        top1_hits = 0
        top3_hits = 0
        competitor_wins: dict[str, int] = {}

        for task in suite.tasks:
            target_score = max(
                (
                    _score_trigger(task.prompt, m_name, m_desc, m_body)
                    for m_name, m_desc, m_body in profiles
                ),
                default=0.0,
            )
            triggered = (
                target_score > 0.0
                or pack_name.lower() in logged_skills
                or any(m_name.lower() in logged_skills for m_name, _, _ in profiles)
            )
            if triggered:
                tp += 1
            else:
                fn += 1

            if dist_profiles and target_score > 0.0:
                better_count = 0
                for d_name, d_desc, d_body in dist_profiles:
                    if d_name.lower() == pack_name.lower():
                        continue
                    d_score = _score_trigger(task.prompt, d_name, d_desc, d_body)
                    if d_score > target_score:
                        better_count += 1
                        competitor_wins[d_name] = competitor_wins.get(d_name, 0) + 1
                if better_count == 0:
                    top1_hits += 1
                if better_count < 3:
                    top3_hits += 1
            elif not dist_profiles and triggered:
                top1_hits += 1
                top3_hits += 1

        for neg_prompt in suite.near_miss_prompts:
            if any(
                _should_trigger(neg_prompt, m_name, m_desc, m_body)
                for m_name, m_desc, m_body in profiles
            ):
                fp += 1
            else:
                tn += 1

        recall = round(tp / max(1, tp + fn), 4)
        precision = round(tp / max(1, tp + fp), 4)
        f1 = round((2 * precision * recall) / max(1e-6, precision + recall), 4)
        n_tasks = max(1, len(suite.tasks))
        top_competitors = [
            name for name, _ in sorted(competitor_wins.items(), key=lambda kv: (-kv[1], kv[0]))[:5]
        ]
        results.append(
            TriggerMetrics(
                skill_name=pack_name,
                true_positives=tp,
                false_positives=fp,
                false_negatives=fn,
                true_negatives=tn,
                trigger_recall=recall,
                trigger_precision=precision,
                f1=f1,
                distractor_count=len(dist_profiles),
                top1_selection_rate=round(top1_hits / n_tasks, 4),
                top3_selection_rate=round(top3_hits / n_tasks, 4),
                false_trigger_competitors=top_competitors,
            )
        )
    return results
