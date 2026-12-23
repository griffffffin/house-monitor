"""Guard: the private spreadsheets next to the code must not be writable by group or others.

They sit in a world-readable directory of a host that runs other services too, and the owner opens
them: a file anyone can write would be a way in. The mode is inherited, so one bad file spreads:
LibreOffice (writes a new file) and openpyxl (writes in place) both keep the old mode, and `cp -p`
copies it into every backup. A clean checkout (CI) has none of these files, so nothing to check.
"""

import stat
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SPREADSHEETS = ("*.xlsx", "*.xls", "*.ods", "*.csv")  # as in .gitignore


def writable_by_others(root: Path) -> list[str]:
    """`<mode> <path>` of every spreadsheet, of backup/ and of all in it, that group/others can write."""
    paths = [p for pattern in SPREADSHEETS for p in root.glob(pattern)]
    backup = root / "backup"
    if backup.is_dir():
        paths += [backup, *backup.rglob("*")]
    modes = {p.relative_to(root): stat.S_IMODE(p.stat().st_mode) for p in paths}
    return [f"{mode:o} {path}" for path, mode in sorted(modes.items()) if mode & 0o022]


def test_private_spreadsheets_are_not_writable_by_others():
    found = writable_by_others(PROJECT_ROOT)
    assert (
        not found
    ), "writable by group or others (fix: chmod 600 the files, 700 backup/):\n" + "\n".join(found)


@pytest.fixture
def private_tree(tmp_path):
    (tmp_path / "backup").mkdir()
    for name in ("Sheet.xlsx", "backup/Sheet_1.xlsx"):
        (tmp_path / name).touch()
        (tmp_path / name).chmod(0o600)
    (tmp_path / "backup").chmod(0o700)
    return tmp_path


def test_owner_only_files_pass(private_tree):
    assert writable_by_others(private_tree) == []


@pytest.mark.parametrize("path", ["Sheet.xlsx", "backup", "backup/Sheet_1.xlsx"])
@pytest.mark.parametrize("mode", [0o777, 0o775, 0o720, 0o702])
def test_each_loose_mode_is_found(private_tree, path, mode):
    (private_tree / path).chmod(mode)
    assert writable_by_others(private_tree) == [f"{mode:o} {path}"]


def test_checkout_without_private_files_passes(tmp_path):
    (tmp_path / "README.md").touch()
    (tmp_path / "README.md").chmod(0o666)
    assert writable_by_others(tmp_path) == []
