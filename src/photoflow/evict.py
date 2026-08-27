"""evict: move a person's photos out of the organized library (never deletes).

Selection: ``--person NAME`` (files with a face assigned to that person - i.e. after
``enrich apply`` baked the name into ``faces.person_id``) and/or ``--file-id N``.
Expansion: byte-identical twins (same ``content_hash``) and RAW+JPEG / Live Photo pair
partners (the planner's own key: same folder + same stem) come along, otherwise ``plan``
would promote a twin to keeper and ``apply`` would copy the photo straight back in.
Effect: the library file (+ its provenance ``.xmp``) moves to ``workdir/evicted/<rel>``;
every selected row becomes ``status='skipped_manual'`` (durable - plan/apply/scan all leave
it alone) with ``dest_path`` cleared; unassigned faces on those files are marked ignored.
Sources are listed in ``workdir/evicted_sources.txt`` for manual review, or - the one
deliberate, opt-in exception to "sources are read-only" - moved into ``--move-sources DIR``.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import NoReturn

COMMIT_EVERY = 200
PAIR_KINDS = ({"image", "raw"}, {"image", "video"})


def _fail(msg: str) -> NoReturn:
    sys.exit(f"evict: {msg}")


def _resolve_persons(conn, names: list[str]) -> dict[str, int]:
    """Exact-name lookup; on a miss, suggest case-insensitive / substring near matches."""
    all_names = {r["name"]: r["id"] for r in conn.execute("SELECT id, name FROM persons")}
    out: dict[str, int] = {}
    for name in names:
        if not name.strip():
            _fail("empty person name")
        if name in all_names:
            out[name] = all_names[name]
            continue
        near = [n for n in all_names if name.lower() in n.lower() or n.lower() in name.lower()]
        hint = f" - did you mean: {', '.join(sorted(near))}?" if near else ""
        _fail(f"no person named {name!r}{hint} (names become durable after `enrich apply`)")
    return out


def select_files(
    conn, persons: list[str], file_ids: list[int], only_alone: bool
) -> dict[int, dict]:
    """file_id -> row dict (+ 'why'); the user's explicit selection, before expansion."""
    if not persons and not file_ids:
        _fail("nothing selected - pass --person NAME and/or --file-id N")
    selected: dict[int, dict] = {}
    if persons:
        by_name = _resolve_persons(conn, persons)
        pids = list(by_name.values())
        marks = ",".join("?" * len(pids))
        sql = f"""SELECT DISTINCT f.*, p.name AS person FROM files f
                  JOIN faces fa ON fa.file_id = f.id JOIN persons p ON p.id = fa.person_id
                  WHERE fa.person_id IN ({marks}) AND f.status = 'copied'
                    AND f.dest_path IS NOT NULL"""
        params: list = list(pids)
        if only_alone:
            sql += f""" AND NOT EXISTS (SELECT 1 FROM faces o WHERE o.file_id = f.id
                        AND o.person_id IS NOT NULL AND o.person_id NOT IN ({marks}))"""
            params += pids
        sql += (
            " ORDER BY f.id, p.name"  # deterministic 'why' when two selected persons share a file
        )
        for r in conn.execute(sql, params):
            d = dict(r)
            person = d.pop("person")
            selected.setdefault(r["id"], d | {"why": f"person:{person}"})
    for fid in file_ids:
        r = conn.execute("SELECT * FROM files WHERE id=?", (fid,)).fetchone()
        if r is None:
            _fail(f"no manifest row with id {fid}")
        selected.setdefault(fid, dict(r) | {"why": "file-id"})
    return selected


def _pair_partners(conn, row: dict) -> list:
    """Rows the planner would pair with `row`: same folder, same stem (case-insensitive),
    kinds image+raw or image+video.

    LIKE is only a prefilter (`_`/`%` in paths are wildcards); the exact match happens in
    Python. Do NOT wrap either side in SQL lower(): SQLite's lower() is ASCII-only while
    Python's is Unicode, so a folder like 'Été 2019' would never match and the partner
    would be silently dropped. LIKE is already ASCII-case-insensitive, and both halves of
    a pair share the identical os.walk folder string, so non-ASCII chars match exactly.
    """
    p = Path(row["source_path"])
    parent, stem = str(p.parent).lower(), p.stem.lower()
    cands = conn.execute(
        "SELECT * FROM files WHERE id<>? AND kind IN ('image','raw','video') "
        "AND source_path LIKE ?",
        (row["id"], f"{p.parent}%{p.stem}.%"),
    )
    out = []
    for c in cands:
        cp = Path(c["source_path"])
        if str(cp.parent).lower() != parent or cp.stem.lower() != stem:
            continue
        # an image with both a .cr2 and a .mov sibling deliberately pulls both -
        # over-inclusive is the right side to err on for eviction
        if {row["kind"], c["kind"]} in PAIR_KINDS:
            out.append(c)
    return out


def expand_selection(conn, selected: dict[int, dict]) -> dict[int, dict]:
    """Add byte-identical twins and pair partners, iterating to a fixpoint.

    Twins: same content_hash, any status. Without this `plan` (which skips
    skipped_manual rows) picks the twin as keeper and `apply` copies it back.
    Pairs: the planner's own key - same folder, same stem, image+raw or image+video
    (see _pair_partners). The RAW/MOV half never gets faces, so it would otherwise
    be left behind.
    """
    out = dict(selected)
    frontier = list(out)
    while frontier:
        nxt: list[int] = []
        for fid in frontier:
            r = out[fid]
            if r.get("content_hash"):
                for t in conn.execute(
                    "SELECT * FROM files WHERE content_hash=? AND id<>?", (r["content_hash"], fid)
                ):
                    if t["id"] not in out:
                        out[t["id"]] = dict(t) | {"why": f"twin-of:{fid}"}
                        nxt.append(t["id"])
            for p in _pair_partners(conn, r):
                if p["id"] not in out:
                    out[p["id"]] = dict(p) | {"why": f"pair-of:{fid}"}
                    nxt.append(p["id"])
        frontier = nxt
    return out


def cmd_evict(conn, workdir, run_id, log_fh, args, cfg):
    raise NotImplementedError  # Task 4
