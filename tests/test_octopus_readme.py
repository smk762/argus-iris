"""Octopus setup must tell the operator to rotate the bootstrap Full-access key."""

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_octopus_readme_says_to_rotate_the_bootstrap_key() -> None:
    text = (ROOT / ".octopus" / "README.md").read_text()
    assert "After the first `terraform apply`, replace that key with one scoped to the iris space" in text
    assert "rotate the bootstrap key" in text
