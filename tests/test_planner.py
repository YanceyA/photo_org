"""Unit tests for cmd_plan: keeper preference, idempotence, live-pair dates."""

import csv
import os
import shutil
import sqlite3
from collections import defaultdict
from pathlib import Path

import pytest
from conftest import _gradient, _set_exif, pf, q

pytestmark = pytest.mark.exiftool

MTIME_2018 = 1514764800  # 2018-01-01 UTC
MTIME_2020 = 1577836800  # 2020-01-01 UTC


def test_keeper_prefers_earliest_mtime(tmp_path: Path):
    work = tmp_path / "work"
    src = tmp_path / "src"
    src.mkdir()
    later = src / "later.jpg"
    _gradient(640, 480, seed=21).save(later, "JPEG", quality=92)
    earlier = src / "earlier.jpg"
    shutil.copy2(later, earlier)
    os.utime(later, (MTIME_2020, MTIME_2020))
    os.utime(earlier, (MTIME_2018, MTIME_2018))

    pf(work, "scan", str(src))
    pf(work, "plan")

    rows = {Path(r["source_path"]).name: r for r in q(work, "SELECT * FROM files")}
    assert rows["earlier.jpg"]["role"] == "keep"
    assert rows["later.jpg"]["role"] == "exact_dupe"
    assert rows["later.jpg"]["dupe_of"] == rows["earlier.jpg"]["id"]


def test_keeper_prefers_already_copied(tmp_path: Path):
    work = tmp_path / "work"
    lib = tmp_path / "lib"
    src1 = tmp_path / "src1"
    src1.mkdir()
    orig = src1 / "photo.jpg"
    _gradient(640, 480, seed=22).save(orig, "JPEG", quality=92)
    os.utime(orig, (MTIME_2020, MTIME_2020))

    pf(work, "scan", str(src1))
    pf(work, "plan")
    pf(work, "apply", "--out", str(lib))
    assert q(work, "SELECT status FROM files")[0]["status"] == "copied"

    # byte-copy with an EARLIER mtime: mtime alone would crown it keeper,
    # proving copied-status takes precedence over mtime in the sort key
    src2 = tmp_path / "src2"
    src2.mkdir()
    twin = src2 / "photo_twin.jpg"
    shutil.copy2(orig, twin)
    os.utime(twin, (MTIME_2018, MTIME_2018))

    pf(work, "scan", str(src2))
    pf(work, "plan")

    rows = {Path(r["source_path"]).name: r for r in q(work, "SELECT * FROM files")}
    assert rows["photo.jpg"]["role"] == "keep"
    assert rows["photo_twin.jpg"]["role"] == "exact_dupe"
    assert rows["photo_twin.jpg"]["dupe_of"] == rows["photo.jpg"]["id"]

    before = {p for p in lib.rglob("*") if p.is_file()}
    pf(work, "apply", "--out", str(lib))
    after = {p for p in lib.rglob("*") if p.is_file()}
    assert after == before  # library gained zero files


def test_plan_is_idempotent(photo_fixture: Path, tmp_path: Path):
    work = tmp_path / "work"
    pf(work, "scan", str(photo_fixture))

    def snapshot():
        rows = q(
            work,
            "SELECT source_path, role, dupe_of, status, group_id FROM files ORDER BY source_path",
        )
        flat = [(r["source_path"], r["role"], r["dupe_of"], r["status"]) for r in rows]
        # group_id numbering may differ between runs; compare group membership
        groups = defaultdict(set)
        for r in rows:
            if r["group_id"] is not None:
                groups[r["group_id"]].add(r["source_path"])
        return flat, {frozenset(v) for v in groups.values()}

    pf(work, "plan")
    first = snapshot()
    pf(work, "plan")
    second = snapshot()
    assert first == second


