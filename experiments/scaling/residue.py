"""After an item is deleted, when are its words really gone from the files?

A small index of made-up text holds two marker words: one in an item of the bulk load, one in an item added
afterwards (which some designs keep elsewhere at first). Both items are deleted, then the design's upkeep
steps run one at a time, and after each the raw files are searched. Parquet and Lance files are also
decoded, because their text is compressed; a Lance file is read whole, rows marked deleted included. A
marker that could not be found before the deletion proves nothing, and is reported as unknown.
"""
from __future__ import annotations

import time
from pathlib import Path

from base import Doc
from designs import open_design

MARKERS = {"bulk-loaded item": "qzvxkbulk", "item added later": "qzvxklate"}
WORDS = "the billing cutover moved because the contract is not signed and the team agreed".split()


def holding(folder: Path, word: str) -> list[str]:
    """Files under folder that hold the word, ignoring case. An unreadable file raises PermissionError."""
    needle, found = word.lower().encode(), []
    for path in sorted(p for p in folder.rglob("*") if p.is_file()):
        hit = needle in path.read_bytes().lower()
        if not hit and path.suffix == ".parquet":
            hit = _in_parquet(path, word)
        if not hit and path.suffix == ".lance":
            hit = _in_lance(path, word)
        if hit:
            found.append(path.relative_to(folder).as_posix())
    return found


def _in_lance(path: Path, word: str) -> bool:
    from lance.file import LanceFileReader

    try:
        table = LanceFileReader(str(path)).read_all().to_table()
    except (OSError, ValueError):
        return False            # an index file, which has another layout
    return _in_columns(table, word)


def _in_parquet(path: Path, word: str) -> bool:
    import pyarrow.parquet as pq

    return _in_columns(pq.ParquetFile(path).read(), word)


def _in_columns(table, word: str) -> bool:
    import pyarrow as pa
    import pyarrow.compute as pc

    for column in table.columns:
        if pa.types.is_string(column.type) or pa.types.is_large_string(column.type):
            if pc.any(pc.match_substring(column, word, ignore_case=True)).as_py():
                return True
    return False


def _kind(name: str) -> str:
    """A file named by what it is: the names themselves are random."""
    suffix = Path(name).suffix
    folders = [p for p in Path(name).parts[:-1] if p.startswith("_") or p in ("data", "tmp")]
    return f"{folders[-1]}/*{suffix}" if folders else Path(name).name if suffix != ".parquet" else "*.parquet"


def _text(i: int, extra: str = "") -> Doc:
    words = " ".join(WORDS[(i + j) % len(WORDS)] for j in range(60))
    return Doc(f"filler-{i}", i % 5, f"note {i}", f"{words} {extra}")


def probe(name: str, folder: Path) -> list[dict]:
    """One record per marker and step: where the word still is."""
    design = open_design(name, folder)
    if hasattr(design, "readable_files"):
        design.readable_files()         # so that a raw search can see what is stored
    bulk, late = MARKERS["bulk-loaded item"], MARKERS["item added later"]
    design.load([[_text(i, bulk if i == 77 else "") for i in range(200)]])
    design.update([_text(200, late)])
    records = []

    def look(step: str, seconds: float) -> None:
        nonlocal design
        closed = False
        try:
            found = {m: holding(folder, w) for m, w in MARKERS.items()}
        except PermissionError:     # a file only its owner may read while it is open
            design.close()
            closed = True
            found = {m: holding(folder, w) for m, w in MARKERS.items()}
            design = open_design(name, folder)
        for marker, files in found.items():
            records.append({"type": "residue", "marker": marker, "step": step,
                            "found_in": sorted({_kind(f) for f in files}), "seconds": round(seconds, 3),
                            "read_after_closing": closed})

    look("before the deletion", 0)
    design.remove("erb:filler-77")
    design.remove("erb:filler-200")
    look("delete", 0)
    for i in range(len(design.purge_steps())):
        step, run = design.purge_steps()[i]     # asked again: looking may have reopened the design
        began = time.perf_counter()
        run()
        look(step, time.perf_counter() - began)
    design.close()
    records.extend({"type": "residue", "marker": m, "step": "close", "seconds": 0, "read_after_closing": True,
                    "found_in": sorted({_kind(f) for f in holding(folder, w)})} for m, w in MARKERS.items())
    return records


def gone_after(records: list[dict], marker: str) -> str | None:
    """The first step after which the word was in no file, then and ever after. None if it could not be
    seen to begin with; "never" if it was still there at the end."""
    steps = [r for r in records if r["marker"] == marker]
    if not steps or not steps[0]["found_in"]:
        return None
    answer = "never"
    for record in reversed(steps[1:]):
        if record["found_in"]:
            break
        answer = record["step"]
    return answer
