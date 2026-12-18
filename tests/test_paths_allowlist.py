from pathlib import Path

from bioa.execution.paths import PathNotAllowedError, ensure_allowed_files, path_is_allowed


def test_empty_roots_deny_everything(tmp_path):
    assert path_is_allowed(tmp_path / "x.csv", []) is False
    try:
        ensure_allowed_files({"x": tmp_path / "x.csv"}, [])
    except PathNotAllowedError:
        pass
    else:  # pragma: no cover - fail loudly
        raise AssertionError("empty roots must deny")


def test_inside_root_is_allowed(tmp_path):
    path = tmp_path / "data" / "x.csv"
    path.parent.mkdir()
    path.write_text("a\n", encoding="utf-8")
    assert path_is_allowed(path, [str(tmp_path)]) is True


def test_outside_root_is_denied(tmp_path):
    inside = tmp_path / "allowed"
    inside.mkdir()
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    path = outside / "x.csv"
    path.write_text("a\n", encoding="utf-8")
    assert path_is_allowed(path, [str(inside)]) is False