def test_live_pair_video_inherits_date(tmp_path: Path):
    work = tmp_path / "work"
    src = tmp_path / "src"
    src.mkdir()
    jpg = src / "clip.jpg"
    _gradient(640, 480, seed=23).save(jpg, "JPEG", quality=92)
    _set_exif(jpg, DateTimeOriginal="2017:05:01 09:15:30", Model="Apple iPhone 7")
    # kind classification is by extension; content (and missing exif) don't matter
    (src / "clip.mp4").write_bytes(b"fakevideo" * 64)

    pf(work, "scan", str(src))
    pf(work, "plan")

    rows = {Path(r["source_path"]).name: r for r in q(work, "SELECT * FROM files")}
    mp4 = rows["clip.mp4"]
    assert mp4["role"] == "live_pair"
    assert mp4["date_source"] == "exif"
    assert mp4["date_taken"] == rows["clip.jpg"]["date_taken"] == "2017-05-01T09:15:30"


# ---- exact twins of a rejected (skipped_manual) file must never be resurrected


def _near_dupe_pair(folder: Path) -> tuple[Path, Path]:
    """Two pHash-identical, byte-different JPEGs (same recipe as the conftest sunset pair)."""
    folder.mkdir(parents=True, exist_ok=True)
    big, small = folder / "sunset_big.jpg", folder / "sunset_small.jpg"
    img = _gradient(1000, 750, seed=11)
    img.save(big, "JPEG", quality=92)
    img.resize((400, 300)).save(small, "JPEG", quality=70)
    return big, small


