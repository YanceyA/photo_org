"""evict: move a person's photos out of the organized library (never deletes).

Selection: ``--person NAME`` (files with a face assigned to that person - i.e. after
``enrich apply`` baked the name into ``faces.person_id``) and/or ``--file-id N``.
Expansion: byte-identical twins (same ``content_hash``) and RAW+JPEG / Live Photo pair
partners (same ``group_id`` with a pair role) come along, otherwise ``plan`` would promote
a twin to keeper and ``apply`` would copy the photo straight back in.
Effect: the library file (+ its provenance ``.xmp``) moves to ``workdir/evicted/<rel>``;
every selected row becomes ``status='skipped_manual'`` (durable - plan/apply/scan all leave
it alone) with ``dest_path`` cleared; unassigned faces on those files are marked ignored.
Sources are listed in ``workdir/evicted_sources.txt`` for manual review, or - the one
deliberate, opt-in exception to "sources are read-only" - moved into ``--move-sources DIR``.
"""

from __future__ import annotations

import sys

COMMIT_EVERY = 200
PAIR_ROLES = ("raw_jpeg_pair", "live_pair")


def _fail(msg: str) -> None:
    print(f"evict: {msg}")
    sys.exit(1)


def _resolve_persons(conn, names: list[str]) -> dict[str, int]:
    """Exact-name lookup; on a miss, suggest case-insensitive / substring near matches."""
    all_names = {r["name"]: r["id"] for r in conn.execute("SELECT id, name FROM persons")}
    out: dict[str, int] = {}
    for name in names:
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


def expand_selection(conn, selected: dict[int, dict]) -> dict[int, dict]:
    return selected  # Task 3


def cmd_evict(conn, workdir, run_id, log_fh, args, cfg):
    raise NotImplementedError  # Task 4
