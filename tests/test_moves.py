"""Shared move helpers used by prune-sidecars and evict."""

from pathlib import Path

import pytest

from photoflow.moves import free_path, warn_if_workdir_inside_out


def test_free_path_returns_path_when_nothing_is_there(tmp_path: Path):
    p = tmp_path / "a" / "b.jpg"
    assert free_path(p) == p


def test_free_path_suffixes_until_free(tmp_path: Path):
    p = tmp_path / "b.jpg"
    p.write_bytes(b"x")
    (tmp_path / "b_1.jpg").write_bytes(b"x")
    assert free_path(p) == tmp_path / "b_2.jpg"


def test_warn_if_workdir_inside_out(tmp_path: Path, capsys):
    out = tmp_path / "lib"
    warn_if_workdir_inside_out(out / "photoflow_work" / "pruned", out)
    assert "WARNING" in capsys.readouterr().out
    warn_if_workdir_inside_out(tmp_path / "work" / "pruned", out)
    assert capsys.readouterr().out == ""


def test_free_path_gives_up_after_999_collisions(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(Path, "exists", lambda self: True)
    with pytest.raises(OSError):
        free_path(tmp_path / "b.jpg")


def test_warn_if_inside_names_the_offender_and_the_root(tmp_path: Path, capsys):
    from photoflow.moves import warn_if_inside

    src_root = tmp_path / "src"
    assert warn_if_inside(src_root / "to_delete", src_root, "--move-sources", "a source root")
    out = capsys.readouterr().out
    assert out.startswith("WARNING: --move-sources is inside a source root")
    assert str(src_root) in out
    assert not warn_if_inside(tmp_path / "elsewhere", src_root, "--move-sources", "a source root")
    assert capsys.readouterr().out == ""
