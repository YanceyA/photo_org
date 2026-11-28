"""verify-coverage: is it safe to delete this source folder?

Answers one question from the manifest plus the disk as it is right now: does every media
file under FOLDER have its exact bytes in the organized library? Strictly read-only - it
reads source files (to hash the ones the manifest cannot vouch for) and library files, and
writes nothing except its report and one audit row. It never deletes anything; it only
tells you (or an agent) whether deleting would lose a photo.

Per media file (image / raw / video by extension):

* identify the bytes - the manifest hash when the path is in the manifest with unchanged
  size and mtime (the same rule scan uses to skip a file), otherwise by hashing the file
  now; --rehash hashes everything;
* classify the hash:
    covered           a row with those bytes is copied AND its library file is on disk
    library_missing   copied according to the manifest, but the library file is gone/empty
    library_mismatch  the library copy has the wrong size (different from the source for
                      RAW/video, under half of it for embedded-XMP types), or with --deep
                      a RAW/video copy whose bytes differ from the source
    library_inside_folder  the library copy sits inside a folder being verified
    unsupported_media a photo/video format photoflow does not ingest (.mkv, .avif, .hif ...)
    rejected          not in the library because you skipped it in review or evicted it
    pending           in the manifest but never copied (planned / held for review / error)
    unknown           bytes the manifest has never seen
    unreadable        could not be read

Verdict SAFE (exit 0) only when there is media and every media file is covered
(--rejected-ok also accepts rejected ones); NOT_SAFE (exit 1) otherwise; NO_MEDIA (exit 3)
when no media file was found at all, so nothing was verified. A bad invocation - missing
folder, FOLDER and --out overlapping - exits 2 and prints no verdict.

What the verdict does NOT cover, and the report says so: sidecars and non-media files
(catalogs, PSDs, PDFs, zips) - photoflow never copies those; and how many copies remain -
"last_source_copy" counts files whose only other copy, after deleting, is the library.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

from photoflow.audit import log_action
from photoflow.hashing import content_hash
from photoflow.models import classify
from photoflow.xmp import EMBED_EXT

#: every category a media file can land in; "covered" is the only safe one
CATEGORIES = (
    "covered",
    "library_missing",
    "library_mismatch",
    "library_inside_folder",
    "rejected",
    "pending",
    "unknown",
    "unsupported_media",
    "unreadable",
)
#: photo/video formats photoflow does not ingest (not in any cfg extension set). They can
#: never be in the library, so a file like this must block the verdict rather than hide
#: among the "non-media" files. Anything added to the cfg sets is handled as normal media.
UNSUPPORTED_MEDIA_EXT = frozenset(
    {".mkv", ".webm", ".avif", ".hif", ".3g2", ".mpo", ".jxl", ".jp2", ".j2k", ".insv", ".insp"}
    | {".gpr", ".mxf", ".vob", ".mod", ".tod", ".asf", ".flv", ".ogv", ".divx", ".dv", ".lrv"}
    | {".ts", ".rm", ".rmvb", ".f4v", ".braw", ".r3d", ".cine", ".fff", ".ari", ".dcs", ".raw"}
)
#: files that hold edits/ratings existing nowhere else - worth keeping even if originals go
CATALOG_EXT = frozenset({".cocatalogdb", ".cocatalog", ".cos", ".lrcat", ".psd", ".psb"})
ARCHIVE_EXT = frozenset({".zip", ".7z", ".rar", ".tar", ".gz", ".tgz"})
EXAMPLES = 20  # paths shown per category in the text report / kept as redundancy examples

_YEAR, _MONTH = re.compile(r"^\d{4}$"), re.compile(r"^\d{2}$")


def _norm(p) -> str:
    return os.path.normcase(os.path.normpath(str(p)))


def _under(path_norm: str, roots_norm: list[str]) -> bool:
    return any(path_norm == r or path_norm.startswith(r.rstrip("\\/") + os.sep) for r in roots_norm)


def _library_tail(dest: Path) -> tuple[str, ...] | None:
    """The part of a dest path below the library root, from the (stable) naming scheme:
    <root>/YYYY/MM/<name> or <root>/unknown-date/<name>. None if it does not look like one."""
    parts = dest.parts
    if len(parts) >= 3 and parts[-2] == "unknown-date":
        return parts[-2:]
    if len(parts) >= 4 and _YEAR.match(parts[-3]) and _MONTH.match(parts[-2]):
        return parts[-3:]
    return None


class _Library:
    """Resolves and checks library files, re-rooting dest paths recorded under an old root."""

    def __init__(self, out_root: Path | None, deep: bool, roots_real: list[str]):
        self.roots_real = roots_real  # realpath of every folder being verified
        self.out_root = out_root.resolve() if out_root else None
        self._out_norm = [_norm(self.out_root)] if self.out_root else []
        self.deep = deep
        self.rerooted = 0
        self.deep_verified = 0
        self.deep_not_comparable = 0
        self._rerooted_seen: set[str] = set()

    def resolve(self, dest_path: str) -> Path:
        d = Path(dest_path)
        if self.out_root is None or _under(_norm(d), self._out_norm):
            return d
        tail = _library_tail(d)
        if tail is None:
            return d
        if dest_path not in self._rerooted_seen:
            self._rerooted_seen.add(dest_path)
            self.rerooted += 1
        return self.out_root.joinpath(*tail)

    def check(self, row: dict, source_hash: str) -> tuple[str, Path]:
        """-> ("ok" | "missing" | "mismatch" | "inside", resolved library path) for one
        copied manifest row."""
        lib = self.resolve(row["dest_path"])
        # A "library copy" that sits inside a folder being verified would be deleted along
        # with it - it must never count as the surviving copy (a RAW/video library file is
        # byte-identical to its source, so the library would otherwise vouch for itself).
        if _under(_norm(os.path.realpath(lib)), self.roots_real):
            return "inside", lib
        try:
            if not lib.is_file():
                return "missing", lib
            lib_size = lib.stat().st_size
        except OSError:
            return "missing", lib
        if lib_size == 0:
            return "missing", lib
        # RAW, video and bmp/gif/webp are copied byte for byte (provenance goes in a sidecar),
        # so their size must equal the source's. For the types with EMBEDDED provenance the
        # bytes legitimately differ, and exiftool's rewrite can shrink a file as well as grow
        # it (observed: JPEG/TIFF copies up to ~10 KB smaller once padding is dropped), so
        # only a grossly short copy - under half the source - is called a mismatch. Judged by
        # the LIBRARY file's extension: twins can carry different source extensions.
        embedded = lib.suffix.lower() in EMBED_EXT
        src_size = row["size"]
        if src_size is not None and (lib_size * 2 < src_size if embedded else lib_size != src_size):
            return "mismatch", lib
        if self.deep:
            if embedded:
                self.deep_not_comparable += 1
            else:
                try:
                    if content_hash(lib) != source_hash:
                        return "mismatch", lib
                except OSError:
                    return "missing", lib
                self.deep_verified += 1
        return "ok", lib


def analyze(
    conn,
    folders: list[Path],
    cfg,
    *,
    out_root: Path | None = None,
    rehash: bool = False,
    deep: bool = False,
    rejected_ok: bool = False,
    skip_excluded_dirs: bool = False,
    say=lambda msg: None,
) -> dict:
    """Build the coverage report for the given folders. Pure read: no DB or disk writes."""
    folders = [Path(f).expanduser().resolve() for f in folders]
    roots_norm = [_norm(f) for f in folders]
    roots_real = [_norm(os.path.realpath(f)) for f in folders]

    by_path: dict[str, dict | None] = {}
    by_hash: dict[str, list[dict]] = defaultdict(list)
    for r in conn.execute(
        "SELECT id, source_path, size, mtime, content_hash, status, dest_path, ext FROM files"
    ):
        r = dict(r)
        key = _norm(r["source_path"])
        prev = by_path.get(key)
        if key in by_path and (prev is None or prev["content_hash"] != r["content_hash"]):
            by_path[key] = None  # two rows disagree about this path: hash the file instead
        else:
            by_path[key] = r
        if r["content_hash"]:
            by_hash[r["content_hash"]].append(r)

    excluded = {d.lower() for d in cfg.exclude_dirs if "*" not in d and "?" not in d}
    exclude_globs = [d.lower() for d in cfg.exclude_dirs if "*" in d or "?" in d]

    def is_excluded(name: str) -> bool:
        n = name.lower()
        return n in excluded or any(fnmatch.fnmatchcase(n, g) for g in exclude_globs)

    library = _Library(out_root, deep, roots_real)
    walk = {"files": 0, "unreadable_dirs": 0, "excluded_dirs_skipped": 0}
    identified = {"manifest": 0, "hashed": 0}
    files: list[dict] = []
    sidecars = 0
    non_media: list[str] = []
    verdict_cache: dict[str, dict] = {}
    survivor_cache: dict[str, bool] = {}

    def _walk_error(err: OSError) -> None:
        walk["unreadable_dirs"] += 1
        say(f"  unreadable directory: {err}")

    def classify_hash(h: str) -> dict:
        """Category for these bytes (cached: twins inside the folder share one answer)."""
        hit = verdict_cache.get(h)
        if hit is not None:
            return hit
        rows = by_hash.get(h, [])
        copied = [r for r in rows if r["status"] == "copied" and r["dest_path"]]
        out: dict
        if copied:
            rank = {"missing": 1, "mismatch": 2, "inside": 3, "ok": 4}
            worst, lib_path, row_id = "", None, None
            for r in copied:  # one good library copy is enough; else report the gravest
                state, lib = library.check(r, h)
                if rank[state] > rank.get(worst, 0):
                    worst, lib_path, row_id = state, lib, r["id"]
                if state == "ok":
                    break
            category = {
                "ok": "covered",
                "missing": "library_missing",
                "mismatch": "library_mismatch",
                "inside": "library_inside_folder",
            }[worst]
            out = {"category": category, "library_path": str(lib_path), "file_id": row_id}
        elif any(r["status"] == "skipped_manual" for r in rows):
            anchor = next(r for r in rows if r["status"] == "skipped_manual")
            out = {"category": "rejected", "file_id": anchor["id"]}
        elif rows:
            out = {
                "category": "pending",
                "file_id": rows[0]["id"],
                "statuses": sorted({r["status"] or "?" for r in rows}),
            }
        else:
            out = {"category": "unknown"}
        verdict_cache[h] = out
        return out

    def survives_elsewhere(h: str) -> bool:
        """Does a manifest-known copy of these bytes exist on disk OUTSIDE the folders?"""
        hit = survivor_cache.get(h)
        if hit is None:
            hit = any(
                not _under(_norm(r["source_path"]), roots_norm) and os.path.isfile(r["source_path"])
                for r in by_hash.get(h, [])
            )
            survivor_cache[h] = hit
        return hit

    for root in folders:
        say(f"walking {root} ...")
        for dirpath, dirnames, filenames in os.walk(root, onerror=_walk_error):
            dirnames.sort()
            if skip_excluded_dirs:
                kept = [d for d in dirnames if not is_excluded(d)]
                walk["excluded_dirs_skipped"] += len(dirnames) - len(kept)
                dirnames[:] = kept
            rel_parts = Path(dirpath).relative_to(root).parts
            in_excluded = any(is_excluded(part) for part in rel_parts)
            for fn in sorted(filenames):
                walk["files"] += 1
                p = Path(dirpath) / fn
                ext = p.suffix.lower()
                kind = classify(ext, cfg)
                if kind == "sidecar":
                    sidecars += 1
                    continue
                if kind == "other":
                    if ext in UNSUPPORTED_MEDIA_EXT:
                        files.append(
                            {
                                "path": str(p),
                                "kind": "unsupported",
                                "in_excluded_dir": in_excluded,
                                "category": "unsupported_media",
                            }
                        )
                    else:
                        non_media.append(str(p))
                    continue
                rec: dict = {"path": str(p), "kind": kind, "in_excluded_dir": in_excluded}
                files.append(rec)
                try:
                    st = p.stat()
                    rec["size"] = st.st_size
                    row = by_path.get(_norm(p))
                    if (
                        not rehash
                        and row
                        and row["content_hash"]
                        and row["size"] == st.st_size
                        and row["mtime"] is not None
                        and abs(row["mtime"] - st.st_mtime) < 1
                    ):
                        h = row["content_hash"]
                        identified["manifest"] += 1
                    else:
                        h = content_hash(p)
                        identified["hashed"] += 1
                        if identified["hashed"] % 500 == 0:
                            say(f"  hashed {identified['hashed']} files...")
                except OSError as e:
                    rec.update(category="unreadable", error=str(e))
                    continue
                rec["content_hash"] = h
                rec.update(classify_hash(h))

    counts = Counter(f["category"] for f in files)
    media = {"total": len(files)} | {c: counts.get(c, 0) for c in CATEGORIES}
    media["unknown_in_excluded_dirs"] = sum(
        1 for f in files if f["category"] == "unknown" and f["in_excluded_dir"]
    )

    last_copy = [
        f["path"]
        for f in files
        if f["category"] in ("covered", "rejected") and not survives_elsewhere(f["content_hash"])
    ]

    accepted = {"covered"} | ({"rejected"} if rejected_ok else set())
    not_covered = [f for f in files if f["category"] != "covered"]
    blocking = Counter(f["category"] for f in files if f["category"] not in accepted)
    reasons = [f"{n} media file(s) {c.replace('_', ' ')}" for c, n in sorted(blocking.items())]
    if walk["unreadable_dirs"]:
        reasons.append(f"{walk['unreadable_dirs']} directory(ies) could not be read")
    if not files and not reasons:
        # nothing to vouch for: an empty folder, or only files photoflow does not recognise
        verdict, safe = "NO_MEDIA", False
        reasons.append("no media files found - nothing was verified")
    else:
        safe = not reasons
        verdict = "SAFE" if safe else "NOT_SAFE"

    ext_counts = Counter(Path(p).suffix.lower() or "(none)" for p in non_media)
    catalogs = [p for p in non_media if Path(p).suffix.lower() in CATALOG_EXT]
    archives = [p for p in non_media if Path(p).suffix.lower() in ARCHIVE_EXT]
    warnings = []
    if non_media or sidecars:
        warnings.append(
            f"{len(non_media)} non-media file(s) and {sidecars} sidecar(s) were not inspected: "
            "photoflow never copies them, so the verdict says nothing about them"
        )
    if catalogs:
        warnings.append(
            f"{len(catalogs)} catalog/edit file(s) (.cocatalogdb/.cos/.lrcat/.psd): edits and "
            "ratings stored there exist nowhere else - keep them"
        )
    if archives:
        warnings.append(f"{len(archives)} archive(s): photoflow does not read inside archives")
    if last_copy:
        warnings.append(
            f"{len(last_copy)} file(s) have no other known source copy outside the verified "
            "folder(s): after deleting, the library (and its backups) holds the only copy"
        )
    if media["rejected"] and rejected_ok:
        warnings.append(
            f"{media['rejected']} rejected file(s) accepted by --rejected-ok: they are NOT in "
            "the library and deleting removes them for good"
        )
    if out_root is None:
        warnings.append("library files were checked at their recorded dest paths (no --out)")

    return {
        "verdict": verdict,
        "safe": safe,
        "reasons": reasons,
        "folders": [str(f) for f in folders],
        "options": {
            "rehash": rehash,
            "deep": deep,
            "rejected_ok": rejected_ok,
            "skip_excluded_dirs": skip_excluded_dirs,
        },
        "walk": walk,
        "identified": identified,
        "media": media,
        "library": {
            "root": str(library.out_root) if library.out_root else None,
            "rerooted": library.rerooted,
            "deep_verified": library.deep_verified,
            "deep_not_comparable": library.deep_not_comparable,
        },
        "redundancy": {"last_source_copy": len(last_copy), "examples": last_copy[:EXAMPLES]},
        "other_files": {
            "sidecars": sidecars,
            "non_media": len(non_media),
            "by_ext": dict(ext_counts.most_common()),
            "catalogs": catalogs,
            "archives": archives,
        },
        "warnings": warnings,
        "not_covered": not_covered,
        "files": files,
    }


_LABELS = {
    "covered": "covered (bytes are in the library, file present)",
    "library_missing": "LIBRARY FILE MISSING (manifest says copied)",
    "library_mismatch": "LIBRARY COPY DIFFERS from the source (wrong size, or bytes with --deep)",
    "library_inside_folder": "LIBRARY COPY IS INSIDE the folder being verified",
    "unsupported_media": "media format photoflow does not ingest (never in the library)",
    "rejected": "rejected (skipped in review / evicted - not in library)",
    "pending": "pending (in manifest, never copied)",
    "unknown": "unknown (bytes the manifest has never seen)",
    "unreadable": "unreadable",
}


def render_text(rep: dict) -> str:
    m, w, lib, other = rep["media"], rep["walk"], rep["library"], rep["other_files"]
    lines = ["verify-coverage: " + " + ".join(rep["folders"])]
    lines.append(
        f"  walked {w['files']} files: {m['total']} media, {other['sidecars']} sidecars, "
        f"{other['non_media']} non-media"
        + (
            f"; {w['excluded_dirs_skipped']} excluded dirs skipped"
            if w["excluded_dirs_skipped"]
            else ""
        )
        + (f"; {w['unreadable_dirs']} UNREADABLE dirs" if w["unreadable_dirs"] else "")
    )
    ident = rep["identified"]
    lines.append(
        f"  identified {ident['manifest']} from the manifest (size+mtime unchanged), "
        f"{ident['hashed']} hashed now"
    )
    where = lib["root"] or "recorded dest paths"
    extra = f", {lib['rerooted']} dest paths re-rooted" if lib["rerooted"] else ""
    if rep["options"]["deep"]:
        extra += (
            f", deep: {lib['deep_verified']} byte-verified, "
            f"{lib['deep_not_comparable']} not comparable (embedded XMP)"
        )
    lines.append(f"  library checked on disk: {where}{extra}")
    lines.append("  media:")
    for c in CATEGORIES:
        if m[c] or c == "covered":
            lines.append(f"    {m[c]:>8}  {_LABELS[c]}")
    if m["unknown_in_excluded_dirs"]:
        lines.append(
            f"              ({m['unknown_in_excluded_dirs']} of the unknown sit in folders scan "
            "skips - caches/previews/trash; --skip-excluded-dirs ignores those)"
        )
    by_cat = defaultdict(list)
    for f in rep["not_covered"]:
        by_cat[f["category"]].append(f)
    for c in CATEGORIES:
        if not by_cat[c]:
            continue
        lines.append(f"  {c} ({len(by_cat[c])}):")
        for f in by_cat[c][:EXAMPLES]:
            detail = f.get("library_path") if c.startswith("library") else f.get("error")
            lines.append(f"    {f['path']}" + (f"  [{detail}]" if detail else ""))
        if len(by_cat[c]) > EXAMPLES:
            lines.append(f"    ... {len(by_cat[c]) - EXAMPLES} more (--json or --report lists all)")
    if other["non_media"]:
        top = ", ".join(f"{e} x{n}" for e, n in list(other["by_ext"].items())[:10])
        lines.append(f"  non-media by extension: {top}")
    for kind in ("catalogs", "archives"):
        for p in other[kind][:EXAMPLES]:
            lines.append(f"    {'catalog/edit file' if kind == 'catalogs' else 'archive'}: {p}")
    for msg in rep["warnings"]:
        lines.append(f"  NOTE: {msg}")
    if rep["verdict"] == "SAFE":
        left_out = ""
        if other["non_media"] or other["sidecars"]:
            left_out = (
                f"; {other['non_media']} non-media file(s) and {other['sidecars']} sidecar(s) "
                "are NOT covered by this verdict"
            )
        lines.append("VERDICT: SAFE - every media file's bytes are in the library" + left_out)
    elif rep["verdict"] == "NO_MEDIA":
        lines.append(
            "VERDICT: NO MEDIA - nothing was verified, so this report cannot vouch for the folder"
        )
    else:
        lines.append("VERDICT: NOT SAFE - " + "; ".join(rep["reasons"]))
    return "\n".join(lines)


EXIT_CODES = {"SAFE": 0, "NOT_SAFE": 1, "NO_MEDIA": 3}  # 2 = bad invocation, no verdict


def _real(p) -> str:
    return _norm(os.path.realpath(Path(p).expanduser()))


def cmd_verify_coverage(conn, workdir, run_id, log_fh, args, cfg) -> int:
    as_json = getattr(args, "json", False)
    for stream in (sys.stdout, sys.stderr):
        # a file name the console codepage cannot print must not abort a safety report
        try:
            stream.reconfigure(errors="backslashreplace")
        except (AttributeError, ValueError):
            pass

    def say(msg: str) -> None:  # progress never pollutes --json stdout
        print(msg, file=sys.stderr if as_json else sys.stdout, flush=True)

    def refuse(msg: str) -> int:
        print(f"verify-coverage: {msg}", file=sys.stderr)
        return 2

    folders = [Path(f).expanduser() for f in args.folders]
    missing = [str(f) for f in folders if not f.is_dir()]
    if missing:
        return refuse(f"not a folder: {', '.join(missing)}")
    out_root = Path(args.out).expanduser() if args.out else None
    if out_root is not None and not out_root.is_dir():
        return refuse(f"--out is not a folder: {out_root}")
    roots_real = [_real(f) for f in folders]
    if out_root is not None:
        out_real = _real(out_root)
        if _under(out_real, roots_real) or any(_under(r, [out_real]) for r in roots_real):
            return refuse(
                f"FOLDER and --out overlap ({out_root}): the library cannot vouch for a "
                "folder it is part of"
            )
    if args.report:
        report_real = _real(args.report)
        protected = roots_real + ([_real(out_root)] if out_root is not None else [])
        if _under(report_real, protected):
            return refuse(
                f"--report {args.report} is inside a verified folder or the library; "
                "write it somewhere else"
            )

    rep = analyze(
        conn,
        folders,
        cfg,
        out_root=out_root,
        rehash=args.rehash,
        deep=args.deep,
        rejected_ok=args.rejected_ok,
        skip_excluded_dirs=args.skip_excluded_dirs,
        say=say,
    )

    # audit first: the record must exist even if writing the report fails
    log_action(
        conn,
        log_fh,
        run_id,
        0,
        "verify_coverage",
        f"{rep['verdict']} {' + '.join(rep['folders'])} "
        + " ".join(f"{k}={v}" for k, v in rep["media"].items()),
    )
    conn.commit()

    if args.report:
        rp = Path(args.report).expanduser()
        rp.parent.mkdir(parents=True, exist_ok=True)
        rp.write_text(json.dumps(rep, indent=1), encoding="utf-8")
        say(f"full report -> {rp}")
    if as_json:
        # every not-covered file is listed; the per-file list of covered ones is --report only
        print(json.dumps({k: v for k, v in rep.items() if k != "files"}, indent=1))
    else:
        print(render_text(rep))
    return EXIT_CODES[rep["verdict"]]
