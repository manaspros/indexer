"""Raw results as JSON lines, one step at a time, so that a stopped run resumes.

A step is one phase of one repetition of one design at one size. Its records are written together and
end with a "done" line; records without one are ignored and the step runs again.
"""
from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path

FIELDS = ("design", "size", "rep", "phase", "config")


class Results:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        pending: dict[tuple, list[dict]] = {}
        self._steps: dict[tuple, list[dict]] = {}
        text = self.path.read_text("utf-8") if self.path.exists() else ""
        for line in text.splitlines():
            try:
                record = json.loads(line)
                step = tuple(record[f] for f in FIELDS)
            except (json.JSONDecodeError, KeyError):
                continue        # a line cut off by a stop
            if record["type"] == "start":
                pending[step] = []
            elif record["type"] == "done":
                self._steps[step] = pending.pop(step, [])
            else:
                pending.setdefault(step, []).append(record)

    def done(self, key: dict) -> bool:
        return tuple(key[f] for f in FIELDS) in self._steps

    def add(self, key: dict, records: Sequence[dict]) -> None:
        self._write(key, [{"type": "start"}, *records, {"type": "done"}])
        self._steps[tuple(key[f] for f in FIELDS)] = [key | r for r in records]

    def fail(self, key: dict, reason: str) -> None:
        self._write(key, [{"type": "failed", "reason": reason}])

    def postpone(self, key: dict, reason: str) -> None:
        """A step put off for a cause that is not the design's."""
        self._write(key, [{"type": "postponed", "reason": reason}])

    def not_fit(self, key: dict, reason: str) -> None:
        self._write(key, [{"type": "did_not_fit", "reason": reason}])

    def not_fitting(self) -> list[dict]:
        """Steps recorded as too big to run and not finished since, the latest reason of each."""
        found = {}
        text = self.path.read_text("utf-8") if self.path.exists() else ""
        for line in text.splitlines():
            try:
                record = json.loads(line)
                step = tuple(record[f] for f in FIELDS)
            except (json.JSONDecodeError, KeyError):
                continue
            if record["type"] == "did_not_fit" and step not in self._steps:
                found[step] = record
        return list(found.values())

    def finished(self) -> list[dict]:
        """Records of completed steps; where a step ran twice, the later run."""
        return [record for records in self._steps.values() for record in records]

    def _write(self, key: dict, records: Sequence[dict]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lead = ""
        if self.path.exists() and self.path.stat().st_size:
            with self.path.open("rb") as file:
                file.seek(-1, 2)
                lead = "" if file.read() == b"\n" else "\n"
        with self.path.open("a", encoding="utf-8", newline="\n") as file:
            file.write(lead + "".join(json.dumps(key | record) + "\n" for record in records))
