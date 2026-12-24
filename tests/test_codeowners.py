"""`.github/CODEOWNERS` names only paths that exist, and covers itself."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _rules() -> list[tuple[str, list[str]]]:
    lines = (ROOT / ".github" / "CODEOWNERS").read_text().splitlines()
    return [(p, owners) for p, *owners in (ln.split() for ln in lines if ln.strip() and not ln.startswith("#"))]


def test_every_codeowners_path_exists_and_has_an_owner():
    rules = _rules()
    assert rules
    for path, owners in rules:
        assert path.startswith("/"), f"{path}: anchor it at the repo root"
        assert (ROOT / path.strip("/")).exists(), f"{path} is not in the repo"
        assert owners and all(o.startswith("@") for o in owners), f"{path} has no owner"


def test_codeowners_covers_itself_after_the_directory_rule():
    # The last matching rule wins, so the file's own line comes after /.github/.
    paths = [p for p, _ in _rules()]
    assert paths.index("/.github/CODEOWNERS") > paths.index("/.github/")
