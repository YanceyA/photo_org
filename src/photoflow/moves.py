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


def warn_if_workdir_inside_out(target_root: Path, out_root: Path) -> None:
    """Moved-out files that still sit under the library root are still visible to
    Immich/backups - say so."""
    try:
        target_root.resolve().relative_to(out_root.resolve())
    except ValueError:
        return
    print(
        f"WARNING: --workdir is inside --out, so moved files stay under the "
        f"library root ({target_root}); Immich/backups will still see them. "
        f"Consider a workdir outside the library."
    )
