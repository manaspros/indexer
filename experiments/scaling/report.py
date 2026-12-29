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
LATER = [100_000, 500_000]      # sizes estimated unless measured
FARTHEST = 10                   # no estimate beyond this many times the largest measured size
UNIQUE_DOCUMENTS = 511_958


def leader(a: tuple, b: tuple) -> str | None:
    """Which of two points, (value, estimated[, (low, high) of the repetitions]), clearly has the lower
    value. None, a tie, if they are within a fifth of each other or their repetitions overlap."""
    if max(a[0], b[0]) <= min(a[0], b[0]) * (1 + TIE):
        return None
    low, high = (a, b) if a[0] < b[0] else (b, a)
    spreads = [p[2] if len(p) > 2 and p[2] else (p[0], p[0]) for p in (low, high)]
    if spreads[0][1] >= spreads[1][0]:
        return None
    return "a" if low is a else "b"


def crossings(a: dict[float, tuple], b: dict[float, tuple]) -> list[dict]:
    """Where the lead clearly changes hands. a and b map x to (value, estimated[, spread]); lower is better.

    A crossing is reported only when one side clearly leads both before and after, at the place where the
    lines meet (straight on log axes).
    """
    xs = sorted(a.keys() & b.keys())

    def lead(x: float) -> str | None:
        return leader(a[x], b[x])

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
            row["load_whole_s"].append(r["seconds"])
            row["load_cpu_s"].append(r["cpu_seconds"])
            row["load_peak"].append(r["peak_bytes"])
            row["passages"].append(r["passages"])
            row["threads"].append(r.get("threads"))
        elif kind == "index_only":
            row["index_load_s"].append(r["seconds"])
            row["index_disk"].append(r["bytes"])
        elif kind == "disk":
            row["disk_whole"].append(r["bytes"])
        elif kind == "cold":
            row["open_ms"].append(r["open_ms"])
            row["cold_ms"].append(r["first_search_ms"])
        elif kind == "search":
            key = f"search_{r['share']:g}_{r['at_once']}"
            if r["state"] == "as loaded":
                row[f"{key}_loaded"].append(r["p50_ms"])
                row[f"{key}_loaded95"].append(r["p95_ms"])
                row[f"{key}_loaded_cpu"].append(r["cpu_ms"])
            else:
                row[f"{key}_p50"].append(r["p50_ms"])
                row[f"{key}_p95"].append(r["p95_ms"])
                row[f"{key}_cpu"].append(r["cpu_ms"])
                if "p95_low_ms" in r:
                    row[f"{key}_p95low"].append(r["p95_low_ms"])
                    row[f"{key}_p95high"].append(r["p95_high_ms"])
        elif kind == "upkeep":
            row["upkeep_s"].append(r["seconds"])
            row["upkeep_cpu_s"].append(r["cpu_seconds"])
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
            if r.get("still_shown"):
                row["check_revoke"].append(False)
        elif kind == "small_writes":
            row["written_ms"].append(r["before_p50_ms"])
            row["written_upkept_ms"].append(r["after_p50_ms"])
            row["written_upkeep_s"].append(r["upkeep_seconds"])
        elif kind == "check":
            row[f"check_{r['check']}"].append(r["passed"])
        elif kind == "machine":
            row["cpu_busy"].append(r["cpu_percent"])
        elif kind == "machine_during":
            row["cpu_during"].append(r["cpu_percent"])
    for row in rows.values():       # like for like: what a design holds beyond passages and index is apart
        row["load_s"] = row.get("index_load_s") or row.get("load_whole_s", [])
        row["disk"] = row.get("index_disk") or row.get("disk_whole", [])
    return rows


def latest(records: list[dict]) -> list[dict]:
    """Only the newest settings, product and packages a design was run with at each size."""
    newest = {(r["design"], r["size"]): r.get("config") for r in records}
    return [r for r in records if r.get("config") == newest[r["design"], r["size"]]]


