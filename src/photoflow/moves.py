"""Helpers shared by the in-library move commands (prune-sidecars, evict)."""

from __future__ import annotations

from pathlib import Path


def free_path(p: Path) -> Path:
    """Never overwrite something already sitting at the target: b.jpg -> b_1.jpg -> b_2.jpg."""
    if not p.exists():
        return p
    for n in range(1, 1000):
        cand = p.with_name(f"{p.stem}_{n}{p.suffix}")
        if not cand.exists():
            return cand
    raise OSError(f"no free name for {p}")


def warn_if_inside(target_root: Path, root: Path, what: str, where: str) -> bool:
    """Files moved to `target_root` that still sit under `root` are still visible to whatever
    watches `root` (Immich, backups, the next `scan`) - say so. Returns True if it warned."""
    try:
        target_root.resolve().relative_to(root.resolve())
    except ValueError:
        return False
    print(
        f"WARNING: {what} is inside {where} ({root}), so files moved to {target_root} "
        f"stay under it; Immich/backups/scans will still see them. "
        f"Consider a {what.lstrip('-')} outside it."
    )
    return True


def warn_if_workdir_inside_out(target_root: Path, out_root: Path) -> None:
    """The prune-sidecars / evict case: workdir/<pruned|evicted> under the library root."""
    warn_if_inside(target_root, out_root, "--workdir", "--out")
