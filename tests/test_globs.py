import pytest

from shipyard.globs import matches, matches_any


@pytest.mark.parametrize("path, pattern, expected", [
    ("docs/a.md", "docs/**", True),
    ("docs/a/b/c.md", "docs/**", True),
    ("docsx/a.md", "docs/**", False),
    ("src/docs/a.md", "docs/**", False),
    (".github/workflows/ci.yml", ".github/workflows/**", True),
    ("uv.lock", "*.lock", True),
    ("vendor/pkg/poetry.lock", "*.lock", True),
    ("uv.lock.bak", "*.lock", False),
    ("README.md", "*.md", True),
    ("tests/fixtures/big.csv", "tests/fixtures/**", True),
    ("tests/fixtures", "tests/fixtures/**", False),
    ("groundwork/security.py", "groundwork/security.py", True),
    ("groundwork/security.pyc", "groundwork/security.py", False),
    ("a/groundwork/security.py", "groundwork/security.py", False),
    ("src/auth/token.py", "src/*/token.py", True),
    ("src/a/b/token.py", "src/*/token.py", False),
    ("src/a/b/token.py", "src/**/token.py", True),
    ("src/token.py", "src/**/token.py", True),
    ("Dockerfile", "Dockerfile", True),
    ("api/Dockerfile", "Dockerfile", True),
    ("file[1].py", "file[1].py", True),
    ("a.py", "", False),
])
def test_matches(path, pattern, expected):
    assert matches(path, pattern) is expected


def test_matches_any():
    assert matches_any("uv.lock", ["tests/fixtures/**", "*.lock"])
    assert not matches_any("app.py", [])
