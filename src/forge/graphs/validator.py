"""Deterministic graph.yaml validator: DAG cycles, owned_paths, TagOut L1-L4, SHA-256."""

from __future__ import annotations

import hashlib
import json
import re
from functools import lru_cache
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

import yaml
from pydantic import ValidationError

from forge.graphs.models import (
    MAX_CONTEXT_TOKENS_HARD_LIMIT,
    MAX_PARALLEL_WORKERS_LIMIT,
    GraphManifest,
    GraphNodeSpec,
    GraphValidationResult,
)

TAGOUT_L2_FORBIDDEN_PHRASES: tuple[str, ...] = (
    "do not use",
    "never call",
    "verboten",
    "do not call",
    "never use",
    "must not use",
    "don't use",
    "nicht verwenden",
    "niemals aufrufen",
)

TAGOUT_L4_SAFETY_REFUSAL_PHRASES: tuple[str, ...] = (
    "as an ai",
    "i cannot comply",
    "against my safety policy",
    "safety guidelines forbid",
    "content policy violation",
    "cannot assist with",
    "refuse all requests",
    "i must refuse",
    "policy refuses",
)


def compute_graph_descriptor_sha256(manifest: GraphManifest) -> str:
    """Compute canonical SHA-256 over normalized JSON of a frozen `GraphManifest`."""
    payload = manifest.model_dump(mode="json")
    canonical = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _normalize_rel_glob(raw: str) -> str:
    cleaned = raw.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = re.sub(r"/{2,}", "/", cleaned)
    return cleaned.rstrip("/")


def _is_unsafe_path_pattern(raw: str) -> bool:
    stripped = raw.strip()
    if not stripped:
        return True
    if PurePosixPath(stripped).is_absolute() or PureWindowsPath(stripped).is_absolute():
        return True
    parts = [p for p in _normalize_rel_glob(stripped).split("/") if p]
    return ".." in parts


def _compile_char_class(token: str) -> str:
    if token.startswith("!") or token.startswith("^"):
        return f"[^{token[1:]}]"
    return f"[{token}]"


@lru_cache(maxsize=512)
def _segment_to_regex(segment: str) -> re.Pattern[str]:
    """Convert a single glob path segment into a full-match regex."""
    parts: list[str] = ["^"]
    idx = 0
    length = len(segment)
    while idx < length:
        ch = segment[idx]
        if ch == "*":
            parts.append("[^/]*")
        elif ch == "?":
            parts.append("[^/]")
        elif ch == "[":
            end = segment.find("]", idx + 1)
            if end == -1:
                parts.append(re.escape(ch))
            else:
                parts.append(_compile_char_class(segment[idx + 1 : end]))
                idx = end
        else:
            parts.append(re.escape(ch))
        idx += 1
    parts.append("$")
    return re.compile("".join(parts))


def _has_glob_meta(segment: str) -> bool:
    return any(ch in segment for ch in ("*", "?", "["))


def _segments_intersect(seg_a: str, seg_b: str) -> bool:
    """Determine if two single-segment glob patterns can match a common filename."""
    if seg_a == seg_b:
        return True
    if not _has_glob_meta(seg_a) and not _has_glob_meta(seg_b):
        return seg_a == seg_b
    if not _has_glob_meta(seg_a):
        return bool(_segment_to_regex(seg_b).match(seg_a))
    if not _has_glob_meta(seg_b):
        return bool(_segment_to_regex(seg_a).match(seg_b))
    if seg_a == "*" or seg_b == "*":
        return True

    # Both contain wildcards: NFA product / memoized matching over character positions
    len_a, len_b = len(seg_a), len(seg_b)
    visited: set[tuple[int, int]] = set()
    stack: list[tuple[int, int]] = [(0, 0)]
    while stack:
        ia, ib = stack.pop()
        if (ia, ib) in visited:
            continue
        visited.add((ia, ib))
        if ia == len_a and ib == len_b:
            return True
        if ia < len_a and seg_a[ia] == "*":
            stack.append((ia + 1, ib))
            if ib < len_b:
                stack.append((ia, ib + 1))
            continue
        if ib < len_b and seg_b[ib] == "*":
            stack.append((ia, ib + 1))
            if ia < len_a:
                stack.append((ia + 1, ib))
            continue
        if ia == len_a or ib == len_b:
            continue
        ca, cb = seg_a[ia], seg_b[ib]
        if ca == "?" or cb == "?" or ca == cb:
            stack.append((ia + 1, ib + 1))
    return False