def _decide(work: Path, decisions: dict[str, str]) -> None:
    """Run review, then fill decisions.csv by source file name."""
    pf(work, "review")
    dec = work / "decisions.csv"
    with open(dec, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    for r in rows:
        r["decision"] = decisions[Path(r["source_path"]).name]
    with open(dec, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=rows[0].keys())
        w.writeheader()
        w.writerows(rows)


def _by_name(work: Path) -> dict[str, dict]:
    return {Path(r["source_path"]).name: dict(r) for r in q(work, "SELECT * FROM files")}


def _lib_files(lib: Path) -> set[Path]:
    return {p for p in lib.rglob("*") if p.is_file()} if lib.exists() else set()


def test_twin_of_rejected_file_is_exact_dupe_not_keeper(tmp_path: Path):
    work, lib = tmp_path / "work", tmp_path / "lib"
    _, small = _near_dupe_pair(tmp_path / "src")
    pf(work, "scan", str(tmp_path / "src"))
    pf(work, "plan")
    _decide(work, {"sunset_big.jpg": "skip", "sunset_small.jpg": "skip"})
    pf(work, "apply", "--out", str(lib))
    rejected = _by_name(work)["sunset_small.jpg"]
    assert rejected["status"] == "skipped_manual"
    assert _lib_files(lib) == set()

    # a backup folder holds a byte-identical copy of the rejected file
    backup = tmp_path / "backup"
    backup.mkdir()
    shutil.copy2(small, backup / "twin.jpg")
    shutil.copy2(small, backup / "twin2.jpg")
    pf(work, "scan", str(backup))
    pf(work, "plan")

    rows = _by_name(work)
    twin = rows["twin.jpg"]
    assert twin["role"] == "exact_dupe"  # not keep / review
    assert twin["dupe_of"] == rejected["id"]
    assert twin["group_id"] is not None
    assert twin["status"] == "planned"
    twin2 = rows["twin2.jpg"]  # every twin: same anchor, one shared group
    assert (twin2["role"], twin2["dupe_of"]) == ("exact_dupe", rejected["id"])
    assert twin2["group_id"] == twin["group_id"] != rejected["group_id"]
    assert rows["sunset_small.jpg"] == rejected  # the manual decision row is untouched

    pf(work, "apply", "--out", str(lib))
    assert _by_name(work)["twin.jpg"]["status"] == "skipped_dupe"
    assert _by_name(work)["twin2.jpg"]["status"] == "skipped_dupe"
    assert _lib_files(lib) == set()  # the rejected content was not resurrected

    # idempotent: another plan/apply round changes nothing
    pf(work, "plan")
    pf(work, "apply", "--out", str(lib))
    rows = _by_name(work)
    assert rows["twin.jpg"]["role"] == "exact_dupe"
    assert rows["twin.jpg"]["status"] == "skipped_dupe"
    assert rows["sunset_small.jpg"] == rejected
    assert _lib_files(lib) == set()


def test_twin_of_rejected_file_does_not_reopen_review_with_copied_near_dupe(tmp_path: Path):
    work, lib = tmp_path / "work", tmp_path / "lib"
    _, small = _near_dupe_pair(tmp_path / "src")
    pf(work, "scan", str(tmp_path / "src"))
    pf(work, "plan")
    _decide(work, {"sunset_big.jpg": "keep", "sunset_small.jpg": "skip"})
    pf(work, "apply", "--out", str(lib))
    before_rows = _by_name(work)
    assert before_rows["sunset_big.jpg"]["status"] == "copied"
    assert before_rows["sunset_small.jpg"]["status"] == "skipped_manual"
    before_lib = _lib_files(lib)

    backup = tmp_path / "backup"
    backup.mkdir()
    shutil.copy2(small, backup / "twin.jpg")
    pf(work, "scan", str(backup))
    out = pf(work, "plan").stdout
    assert "0 near-dupe groups need review" in out

    rows = _by_name(work)
    assert rows["twin.jpg"]["role"] == "exact_dupe"
    assert rows["twin.jpg"]["dupe_of"] == before_rows["sunset_small.jpg"]["id"]
    assert rows["sunset_big.jpg"]["role"] == "keep"  # copied keeper not dragged back to review
    assert rows["sunset_big.jpg"]["status"] == "copied"
    assert rows["sunset_small.jpg"] == before_rows["sunset_small.jpg"]
    assert not q(work, "SELECT id FROM files WHERE status='review'")

    pf(work, "apply", "--out", str(lib))
    assert _by_name(work)["twin.jpg"]["status"] == "skipped_dupe"
    assert _lib_files(lib) == before_lib

    # decisions.csv carry-forward still works: the skip survives regeneration
    pf(work, "review")
    with open(work / "decisions.csv", newline="", encoding="utf-8") as f:
        kept = {r["file_id"]: r["decision"] for r in csv.DictReader(f) if r["decision"]}
    assert kept == {str(before_rows["sunset_small.jpg"]["id"]): "skip"}


def test_copied_member_stays_keeper_when_group_also_has_a_rejected_member(tmp_path: Path):
    work, lib = tmp_path / "work", tmp_path / "lib"
    src = tmp_path / "src"
    src.mkdir()
    first = src / "first.jpg"
    _gradient(640, 480, seed=24).save(first, "JPEG", quality=92)
    shutil.copy2(first, src / "second.jpg")
    os.utime(first, (MTIME_2018, MTIME_2018))
    os.utime(src / "second.jpg", (MTIME_2020, MTIME_2020))
    pf(work, "scan", str(src))
    pf(work, "plan")
    pf(work, "apply", "--out", str(lib))
    assert _by_name(work)["first.jpg"]["status"] == "copied"

    # copied + skipped_manual in one hash group: what a pre-fix workdir holds (a twin of a
    # rejected file was promoted and copied) and what evict leaves when one library move
    # fails. Set up directly - the fixed planner no longer produces it.
    conn = sqlite3.connect(work / "photoflow.db")
    conn.execute("UPDATE files SET status='skipped_manual' WHERE source_path LIKE '%second.jpg'")
    conn.commit()
    conn.close()
    rejected = _by_name(work)["second.jpg"]
    before_lib = _lib_files(lib)

    backup = tmp_path / "backup"
    backup.mkdir()
    shutil.copy2(first, backup / "third.jpg")
    os.utime(backup / "third.jpg", (MTIME_2018 - 86400, MTIME_2018 - 86400))
    pf(work, "scan", str(backup))
    pf(work, "plan")

    rows = _by_name(work)
    assert rows["first.jpg"]["role"] == "keep"
    assert rows["first.jpg"]["status"] == "copied"
    assert rows["third.jpg"]["role"] == "exact_dupe"
    assert rows["third.jpg"]["dupe_of"] == rows["first.jpg"]["id"]
    assert rows["third.jpg"]["group_id"] == rows["first.jpg"]["group_id"]
    assert rows["second.jpg"] == rejected

    pf(work, "apply", "--out", str(lib))
    assert _by_name(work)["third.jpg"]["status"] == "skipped_dupe"
    assert _lib_files(lib) == before_lib


def test_rejected_file_twin_never_becomes_a_raw_pair_keeper(tmp_path: Path):
    work, lib = tmp_path / "work", tmp_path / "lib"
    _, small = _near_dupe_pair(tmp_path / "src")
    pf(work, "scan", str(tmp_path / "src"))
    pf(work, "plan")
    _decide(work, {"sunset_big.jpg": "skip", "sunset_small.jpg": "skip"})
    pf(work, "apply", "--out", str(lib))

    # the twin sits beside a same-stem RAW: the RAW is a new file and is kept on its own,
    # but the twin must stay an exact dupe rather than being upgraded to raw_jpeg_pair
    backup = tmp_path / "backup"
    backup.mkdir()
    shutil.copy2(small, backup / "shot.jpg")
    (backup / "shot.dng").write_bytes(b"\x00RAWPAYLOAD" * 32)
    pf(work, "scan", str(backup))
    pf(work, "plan")

    rows = _by_name(work)
    assert rows["shot.jpg"]["role"] == "exact_dupe"
    assert rows["shot.jpg"]["dupe_of"] == rows["sunset_small.jpg"]["id"]
    assert rows["shot.dng"]["role"] == "keep"

    pf(work, "apply", "--out", str(lib))
    assert _by_name(work)["shot.jpg"]["status"] == "skipped_dupe"
    assert not [p for p in _lib_files(lib) if p.suffix.lower() in (".jpg", ".jpeg")]


def test_twin_scanned_after_evict_is_exact_dupe_and_error_row_is_untouched(tmp_path: Path):
    work, lib = tmp_path / "work", tmp_path / "lib"
    src = tmp_path / "src"
    src.mkdir()
    photo = src / "photo.jpg"
    _gradient(640, 480, seed=25).save(photo, "JPEG", quality=92)
    shutil.copy2(photo, src / "broken.jpg")
    pf(work, "scan", str(src))
    pf(work, "plan")

    # evict-shaped anchor (derived state cleared, see evict.py) + a durable error twin
    conn = sqlite3.connect(work / "photoflow.db")
    conn.execute(
        "UPDATE files SET status='skipped_manual', dest_path=NULL, role=NULL, group_id=NULL, "
        "dupe_of=NULL WHERE source_path LIKE '%photo.jpg'"
    )
    conn.execute(
        "UPDATE files SET status='error', error='disk full', role=NULL, group_id=NULL, "
        "dupe_of=NULL WHERE source_path LIKE '%broken.jpg'"
    )
    conn.commit()
    conn.close()
    before = _by_name(work)

    # the upgrade path too: this twin sits in the manifest as a pre-fix 'review' row
    backup = tmp_path / "backup"
    backup.mkdir()
    shutil.copy2(photo, backup / "later.jpg")
    pf(work, "scan", str(backup))
    conn = sqlite3.connect(work / "photoflow.db")
    conn.execute(
        "UPDATE files SET status='review', role='review' WHERE source_path LIKE '%later.jpg'"
    )
    conn.commit()
    conn.close()
    pf(work, "plan")

    rows = _by_name(work)
    assert rows["later.jpg"]["role"] == "exact_dupe"
    assert rows["later.jpg"]["dupe_of"] == before["photo.jpg"]["id"]  # never the error row
    assert rows["later.jpg"]["status"] == "planned"
    assert rows["photo.jpg"] == before["photo.jpg"]
    assert rows["broken.jpg"] == before["broken.jpg"]

    pf(work, "apply", "--out", str(lib))
    rows = _by_name(work)
    assert rows["later.jpg"]["status"] == "skipped_dupe"
    assert rows["broken.jpg"] == before["broken.jpg"]
    assert _lib_files(lib) == set()
