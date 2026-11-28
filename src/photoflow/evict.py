"""evict: move a person's photos out of the organized library (never deletes).

Selection: ``--person NAME`` (files with a face assigned to that person - i.e. after
``enrich apply`` baked the name into ``faces.person_id``) and/or ``--file-id N``.
Expansion: byte-identical twins (same ``content_hash``) and RAW+JPEG / Live Photo pair
partners (the planner's own key: same folder + same stem) come along, so every copy of the
photo is marked and its source listed/moved. (``plan`` also refuses to promote an exact twin
of a ``skipped_manual`` row, so a twin scanned later is skipped rather than copied back.)
Effect: the library file (+ its provenance ``.xmp``) moves to ``workdir/evicted/<rel>``;
every selected row becomes ``status='skipped_manual'`` (durable - plan/apply/scan all leave
it alone) with ``dest_path`` cleared; unassigned faces on those files are marked ignored.
Sources are listed in ``workdir/evicted_sources.txt`` for manual review, or - the one
deliberate, opt-in exception to "sources are read-only" - moved into ``--move-sources DIR``.
"""

from __future__ import annotations

import shutil
import sys
from itertools import chain
from pathlib import Path
from typing import NoReturn

from photoflow.audit import log_action
from photoflow.moves import free_path, warn_if_inside, warn_if_workdir_inside_out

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

    Twins: same content_hash, any status, so every copy is marked skipped_manual and its
    source listed/moved. (`plan` anchors a hash group on a skipped_manual row too, so a
    twin scanned after the evict is skipped as an exact dupe, not copied back.)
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


def _move(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dst))


def _free_source_path(conn, p: Path) -> Path:
    """Like moves.free_path, but a candidate must also be free in the manifest:
    files.source_path is UNIQUE and scan never deletes rows, so a stale row still pointing
    at DIR/<rel> (file long gone) would make the post-move UPDATE fail after the move."""
    cands = chain((p,), (p.with_name(f"{p.stem}_{n}{p.suffix}") for n in range(1, 1000)))
    for cand in cands:
        if cand.exists():
            continue
        if conn.execute("SELECT 1 FROM files WHERE source_path=?", (str(cand),)).fetchone():
            continue
        return cand
    raise OSError(f"no free name for {p}")


def _log(conn, log_fh, run_id, fid, action, detail=""):
    """Audit + flush per action so the JSONL stays authoritative if the process is killed."""
    log_action(conn, log_fh, run_id, fid, action, detail)
    log_fh.flush()


def _evict_library_file(
    conn,
    log_fh,
    run_id,
    fid: int,
    dest: Path,
    out_root: Path,
    evicted_root: Path,
    tag: str,
    dry_run: bool,
) -> str:
    """Move one library file (+ its provenance .xmp) into workdir/evicted/<rel>.

    Returns "moved" | "missing" (already gone from disk) | "failed" | "outside" (not under
    --out). The caller updates the manifest row only on "moved" / "missing".

    Partial-row rule (see prune.py): attachment before anchor. If the sidecar move fails
    nothing else is touched; if the main move fails after the sidecar moved, the sidecar is
    left orphaned in evicted/ (logged) but the row is left alone, since dest_path still
    points at a real, unmoved file.
    """
    try:
        rel = dest.resolve().relative_to(out_root)
    except ValueError:
        print(f"  {tag} not under --out, leaving alone: {dest}")
        return "outside"
    main_target = free_path(evicted_root / rel)
    sidecar = dest.with_name(dest.name + ".xmp")
    sidecar_target = (
        free_path(main_target.with_name(main_target.name + ".xmp")) if sidecar.exists() else None
    )
    if dry_run:
        if dest.exists():
            print(f"DRY  {tag} {dest}  ->  {main_target}")
        else:
            print(f"DRY  {tag} already gone: {dest}")
        if sidecar_target is not None:
            print(f"DRY  {tag} {sidecar}  ->  {sidecar_target}")
        return "moved" if dest.exists() else "missing"

    if sidecar_target is not None:
        try:
            _move(sidecar, sidecar_target)
        except OSError as e:
            print(f"  {tag} error: {sidecar}: {e}")
            _log(conn, log_fh, run_id, fid, "evict_error", str(e))
            return "failed"
        _log(conn, log_fh, run_id, fid, "evicted_library", f"{sidecar} -> {sidecar_target}")
    if not dest.exists():
        print(f"  {tag} already gone: {dest}")
        return "missing"
    try:
        _move(dest, main_target)
    except OSError as e:
        print(f"  {tag} error: {dest}: {e}")
        _log(conn, log_fh, run_id, fid, "evict_error", str(e))
        return "failed"
    _log(conn, log_fh, run_id, fid, "evicted_library", f"{dest} -> {main_target}")
    return "moved"


