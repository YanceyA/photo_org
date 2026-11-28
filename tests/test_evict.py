"""evict: move a person's photos out of the library (never delete).

No exiftool / model stack needed: manifest rows, faces and library files are built directly.
"""

import shutil
from pathlib import Path

import pytest
from conftest import pf, q

from photoflow import evict as evict_mod
from photoflow.config import Config
from photoflow.db import new_run, open_db
from photoflow.evict import cmd_evict, expand_selection, select_files

H1, H3, H4, H5 = "a" * 64, "c" * 64, "d" * 64, "e" * 64


class Args:
    def __init__(
        self, out, person=(), file_id=(), only_alone=False, move_sources=None, dry_run=False
    ):
        self.out = str(out)
        self.person = list(person)
        self.file_id = list(file_id)
        self.only_alone = only_alone
        self.move_sources = move_sources
        self.dry_run = dry_run


def _fixture(tmp_path: Path):
    """persons Alice(1), Bob(2).

    id  file                       hash  status        role           group  faces
    1   src/a/IMG_1.jpg  (lib)     H1    copied        raw_jpeg_pair  7      Alice, <unassigned>
    2   src/b/IMG_1 copy.jpg       H1    skipped_dupe  exact_dupe     7      -   (twin of 1)
    3   src/a/IMG_3.jpg  (lib)     H3    copied        keep           -      Alice, Bob
    4   src/a/IMG_1.cr2  (lib+xmp) H4    copied        raw_jpeg_pair  7      -   (RAW partner of 1)
    5   src/a/IMG_5.jpg  (lib)     H5    copied        keep           -      Bob

    role/group values are illustrative hand-written state, NOT what the planner would
    assign (it keeps an exact-dupe gid on the JPEG and gives the RAW a fresh pair gid);
    expansion pairs by folder+stem and never consults them.
    """
    work, lib, src = tmp_path / "work", tmp_path / "lib", tmp_path / "src"
    conn = open_db(work)
    rows = [
        # id, rel_path, hash, kind, ext, status, role, group, dest_name, mtime
        (
            1,
            "a/IMG_1.jpg",
            H1,
            "image",
            ".jpg",
            "copied",
            "raw_jpeg_pair",
            7,
            "20200101_100000_img-1_aaaaaaaa.jpg",
            100.0,
        ),
        (2, "b/IMG_1 copy.jpg", H1, "image", ".jpg", "skipped_dupe", "exact_dupe", 7, None, 200.0),
        (
            3,
            "a/IMG_3.jpg",
            H3,
            "image",
            ".jpg",
            "copied",
            "keep",
            None,
            "20200101_100003_img-3_cccccccc.jpg",
            100.0,
        ),
        (
            4,
            "a/IMG_1.cr2",
            H4,
            "raw",
            ".cr2",
            "copied",
            "raw_jpeg_pair",
            7,
            "20200101_100000_img-1_dddddddd.cr2",
            100.0,
        ),
        (
            5,
            "a/IMG_5.jpg",
            H5,
            "image",
            ".jpg",
            "copied",
            "keep",
            None,
            "20200101_100005_img-5_eeeeeeee.jpg",
            100.0,
        ),
    ]
    dests = {}
    for fid, rel, h, kind, ext, status, role, gid, dest_name, mtime in rows:
        sp = src / rel
        sp.parent.mkdir(parents=True, exist_ok=True)
        sp.write_bytes(b"src" + str(fid).encode())
        dest = None
        if dest_name:
            dest = lib / "2020" / "01" / dest_name
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(b"lib" + str(fid).encode())
            if kind == "raw":
                dest.with_name(dest.name + ".xmp").write_text("<xmp/>", encoding="utf-8")
            dests[fid] = dest
        conn.execute(
            "INSERT INTO files(id, source_path, source_root, rel_path, content_hash, kind, ext, "
            "status, role, group_id, dupe_of, dest_path, mtime, size) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                fid,
                str(sp),
                str(src),
                rel,
                h,
                kind,
                ext,
                status,
                role,
                gid,
                1 if fid == 2 else None,
                str(dest) if dest else None,
                mtime,
                4,
            ),
        )
    conn.execute("INSERT INTO persons(id, name, created) VALUES (1,'Alice',''),(2,'Bob','')")
    for fid, pid in ((1, 1), (1, None), (3, 1), (3, 2), (5, 2)):
        conn.execute("INSERT INTO faces(file_id, person_id, ignored) VALUES (?,?,0)", (fid, pid))
    conn.commit()
    return conn, work, lib, src, dests


