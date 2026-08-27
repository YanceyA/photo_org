"""evict: move a person's photos out of the library (never delete).

No exiftool / model stack needed: manifest rows, faces and library files are built directly.
"""

from pathlib import Path

import pytest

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


def test_select_unknown_person_fails_with_suggestions(tmp_path: Path, capsys):
    conn, *_ = _fixture(tmp_path)
    with pytest.raises(SystemExit):
        select_files(conn, ["alice"], [], only_alone=False)
    out = capsys.readouterr().out
    assert "Alice" in out  # near-miss suggestion (case-insensitive match)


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