def _relocate_source(conn, log_fh, run_id, r: dict, move_root: Path, dry_run: bool) -> str:
    """Move one row's source file into --move-sources DIR/<rel_path>, updating source_path.

    Returns "moved" | "already" (already under DIR) | "missing" | "failed". Sets
    r["source_path"] / r["moved_now"] on a real move.
    """
    sp = Path(r["source_path"])
    tag = f"#{r['id']}"
    if move_root in sp.resolve().parents:
        print(f"  {tag} already in {move_root}: {sp}")
        return "already"
    if not sp.exists():
        print(f"  {tag} source already gone: {sp}")
        return "missing"
    rel = Path(r["rel_path"]) if r.get("rel_path") else Path(sp.name)
    # hand-edited manifest: never let the target escape DIR. `anchor` catches absolute,
    # rooted-without-drive (`/x`, not is_absolute() on Windows) and drive-relative (`C:x`)
    # forms; `..` parts catch traversal.
    if rel.anchor or ".." in rel.parts:
        rel = Path(sp.name)
    target = _free_source_path(conn, move_root / rel)
    if dry_run:
        print(f"DRY  {tag} {sp}  ->  {target}")
        return "moved"
    try:
        _move(sp, target)
    except OSError as e:
        print(f"  {tag} error: {sp}: {e}")
        _log(conn, log_fh, run_id, r["id"], "evict_error", str(e))
        return "failed"
    conn.execute("UPDATE files SET source_path=? WHERE id=?", (str(target), r["id"]))
    _log(conn, log_fh, run_id, r["id"], "evicted_source", f"{sp} -> {target}")
    r["source_path"] = str(target)
    r["moved_now"] = True
    return "moved"


