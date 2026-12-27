"""The README shows this output, so it must stay true."""
import runpy
from pathlib import Path

ROOT = Path(__file__).parents[1]


def test_the_demo_prints_what_the_readme_shows(capsys):
    runpy.run_path(str(ROOT / "examples/demo.py"))["main"]()
    printed = capsys.readouterr().out.strip()
    assert "Ben's agent gets 1 result:" in printed
    assert printed in (ROOT / "README.md").read_text(encoding="utf-8")
