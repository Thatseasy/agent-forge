"""Deterministic 0-USD freshness checks for web bundles and Tauri desktop binaries."""

from __future__ import annotations

import json
import re
from pathlib import Path

from pydantic import BaseModel, Field

SOURCE_EXTS = frozenset({".ts", ".tsx", ".js", ".jsx", ".vue", ".svelte", ".css", ".html", ".rs"})
SKIP_DIRS = frozenset(
    {
        "node_modules",
        "target",
        "dist",
        ".git",
        ".venv",
        "__pycache__",
        "qa-artifacts",
        ".agents",
    }
)
CARGO_NAME_RE = re.compile(r'(?m)^\s*name\s*=\s*"([^"]+)"')


class StaleTargetDetail(BaseModel):
    """Describes one stale build artifact relative to source modifications."""

    kind: str  # "web_bundle" | "tauri_binary"
    artifact_path: str
    rebuild_command: str
    reason: str


class TargetFreshnessReport(BaseModel):
    """Result of comparing frontend/Rust source mtimes against compiled build targets."""

    project_root: str
    latest_source_mtime: float = 0.0
    latest_source_path: str = ""
    stale_targets: list[StaleTargetDetail] = Field(default_factory=list)

    @property
    def is_fresh(self) -> bool:
        return len(self.stale_targets) == 0


def _latest_source_mtime(search_dirs: list[Path]) -> tuple[float, str]:
    newest_mtime = 0.0
    newest_path = ""
    for base in search_dirs:
        if not base.is_dir():
            continue
        for path in base.rglob("*"):
            if any(part in SKIP_DIRS for part in path.parts):
                continue
            if path.is_file() and path.suffix.lower() in SOURCE_EXTS:
                try:
                    mtime = path.stat().st_mtime
                except OSError:
                    continue
                if mtime > newest_mtime:
                    newest_mtime = mtime
                    newest_path = str(path)
    return newest_mtime, newest_path


def _resolve_tauri_binary_names(tauri_dir: Path) -> list[str]:
    names: list[str] = []
    cargo_toml = tauri_dir / "Cargo.toml"
    if cargo_toml.is_file():
        match = CARGO_NAME_RE.search(cargo_toml.read_text(encoding="utf-8", errors="ignore"))
        if match:
            names.append(match.group(1).strip())
    conf = tauri_dir / "tauri.conf.json"
    if conf.is_file():
        try:
            data = json.loads(conf.read_text(encoding="utf-8"))
            prod = str(data.get("productName") or "").strip()
            if prod and prod not in names:
                names.append(prod)
        except (OSError, json.JSONDecodeError):
            pass
    return names


def check_runtime_target_freshness(
    project_root: Path,
    *,
    skew_seconds: float = 2.0,
) -> TargetFreshnessReport:
    """Check whether `dist/` bundles and Tauri binaries are up-to-date with source files."""
    root = project_root.resolve()
    gui_roots = [root]
    if (root / "gui").is_dir():
        gui_roots.append(root / "gui")

    src_dirs: list[Path] = []
    for candidate_root in gui_roots:
        for sub in ("src", "app", "src-tauri/src"):
            p = candidate_root / sub
            if p.is_dir():
                src_dirs.append(p)

    latest_mtime, latest_path = _latest_source_mtime(src_dirs)
    stale: list[StaleTargetDetail] = []
    if latest_mtime <= 0.0:
        return TargetFreshnessReport(project_root=str(root))

    for candidate_root in gui_roots:
        dist_index = candidate_root / "dist" / "index.html"
        if dist_index.is_file():
            try:
                dist_mtime = dist_index.stat().st_mtime
            except OSError:
                dist_mtime = 0.0
            if latest_mtime > dist_mtime + skew_seconds:
                stale.append(
                    StaleTargetDetail(
                        kind="web_bundle",
                        artifact_path=str(dist_index),
                        rebuild_command="npm run build",
                        reason=(
                            f"Web bundle {dist_index.name} is older than modified source "
                            f"{Path(latest_path).name}"
                        ),
                    )
                )

        tauri_dir = candidate_root / "src-tauri"
        if (tauri_dir / "Cargo.toml").is_file():
            bin_names = _resolve_tauri_binary_names(tauri_dir)
            existing_bins: list[Path] = []
            for profile in ("release", "debug"):
                for bname in bin_names:
                    for ext in (".exe", ""):
                        cand = tauri_dir / "target" / profile / f"{bname}{ext}"
                        if cand.is_file() and cand not in existing_bins:
                            existing_bins.append(cand)
            if existing_bins:
                newest_bin = max(existing_bins, key=lambda p: p.stat().st_mtime)
                bin_mtime = newest_bin.stat().st_mtime
                if latest_mtime > bin_mtime + skew_seconds:
                    stale.append(
                        StaleTargetDetail(
                            kind="tauri_binary",
                            artifact_path=str(newest_bin),
                            rebuild_command="npm run tauri build",
                            reason=(
                                f"Tauri binary {newest_bin.name} is older than modified source "
                                f"{Path(latest_path).name}"
                            ),
                        )
                    )

    return TargetFreshnessReport(
        project_root=str(root),
        latest_source_mtime=latest_mtime,
        latest_source_path=latest_path,
        stale_targets=stale,
    )