def _run(conn, work, lib, **kw):
    run_id = new_run(conn, "evict", {})
    (work / "logs").mkdir(exist_ok=True)
    with open(work / "logs" / f"test_{run_id}.jsonl", "a", encoding="utf-8") as fh:
        cmd_evict(conn, work, run_id, fh, Args(lib, **kw), Config())


def _listed(work) -> list[tuple[int, str]]:
    """evicted_sources.txt rows as (manifest id, path)."""
    out = []
    for line in (work / "evicted_sources.txt").read_text(encoding="utf-8").splitlines():
        fid, path = line.split("	", 1)
        out.append((int(fid), path))
    return out


def _listed_paths(work) -> list[str]:
    return [path for _, path in _listed(work)]


# ---- selection -----------------------------------------------------------------


def test_select_by_person_picks_copied_files_with_that_face(tmp_path: Path):
    conn, *_ = _fixture(tmp_path)
    sel = select_files(conn, ["Alice"], [], only_alone=False)
    assert sorted(sel) == [1, 3]
    assert sel[1]["why"] == "person:Alice"


def test_select_only_alone_skips_photos_with_another_named_person(tmp_path: Path):
    conn, *_ = _fixture(tmp_path)
    sel = select_files(conn, ["Alice"], [], only_alone=True)
    assert sorted(sel) == [1]  # 3 has Bob; the unassigned stranger on 1 does not count


def test_select_by_file_id_and_person_union(tmp_path: Path):
    conn, *_ = _fixture(tmp_path)
    sel = select_files(conn, ["Alice"], [5], only_alone=False)
    assert sorted(sel) == [1, 3, 5]
    assert sel[5]["why"] == "file-id"


def test_select_unknown_person_fails_with_suggestions(tmp_path: Path):
    conn, *_ = _fixture(tmp_path)
    with pytest.raises(SystemExit) as ei:
        select_files(conn, ["alice"], [], only_alone=False)
    # sys.exit("message") - the message is the exit payload (printed to stderr by Python)
    assert "Alice" in str(ei.value)  # near-miss suggestion (case-insensitive match)


def test_select_empty_person_name_fails(tmp_path: Path):
    conn, *_ = _fixture(tmp_path)
    with pytest.raises(SystemExit) as ei:
        select_files(conn, [""], [], only_alone=False)
    assert "empty person name" in str(ei.value)


def test_select_unknown_file_id_fails(tmp_path: Path):
    conn, *_ = _fixture(tmp_path)
    with pytest.raises(SystemExit):
        select_files(conn, [], [999], only_alone=False)


def test_select_requires_a_selector(tmp_path: Path):
    conn, *_ = _fixture(tmp_path)
    with pytest.raises(SystemExit):
        select_files(conn, [], [], only_alone=False)


# ---- expansion -----------------------------------------------------------------


def test_expand_adds_exact_twins_and_pair_partners(tmp_path: Path):
    conn, *_ = _fixture(tmp_path)
    sel = expand_selection(conn, select_files(conn, ["Alice"], [], only_alone=False))
    assert sorted(sel) == [1, 2, 3, 4]
    assert sel[2]["why"] == "twin-of:1"
    assert sel[4]["why"] == "pair-of:1"


