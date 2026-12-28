"""Dollars per month from measured size, memory and processor time. Prices and usage come from prices.toml.

Every design here is self-run, so all are priced alike: one machine that meets the stated limit, a standby
for larger companies, each with a disk for the measured files, and a backup of them. A design that misses
the limit on one machine has no price. The language model's price for reading what a search
returns is kept apart: it does not depend on the storage.
"""
from __future__ import annotations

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
            search_cpu_s: float, update_cpu_s: float, search_s: float, p95_s: dict[int, float], threads: int,
            prices: dict, usage: dict, machines: list[dict]) -> dict:
    """One machine, with a standby from usage["standby_from_people"], or `works` False and why.

    The limit: the 95th percentile under usage["p95_limit_s"] at the peak, on one machine. search_s is a
    typical search and p95_s the 95th percentile by number of searches at once, both measured on `threads`
    cores. A machine with fewer is taken to be slower in that proportion, the most it could be; one with
    more is not priced, as nothing was measured there.
    """
    people = passages / usage["passages_per_person"]
    answers = people * usage["questions_per_person_day"] * usage["working_days_month"]
    searches = answers * usage["searches_per_question"]
    updates = documents * usage["documents_changed_month"]
    busy_seconds = usage["working_days_month"] * usage["working_hours_day"] * 3600
    cores = (searches * search_cpu_s + updates * update_cpu_s) / busy_seconds * usage["peak_factor"]
    at_once = searches / busy_seconds * usage["peak_factor"] * search_s       # Little's law
    level = next((n for n in sorted(p95_s) if n >= at_once), None)
    need = usage["os_memory_gb"] + memory_bytes / GB
    eligible = [m for m in machines if m["vcpus"] <= threads]
    holding = [m for m in eligible if m["memory_gb"] >= need]

    def slowest(machine: dict) -> float:
        return p95_s[level] * threads / machine["vcpus"]

    fitting = [] if level is None else [
        m for m in holding
        if slowest(m) < usage["p95_limit_s"] and cores <= m["vcpus"] * usage["cpu_usable"]]
    why = None
    if level is None:
        why = f"{at_once:.0f} searches at once at the peak, more than the {max(p95_s)} measured"
    elif not eligible:
        why = f"no machine with {threads} cores or fewer is listed"
    elif not holding:
        why = f"needs {need:.0f} GB of memory, more than any machine of up to {threads} cores holds"
    elif not fitting:
        best = max(holding, key=lambda m: m["vcpus"])
        if slowest(best) >= usage["p95_limit_s"]:
            why = f"95th percentile {slowest(best):.2f} s with {level} at once"
        else:
            why = f"needs {cores:.1f} busy processor cores at the peak, more than one machine gives"

    copies = 2 if people >= usage["standby_from_people"] else 1
    found = {"people": people, "answers": answers, "llm_short": answers * prices["answer_short"],
             "llm_long": answers * prices["answer_long"], "works": why is None, "why": why, "level": level,
             "machines": copies, "machine": None, "compute": None, "disk": None, "backup": None,
             "infrastructure": None}
    if why:
        return found
    machine = min(fitting, key=lambda m: (m["hour"], -m["vcpus"]))
    disk_gb = max(disk_bytes / GB * usage["disk_headroom"], usage["min_disk_gb"])
    parts = {"compute": copies * machine["hour"] * HOURS_MONTH,
             "disk": copies * disk_gb * prices["disk_gb_month"],
             "backup": disk_bytes / GB * prices["backup_gb_month"]}
    return found | parts | {"machine": machine["name"], "infrastructure": sum(parts.values())}
