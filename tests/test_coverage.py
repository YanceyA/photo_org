"""verify-coverage: is every media file in a folder safely in the library?

No exiftool needed: manifest rows and library files are built directly.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

from conftest import q

from photoflow.config import Config
from photoflow.coverage import analyze, cmd_verify_coverage
from photoflow.db import new_run, open_db
from photoflow.hashing import content_hash


class Args:
    def __init__(self, folders, **kw):
        self.folders = [str(f) for f in folders]
        self.out = kw.get("out")
        self.rehash = kw.get("rehash", False)
        self.deep = kw.get("deep", False)
        self.rejected_ok = kw.get("rejected_ok", False)
        self.skip_excluded_dirs = kw.get("skip_excluded_dirs", False)
        self.json = kw.get("json", False)
        self.report = kw.get("report")


def _put(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _row(conn, src: Path, status: str, dest: Path | None = None, **over) -> int:
    """Insert a manifest row describing src as scan would have recorded it."""
    st = src.stat()
    vals = {
        "source_path": str(src),
        "size": st.st_size,
        "mtime": st.st_mtime,
        "ext": src.suffix.lower(),
        "kind": "image",
        "content_hash": content_hash(src),
        "status": status,
        "dest_path": str(dest) if dest else None,
    } | over
    cur = conn.execute(
        f"INSERT INTO files({','.join(vals)}) VALUES ({','.join('?' * len(vals))})",
        tuple(vals.values()),
    )
    conn.commit()
    return cur.lastrowid


def _copied(conn, src: Path, lib: Path, name: str | None = None, **over) -> Path:
    """A source file that apply copied into lib/2020/01/."""
    dest = _put(lib / "2020" / "01" / (name or src.name), src.read_bytes() + b"<xmp>")
    _row(conn, src, "copied", dest, **over)
    return dest


def _env(tmp_path: Path):
    work, lib, folder = tmp_path / "work", tmp_path / "lib", tmp_path / "folder"
    folder.mkdir()
    return open_db(work), work, lib, folder


def _analyze(conn, folder, **kw):
    return analyze(conn, [Path(folder)], Config(), **kw)


# ---- the core test: every media hash is a copied library file ---------------------


def test_folder_whose_media_is_all_in_the_library_is_safe(tmp_path: Path):
    conn, work, lib, folder = _env(tmp_path)
    for n in range(3):
        _copied(conn, _put(folder / "sub" / f"p{n}.jpg", b"photo-%d" % n), lib)

    rep = _analyze(conn, folder)

    assert rep["verdict"] == "SAFE"
    assert rep["safe"] is True
    assert rep["media"]["total"] == 3
    assert rep["media"]["covered"] == 3
    assert rep["identified"] == {"manifest": 3, "hashed": 0}  # unchanged files are not re-read
    assert rep["not_covered"] == []


def test_a_copy_the_manifest_never_saw_is_recognised_by_content(tmp_path: Path):
    conn, work, lib, folder = _env(tmp_path)
    elsewhere = _put(tmp_path / "scanned" / "a.jpg", b"same-bytes")
    _copied(conn, elsewhere, lib)
    _put(folder / "renamed copy.jpg", b"same-bytes")  # not in the manifest at this path

    rep = _analyze(conn, folder)

    assert rep["verdict"] == "SAFE"
    assert rep["identified"] == {"manifest": 0, "hashed": 1}


def test_file_unknown_to_the_manifest_makes_the_folder_unsafe(tmp_path: Path):
    conn, work, lib, folder = _env(tmp_path)
    _copied(conn, _put(folder / "ok.jpg", b"ok"), lib)
    new = _put(folder / "never_scanned.arw", b"raw-bytes")

    rep = _analyze(conn, folder)

    assert rep["verdict"] == "NOT_SAFE"
    assert rep["media"]["covered"] == 1
    assert rep["media"]["unknown"] == 1
    assert [(f["path"], f["category"]) for f in rep["not_covered"]] == [(str(new), "unknown")]


def test_source_edited_since_the_scan_is_rehashed_not_trusted(tmp_path: Path):
    conn, work, lib, folder = _env(tmp_path)
    src = _put(folder / "edited.jpg", b"original")
    _copied(conn, src, lib)
    src.write_bytes(b"edited in place, longer")  # manifest row still has the old hash

    rep = _analyze(conn, folder)

    assert rep["verdict"] == "NOT_SAFE"
    assert rep["media"]["unknown"] == 1
    assert rep["identified"] == {"manifest": 0, "hashed": 1}


def test_rehash_ignores_the_manifest_shortcut(tmp_path: Path):
    conn, work, lib, folder = _env(tmp_path)
    src = _put(folder / "a.jpg", b"aaaa")
    _copied(conn, src, lib)
    st = src.stat()
    src.write_bytes(b"bbbb")  # same size, and the mtime is put back: only a re-hash sees it
    os.utime(src, (st.st_atime, st.st_mtime))

    assert _analyze(conn, folder)["verdict"] == "SAFE"
    rep = _analyze(conn, folder, rehash=True)
    assert rep["verdict"] == "NOT_SAFE"
    assert rep["identified"] == {"manifest": 0, "hashed": 1}


def test_planned_but_not_yet_copied_is_pending(tmp_path: Path):
    conn, work, lib, folder = _env(tmp_path)
    src = _put(folder / "waiting.jpg", b"waiting")
    _row(conn, src, "planned")
    _row(conn, _put(tmp_path / "other" / "twin.jpg", b"waiting"), "skipped_dupe")

    rep = _analyze(conn, folder)

    assert rep["verdict"] == "NOT_SAFE"
    assert rep["media"]["pending"] == 1
    assert rep["not_covered"][0]["category"] == "pending"


def test_rejected_content_blocks_unless_rejected_ok(tmp_path: Path):
    conn, work, lib, folder = _env(tmp_path)
    _row(conn, _put(folder / "rejected.jpg", b"nope"), "skipped_manual")
    _row(conn, _put(folder / "twin_of_rejected.jpg", b"nope"), "skipped_dupe")

    rep = _analyze(conn, folder)
    assert rep["verdict"] == "NOT_SAFE"
    assert rep["media"]["rejected"] == 2

    rep = _analyze(conn, folder, rejected_ok=True)
    assert rep["verdict"] == "SAFE"
    assert rep["media"]["rejected"] == 2  # still reported, just not blocking
    assert {f["category"] for f in rep["not_covered"]} == {"rejected"}


def test_error_row_is_not_coverage(tmp_path: Path):
    conn, work, lib, folder = _env(tmp_path)
    _row(conn, _put(folder / "failed.jpg", b"failed"), "error")
    assert _analyze(conn, folder)["media"]["pending"] == 1


# ---- the library file itself is checked on disk -----------------------------------


def test_copied_row_whose_library_file_is_gone_is_not_covered(tmp_path: Path):
    conn, work, lib, folder = _env(tmp_path)
    dest = _copied(conn, _put(folder / "a.jpg", b"a"), lib)
    dest.unlink()

    rep = _analyze(conn, folder)

    assert rep["verdict"] == "NOT_SAFE"
    assert rep["media"]["library_missing"] == 1
    assert rep["not_covered"][0]["library_path"] == str(dest)


def test_empty_library_file_is_not_covered(tmp_path: Path):
    conn, work, lib, folder = _env(tmp_path)
    dest = _copied(conn, _put(folder / "a.jpg", b"a"), lib)
    dest.write_bytes(b"")
    assert _analyze(conn, folder)["media"]["library_missing"] == 1


def test_any_one_good_library_copy_is_enough(tmp_path: Path):
    conn, work, lib, folder = _env(tmp_path)
    gone = _copied(conn, _put(tmp_path / "x" / "a.jpg", b"a"), lib, name="gone.jpg")
    gone.unlink()
    _copied(conn, _put(folder / "a.jpg", b"a"), lib, name="present.jpg")
    assert _analyze(conn, folder)["verdict"] == "SAFE"


def test_out_reroots_dest_paths_recorded_under_an_old_library_root(tmp_path: Path):
    conn, work, lib, folder = _env(tmp_path)
    old = tmp_path / "old_drive" / "photos_org"
    dated = _put(folder / "dated.jpg", b"dated")
    undated = _put(folder / "undated.jpg", b"undated")
    _put(lib / "2019" / "03" / "20190304_dated_abcd1234.jpg", b"dated+xmp")
    _put(lib / "unknown-date" / "undated_abcd5678.jpg", b"undated+xmp")
    _row(conn, dated, "copied", old / "2019" / "03" / "20190304_dated_abcd1234.jpg")
    _row(conn, undated, "copied", old / "unknown-date" / "undated_abcd5678.jpg")

    assert _analyze(conn, folder)["media"]["library_missing"] == 2  # old root is gone
    rep = _analyze(conn, folder, out_root=lib)
    assert rep["verdict"] == "SAFE"
    assert rep["library"]["rerooted"] == 2
    assert rep["library"]["root"] == str(lib)


def test_deep_catches_a_raw_library_copy_with_different_bytes(tmp_path: Path):
    conn, work, lib, folder = _env(tmp_path)
    raw = _put(folder / "shot.arw", b"raw-sensor-data")
    dest = _put(lib / "2020" / "01" / "shot.arw", b"raw-sensor-data")
    _row(conn, raw, "copied", dest, kind="raw")
    jpg = _put(folder / "shot.jpg", b"jpeg")
    _copied(conn, jpg, lib)  # embedded XMP: bytes legitimately differ, deep can't compare

    rep = _analyze(conn, folder, deep=True)
    assert rep["verdict"] == "SAFE"
    assert rep["library"]["deep_verified"] == 1
    assert rep["library"]["deep_not_comparable"] == 1

    dest.write_bytes(b"raw-sensor-dat\x00")  # same size, corrupted
    assert _analyze(conn, folder)["verdict"] == "SAFE"  # existence check alone can't see it
    rep = _analyze(conn, folder, deep=True)
    assert rep["verdict"] == "NOT_SAFE"
    assert rep["media"]["library_mismatch"] == 1


# ---- what photoflow cannot vouch for ----------------------------------------------


def test_non_media_and_sidecars_are_reported_but_do_not_decide_the_verdict(tmp_path: Path):
    conn, work, lib, folder = _env(tmp_path)
    _copied(conn, _put(folder / "a.jpg", b"a"), lib)
    _put(folder / "Catalog.cocatalogdb", b"edits")
    _put(folder / "notes.pdf", b"pdf")
    _put(folder / "more.pdf", b"pdf2")
    _put(folder / "videos.zip", b"zip")
    _put(folder / "a.xmp", b"<xmp/>")
    _put(folder / ".hidden", b"dot")

    rep = _analyze(conn, folder)

    assert rep["verdict"] == "SAFE"
    other = rep["other_files"]
    assert other["sidecars"] == 1
    assert other["non_media"] == 5
    assert other["by_ext"][".pdf"] == 2
    assert [Path(p).name for p in other["catalogs"]] == ["Catalog.cocatalogdb"]
    assert [Path(p).name for p in other["archives"]] == ["videos.zip"]
    assert any("not inspected" in w for w in rep["warnings"])


def test_media_in_a_scan_excluded_dir_still_counts_unless_skipped(tmp_path: Path):
    conn, work, lib, folder = _env(tmp_path)
    _copied(conn, _put(folder / "a.jpg", b"a"), lib)
    _put(folder / "Cache" / "preview.jpg", b"derivative")

    rep = _analyze(conn, folder)
    assert rep["verdict"] == "NOT_SAFE"
    assert rep["not_covered"][0]["in_excluded_dir"] is True
    assert rep["media"]["unknown_in_excluded_dirs"] == 1

    rep = _analyze(conn, folder, skip_excluded_dirs=True)
    assert rep["verdict"] == "SAFE"
    assert rep["walk"]["excluded_dirs_skipped"] == 1


def test_last_source_copy_is_counted(tmp_path: Path):
    conn, work, lib, folder = _env(tmp_path)
    _copied(conn, _put(folder / "only_here.jpg", b"only"), lib)
    _copied(conn, _put(folder / "also_elsewhere.jpg", b"both"), lib, name="b.jpg")
    _row(conn, _put(tmp_path / "backup" / "b.jpg", b"both"), "skipped_dupe")
    _copied(conn, _put(folder / "twin_deleted.jpg", b"gone"), lib, name="c.jpg")
    gone = _put(tmp_path / "backup" / "c.jpg", b"gone")
    _row(conn, gone, "skipped_dupe")
    gone.unlink()  # the manifest remembers it, the disk does not

    rep = _analyze(conn, folder)

    assert rep["verdict"] == "SAFE"  # informational: it does not block
    red = rep["redundancy"]
    assert red["last_source_copy"] == 2
    assert sorted(Path(p).name for p in red["examples"]) == ["only_here.jpg", "twin_deleted.jpg"]


def test_copies_inside_another_verified_folder_do_not_count_as_surviving(tmp_path: Path):
    conn, work, lib, folder = _env(tmp_path)
    other = tmp_path / "folder2"
    _copied(conn, _put(folder / "a.jpg", b"a"), lib)
    _row(conn, _put(other / "a.jpg", b"a"), "skipped_dupe")

    rep = analyze(conn, [folder, other], Config())

    assert rep["media"]["total"] == 2
    assert rep["redundancy"]["last_source_copy"] == 2


# ---- the command ------------------------------------------------------------------


def _run(conn, work, args) -> int:
    run_id = new_run(conn, "verify-coverage", {})
    (work / "logs").mkdir(exist_ok=True)
    with open(work / "logs" / f"test_{run_id}.jsonl", "a", encoding="utf-8") as fh:
        return cmd_verify_coverage(conn, work, run_id, fh, args, Config())


def test_command_exit_codes_and_text_report(tmp_path: Path, capsys):
    conn, work, lib, folder = _env(tmp_path)
    _copied(conn, _put(folder / "a.jpg", b"a"), lib)

    assert _run(conn, work, Args([folder])) == 0
    assert "VERDICT: SAFE" in capsys.readouterr().out

    new = _put(folder / "new.jpg", b"new")
    assert _run(conn, work, Args([folder])) == 1
    out = capsys.readouterr().out
    assert "VERDICT: NOT SAFE" in out
    assert str(new) in out

    assert _run(conn, work, Args([tmp_path / "no_such_folder"])) == 2
    assert "VERDICT" not in capsys.readouterr().out


def test_command_never_changes_the_manifest_rows_or_the_folder(tmp_path: Path):
    conn, work, lib, folder = _env(tmp_path)
    _copied(conn, _put(folder / "a.jpg", b"a"), lib)
    _put(folder / "new.jpg", b"new")
    before_rows = [tuple(r) for r in conn.execute("SELECT * FROM files ORDER BY id")]
    before_files = {p: (p.stat().st_size, p.stat().st_mtime) for p in folder.rglob("*")}

    _run(conn, work, Args([folder], deep=True, rehash=True))

    assert [tuple(r) for r in conn.execute("SELECT * FROM files ORDER BY id")] == before_rows
    assert {p: (p.stat().st_size, p.stat().st_mtime) for p in folder.rglob("*")} == before_files
    logged = conn.execute("SELECT detail FROM actions WHERE action='verify_coverage'").fetchall()
    assert len(logged) == 1 and "NOT_SAFE" in logged[0]["detail"]


def test_report_file_lists_every_media_file(tmp_path: Path, capsys):
    conn, work, lib, folder = _env(tmp_path)
    dest = _copied(conn, _put(folder / "a.jpg", b"a"), lib)
    _put(folder / "new.jpg", b"new")
    report = tmp_path / "out" / "report.json"

    _run(conn, work, Args([folder], report=str(report)))

    data = json.loads(report.read_text(encoding="utf-8"))
    files = {Path(f["path"]).name: f for f in data["files"]}
    assert files["a.jpg"]["category"] == "covered"
    assert files["a.jpg"]["library_path"] == str(dest)
    assert files["new.jpg"]["category"] == "unknown"
    assert data["verdict"] == "NOT_SAFE"


def test_cli_json_output_and_exit_code(tmp_path: Path):
    conn, work, lib, folder = _env(tmp_path)
    _copied(conn, _put(folder / "a.jpg", b"a"), lib)
    _put(folder / "new.jpg", b"new")
    conn.close()

    def cli(*extra):
        return subprocess.run(
            [sys.executable, "-m", "photoflow", "--workdir", str(work), "verify-coverage"]
            + [str(folder), *extra],
            capture_output=True,
            text=True,
        )

    proc = cli("--json", "--out", str(lib))
    assert proc.returncode == 1
    data = json.loads(proc.stdout)  # stdout is pure JSON; progress goes to stderr
    assert data["verdict"] == "NOT_SAFE"
    assert data["media"] == {
        "total": 2,
        "covered": 1,
        "library_missing": 0,
        "library_mismatch": 0,
        "library_inside_folder": 0,
        "rejected": 0,
        "pending": 0,
        "unknown": 1,
        "unsupported_media": 0,
        "unreadable": 0,
        "unknown_in_excluded_dirs": 0,
    }

    (folder / "new.jpg").unlink()
    proc = cli()
    assert proc.returncode == 0
    assert "VERDICT: SAFE" in proc.stdout
    assert len(q(work, "SELECT id FROM files")) == 1


# ---- false-SAFE regressions (code review) -----------------------------------------


def _raw_in_library(conn, lib: Path, src: Path) -> Path:
    """A RAW whose library copy is byte-identical to the source, as apply leaves it."""
    dest = _put(lib / "2020" / "01" / f"20200101_{src.stem}_abcd1234{src.suffix}", src.read_bytes())
    _row(conn, src, "copied", dest, kind="raw")
    return dest


def test_library_copy_inside_the_verified_folder_does_not_cover_itself(tmp_path: Path):
    conn, work, lib, folder = _env(tmp_path)
    src = _put(tmp_path / "gone_source" / "shot.arw", b"raw-bytes")
    _raw_in_library(conn, lib, src)
    src.unlink()  # the library now holds the only copy

    for target, kw in (
        (lib / "2020" / "01", {}),
        (lib, {"out_root": lib, "deep": True, "rehash": True}),
        (tmp_path, {"out_root": lib, "deep": True}),
    ):
        rep = _analyze(conn, target, **kw)
        assert rep["verdict"] == "NOT_SAFE", target
        assert rep["media"]["library_inside_folder"] == 1
        assert rep["media"]["covered"] == 0


def test_command_refuses_when_out_and_folder_overlap(tmp_path: Path, capsys):
    conn, work, lib, folder = _env(tmp_path)
    _raw_in_library(conn, lib, _put(folder / "shot.arw", b"raw"))

    assert _run(conn, work, Args([lib], out=str(lib))) == 2
    assert _run(conn, work, Args([lib / "2020"], out=str(lib))) == 2
    assert _run(conn, work, Args([tmp_path], out=str(lib))) == 2
    out = capsys.readouterr()
    assert "VERDICT" not in out.out
    assert "overlap" in out.err


def test_media_with_an_extension_photoflow_does_not_handle_blocks(tmp_path: Path):
    conn, work, lib, folder = _env(tmp_path)
    _copied(conn, _put(folder / "a.jpg", b"a"), lib)
    for name in ("clip.mkv", "pic.avif", "sony.HIF", "clip.webm", "pano.insv"):
        _put(folder / name, name.encode())

    rep = _analyze(conn, folder)

    assert rep["verdict"] == "NOT_SAFE"
    assert rep["media"]["unsupported_media"] == 5
    assert rep["other_files"]["non_media"] == 0


def test_folder_with_no_media_is_never_called_safe(tmp_path: Path, capsys):
    conn, work, lib, folder = _env(tmp_path)

    rep = _analyze(conn, folder)  # empty
    assert (rep["verdict"], rep["safe"]) == ("NO_MEDIA", False)

    _put(folder / "notes.pdf", b"pdf")
    _put(folder / "no_extension", b"who knows")
    rep = _analyze(conn, folder)
    assert (rep["verdict"], rep["safe"]) == ("NO_MEDIA", False)

    assert _run(conn, work, Args([folder])) == 3
    out = capsys.readouterr().out
    assert "VERDICT: NO MEDIA" in out
    assert "SAFE" not in out.replace("NOT SAFE", "")


def test_safe_verdict_line_says_when_non_media_files_are_left_out(tmp_path: Path, capsys):
    conn, work, lib, folder = _env(tmp_path)
    _copied(conn, _put(folder / "a.jpg", b"a"), lib)
    _put(folder / "Catalog.cocatalogdb", b"edits")

    assert _run(conn, work, Args([folder])) == 0
    verdict = [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("VERDICT")][0]
    assert verdict.startswith("VERDICT: SAFE")
    assert "1 non-media" in verdict


def test_deep_comparability_follows_the_library_copy_not_the_source_name(tmp_path: Path):
    conn, work, lib, folder = _env(tmp_path)
    raw = _put(folder / "b.arw", b"identical-bytes")
    dest = _raw_in_library(conn, lib, raw)
    _put(folder / "a.jpg", b"identical-bytes")  # same bytes under an embeddable extension
    dest.write_bytes(b"identical-byteZ")  # corrupted, same size

    rep = _analyze(conn, folder, deep=True)

    assert rep["verdict"] == "NOT_SAFE"
    assert rep["media"]["library_mismatch"] == 2
    assert rep["library"]["deep_not_comparable"] == 0


def test_library_copy_of_the_wrong_size_is_not_coverage(tmp_path: Path):
    conn, work, lib, folder = _env(tmp_path)
    raw = _put(folder / "shot.arw", b"raw-sensor-data")
    dest = _raw_in_library(conn, lib, raw)
    dest.write_bytes(b"raw-sens")  # truncated RAW copy
    jpg = _put(folder / "pic.jpg", b"jpeg-image-data")
    jdest = _copied(conn, jpg, lib)
    jdest.write_bytes(b"jpe")  # exiftool rewrites shrink a little, never to a fraction

    rep = _analyze(conn, folder)

    assert rep["verdict"] == "NOT_SAFE"
    assert rep["media"]["library_mismatch"] == 2


def test_ambiguous_manifest_path_is_hashed_instead_of_trusted(tmp_path: Path):
    conn, work, lib, folder = _env(tmp_path)
    src = _put(folder / "IMG.jpg", b"real-bytes")
    _row(conn, src, "planned")
    covered = _put(tmp_path / "x" / "other.jpg", b"else-bytes")
    _copied(conn, covered, lib)
    # a stale row for the same path in another letter case, claiming the copied hash
    stale = str(src.with_name("img.JPG"))
    if os.path.normcase(stale) != os.path.normcase(str(src)):
        return  # case-sensitive filesystem: the two paths are different files
    _row(conn, src, "skipped_dupe", source_path=stale, content_hash=content_hash(covered))

    rep = _analyze(conn, folder)

    assert rep["identified"] == {"manifest": 0, "hashed": 1}
    assert rep["verdict"] == "NOT_SAFE"


def test_unreadable_file_blocks(tmp_path: Path, monkeypatch):
    from photoflow import coverage

    conn, work, lib, folder = _env(tmp_path)
    _copied(conn, _put(folder / "a.jpg", b"a"), lib)
    _put(folder / "locked.jpg", b"locked")

    def boom(path):
        raise PermissionError(f"locked: {path}")

    monkeypatch.setattr(coverage, "content_hash", boom)
    rep = _analyze(conn, folder)

    assert rep["verdict"] == "NOT_SAFE"
    assert rep["media"]["unreadable"] == 1


def test_report_file_is_refused_inside_a_verified_folder_or_the_library(tmp_path: Path, capsys):
    conn, work, lib, folder = _env(tmp_path)
    _copied(conn, _put(folder / "a.jpg", b"a"), lib)

    assert _run(conn, work, Args([folder], report=str(folder / "r.json"))) == 2
    assert _run(conn, work, Args([folder], out=str(lib), report=str(lib / "r.json"))) == 2
    assert not (folder / "r.json").exists() and not (lib / "r.json").exists()
    assert "VERDICT" not in capsys.readouterr().out


def test_library_is_never_modified(tmp_path: Path):
    conn, work, lib, folder = _env(tmp_path)
    _copied(conn, _put(folder / "a.jpg", b"a"), lib)
    _raw_in_library(conn, lib, _put(folder / "b.arw", b"raw"))
    before = {p: (p.stat().st_size, p.stat().st_mtime) for p in lib.rglob("*")}

    _run(conn, work, Args([folder], out=str(lib), deep=True, rehash=True))

    assert {p: (p.stat().st_size, p.stat().st_mtime) for p in lib.rglob("*")} == before


def test_cli_survives_unprintable_names_and_reports_exit_2_and_3(tmp_path: Path):
    conn, work, lib, folder = _env(tmp_path)
    _put(folder / "фото☃.jpg", b"unknown")
    conn.close()

    def cli(*args):
        return subprocess.run(
            [sys.executable, "-m", "photoflow", "--workdir", str(work), "verify-coverage", *args],
            capture_output=True,
            encoding="cp1252",  # a legacy console codepage that cannot print the name
            errors="replace",
            env=os.environ | {"PYTHONIOENCODING": "cp1252"},
        )

    proc = cli(str(folder))
    assert proc.returncode == 1
    assert "VERDICT: NOT SAFE" in proc.stdout
    assert "Traceback" not in proc.stderr
    assert len(q(work, "SELECT id FROM actions WHERE action='verify_coverage'")) == 1

    assert cli(str(tmp_path / "missing")).returncode == 2
    empty = tmp_path / "empty"
    empty.mkdir()
    assert cli(str(empty)).returncode == 3


def test_embedded_copy_slightly_smaller_than_its_source_is_still_covered(tmp_path: Path):
    """exiftool's rewrite drops padding: real JPEG/TIFF library copies are up to ~10 KB
    smaller than their sources. That is not corruption."""
    conn, work, lib, folder = _env(tmp_path)
    src = _put(folder / "padded.jpg", b"j" * 1000)
    dest = _copied(conn, src, lib)
    dest.write_bytes(b"j" * 900)

    assert _analyze(conn, folder)["verdict"] == "SAFE"