def test_expand_reaches_a_fixpoint_through_pairs(tmp_path: Path):
    """A twin of the RAW partner must come too (else plan would promote it to keeper)."""
    conn, work, lib, src, dests = _fixture(tmp_path)
    conn.execute(
        "INSERT INTO files(id, source_path, content_hash, kind, ext, status, role, mtime, size) "
        "VALUES (6, ?, ?, 'raw', '.cr2', 'skipped_dupe', 'exact_dupe', 300.0, 4)",
        (str(src / "b" / "IMG_1.cr2"), H4),
    )
    conn.commit()
    sel = expand_selection(conn, select_files(conn, ["Alice"], [], only_alone=False))
    assert sorted(sel) == [1, 2, 3, 4, 6]
    assert sel[6]["why"] == "twin-of:4"


def test_expand_matches_real_planner_pairing(tmp_path: Path):
    """Run the real `plan` over seeded rows: the JPEG keeps its exact-dupe gid while the
    RAW gets a fresh pair gid, and the Live-Photo image keeps role='keep'. Expansion must
    still find the RAW and the MOV."""
    from photoflow.planner import cmd_plan

    conn, work, lib, src, dests = _fixture(tmp_path)
    (src / "a" / "IMG_7.jpg").write_bytes(b"src7")
    (src / "a" / "IMG_7.mov").write_bytes(b"src8")
    conn.execute(
        "INSERT INTO files(id, source_path, content_hash, kind, ext, status, mtime, size) "
        "VALUES (7, ?, ?, 'image', '.jpg', 'scanned', 100.0, 4), "
        "       (8, ?, ?, 'video', '.mov', 'scanned', 100.0, 4)",
        (str(src / "a" / "IMG_7.jpg"), "7" * 64, str(src / "a" / "IMG_7.mov"), "8" * 64),
    )
    conn.execute("UPDATE files SET role=NULL, group_id=NULL, dupe_of=NULL")
    conn.commit()
    run_id = new_run(conn, "plan", {})
    (work / "logs").mkdir(exist_ok=True)
    with open(work / "logs" / f"plan_{run_id}.jsonl", "a", encoding="utf-8") as fh:
        cmd_plan(conn, work, run_id, fh, Args(lib), Config())

    rows = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM files")}
    assert rows[1]["group_id"] != rows[4]["group_id"]  # the state that broke group_id pairing
    assert rows[7]["role"] == "keep" and rows[8]["role"] == "live_pair"

    sel = expand_selection(conn, {1: rows[1] | {"why": "person:Alice"}})
    assert sel[4]["why"] == "pair-of:1"
    sel = expand_selection(conn, {7: rows[7] | {"why": "file-id"}})
    assert sel[8]["why"] == "pair-of:7"


def test_expand_pairs_in_non_ascii_folder(tmp_path: Path):
    """SQLite's lower() is ASCII-only: a folder like 'Été 2019' must still pair, and a
    same-stem file in a different folder must not be pulled in."""
    conn, work, lib, src, dests = _fixture(tmp_path)
    folder = src / "Été 2019"
    folder.mkdir()
    for name in ("IMG_9.jpg", "IMG_9.cr2"):
        (folder / name).write_bytes(name.encode())
    (src / "a" / "IMG_9.cr2").write_bytes(b"other")
    conn.execute(
        "INSERT INTO files(id, source_path, content_hash, kind, ext, status, mtime, size) "
        "VALUES (9, ?, ?, 'image', '.jpg', 'copied', 100.0, 4), "
        "       (10, ?, ?, 'raw', '.cr2', 'copied', 100.0, 4), "
        "       (11, ?, ?, 'raw', '.cr2', 'copied', 100.0, 4)",
        (
            str(folder / "IMG_9.jpg"),
            "9" * 64,
            str(folder / "IMG_9.cr2"),
            "1" * 64,
            str(src / "a" / "IMG_9.cr2"),
            "2" * 64,
        ),
    )
    conn.commit()
    row = dict(conn.execute("SELECT * FROM files WHERE id=9").fetchone())
    sel = expand_selection(conn, {9: row | {"why": "file-id"}})
    assert sorted(sel) == [9, 10]
    assert sel[10]["why"] == "pair-of:9"


# ---- command -------------------------------------------------------------------

ALICE_SOURCES = ("a/IMG_1.jpg", "b/IMG_1 copy.jpg", "a/IMG_3.jpg", "a/IMG_1.cr2")


