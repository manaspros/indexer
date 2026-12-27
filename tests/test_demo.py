"""The README shows this output, so it must stay true."""
from pathlib import Path

from indexer import cli

ROOT = Path(__file__).parents[1]


def test_the_demo_prints_what_the_readme_shows(capsys):
    assert cli.main(["demo"]) == 0
    printed = capsys.readouterr().out.strip()
    assert "Ben's agent gets 1 result:" in printed
    assert printed in (ROOT / "README.md").read_text(encoding="utf-8")