def cmd_evict(conn, workdir, run_id, log_fh, args, cfg):
    out_root = Path(args.out).expanduser().resolve()
    evicted_root = workdir / "evicted"
    warn_if_workdir_inside_out(evicted_root, out_root)
    move_root = Path(args.move_sources).expanduser().resolve() if args.move_sources else None

    selected = expand_selection(
        conn, select_files(conn, args.person, args.file_id, args.only_alone)
    )
    if not selected:
        print("no library files match - nothing to evict.")
        return
    print(f"{len(selected)} manifest row(s) selected:")
    if move_root is not None:
        warn_if_inside(move_root, out_root, "--move-sources", "--out")
        for sr in sorted({r["source_root"] for r in selected.values() if r.get("source_root")}):
            warn_if_inside(move_root, Path(sr), "--move-sources", "a source root")

    # actions has no file_id index; one scan up front instead of one per already-evicted row
    evicted_ids = {
        r[0] for r in conn.execute("SELECT DISTINCT file_id FROM actions WHERE action='evicted'")
    }
    lib = {"moved": 0, "missing": 0, "failed": 0, "outside": 0}
    marked = already = 0
    sources: list[dict] = []  # rows whose sources to list/move, in id order

    for fid in sorted(selected):
        r = selected[fid]
        dest = Path(r["dest_path"]) if r["dest_path"] else None
        tag = f"#{fid} [{r['why']}]"  # the id is the handle for a --file-id retry
        r["newly"] = r["moved_now"] = False  # newly = marked by THIS run

        # rows an earlier run already evicted: nothing to move or mark, but their sources
        # still flow into phase 3 so a retry with --move-sources can collect them. A twin the
        # owner skipped on the review page is also skipped_manual without a dest, but has no
        # 'evicted' action yet - it must still be marked and listed like any other twin.
        if r["status"] == "skipped_manual" and dest is None and fid in evicted_ids:
            print(f"  {tag} already evicted: {r['source_path']}")
            already += 1
            sources.append(r)
            continue

        # 1. library file (+ provenance sidecar) -> workdir/evicted/<rel>
        if dest is not None:
            outcome = _evict_library_file(
                conn, log_fh, run_id, fid, dest, out_root, evicted_root, tag, args.dry_run
            )
            lib[outcome] += 1
            if outcome in ("failed", "outside"):
                continue
        elif args.dry_run:
            print(f"DRY  {tag} mark only (never copied): {r['source_path']}")

        # 2. the manifest row: durable skipped_manual, derived state cleared
        if not args.dry_run:
            conn.execute(
                "UPDATE files SET status='skipped_manual', dest_path=NULL, role=NULL, "
                "group_id=NULL, dupe_of=NULL WHERE id=?",
                (fid,),
            )
            conn.execute("UPDATE faces SET ignored=1 WHERE file_id=? AND person_id IS NULL", (fid,))
            # a reversed eviction gets a fresh copy: enrich apply must not skip it because
            # the sig of what it wrote into the *evicted* file still matches
            conn.execute(
                "UPDATE enrich_state SET applied=0, applied_sig=NULL WHERE file_id=?", (fid,)
            )
            _log(conn, log_fh, run_id, fid, "evicted", r["why"])
            marked += 1
            if marked % COMMIT_EVERY == 0:
                conn.commit()
        r["newly"] = True
        sources.append(r)
    if not args.dry_run:
        conn.commit()  # phase-2 state is durable before any source moves

    # 3. sources: list for manual review, or (opt-in) move into --move-sources DIR
    src = {"moved": 0, "already": 0, "missing": 0, "failed": 0, "listed": 0}
    for r in sources:
        if move_root is None:
            if r["newly"]:  # only rows marked this run get a new line in the file
                if args.dry_run:
                    print(f"DRY  #{r['id']} list source: {r['source_path']}")
                src["listed"] += 1
            continue
        src[_relocate_source(conn, log_fh, run_id, r, move_root, args.dry_run)] += 1
        if r["moved_now"] and src["moved"] % COMMIT_EVERY == 0:
            conn.commit()

    if not args.dry_run:
        conn.commit()
        # list only what this run changed: newly evicted rows (current path, moved or not,
        # so a failed move is still reviewable) and sources moved this run
        to_list = [r for r in sources if r["newly"] or r["moved_now"]]
        if to_list:
            with open(workdir / "evicted_sources.txt", "a", encoding="utf-8") as fh:
                for r in to_list:  # <manifest id>\t<current path>
                    fh.write(f"{r['id']}\t{r['source_path']}\n")

    verb = "would evict" if args.dry_run else "evicted"
    n = len(sources) - already
    print(
        f"{verb} {n} row(s): {lib['moved']} library file(s) moved, {lib['missing']} already "
        f"gone, {n - lib['moved'] - lib['missing']} marked only (never copied); {already} "
        f"already evicted, {lib['failed']} failed, {lib['outside']} outside --out."
    )
    if move_root is not None:
        print(
            f"sources: {src['moved']} moved into {move_root}, {src['already']} already there, "
            f"{src['missing']} already gone, {src['failed']} source(s) failed."
        )
    else:
        print(
            f"sources: {src['listed']} newly listed in {workdir / 'evicted_sources.txt'} "
            f"(not touched)."
        )
    if not args.dry_run and lib["moved"]:
        print(f"library files moved into {evicted_root} (nothing was deleted).")
        print("Immich will see these as removed assets; rescan the external library.")