def test_evict_moves_library_files_and_marks_rows(tmp_path: Path, capsys):
    conn, work, lib, src, dests = _fixture(tmp_path)
    _run(conn, work, lib, person=["Alice"])

    ev = work / "evicted" / "2020" / "01"
    for fid in (1, 3, 4):
        assert not dests[fid].exists()
        assert (ev / dests[fid].name).read_bytes() == b"lib" + str(fid).encode()
    assert (ev / (dests[4].name + ".xmp")).exists()  # RAW provenance sidecar came too
    assert not dests[4].with_name(dests[4].name + ".xmp").exists()
    assert dests[5].exists()  # Bob-only photo untouched

    rows = {r["id"]: r for r in conn.execute("SELECT * FROM files")}
    for fid in (1, 2, 3, 4):
        assert rows[fid]["status"] == "skipped_manual", fid
        assert rows[fid]["dest_path"] is None
        assert rows[fid]["role"] is None and rows[fid]["group_id"] is None
    assert rows[5]["status"] == "copied"

    # sources are NOT touched without --move-sources ...
    assert all((src / r).exists() for r in ALICE_SOURCES)
    # ... but they are listed for manual review (twins + pairs included)
    assert sorted(_listed(work)) == sorted(
        (fid, str(src / r)) for fid, r in zip((1, 2, 3, 4), ALICE_SOURCES, strict=True)
    )
    assert "sources: 4 newly listed" in capsys.readouterr().out

    # the unassigned stranger face on file 1 will never resurface in review/assign
    faces = conn.execute("SELECT person_id, ignored FROM faces WHERE file_id=1").fetchall()
    assert {(f["person_id"], f["ignored"]) for f in faces} == {(1, 0), (None, 1)}

    actions = [r["action"] for r in conn.execute("SELECT action FROM actions")]
    assert actions.count("evicted") == 4  # one per marked row (1,2,3,4)
    assert actions.count("evicted_library") == 4  # 3 mains + 1 sidecar


def test_evict_dry_run_changes_nothing(tmp_path: Path, capsys):
    conn, work, lib, src, dests = _fixture(tmp_path)
    _run(conn, work, lib, person=["Alice"], dry_run=True)
    assert all(d.exists() for d in dests.values())
    assert not (work / "evicted").exists()
    assert not (work / "evicted_sources.txt").exists()
    statuses = {r[0] for r in conn.execute("SELECT status FROM files WHERE id IN (1,3,4)")}
    assert statuses == {"copied"}
    out = capsys.readouterr().out
    assert "DRY" in out and "twin-of:1" in out and "pair-of:1" in out
    for fid in (1, 2, 3, 4):  # ids are the handle for --file-id retries, so print them
        assert f"#{fid} " in out, fid


def test_evict_leaves_rows_alone_when_library_file_is_outside_out(tmp_path: Path, capsys):
    conn, work, lib, src, dests = _fixture(tmp_path)
    conn.execute("UPDATE files SET dest_path=? WHERE id=3", (str(tmp_path / "elsewhere.jpg"),))
    conn.commit()
    _run(conn, work, lib, person=["Alice"])
    assert conn.execute("SELECT status FROM files WHERE id=3").fetchone()[0] == "copied"
    assert "not under --out" in capsys.readouterr().out
    assert conn.execute("SELECT COUNT(*) FROM actions WHERE file_id=3").fetchone()[0] == 0
    assert str(src / "a" / "IMG_3.jpg") not in _listed_paths(work)


def test_evict_marks_row_whose_library_file_is_already_gone(tmp_path: Path, capsys):
    conn, work, lib, src, dests = _fixture(tmp_path)
    dests[3].unlink()
    _run(conn, work, lib, person=["Alice"])
    row = conn.execute("SELECT status, dest_path FROM files WHERE id=3").fetchone()
    assert (row["status"], row["dest_path"]) == ("skipped_manual", None)
    assert "already gone" in capsys.readouterr().out


# ---- --move-sources ------------------------------------------------------------