def same_price(designs: dict, failing: set[str] = frozenset()) -> list[str]:
    prices: dict[tuple[int, int], list[str]] = defaultdict(list)
    for design, sizes in designs.items():
        for size, v in sizes.items():
            if design not in failing and v["cost"]["works"]:
                prices[size, round(v["cost"]["infrastructure"])].append(design)
    return [f"At {size:,} documents, ${dollars:,} a month: {', '.join(sorted(names))}: same price; choose "
            "on speed, access and upkeep." for (size, dollars), names in sorted(prices.items())
            if len(names) > 1]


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


SHARE_KEYS = ("0.001", "0.1", "1")
AT_ONCE = (1, 8, 20)
# What the cost is worked out from, beside the passages and documents.
COST_INPUTS = ("disk", "memory", "update_cpu",
               *(f"search_{s}_{n}_{p}" for s in SHARE_KEYS for n in AT_ONCE for p in ("p50", "p95")),
               *(f"search_{s}_1_cpu" for s in SHARE_KEYS))
ESTIMATED = ("load_s", "load_whole_s", "disk_whole", "upkeep_s",
             *(f"search_{s}_1_loaded" for s in SHARE_KEYS), *COST_INPUTS)


def points(rows: dict, later: list[int], caps: dict | None = None) -> dict[str, dict[int, dict]]:
    """Per design and size the medians, measured, and extended to the later sizes where two or more sizes
    were measured, no further than ten times the largest. Everything extended says estimated. A value that
    did not clearly grow is not a line: it is named in `flat`, and holds the largest measured value so
    that a cost can still be worked out, as a lower bound. Estimated memory stops at the design's limit."""
    designs: dict[str, dict[int, dict]] = defaultdict(dict)
    for (design, size), row in sorted(rows.items()):
        values = {key: median(row, key) for key in ("passages", *ESTIMATED)}
        if all(v is not None for v in values.values()):
            spread = {key: (min(row[key]), max(row[key])) for key in ESTIMATED}
            within = {key: (min(row[f"{key[:-4]}_p95low"]), max(row[f"{key[:-4]}_p95high"]))
                      for key in COST_INPUTS if key.endswith("_p95") and row.get(f"{key[:-4]}_p95low")}
            designs[design][size] = values | {"estimated": False, "spread": spread, "flat": set(),
                                              "within": within}
    for design, sizes in designs.items():
        measured = list(sizes.items())
        if len(measured) < 2:
            continue
        largest, last = measured[-1]
        for size in later:
            if largest < size <= FARTHEST * largest:
                passages = size * last["passages"] / largest
                found = {key: extend([(v["passages"], v[key]) for _, v in measured], passages)
                         for key in ESTIMATED}
                flat = {key for key, value in found.items() if value is None}
                found |= {key: last[key] for key in flat}
                found["memory"] = min(found["memory"], (caps or {}).get(design, math.inf))
                sizes[size] = found | {"passages": passages, "estimated": True, "spread": {}, "flat": flat,
                                       "within": {}}
    return designs


def add_costs(designs: dict, prices: dict, usage: dict, machines: list, threads: int) -> None:
    mix = dict(zip(SHARE_KEYS, (usage["reader_share_thousandth"], usage["reader_share_tenth"],
                                usage["reader_share_all"]), strict=True))
    for sizes in designs.values():
        for size, v in sizes.items():
            typical, cpu = (sum(w * v[f"search_{s}_1_{key}"] for s, w in mix.items()) / 1000
                            for key in ("p50", "cpu"))
            slow = {n: max(v[f"search_{s}_{n}_p95"] for s in mix) / 1000 for n in AT_ONCE}
            v["cost"] = cost.monthly(
                passages=v["passages"], documents=size, disk_bytes=v["disk"], memory_bytes=v["memory"],
                search_cpu_s=cpu, update_cpu_s=v["update_cpu"] / 1000, search_s=typical, p95_s=slow,
                threads=threads, prices=prices, usage=usage, machines=machines)
            level = v["cost"]["level"]
            seen = [v["within"].get(f"search_{s}_{level}_p95") for s in mix]
            v["p95_at_peak"] = (slow[level], (max(low for low, _ in seen) / 1000,
                                              max(high for _, high in seen) / 1000)
                                if all(seen) else None) if level else None
            v["floor"] = bool(v["flat"] & set(COST_INPUTS))


