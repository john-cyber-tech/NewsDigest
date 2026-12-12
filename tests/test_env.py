"""Offline test for .env loading."""
import os

from newsdigest.config import load_env


def test_load_env(tmp_path, monkeypatch):
    """Comments, export prefix and quotes handled; shell variables win; blank values skipped."""
    for k in ("ND_A", "ND_B", "ND_C", "ND_EMPTY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("ND_C", "from-shell")
    f = tmp_path / ".env"
    f.write_text('# comment\nND_A=plain\nexport ND_B="quoted"\nND_C=from-file\nND_EMPTY=\nnot a pair\n')
    load_env(f)
    assert os.environ["ND_A"] == "plain"
    assert os.environ["ND_B"] == "quoted"
    assert os.environ["ND_C"] == "from-shell"   # existing env wins
    assert "ND_EMPTY" not in os.environ         # blank placeholder ignored


def test_load_env_missing_file(tmp_path):
    """A missing .env is not an error."""
    load_env(tmp_path / "nope.env")