def test_move_sources_relocates_originals_preserving_rel_path(tmp_path: Path):
    conn, work, lib, src, dests = _fixture(tmp_path)
    collect = tmp_path / "to_delete"
    _run(conn, work, lib, person=["Alice"], move_sources=str(collect))

    for rel in ALICE_SOURCES:
        assert not (src / rel).exists(), rel
        assert (collect / rel).exists(), rel
    assert (src / "a" / "IMG_5.jpg").exists()  # Bob's photo stays

    rows = {r["id"]: r["source_path"] for r in conn.execute("SELECT id, source_path FROM files")}
    assert rows[1] == str(collect / "a" / "IMG_1.jpg")
    assert rows[5] == str(src / "a" / "IMG_5.jpg")
    assert (1, str(collect / "a" / "IMG_1.jpg")) in _listed(work)
    actions = [r["action"] for r in conn.execute("SELECT action FROM actions")]
    assert actions.count("evicted_source") == 4


def test_move_sources_never_overwrites_and_skips_missing(tmp_path: Path, capsys):
    conn, work, lib, src, dests = _fixture(tmp_path)
    collect = tmp_path / "to_delete"
    (collect / "a").mkdir(parents=True)
    (collect / "a" / "IMG_1.jpg").write_bytes(b"pre-existing")
    (src / "a" / "IMG_3.jpg").unlink()
    _run(conn, work, lib, person=["Alice"], move_sources=str(collect))
    assert (collect / "a" / "IMG_1.jpg").read_bytes() == b"pre-existing"
    assert (collect / "a" / "IMG_1_1.jpg").read_bytes() == b"src1"
    assert "source already gone" in capsys.readouterr().out
    # the row whose source vanished is still evicted from the library
    assert conn.execute("SELECT status FROM files WHERE id=3").fetchone()[0] == "skipped_manual"


def test_move_sources_dry_run_touches_nothing(tmp_path: Path, capsys):
    conn, work, lib, src, dests = _fixture(tmp_path)
    collect = tmp_path / "to_delete"
    _run(conn, work, lib, person=["Alice"], move_sources=str(collect), dry_run=True)
    assert not collect.exists()
    assert (src / "a" / "IMG_1.jpg").exists()
    assert str(collect / "a" / "IMG_1.jpg") in capsys.readouterr().out
    assert conn.execute("SELECT source_path FROM files WHERE id=1").fetchone()[0] == str(
        src / "a" / "IMG_1.jpg"
    )
    assert not (work / "evicted_sources.txt").exists()


# ---- the bug this command exists to prevent ------------------------------------


def test_plan_after_evict_does_not_promote_the_twin(tmp_path: Path):
    """Row 2 is a byte-identical twin of evicted row 1: evict marks both, and plan leaves
    both alone. (A twin scanned AFTER the evict is covered in test_planner.py - plan makes
    it an exact dupe of the evicted row.)"""
    from photoflow.planner import cmd_plan

    conn, work, lib, src, dests = _fixture(tmp_path)
    _run(conn, work, lib, person=["Alice"])
    run_id = new_run(conn, "plan", {})
    with open(work / "logs" / f"plan_{run_id}.jsonl", "a", encoding="utf-8") as fh:
        cmd_plan(conn, work, run_id, fh, Args(lib), Config())

    rows = {r["id"]: r for r in conn.execute("SELECT id, status, role FROM files")}
    assert rows[2]["status"] == "skipped_manual" and rows[2]["role"] is None
    assert rows[1]["status"] == "skipped_manual"
    assert not any(rows[i]["role"] == "keep" for i in (1, 2, 3, 4))
    assert rows[5]["status"] == "copied" and rows[5]["role"] == "keep"


def test_move_sources_falls_back_to_basename_when_rel_path_is_null(tmp_path: Path):
    conn, work, lib, src, dests = _fixture(tmp_path)
    conn.execute("UPDATE files SET rel_path=NULL WHERE id=3")
    conn.commit()
    collect = tmp_path / "to_delete"
    _run(conn, work, lib, person=["Alice"], move_sources=str(collect))
    assert (collect / "IMG_3.jpg").read_bytes() == b"src3"
    assert conn.execute("SELECT source_path FROM files WHERE id=3").fetchone()[0] == str(
        collect / "IMG_3.jpg"
    )