# --- output -------------------------------------------------------------------------------------

def _search(share: str):
    return lambda v: v[f"search_{share}_1_p50"]


AS_LOADED = "faint line: as loaded, before upkeep"
WHOLE = "faint line: the whole store, with documents, access rules and history"
# name: (title, unit, value, key, faint key, faint note, scale)
CHARTS = {
    "search-all": ("Median search time after upkeep, reader of all containers", "milliseconds",
                   _search("1"), "search_1_1_p50", "search_1_1_loaded", AS_LOADED, 1),
    "search-tenth": ("Median search time after upkeep, reader of 10% of containers", "milliseconds",
                     _search("0.1"), "search_0.1_1_p50", "search_0.1_1_loaded", AS_LOADED, 1),
    "search-thousandth": ("Median search time after upkeep, reader of 0.1% of containers", "milliseconds",
                          _search("0.001"), "search_0.001_1_p50", "search_0.001_1_loaded", AS_LOADED, 1),
    "upkeep": ("Time the upkeep after loading takes", "seconds", lambda v: v["upkeep_s"], "upkeep_s",
               None, "", 1),
    "load": ("Time to load, passages and index only", "seconds", lambda v: v["load_s"], "load_s",
             "load_whole_s", WHOLE, 1),
    "disk": ("Size on disk after loading, passages and index only", "MB", lambda v: v["disk"] / 1e6,
             "disk", "disk_whole", WHOLE, 1e-6),
    "cost": ("Storage and compute per month, one machine and a standby, without the language model",
             "US dollars", lambda v: v["cost"]["infrastructure"], None, None, "", 1),
}


def failing_designs(rows: dict) -> set[str]:
    return {design for (design, _), row in rows.items() for key in CHECKS
            if verdict(row.get(key, [])) == "NO"}


def charts(designs: dict, rows: dict, out: Path, usage: dict) -> list[str]:
    """Write the SVG files. Returns a line for every crossing and every tie at the largest size."""
    failing, notes = failing_designs(rows), []
    for name, (title, unit, value, key, faint_key, faint_note, scale) in CHARTS.items():
        series, faint = {}, {}
        for design, sizes in designs.items():
            drawn = [v for v in sizes.values()
                     if (value(v) is not None if key is None else key not in v["flat"]) and value(v) > 0]
            series[design] = [
                (v["passages"], value(v), v["estimated"],
                 tuple(s * scale for s in v["spread"][key]) if key in v["spread"] else None)
                for v in drawn]
            if faint_key:
                beside = [(v["passages"], v[faint_key] * scale, v["estimated"]) for v in sizes.values()
                          if faint_key not in v["flat"]]
                # Only where it says something: a design that holds nothing more has one line.
                if faint_note == AS_LOADED or any(y != value(v) for (_, y, _), v in
                                                  zip(beside, sizes.values(), strict=False)):
                    faint[design] = beside
        marks = []
        names = sorted(series)
        for i, first in enumerate(names):
            for second in names[i + 1:]:
                if first in failing or second in failing:
                    continue        # a design that fails an access check is not a choice
                a, b = ({x: (y, e, s) for x, y, e, s in series[d]} for d in (first, second))
                if name == "cost":      # a lower bound can't be said to beat anything
                    floors = {v["passages"] for d in (first, second) for v in designs[d].values()
                              if v["floor"]}
                    a, b = ({x: p for x, p in side.items() if x not in floors} for side in (a, b))
                for c in crossings(a, b):
                    lower = first if c["lower_after"] == "a" else second
                    other = second if lower == first else first
                    text = (f"{lower} overtakes {other} at about {c['x']:,.0f} passages"
                            f"{' (estimated)' if c['estimated'] else ''}")
                    marks.append((c["x"], c["y"], c["estimated"], text))
                    notes.append(f"{title}: {text}")
                last = max(a.keys() & b.keys(), default=None)
                if name != "cost" and last and not leader(a[last], b[last]):
                    notes.append(f"{title}: {first} and {second} tie at {last:,.0f} passages")
        extra = []
        xs = sorted({x for s in series.values() for x, *_ in s})
        if name == "cost" and xs:
            answers = {x: x / usage["passages_per_person"] * usage["questions_per_person_day"]
                       * usage["working_days_month"] for x in xs}
            prices, _, _ = cost.load()
            extra = [(f"language model, {kind} results (10-question trial)",
                      [(x, answers[x] * prices[f"answer_{kind}"]) for x in xs]) for kind in ("short", "long")]
        write_chart(out / f"{name}.svg", Panel(title, unit, series, marks, failing, extra,
                                               ticks(designs, usage), faint, faint_note))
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