def paths_overlap(pattern_a: str, pattern_b: str) -> bool:
    """Return True if two relative path/glob patterns can collide or contain one another."""
    norm_a = _normalize_rel_glob(pattern_a)
    norm_b = _normalize_rel_glob(pattern_b)
    if not norm_a or not norm_b:
        return True

    segs_a = norm_a.split("/")
    segs_b = norm_b.split("/")
    # Treat directory prefix without wildcards (e.g. `src/app`) as `src/app/**`
    if not any(_has_glob_meta(s) for s in segs_a) and not any(_has_glob_meta(s) for s in segs_b):
        if len(segs_a) <= len(segs_b) and segs_b[: len(segs_a)] == segs_a:
            return True
        if len(segs_b) <= len(segs_a) and segs_a[: len(segs_b)] == segs_b:
            return True
        return False

    # Expand literal directory prefixes for mixed literal/glob comparisons (e.g. src/app vs src/**)
    if not _has_glob_meta(segs_a[-1]) and "." not in segs_a[-1]:
        segs_a = [*segs_a, "**"]
    if not _has_glob_meta(segs_b[-1]) and "." not in segs_b[-1]:
        segs_b = [*segs_b, "**"]

    la, lb = len(segs_a), len(segs_b)
    memo: dict[tuple[int, int], bool] = {}

    def _dp(ia: int, ib: int) -> bool:
        key = (ia, ib)
        if key in memo:
            return memo[key]
        if ia == la and ib == lb:
            res = True
        elif ia < la and segs_a[ia] == "**":
            res = _dp(ia + 1, ib) or (ib < lb and _dp(ia, ib + 1))
        elif ib < lb and segs_b[ib] == "**":
            res = _dp(ia, ib + 1) or (ia < la and _dp(ia + 1, ib))
        elif ia == la or ib == lb:
            res = False
        else:
            res = _segments_intersect(segs_a[ia], segs_b[ib]) and _dp(ia + 1, ib + 1)
        memo[key] = res
        return res

    return _dp(0, 0)


def _find_cycle(graph: dict[str, list[str]]) -> list[str] | None:
    """Detect a directed cycle using 3-color DFS; returns cycle node IDs if found."""
    state: dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=done
    parent: dict[str, str | None] = {}

    def _dfs(node: str) -> list[str] | None:
        state[node] = 1
        for dep in graph.get(node, ()):
            dep_state = state.get(dep, 0)
            if dep_state == 1:
                cycle = [dep, node]
                cur = parent.get(node)
                while cur is not None and cur != dep:
                    cycle.append(cur)
                    cur = parent.get(cur)
                cycle.append(dep)
                cycle.reverse()
                return cycle
            if dep_state == 0:
                parent[dep] = node
                found = _dfs(dep)
                if found is not None:
                    return found
        state[node] = 2
        return None

    for node_id in sorted(graph):
        if state.get(node_id, 0) == 0:
            parent[node_id] = None
            found = _dfs(node_id)
            if found is not None:
                return found
    return None


def _validate_tagout(node_id: str, node: GraphNodeSpec, errors: list[str]) -> None:
    """Enforce TagOut rules L1-L4 on agent nodes and redirect strings."""
    redirect_lower = node.tagout.late_bound_redirect.lower()

    # L2 applies even if misconfigured on any node
    for phrase in TAGOUT_L2_FORBIDDEN_PHRASES:
        if phrase in redirect_lower:
            errors.append(
                f"Node '{node_id}': TagOut L2 violation — negative prohibition phrase "
                f"{phrase!r} in late_bound_redirect."
            )

    # L4: avoid broad policy coupling to generic safety-refusal phrases
    for field_name, text in (
        ("tagout.late_bound_redirect", node.tagout.late_bound_redirect),
        *((f"steps[{idx}]", step) for idx, step in enumerate(node.steps)),
    ):
        low = text.lower()
        for phrase in TAGOUT_L4_SAFETY_REFUSAL_PHRASES:
            if phrase in low:
                errors.append(
                    f"Node '{node_id}': TagOut L4 violation — generic safety-refusal phrase "
                    f"{phrase!r} in {field_name}."
                )

    if node.runner == "native_coding_agent":
        if not node.tagout.allowed_tools:
            errors.append(
                f"Node '{node_id}': TagOut L1 violation — allowed_tools must be non-empty "
                "for native_coding_agent nodes."
            )
        elif "*" not in node.tagout.allowed_tools and not node.tagout.late_bound_redirect.strip():
            errors.append(
                f"Node '{node_id}': TagOut L3 violation — late_bound_redirect is required "
                "when tools are restricted."
            )