def test_move_sources_skips_a_target_path_that_a_stale_manifest_row_still_owns(tmp_path: Path):
    """files.source_path is UNIQUE and scan never deletes rows: a stale row pointing at
    DIR/<rel> (file long gone) must not make the post-move UPDATE blow up."""
    conn, work, lib, src, dests = _fixture(tmp_path)
    collect = tmp_path / "to_delete"
    conn.execute(
        "INSERT INTO files(id, source_path, kind, ext, status, mtime, size) "
        "VALUES (99, ?, 'image', '.jpg', 'scanned', 1.0, 4)",
        (str(collect / "a" / "IMG_1.jpg"),),
    )
    conn.commit()
    _run(conn, work, lib, person=["Alice"], move_sources=str(collect))
    assert (collect / "a" / "IMG_1_1.jpg").read_bytes() == b"src1"
    assert not (collect / "a" / "IMG_1.jpg").exists()
    assert conn.execute("SELECT source_path FROM files WHERE id=1").fetchone()[0] == str(
        collect / "a" / "IMG_1_1.jpg"
    )
    assert conn.execute("SELECT status FROM files WHERE id=1").fetchone()[0] == "skipped_manual"


def test_evict_rerun_is_idempotent(tmp_path: Path, capsys):
    """A retry (by file id - evicted rows are no longer 'copied', so --person cannot re-find
    them) moves nothing, renames nothing, logs nothing twice, lists nothing twice."""
    conn, work, lib, src, dests = _fixture(tmp_path)
    collect = tmp_path / "to_delete"
    _run(conn, work, lib, person=["Alice"], move_sources=str(collect))
    first = (work / "evicted_sources.txt").read_text(encoding="utf-8")
    snapshot = sorted(str(p.relative_to(collect)) for p in collect.rglob("*") if p.is_file())

    _run(conn, work, lib, file_id=[1, 3], move_sources=str(collect))
    out = capsys.readouterr().out
    assert "already evicted" in out and "already in" in out

    assert (work / "evicted_sources.txt").read_text(encoding="utf-8") == first
    assert (
        sorted(str(p.relative_to(collect)) for p in collect.rglob("*") if p.is_file()) == snapshot
    )
    assert not (collect / "a" / "IMG_1_1.jpg").exists()
    actions = [r["action"] for r in conn.execute("SELECT action FROM actions")]
    assert actions.count("evicted") == 4
    assert actions.count("evicted_source") == 4
    lines = first.splitlines()
    assert len(lines) == len(set(lines)) == 4


def test_evict_rerun_with_move_sources_relocates_sources_of_already_evicted_rows(tmp_path: Path):
    """First run without --move-sources, second run with: rows are already evicted but
    their sources still need collecting."""
    conn, work, lib, src, dests = _fixture(tmp_path)
    _run(conn, work, lib, person=["Alice"])
    collect = tmp_path / "to_delete"
    _run(conn, work, lib, file_id=[1, 3], move_sources=str(collect))
    for rel in ALICE_SOURCES:
        assert (collect / rel).exists(), rel
    actions = [r["action"] for r in conn.execute("SELECT action FROM actions")]
    assert actions.count("evicted") == 4  # not logged a second time
    assert actions.count("evicted_source") == 4
    lines = _listed(work)
    assert len(lines) == 8  # 4 listed by run 1 (src/ paths) + 4 moved by run 2 (DIR paths)
    assert (1, str(collect / "a" / "IMG_1.jpg")) in lines