CHECKS = ("check_no_forbidden", "check_order_unchanged", "check_revoke")
TABLE = [("passages", "passages", 1, 0),
         ("load, passages and index only, s", "load_s", 1, 1),
         ("load, whole store, s", "load_whole_s", 1, 1),
         ("disk, passages and index only, MB", "disk", 1e-6, 1),
         ("disk, whole store, MB", "disk_whole", 1e-6, 1),
         ("load peak memory, MB", "load_peak", 1e-6, 0), ("search peak memory, MB", "memory", 1e-6, 0),
         ("cold: open, ms", "open_ms", 1, 0), ("cold: first search, ms", "cold_ms", 1, 0),
         ("upkeep after loading, s", "upkeep_s", 1, 2),
         *((f"search {share}, {n} at once, {p}, {state}, ms", f"search_{key}_{n}_{field}", 1, 1)
           for share, key in (("0.1%", "0.001"), ("10%", "0.1"), ("100%", "1"))
           for n in AT_ONCE
           for p, state, field in (("p50", "after upkeep", "p50"), ("p95", "after upkeep", "p95"),
                                   ("p50", "as loaded", "loaded"), ("p95", "as loaded", "loaded95"))),
         *((f"processor per search {share}, {state}, ms", f"search_{key}_1_{field}", 1, 1)
           for share, key in (("0.1%", "0.001"), ("10%", "0.1"), ("100%", "1"))
           for state, field in (("after upkeep", "cpu"), ("as loaded", "loaded_cpu"))),
         *((f"search {share}, 20 at once, p95 of the {word} fifth of a run, ms",
            f"search_{key}_20_p95{field}", 1, 1)
           for share, key in (("0.1%", "0.001"), ("10%", "0.1"), ("100%", "1"))
           for word, field in (("fastest", "low"), ("slowest", "high"))),
         ("read 20 passages, ms", "read_ms", 1, 2), ("update to visible, ms", "update_ms", 1, 0),
         ("item removal, ms", "remove_ms", 1, 0), ("access removal to hidden, ms", "revoke_ms", 1, 0),
         ("search after many small writes, ms", "written_ms", 1, 1),
         ("... and upkeep again, ms", "written_upkept_ms", 1, 1),
         ("that upkeep, s", "written_upkeep_s", 1, 2), ("machine busy before, %", "cpu_busy", 1, 0),
         ("machine busy during, %", "cpu_during", 1, 0)]


def table(rows: dict, size: int) -> str:
    names = [design for design in DESIGNS if (design, size) in rows]
    lines = [f"\n{size:,} documents{' (MADE UP)' if size > UNIQUE_DOCUMENTS else ''}, median (min-max)\n",
             "| | " + " | ".join(names) + " |", "|---" * (len(names) + 1) + "|"]
    for label, key, scale, digits in TABLE:
        cells = " | ".join(show(rows[n, size], key, scale, digits) for n in names)
        lines.append(f"| {label} | {cells} |")
    for label, key in (("never shows a closed passage", "check_no_forbidden"),
                       ("hidden text leaves the order alone", "check_order_unchanged"),
                       ("a removed container stops showing", "check_revoke")):
        lines.append(f"| {label} | " + " | ".join(verdict(rows[n, size].get(key, [])) for n in names) + " |")
    return "\n".join(lines)