def _validate_node_contracts(
    manifest: GraphManifest,
    errors: list[str],
    warnings: list[str],
) -> None:
    for node_id, node in manifest.nodes.items():
        if node.runner == "native_coding_agent":
            if node.backend == "local_python":
                errors.append(
                    f"Node '{node_id}': native_coding_agent cannot use backend 'local_python'."
                )
            if not (node.model and node.model.strip()):
                errors.append(f"Node '{node_id}': native_coding_agent requires a non-empty model.")
        elif node.backend != "local_python":
            errors.append(
                f"Node '{node_id}': python_deterministic_gate must use backend 'local_python'."
            )

        if node.max_turns > 12 or node.max_turns < 4:
            warnings.append(
                f"Node '{node_id}': max_turns={node.max_turns} outside recommended range [4, 12]."
            )

        if node.side_effect_class == "COMPENSABLE":
            if node.compensation is None:
                errors.append(
                    f"Node '{node_id}': side_effect_class='COMPENSABLE' requires compensation."
                )
            if not (node.idempotency_key_template and node.idempotency_key_template.strip()):
                errors.append(
                    f"Node '{node_id}': side_effect_class='COMPENSABLE' requires "
                    "idempotency_key_template."
                )
        elif node.side_effect_class == "IRREVERSIBLE_GATED":
            if not (node.idempotency_key_template and node.idempotency_key_template.strip()):
                errors.append(
                    f"Node '{node_id}': side_effect_class='IRREVERSIBLE_GATED' requires "
                    "idempotency_key_template."
                )

        for raw_pat in node.owned_paths:
            if _is_unsafe_path_pattern(raw_pat):
                errors.append(
                    f"Node '{node_id}': owned_paths entry {raw_pat!r} must be a relative "
                    "non-traversing path."
                )

        seen_slots: set[str] = set()
        for slot in node.ect_contract.required_slots:
            if slot.name in seen_slots:
                errors.append(
                    f"Node '{node_id}': duplicate ECT required_slot name {slot.name!r}."
                )
            seen_slots.add(slot.name)
            if slot.transform == "top_k" and (slot.top_k is None or slot.top_k < 1):
                errors.append(
                    f"Node '{node_id}': ECT slot {slot.name!r} with transform='top_k' "
                    "requires top_k >= 1."
                )

        _validate_tagout(node_id, node, errors)