def test_evict_warns_when_move_sources_is_inside_a_source_root_or_out(tmp_path: Path, capsys):
    conn, work, lib, src, dests = _fixture(tmp_path)
    _run(conn, work, lib, person=["Alice"], move_sources=str(src / "to_delete"), dry_run=True)
    out = capsys.readouterr().out
    assert "WARNING: --move-sources is inside a source root" in out

    conn, work, lib, src, dests = _fixture(tmp_path / "second")
    _run(conn, work, lib, person=["Alice"], move_sources=str(lib / "to_delete"), dry_run=True)
    out = capsys.readouterr().out
    assert "WARNING: --move-sources is inside --out" in out


# ---- failure ordering (partial-row rule) ---------------------------------------


def _flaky(monkeypatch, suffix: str):
    real_move = shutil.move

    def flaky_move(s, d):
        if str(s).endswith(suffix):
            raise PermissionError("locked by another process")
        return real_move(s, d)

    monkeypatch.setattr(evict_mod.shutil, "move", flaky_move)


def test_evict_sidecar_move_failure_leaves_the_row_untouched(tmp_path: Path, monkeypatch, capsys):
    conn, work, lib, src, dests = _fixture(tmp_path)
    _flaky(monkeypatch, ".xmp")
    _run(conn, work, lib, person=["Alice"])

    assert dests[4].exists() and dests[4].with_name(dests[4].name + ".xmp").exists()
    assert conn.execute("SELECT status FROM files WHERE id=4").fetchone()[0] == "copied"
    assert not (work / "evicted" / "2020" / "01" / dests[4].name).exists()
    # rows 1 and 3 (no sidecar) still evicted
    assert conn.execute("SELECT status FROM files WHERE id=1").fetchone()[0] == "skipped_manual"
    actions = [(r["file_id"], r["action"]) for r in conn.execute("SELECT * FROM actions")]
    assert (4, "evict_error") in actions and (4, "evicted") not in actions
    assert "1 failed" in capsys.readouterr().out
    assert str(src / "a" / "IMG_1.cr2") not in _listed_paths(work)


def test_evict_main_move_failure_after_sidecar_moved_leaves_row_copied(tmp_path: Path, monkeypatch):
    conn, work, lib, src, dests = _fixture(tmp_path)
    _flaky(monkeypatch, ".cr2")
    _run(conn, work, lib, person=["Alice"])

    assert dests[4].exists()  # main still in the library
    assert (work / "evicted" / "2020" / "01" / (dests[4].name + ".xmp")).exists()  # orphan
    assert conn.execute("SELECT status FROM files WHERE id=4").fetchone()[0] == "copied"
    actions = [(r["file_id"], r["action"]) for r in conn.execute("SELECT * FROM actions")]
    assert (4, "evict_error") in actions and (4, "evicted") not in actions


def test_evict_source_move_failure_keeps_row_evicted_and_lists_unmoved_path(
    tmp_path: Path, monkeypatch, capsys
):
    conn, work, lib, src, dests = _fixture(tmp_path)
    _flaky(monkeypatch, "IMG_3.jpg")
    collect = tmp_path / "to_delete"
    _run(conn, work, lib, person=["Alice"], move_sources=str(collect))

    assert conn.execute("SELECT status FROM files WHERE id=3").fetchone()[0] == "skipped_manual"
    assert (src / "a" / "IMG_3.jpg").exists() and not (collect / "a" / "IMG_3.jpg").exists()
    assert conn.execute("SELECT source_path FROM files WHERE id=3").fetchone()[0] == str(
        src / "a" / "IMG_3.jpg"
    )
    actions = [(r["file_id"], r["action"]) for r in conn.execute("SELECT * FROM actions")]
    assert (3, "evict_error") in actions and (3, "evicted") in actions
    assert (3, str(src / "a" / "IMG_3.jpg")) in _listed(work)  # still reviewable by the owner
    assert (collect / "a" / "IMG_1.jpg").exists()  # the others moved fine
    assert "1 source(s) failed" in capsys.readouterr().out