def cost_table(designs: dict, usage: dict, threads: int) -> str:
    lines = [f"\nCost per month, one machine and a standby, measured with {threads} threads. A design has a "
             f"price only if its 95th percentile stays under {usage['p95_limit_s']:g} s at peak load; the "
             f"standby starts at {usage['standby_from_people']:g} people.\n"
             f"Assumed mix of searches: {usage['reader_share_thousandth']:.0%} by readers of 0.1% of "
             f"containers, {usage['reader_share_tenth']:.0%} of 10%, {usage['reader_share_all']:.0%} of all. "
             "Modelled from these and prices.toml; * = estimated inputs.\n",
             "| design | documents | passages | people | p95 at the peak, s (lowest-highest fifth) | "
             "machine | storage+compute $ | model, short $ | model, long $ |", "|---" * 9 + "|"]
    for design, sizes in designs.items():
        for size, v in sizes.items():
            c = v["cost"]
            floor = " (at least)" if v["floor"] else ""
            if c["works"]:
                machine, price = f"{c['machines']} x {c['machine']}", f"{c['infrastructure']:,.0f}{floor}"
            else:
                machine, price = "-", f"does not work at this size: {c['why']}"
            p95 = "-"
            if v["p95_at_peak"]:
                typical, within = v["p95_at_peak"]
                p95 = f"{typical:.2f}" + (f" ({within[0]:.2f}-{within[1]:.2f})" if within else "")
            lines.append(f"| {design} | {size:,}{'*' if v['estimated'] else ''} | {v['passages']:,.0f} | "
                         f"{c['people']:,.0f} | {p95} | {machine} | {price} | {c['llm_short']:,.0f} | "
                         f"{c['llm_long']:,.0f} |")
    return "\n".join(lines)


def estimate_table(designs: dict) -> str:
    lines = [f"\nEstimates, at most {FARTHEST} times the largest measured size (straight line through the "
             "measured sizes: rough)\n",
             "| design | documents | load, h | disk, GB | search peak memory, GB | search 100%, ms |",
             "|---" * 6 + "|"]
    for design, sizes in designs.items():
        for size, v in sizes.items():
            if v["estimated"]:
                load = "did not grow" if "load_s" in v["flat"] else f"{v['load_s'] / 3600:,.2f}"
                search = ("did not grow" if "search_1_1_p50" in v["flat"]
                          else f"{v['search_1_1_p50']:,.0f}")
                lines.append(f"| {design} | {size:,} | {load} | {v['disk'] / 1e9:,.1f} | "
                             f"{v['memory'] / 1e9:,.1f} | {search} |")
    return "\n".join(lines) if len(lines) > 3 else "\nNo estimates: fewer than two sizes measured."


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

    results = Results(args.results)
    records = sorted(latest(results.finished()), key=lambda r: list(DESIGNS).index(r["design"]))
    rows = summarise(records)
    prices, usage, machines = cost.load()
    caps = {r["design"]: r["settings"]["memory_cap_bytes"] for r in records
            if r["type"] == "load" and "memory_cap_bytes" in r.get("settings", {})}
    designs = points(rows, [] if args.no_estimates else LATER, caps)
    threads = {t for row in rows.values() for t in row.get("threads", [])}
    if len(threads) != 1:
        raise SystemExit(f"results measured with different thread counts ({threads}) can't be compared")
    [threads] = threads
    add_costs(designs, prices, usage, machines, threads)
    for size in sorted({size for _, size in rows}):
        print(table(rows, size))
    print(residue_table(records))
    print(cost_table(designs, usage, threads))
    print("\n".join(same_price(designs, failing_designs(rows))))
    print(estimate_table(designs))
    for r in results.not_fitting():
        print(f"\ndid not fit: {r['design']} at {r['size']:,} documents: {r['reason']}")
    print("\nCrossing points and ties (designs that fail an access check are left out)\n")
    print("\n".join(charts(designs, rows, args.out, usage)) or "none")

if __name__ == "__main__":
    main()
