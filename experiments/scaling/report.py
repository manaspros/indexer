"""Turn the raw results into a table, estimates for larger sizes, crossing points and charts.

    python experiments/scaling/report.py
"""
from __future__ import annotations

import argparse
import math
import statistics
from collections import defaultdict
from pathlib import Path

import cost
from charts import Panel, write_chart
from designs import DESIGNS
from residue import MARKERS, gone_after
from results import Results

HERE = Path(__file__).parent
TIE = 0.2
LATER = [100_000, 500_000, 2_000_000, 5_000_000]        # sizes estimated unless measured
UNIQUE_DOCUMENTS = 511_958


def crossings(a: dict[float, tuple[float, bool]], b: dict[float, tuple[float, bool]]) -> list[dict]:
    """Where the lead clearly changes hands. a and b map x to (value, estimated); lower is better.

    Values within a fifth of each other are a tie. A crossing is reported only when one side leads by more
    than that both before and after, at the place where the lines meet (straight on log axes).
    """
    xs = sorted(a.keys() & b.keys())

    def lead(x: float) -> str | None:
        high, low = max(a[x][0], b[x][0]), min(a[x][0], b[x][0])
        return None if high <= low * (1 + TIE) else "a" if a[x][0] < b[x][0] else "b"

    found, last = [], None
    for i, x in enumerate(xs):
        now = lead(x)
        if not now:
            continue
        if last and lead(xs[last[0]]) != now:
            for left, right in zip(xs[last[0]:i], xs[last[0] + 1:i + 1], strict=True):
                d0, d1 = (math.log(a[v][0] / b[v][0]) for v in (left, right))
                if d0 == 0 or d0 * d1 <= 0:
                    share = 0 if d0 == d1 else d0 / (d0 - d1)
                    at = math.exp(math.log(left) + share * math.log(right / left))
                    value = math.exp(math.log(a[left][0]) + share * math.log(a[right][0] / a[left][0]))
                    # Estimated if either clear lead, or anything between them, rests on an estimate.
                    estimated = any(a[v][1] or b[v][1] for v in xs[last[0]:i + 1])
                    found.append({"x": at, "y": value, "estimated": estimated, "lower_after": now})
                    break
        last = (i, now)
    return found


# --- from records to one row of numbers per design and size --------------------------------------


