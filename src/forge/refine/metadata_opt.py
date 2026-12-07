"""Skill++ 0-USD Tier-1 metadata (`name`/`description`) optimizer for routing accuracy."""

from __future__ import annotations

import difflib
import re
from collections import Counter
from pathlib import Path

from pydantic import BaseModel, Field

from forge.benchmark.models import EvalSuite
from forge.benchmark.trigger_eval import evaluate_triggers
from forge.config import estimate_tokens, write_text_utf8_lf
from forge.gate.validator import parse_frontmatter

STOPWORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "that",
        "this",
        "from",
        "into",
        "when",
        "use",
        "your",
        "using",
        "instead",
        "over",
        "under",
        "only",
        "all",
        "any",
        "are",
        "not",
    }
)


class MetadataOptProposal(BaseModel):
    """Before/after Tier-1 metadata optimization result."""

    skill_dir: str
    old_description: str
    new_description: str
    tokens_before: int
    tokens_after: int
    f1_before: float
    f1_after: float
    top1_before: float
    top1_after: float
    improved: bool
    candidate_path: str = ""
    diff_preview: str = ""
    added_positive_terms: list[str] = Field(default_factory=list)
    added_negative_terms: list[str] = Field(default_factory=list)


def _extract_discriminative_terms(
    positives: list[str],
    negatives: list[str],
    existing_desc: str,
    limit: int = 6,
) -> list[str]:
    pos_counts: Counter[str] = Counter()
    neg_tokens: set[str] = set()
    existing_tokens = set(re.findall(r"[a-z0-9]{3,}", existing_desc.lower()))

    for text in negatives:
        for tok in re.findall(r"[a-z0-9]{4,}", text.lower()):
            neg_tokens.add(tok)

    for text in positives:
        for tok in re.findall(r"[a-z0-9]{4,}", text.lower()):
            if tok not in STOPWORDS and tok not in neg_tokens and tok not in existing_tokens:
                pos_counts[tok] += 1

    return [tok for tok, _ in pos_counts.most_common(limit)]


def _extract_negative_guardrails(
    near_miss_prompts: list[str],
    positives: list[str],
    limit: int = 3,
) -> list[str]:
    pos_tokens: set[str] = set()
    for text in positives:
        for tok in re.findall(r"[a-z0-9]{4,}", text.lower()):
            pos_tokens.add(tok)

    neg_counts: Counter[str] = Counter()
    for text in near_miss_prompts:
        for tok in re.findall(r"[a-z0-9]{4,}", text.lower()):
            if tok not in STOPWORDS and tok not in pos_tokens:
                neg_counts[tok] += 1
    return [tok for tok, _ in neg_counts.most_common(limit)]


def _rebuild_frontmatter(original: str, new_desc: str) -> str:
    lines = original.splitlines()
    if not lines or lines[0].strip() != "---":
        return original
    end_idx = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), -1)
    if end_idx == -1:
        return original

    fm_lines = lines[1:end_idx]
    out_fm: list[str] = []
    replaced = False
    for ln in fm_lines:
        if ln.startswith("description:"):
            safe_desc = new_desc.replace('"', "'")
            out_fm.append(f'description: "{safe_desc}"')
            replaced = True
        else:
            out_fm.append(ln)
    if not replaced:
        safe_desc = new_desc.replace('"', "'")
        out_fm.append(f'description: "{safe_desc}"')

    body = "\n".join(lines[end_idx + 1 :])
    return "---\n" + "\n".join(out_fm) + "\n---\n" + body.lstrip("\n")


def optimize_skill_metadata(
    skill_dir: Path,
    suite: EvalSuite,
    distractor_dirs: list[Path] | None = None,
    write_candidate: bool = False,
) -> MetadataOptProposal:
    """Optimize Tier-1 `description` deterministically for routing F1 & Top-1 selection."""
    resolved = skill_dir.resolve()
    skill_md = resolved / "SKILL.md"
    if not skill_md.is_file():
        raise FileNotFoundError(f"Missing SKILL.md in {resolved}")

    original = skill_md.read_text(encoding="utf-8", errors="replace")
    meta, _ = parse_frontmatter(original)
    old_desc = str(meta.get("description") or "").strip()

    before_metrics = evaluate_triggers(
        suite, [resolved], distractor_dirs=distractor_dirs
    )[0]

    pos_prompts = [t.prompt for t in suite.tasks]
    pos_terms = _extract_discriminative_terms(
        pos_prompts, suite.near_miss_prompts, old_desc, limit=6
    )
    neg_terms = _extract_negative_guardrails(suite.near_miss_prompts, pos_prompts, limit=3)

    base = old_desc.rstrip(".") if old_desc else f"Use when handling {resolved.name}"
    if pos_terms:
        base = f"{base}; covers {', '.join(pos_terms)}"
    if neg_terms and "do not use" not in base.lower():
        base = f"{base}. Do not use for {', '.join(neg_terms)}"
    new_desc = (base.strip().rstrip(".") + ".").strip()

    # Cap Tier-1 description budget to <= 65 tokens
    words = new_desc.split()
    if estimate_tokens(new_desc) > 65 and len(words) > 40:
        new_desc = " ".join(words[:40]).rstrip(".,;") + "."

    candidate_text = _rebuild_frontmatter(original, new_desc)

    # Evaluate candidate in-place via temporary sibling or direct temp dir
    import tempfile

    with tempfile.TemporaryDirectory(prefix="forge-meta-opt-") as tmp_dir:
        cand_dir = Path(tmp_dir) / resolved.name
        cand_dir.mkdir(parents=True, exist_ok=True)
        write_text_utf8_lf(cand_dir / "SKILL.md", candidate_text)
        after_metrics = evaluate_triggers(
            suite, [cand_dir], distractor_dirs=distractor_dirs
        )[0]

    improved = (after_metrics.f1, after_metrics.top1_selection_rate) > (
        before_metrics.f1,
        before_metrics.top1_selection_rate,
    ) and estimate_tokens(new_desc) <= 70

    cand_path = resolved / "SKILL.meta_opt.md"
    written_path = ""
    if write_candidate and improved:
        write_text_utf8_lf(cand_path, candidate_text)
        written_path = str(cand_path)

    diff_lines = list(
        difflib.unified_diff(
            original.splitlines(),
            candidate_text.splitlines(),
            fromfile="SKILL.md",
            tofile="SKILL.meta_opt.md",
            lineterm="",
        )
    )
    return MetadataOptProposal(
        skill_dir=str(resolved),
        old_description=old_desc,
        new_description=new_desc,
        tokens_before=estimate_tokens(old_desc),
        tokens_after=estimate_tokens(new_desc),
        f1_before=before_metrics.f1,
        f1_after=after_metrics.f1,
        top1_before=before_metrics.top1_selection_rate,
        top1_after=after_metrics.top1_selection_rate,
        improved=improved,
        candidate_path=written_path,
        diff_preview="\n".join(diff_lines),
        added_positive_terms=pos_terms,
        added_negative_terms=neg_terms,
    )