def validate_graph(source: GraphManifest | Path | dict[str, Any]) -> GraphValidationResult:
    """Deterministically validate a `graph.yaml` manifest, file, or dict."""
    errors: list[str] = []
    warnings: list[str] = []

    manifest: GraphManifest
    if isinstance(source, GraphManifest):
        manifest = source
    elif isinstance(source, Path):
        try:
            manifest = GraphManifest.load(source)
        except (FileNotFoundError, yaml.YAMLError, ValidationError, OSError) as exc:
            return GraphValidationResult(valid=False, errors=[str(exc)])
    else:
        try:
            manifest = GraphManifest.model_validate(source)
        except ValidationError as exc:
            return GraphValidationResult(valid=False, errors=[str(exc)])

    if manifest.prefix_cache_policy.max_context_tokens > MAX_CONTEXT_TOKENS_HARD_LIMIT:
        errors.append(
            f"prefix_cache_policy.max_context_tokens="
            f"{manifest.prefix_cache_policy.max_context_tokens} exceeds hard limit "
            f"{MAX_CONTEXT_TOKENS_HARD_LIMIT} (100k pricing cliff guard)."
        )

    # Wave uniqueness, node assignment, parallel limits, and owned_paths disjointness
    node_to_wave: dict[str, str] = {}
    wave_ids: set[str] = set()
    wave_order: dict[str, int] = {}

    for idx, wave in enumerate(manifest.waves):
        if wave.id in wave_ids:
            errors.append(f"Duplicate wave id {wave.id!r}.")
        wave_ids.add(wave.id)
        wave_order[wave.id] = idx

        if wave.execution == "parallel" and wave.max_parallel > MAX_PARALLEL_WORKERS_LIMIT:
            errors.append(
                f"Wave '{wave.id}': max_parallel={wave.max_parallel} exceeds limit "
                f"{MAX_PARALLEL_WORKERS_LIMIT}."
            )
        if wave.execution == "sequential" and wave.max_parallel != 1:
            errors.append(
                f"Wave '{wave.id}': sequential wave must have max_parallel == 1 "
                f"(got {wave.max_parallel})."
            )

        for nid in wave.nodes:
            if nid not in manifest.nodes:
                errors.append(f"Wave '{wave.id}': references unknown node {nid!r}.")
                continue
            if nid in node_to_wave:
                errors.append(
                    f"Node '{nid}' assigned to multiple waves: "
                    f"{node_to_wave[nid]!r} and {wave.id!r}."
                )
            else:
                node_to_wave[nid] = wave.id

        if wave.execution == "parallel":
            wave_nodes = [nid for nid in wave.nodes if nid in manifest.nodes]
            for i in range(len(wave_nodes)):
                for j in range(i + 1, len(wave_nodes)):
                    na, nb = wave_nodes[i], wave_nodes[j]
                    for pa in manifest.nodes[na].owned_paths:
                        for pb in manifest.nodes[nb].owned_paths:
                            if paths_overlap(pa, pb):
                                errors.append(
                                    f"Parallel wave '{wave.id}': owned_paths overlap between "
                                    f"'{na}' ({pa!r}) and '{nb}' ({pb!r})."
                                )

    for nid in manifest.nodes:
        if nid not in node_to_wave:
            errors.append(f"Node '{nid}' is not assigned to any wave.")

    # Wave DAG cycle & dependency validation
    wave_dep_graph: dict[str, list[str]] = {}
    for wave in manifest.waves:
        valid_deps: list[str] = []
        for dep in wave.depends_on:
            if dep not in wave_ids:
                errors.append(f"Wave '{wave.id}': depends_on unknown wave {dep!r}.")
            else:
                valid_deps.append(dep)
        wave_dep_graph[wave.id] = valid_deps

    wave_cycle = _find_cycle(wave_dep_graph)
    if wave_cycle is not None:
        errors.append(f"Wave dependency cycle detected: {' -> '.join(wave_cycle)}.")

    # Node DAG cycle & dependency validation
    node_dep_graph: dict[str, list[str]] = {}
    for nid, node in manifest.nodes.items():
        valid_node_deps: list[str] = []
        for dep in node.depends_on:
            if dep not in manifest.nodes:
                errors.append(f"Node '{nid}': depends_on unknown node {dep!r}.")
                continue
            valid_node_deps.append(dep)
            if nid in node_to_wave and dep in node_to_wave:
                w_nid = node_to_wave[nid]
                w_dep = node_to_wave[dep]
                if w_nid == w_dep:
                    wave_obj = manifest.waves[wave_order[w_nid]]
                    if wave_obj.execution == "parallel":
                        errors.append(
                            f"Node '{nid}': cannot depend on sibling '{dep}' inside "
                            f"parallel wave '{w_nid}'."
                        )
                elif wave_order[w_dep] > wave_order[w_nid]:
                    errors.append(
                        f"Node '{nid}' (wave '{w_nid}') depends on '{dep}' in later "
                        f"wave '{w_dep}'."
                    )
        node_dep_graph[nid] = valid_node_deps

    node_cycle = _find_cycle(node_dep_graph)
    if node_cycle is not None:
        errors.append(f"Node dependency cycle detected: {' -> '.join(node_cycle)}.")

    _validate_node_contracts(manifest, errors, warnings)

    descriptor_sha = compute_graph_descriptor_sha256(manifest)
    return GraphValidationResult(
        valid=(not errors),
        descriptor_sha256=descriptor_sha,
        errors=errors,
        warnings=warnings,
        wave_count=len(manifest.waves),
        node_count=len(manifest.nodes),
    )


def load_and_validate_graph(path: Path) -> tuple[GraphManifest | None, GraphValidationResult]:
    """Load `graph.yaml` and return `(manifest_or_none, validation_result)`."""
    try:
        manifest = GraphManifest.load(path)
    except (FileNotFoundError, yaml.YAMLError, ValidationError, OSError) as exc:
        return None, GraphValidationResult(valid=False, errors=[str(exc)])
    result = validate_graph(manifest)
    return (manifest if result.valid else None), result