def test_twin_skipped_in_review_is_still_marked_and_listed(tmp_path: Path):
    """A twin the owner skipped on the review page is skipped_manual with no dest_path,
    but was never evicted (no 'evicted' action) - it must be listed like any other twin."""
    conn, work, lib, src, dests = _fixture(tmp_path)
    conn.execute("UPDATE files SET status='skipped_manual', role=NULL, group_id=NULL WHERE id=2")
    conn.commit()
    _run(conn, work, lib, person=["Alice"])
    assert (2, str(src / "b" / "IMG_1 copy.jpg")) in _listed(work)
    n = conn.execute(
        "SELECT COUNT(*) FROM actions WHERE file_id=2 AND action='evicted'"
    ).fetchone()[0]
    assert n == 1


@pytest.mark.parametrize(
    "rel_path",
    [
        lambda tmp: str(tmp / "elsewhere" / "IMG_3.jpg"),  # absolute
        lambda tmp: "../../escape/IMG_3.jpg",  # parent traversal
        lambda tmp: "/rooted/IMG_3.jpg",  # rooted, no drive (is_absolute() is False on Windows)
    ],
    ids=["absolute", "dotdot", "rooted"],
)
def test_move_sources_falls_back_to_basename_when_rel_path_would_escape(tmp_path: Path, rel_path):
    """A hand-edited rel_path must never let the target escape DIR."""
    conn, work, lib, src, dests = _fixture(tmp_path)
    conn.execute("UPDATE files SET rel_path=? WHERE id=3", (rel_path(tmp_path),))
    conn.commit()
    collect = tmp_path / "to_delete"
    before = {p for p in tmp_path.rglob("*") if p.is_file()}
    _run(conn, work, lib, person=["Alice"], move_sources=str(collect))
    assert (collect / "IMG_3.jpg").read_bytes() == b"src3"
    new_files = {p for p in tmp_path.rglob("*") if p.is_file()} - before
    assert all(collect in p.parents or work in p.parents for p in new_files), new_files
    assert not (tmp_path / "elsewhere").exists() and not (tmp_path / "escape").exists()


# ---- CLI -----------------------------------------------------------------------


def test_cli_evict_runs_end_to_end(tmp_path: Path):
    conn, work, lib, src, dests = _fixture(tmp_path)
    conn.close()
    proc = pf(work, "evict", "--out", str(lib), "--person", "Alice", "--only-alone", "--dry-run")
    assert "DRY" in proc.stdout
    assert dests[1].exists()
    pf(work, "evict", "--out", str(lib), "--person", "Alice", "--file-id", "5")
    statuses = {r["id"]: r["status"] for r in q(work, "SELECT id, status FROM files")}
    assert statuses == {i: "skipped_manual" for i in (1, 2, 3, 4, 5)}
    assert not dests[5].exists()


def test_rerun_without_move_sources_lists_nothing_new(tmp_path: Path, capsys):
    conn, work, lib, src, dests = _fixture(tmp_path)
    _run(conn, work, lib, person=["Alice"])
    first = (work / "evicted_sources.txt").read_text(encoding="utf-8")
    _run(conn, work, lib, file_id=[1, 3])
    out = capsys.readouterr().out
    assert "sources: 0 newly listed" in out
    assert "#1 " in out  # already-evicted lines carry the id too
    assert (work / "evicted_sources.txt").read_text(encoding="utf-8") == first


def test_evict_resets_enrich_applied_state(tmp_path: Path):
    """If the owner later reverses an eviction and the file is re-copied, `enrich apply`
    must not skip it because the old applied_sig still matches."""
    conn, work, lib, src, dests = _fixture(tmp_path)
    for fid in (1, 5):
        conn.execute(
            "INSERT INTO enrich_state(file_id, faces_done, tags_done, applied, applied_sig, "
            "errors) VALUES (?,1,1,1,'sig',2)",
            (fid,),
        )
    conn.commit()
    _run(conn, work, lib, person=["Alice"])
    rows = {r["file_id"]: dict(r) for r in conn.execute("SELECT * FROM enrich_state")}
    assert rows[1]["applied"] == 0 and rows[1]["applied_sig"] is None
    assert (rows[1]["faces_done"], rows[1]["tags_done"], rows[1]["errors"]) == (1, 1, 2)
    assert rows[5]["applied"] == 1 and rows[5]["applied_sig"] == "sig"
