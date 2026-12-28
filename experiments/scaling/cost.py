"""Dollars per month from measured size, memory and processor time. Prices and usage come from prices.toml.

Every design here is self-run, so all are priced on the same machines and disks: the cheapest machine type
whose memory holds the measured search process, enough of them for the processor time at the busiest rate,
a disk for the measured files and a backup of them. The language model's price for reading what a search
returns is kept apart: it does not depend on the storage.
"""
from __future__ import annotations

import math
import tomllib
from pathlib import Path

GB = 1e9
HOURS_MONTH = 730
PRICES = Path(__file__).with_name("prices.toml")


def load(path: Path = PRICES) -> tuple[dict, dict, list[dict]]:
    """Prices, usage and machine types. Every value must say where it is from and when."""
    data = tomllib.loads(path.read_text("utf-8"))
    for entry in [*data["prices"].values(), *data["usage"].values(), *data["machines"]]:
        if not entry.get("source") or not entry.get("date"):
            raise ValueError(f"a value needs a source and a date: {entry}")
    values = [{name: entry["value"] for name, entry in data[t].items()} for t in ("prices", "usage")]
    return values[0], values[1], data["machines"]


def monthly(*, passages: float, documents: float, disk_bytes: float, memory_bytes: float,
            search_cpu_s: float, update_cpu_s: float, prices: dict, usage: dict,
            machines: list[dict]) -> dict:
    people = passages / usage["passages_per_person"]
    answers = people * usage["questions_per_person_day"] * usage["working_days_month"]
    searches = answers * usage["searches_per_question"]
    updates = documents * usage["documents_changed_month"]
    busy_seconds = usage["working_days_month"] * usage["working_hours_day"] * 3600
    cores = (searches * search_cpu_s + updates * update_cpu_s) / busy_seconds * usage["peak_factor"]
    need = usage["os_memory_gb"] + memory_bytes / GB

    def count(machine: dict) -> int:
        return max(1, math.ceil(cores / (machine["vcpus"] * usage["cpu_usable"])))

    holding = [m for m in machines if m["memory_gb"] >= need]
    choices = holding or [max(machines, key=lambda m: m["memory_gb"])]
    machine = min(choices, key=lambda m: (count(m) * m["hour"], m["memory_gb"]))
    copies = 2 if people >= usage["second_copy_from_people"] else 1
    disk_gb = max(disk_bytes / GB * usage["disk_headroom"], usage["min_disk_gb"])
    cost = {"compute": copies * count(machine) * machine["hour"] * HOURS_MONTH,
            "disk": copies * disk_gb * prices["disk_gb_month"],
            "backup": disk_bytes / GB * prices["backup_gb_month"]}
    cost["infrastructure"] = sum(cost.values())
    return cost | {"people": people, "answers": answers, "machine": machine["name"],
                   "machines": copies * count(machine), "fits": bool(holding),
                   "llm_short": answers * prices["answer_short"],
                   "llm_long": answers * prices["answer_long"]}