def summarise(records: list[dict]) -> dict[tuple[str, int], dict[str, list[float]]]:
    """Every number of every repetition, by design and size."""
    rows: dict[tuple[str, int], dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    for r in records:
        if r["phase"] == "purge":
            continue
        row, kind = rows[r["design"], r["size"]], r["type"]
        if kind == "load":
            row["load_s"].append(r["seconds"])
            row["load_cpu_s"].append(r["cpu_seconds"])
            row["load_peak"].append(r["peak_bytes"])
            row["passages"].append(r["passages"])
        elif kind == "disk":
            row["disk"].append(r["bytes"])
        elif kind == "cold":
            row["open_ms"].append(r["open_ms"])
            row["cold_ms"].append(r["first_search_ms"])
        elif kind == "search":
            key = f"search_{r['share']:g}_{r['at_once']}"
            row[f"{key}_p50"].append(r["p50_ms"])
            row[f"{key}_p95"].append(r["p95_ms"])
            row[f"{key}_cpu"].append(r["cpu_ms"])
            row[f"{key}_per_s"].append(r["per_second"])
        elif kind == "read":
            row["read_ms"].append(r["p50_ms"])
            row["read_chars"].append(r["chars"])
        elif kind == "memory":
            row["memory"].append(r["search_peak_bytes"])
        elif kind == "update":
            row["update_ms"].append(r["p50_ms"])
            row["update_cpu"].append(r["cpu_ms"])
        elif kind in ("remove", "revoke"):
            row[f"{kind}_ms"].append(r["p50_ms"])
        elif kind == "compaction":
            row["churned_ms"].append(r["before_p50_ms"])
            row["compacted_ms"].append(r["after_p50_ms"])
            row["compact_s"].append(r["seconds"])
        elif kind == "check":
            row[f"check_{r['check']}"].append(r["passed"])
        elif kind == "machine":
            row["cpu_busy"].append(r["cpu_percent"])
        elif kind == "machine_during":
            row["cpu_during"].append(r["cpu_percent"])
    return rows


def verdict(values: list) -> str:
    if any(v is False for v in values):
        return "NO"
    return "yes" if values and all(v is True for v in values) else "not proven"


def median(row: dict, key: str) -> float | None:
    return statistics.median(row[key]) if row.get(key) else None


def affine(points: list[tuple[float, float]]):
    """value = base + slope * passages through the measured points, neither part negative."""
    xs, ys = zip(*points, strict=True)
    mx, my = statistics.fmean(xs), statistics.fmean(ys)
    spread = sum((x - mx) ** 2 for x in xs)
    slope = max(0.0, sum((x - mx) * (y - my) for x, y in points) / spread) if spread else 0.0
    base = my - slope * mx
    if base < 0:
        base, slope = 0.0, sum(x * y for x, y in points) / sum(x * x for x in xs)
    return lambda x: base + slope * x


def extend(points: list[tuple[float, float]], passages: float) -> float | None:
    """The value at more passages, or None if it did not clearly grow over the measured sizes."""
    ordered = sorted(points)
    if ordered[-1][1] <= ordered[0][1] * (1 + TIE):
        return None
    return affine(points)(passages)


ESTIMATED = ("load_s", "disk", "memory", "search_0.001_1_p50", "search_0.1_1_p50", "search_1_1_p50",
             "search_1_1_cpu", "update_cpu")


def points(rows: dict, later: list[int]) -> dict[str, dict[int, dict]]:
    """Per design and size the medians, measured, and extended to the later sizes where two or more sizes
    were measured. Everything extended says estimated."""
    designs: dict[str, dict[int, dict]] = defaultdict(dict)
    for (design, size), row in sorted(rows.items()):
        values = {key: median(row, key) for key in ("passages", *ESTIMATED)}
        if all(v is not None for v in values.values()):
            spread = {key: (min(row[key]), max(row[key])) for key in ESTIMATED}
            designs[design][size] = values | {"estimated": False, "spread": spread}
    for sizes in designs.values():
        measured = list(sizes.items())
        if len(measured) < 2:
            continue
        per_document = measured[-1][1]["passages"] / measured[-1][0]
        for size in later:
            if size > measured[-1][0]:
                passages = size * per_document
                found = {key: extend([(v["passages"], v[key]) for _, v in measured], passages)
                         for key in ESTIMATED}
                # A cost still needs processor time: where it did not grow, the largest measured is used,
                # which makes the cost a lower bound.
                floor = found["search_1_1_cpu"] is None
                for key in ("search_1_1_cpu", "update_cpu", "disk", "memory"):
                    if found[key] is None:
                        found[key] = measured[-1][1][key]
                sizes[size] = found | {"passages": passages, "estimated": True, "spread": {}, "floor": floor}
    return designs


def add_costs(designs: dict, prices: dict, usage: dict, machines: list) -> None:
    for sizes in designs.values():
        for size, v in sizes.items():
            v["cost"] = cost.monthly(
                passages=v["passages"], documents=size, disk_bytes=v["disk"], memory_bytes=v["memory"],
                search_cpu_s=v["search_1_1_cpu"] / 1000, update_cpu_s=v["update_cpu"] / 1000,
                prices=prices, usage=usage, machines=machines)


# --- output -------------------------------------------------------------------------------------

CHARTS = {
    "search-all": ("Median search time, reader of all containers", "milliseconds",
                   lambda v: v["search_1_1_p50"], "search_1_1_p50"),
    "search-tenth": ("Median search time, reader of 10% of containers", "milliseconds",
                     lambda v: v["search_0.1_1_p50"], "search_0.1_1_p50"),
    "search-thousandth": ("Median search time, reader of 0.1% of containers", "milliseconds",
                          lambda v: v["search_0.001_1_p50"], "search_0.001_1_p50"),
    "load": ("Time to load everything", "seconds", lambda v: v["load_s"], "load_s"),
    "disk": ("Size on disk after loading", "MB", lambda v: v["disk"] / 1e6, "disk"),
    "cost": ("Storage and compute per month, without the language model", "US dollars",
             lambda v: v["cost"]["infrastructure"], None),
}


def charts(designs: dict, rows: dict, out: Path, usage: dict) -> list[str]:
    """Write the SVG files. Returns a line for every crossing and every tie at the largest size."""
    failing = {design for (design, _), row in rows.items()
               for key in ("check_no_forbidden", "check_order_unchanged") if verdict(row[key]) == "NO"}
    notes = []
    for name, (title, unit, value, key) in CHARTS.items():
        series = {}
        for design, sizes in designs.items():
            scale = 1e-6 if key == "disk" else 1
            series[design] = [
                (v["passages"], value(v), v["estimated"],
                 tuple(s * scale for s in v["spread"][key]) if key and key in v["spread"] else None)
                for v in sizes.values() if key is None or v[key] is not None]
        marks = []
        names = sorted(series)
        for i, first in enumerate(names):
            for second in names[i + 1:]:
                if first in failing or second in failing:
                    continue        # a design that fails an access check is not a choice
                a, b = ({x: (y, e) for x, y, e, _ in series[d]} for d in (first, second))
                if name == "cost":      # a lower bound can't be said to beat anything
                    floors = {v["passages"] for d in (first, second) for v in designs[d].values()
                              if v.get("floor")}
                    a, b = ({x: p for x, p in side.items() if x not in floors} for side in (a, b))
                for c in crossings(a, b):
                    lower = first if c["lower_after"] == "a" else second
                    other = second if lower == first else first
                    text = (f"{lower} overtakes {other} at about {c['x']:,.0f} passages"
                            f"{' (estimated)' if c['estimated'] else ''}")
                    marks.append((c["x"], c["y"], c["estimated"], text))
                    notes.append(f"{title}: {text}")
                last = max(a.keys() & b.keys(), default=None)
                if last and max(a[last][0], b[last][0]) <= (1 + TIE) * min(a[last][0], b[last][0]):
                    notes.append(f"{title}: {first} and {second} tie at {last:,.0f} passages")
        extra = []
        if name == "cost":
            xs = sorted({x for s in series.values() for x, *_ in s})
            answers = {x: x / usage["passages_per_person"] * usage["questions_per_person_day"]
                       * usage["working_days_month"] for x in xs}
            prices, _, _ = cost.load()
            extra = [(f"language model, {kind} results (10-question trial)",
                      [(x, answers[x] * prices[f"answer_{kind}"]) for x in xs]) for kind in ("short", "long")]
        write_chart(out / f"{name}.svg", Panel(title, unit, series, marks, failing, extra,
                                               ticks(designs, usage)))
    return notes


def ticks(designs: dict, usage: dict) -> list[tuple[float, str, str]]:
    """Under the passage axis: about how many documents and people a number of passages stands for."""
    sizes = max(designs.values(), key=len)
    return [(v["passages"], f"{short(size)} docs{' (made up)' if size > UNIQUE_DOCUMENTS else ''}",
             people(v["passages"] / usage["passages_per_person"])) for size, v in sizes.items()]


def people(n: float) -> str:
    return "~1 person" if round(n) <= 1 else f"~{short(round(n))} people"


def short(n: float) -> str:
    for limit, suffix in ((1e6, "M"), (1e3, "k")):
        if n >= limit:
            return f"{n / limit:.3g}{suffix}"
    return f"{n:.3g}"


def show(row: dict, key: str, scale: float = 1, digits: int = 1) -> str:
    if not row.get(key):
        return "-"
    values = [v * scale for v in row[key]]
    text = f"{statistics.median(values):,.{digits}f}"
    if len(values) > 1:
        text += f" ({min(values):,.{digits}f}-{max(values):,.{digits}f})"
    return text


TABLE = [("passages", "passages", 1, 0), ("load, s", "load_s", 1, 1), ("disk, MB", "disk", 1e-6, 1),
         ("load peak memory, MB", "load_peak", 1e-6, 0), ("search peak memory, MB", "memory", 1e-6, 0),
         ("cold: open, ms", "open_ms", 1, 0), ("cold: first search, ms", "cold_ms", 1, 0),
         *((f"search {share}, {n} at once, {p}, ms", f"search_{key}_{n}_{p}", 1, 1)
           for share, key in (("0.1%", "0.001"), ("10%", "0.1"), ("100%", "1"))
           for n in (1, 8, 20) for p in ("p50", "p95")),
         ("read 20 passages, ms", "read_ms", 1, 2), ("update to visible, ms", "update_ms", 1, 0),
         ("item removal, ms", "remove_ms", 1, 0), ("access removal to hidden, ms", "revoke_ms", 1, 0),
         ("search after small writes, ms", "churned_ms", 1, 1),
         ("search after upkeep, ms", "compacted_ms", 1, 1),
         ("upkeep, s", "compact_s", 1, 2), ("machine busy before, %", "cpu_busy", 1, 0),
         ("machine busy during, %", "cpu_during", 1, 0)]


def table(rows: dict, size: int) -> str:
    names = [design for design in DESIGNS if (design, size) in rows]
    lines = [f"\n{size:,} documents{' (MADE UP)' if size > UNIQUE_DOCUMENTS else ''}, median (min-max)\n",
             "| | " + " | ".join(names) + " |", "|---" * (len(names) + 1) + "|"]
    for label, key, scale, digits in TABLE:
        cells = " | ".join(show(rows[n, size], key, scale, digits) for n in names)
        lines.append(f"| {label} | {cells} |")
    for label, key in (("never shows a closed passage", "check_no_forbidden"),
                       ("hidden text leaves the order alone", "check_order_unchanged")):
        lines.append(f"| {label} | " + " | ".join(verdict(rows[n, size][key]) for n in names) + " |")
    return "\n".join(lines)


def cost_table(designs: dict) -> str:
    lines = ["\nCost per month (modelled from the inputs above and prices.toml; * = estimated inputs)\n",
             "| design | documents | passages | people | machine | storage+compute $ | model, short $ | "
             "model, long $ |", "|---" * 8 + "|"]
    for design, sizes in designs.items():
        for size, v in sizes.items():
            c = v["cost"]
            floor = " (at least)" if v.get("floor") else ""
            lines.append(f"| {design} | {size:,}{'*' if v['estimated'] else ''} | {v['passages']:,.0f} | "
                         f"{c['people']:,.0f} | {c['machines']} x {c['machine']}"
                         f"{'' if c['fits'] else ' (does not fit)'} | {c['infrastructure']:,.0f}{floor} | "
                         f"{c['llm_short']:,.0f} | {c['llm_long']:,.0f} |")
    return "\n".join(lines)


def estimate_table(designs: dict) -> str:
    lines = ["\nEstimates for larger sizes (straight line through the measured sizes: rough)\n",
             "| design | documents | load, h | disk, GB | search peak memory, GB | search 100%, ms |",
             "|---" * 6 + "|"]
    for design, sizes in designs.items():
        for size, v in sizes.items():
            if v["estimated"]:
                load = "-" if v["load_s"] is None else f"{v['load_s'] / 3600:,.2f}"
                search = "did not grow" if v["search_1_1_p50"] is None else f"{v['search_1_1_p50']:,.0f}"
                lines.append(f"| {design} | {size:,} | {load} | {v['disk'] / 1e9:,.1f} | "
                             f"{v['memory'] / 1e9:,.1f} | {search} |")
    return "\n".join(lines)


def residue_table(records: list[dict]) -> str:
    by_design: dict[str, list[dict]] = defaultdict(list)
    for r in records:
        if r["phase"] == "purge" and r["type"] == "residue":
            by_design[r["design"]].append(r)
    lines = ["\nDeleted words are gone from the files after\n",
             "| design | " + " | ".join(MARKERS) + " |", "|---" * (len(MARKERS) + 1) + "|"]
    for design, found in by_design.items():
        lines.append(f"| {design} | " + " | ".join(
            gone_after(found, m) or "unknown: never visible" for m in MARKERS) + " |")
    return "\n".join(lines)


def main() -> None:
    raw = argparse.RawDescriptionHelpFormatter
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=raw)
    parser.add_argument("--results", type=Path, default=HERE / "results" / "results.jsonl")
    parser.add_argument("--out", type=Path, default=HERE / "results")
    parser.add_argument("--no-estimates", action="store_true")
    args = parser.parse_args()

    records = sorted(Results(args.results).finished(), key=lambda r: list(DESIGNS).index(r["design"]))
    rows = summarise(records)
    prices, usage, machines = cost.load()
    designs = points(rows, [] if args.no_estimates else LATER)
    add_costs(designs, prices, usage, machines)
    for size in sorted({size for _, size in rows}):
        print(table(rows, size))
    print(residue_table(records))
    print(cost_table(designs))
    print(estimate_table(designs))
    print("\nCrossing points and ties (designs that fail an access check are left out)\n")
    print("\n".join(charts(designs, rows, args.out, usage)) or "none")


if __name__ == "__main__":
    main()
