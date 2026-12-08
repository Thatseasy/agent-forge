"""Safe filesystem, path-containment, and non-overlapping tree helpers."""

from __future__ import annotations

import os
import shutil
import uuid
from pathlib import Path


class PathSafetyError(ValueError):
    """Raised when a path escapes its allowed root, overlaps, or contains symlinks."""


def validate_single_segment(name: str, *, label: str = "name") -> str:
    """Validate that `name` is a single relative path segment without traversal."""
    cleaned = name.strip()
    if (
        not cleaned
        or cleaned in {".", ".."}
        or "/" in cleaned
        or "\\" in cleaned
        or ":" in cleaned
        or "\x00" in cleaned
        or Path(cleaned).name != cleaned
    ):
        raise PathSafetyError(f"Invalid {label} {name!r}: must be a single path segment.")
    return cleaned


def assert_contained(path: Path, root: Path, *, allow_equal: bool = False) -> Path:
    """Resolve `path` and `root` and ensure `path` stays strictly inside `root`."""
    resolved_root = root.resolve()
    resolved_path = path.resolve()
    if not resolved_path.is_relative_to(resolved_root):
        raise PathSafetyError(f"Path `{resolved_path}` escapes allowed root `{resolved_root}`.")
    if not allow_equal and resolved_path == resolved_root:
        raise PathSafetyError(
            f"Path `{resolved_path}` must be a strict child of `{resolved_root}`."
        )
    return resolved_path


def assert_no_overlap(src: Path, dst: Path) -> None:
    """Ensure `src` and `dst` are neither identical nor nested inside each other."""
    rsrc = src.resolve()
    rdst = dst.resolve()
    if rsrc == rdst or rsrc.is_relative_to(rdst) or rdst.is_relative_to(rsrc):
        raise PathSafetyError(f"Source `{rsrc}` and destination `{rdst}` overlap.")


def reject_symlinks_in_tree(root: Path) -> None:
    """Reject symlinks at `root` or anywhere beneath it without following directory links."""
    if root.is_symlink():
        raise PathSafetyError(f"Symlink not allowed at `{root}`.")
    if not root.is_dir():
        return
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        base = Path(dirpath)
        for entry in (*dirnames, *filenames):
            candidate = base / entry
            if candidate.is_symlink():
                raise PathSafetyError(f"Symlink not allowed inside tree: `{candidate}`.")


def safe_rmtree(
    path: Path,
    *,
    allowed_root: Path | None = None,
    ignore_errors: bool = False,
) -> None:
    """Remove a directory tree after verifying root safety and optional containment."""
    resolved = path.resolve()
    if resolved.parent == resolved:
        raise PathSafetyError(f"Refusing to remove filesystem root `{resolved}`.")
    if allowed_root is not None:
        assert_contained(resolved, allowed_root, allow_equal=False)
    if path.exists() or path.is_symlink():
        shutil.rmtree(path, ignore_errors=ignore_errors)


def safe_copytree(
    src: Path,
    dst: Path,
    *,
    allowed_dst_root: Path | None = None,
    reject_symlinks: bool = True,
    dirs_exist_ok: bool = False,
) -> None:
    """Copy `src` to `dst` after overlap, containment, and optional symlink checks."""
    assert_no_overlap(src, dst)
    if allowed_dst_root is not None:
        assert_contained(dst, allowed_dst_root, allow_equal=False)
    if reject_symlinks:
        reject_symlinks_in_tree(src)
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(src, dst, dirs_exist_ok=dirs_exist_ok)


def safe_replace_tree(
    src: Path,
    dst: Path,
    *,
    allowed_dst_root: Path | None = None,
    reject_symlinks: bool = True,
) -> None:
    """Stage `src` in a sibling directory, then atomically swap into `dst`."""
    assert_no_overlap(src, dst)
    if allowed_dst_root is not None:
        assert_contained(dst, allowed_dst_root, allow_equal=False)
    if reject_symlinks:
        reject_symlinks_in_tree(src)

    dst.parent.mkdir(parents=True, exist_ok=True)
    staging = dst.parent / f".{dst.name}.staging-{uuid.uuid4().hex[:8]}"
    try:
        shutil.copytree(src, staging)
        if dst.exists() or dst.is_symlink():
            safe_rmtree(dst, allowed_root=allowed_dst_root)
        shutil.move(str(staging), str(dst))
    except Exception:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
        raise
