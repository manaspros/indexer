"""What a profile costs for a company of a given size, and how good it is where we have measured it.

Prices and formulas come from docs/research/cost_model.py; a test keeps the two equal. Labels: P published,
T third party, A our assumption. A quality number appears only when a recorded run of ours measured the same
parts. Everything else reads "not measured".

For the command line: print(describe(estimate("balanced", people=200, runs=Path("docs/benchmarks/results"))))
"""

from __future__ import annotations

import json
import logging
import math
import random
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

log = logging.getLogger("indexer.profiles")
Numbers = dict[str, float]

AS_OF = "2026-12-26"

# --- prices, all read on AS_OF --------------------------------------------------------------------

_ANT = "https://platform.claude.com/docs/en/about-claude/pricing"
_OAI = "https://developers.openai.com/api/docs/pricing"
_VOY = "https://docs.voyageai.com/docs/pricing"
_LLA = "https://www.llamaindex.ai/pricing"
_ORT = "https://openrouter.ai/api/v1/models"
_RUN = "https://www.runpod.io/pricing"
_HCL = "https://www.hetzner.com/cloud/general-purpose"
_HGP = "https://www.hetzner.com/dedicated-rootserver/matrix-gpu/"

# LLMs, $ per 1M tokens: input, 5-min cache write, cache read, output, batch factor, label, url
LLM = {
    "fable-5.2": (8.00, 10.00, 0.20, 40.00, 0.5, "P", _ANT),
    "opus-5.6": (4.00, 5.00, 0.20, 20.00, 0.5, "P", _ANT),
    "sonnet-5.6": (2.00, 2.50, 0.10, 10.00, 0.5, "P", _ANT),
    "haiku-5.5": (0.10, 0.125, 0.01, 0.50, 0.5, "P", _ANT),  # prompts <= 100k tokens
    "gpt-6.3-astra": (8.00, 10.00, 0.40, 40.00, 0.5, "P", _OAI),
    "gpt-6.2-sol": (2.00, 2.50, 0.10, 10.00, 0.5, "P", _OAI),
    "gpt-6-luna": (0.10, 0.125, 0.01, 0.50, 0.5, "P", _OAI),
    "muse-1.5-hosted": (0.30, 0.30, 0.04, 1.20, 1.0, "T", _ORT),
}
PRICE = {
    # key: (value, unit, label, url)
    "voyage-4-large": (0.12, "$/M tok", "P", _VOY),
    "voyage-4": (0.06, "$/M tok", "P", _VOY),
    "voyage-4-lite": (0.02, "$/M tok", "P", _VOY),
    "voyage-batch": (0.67, "x list (33% off)", "P", _VOY),
    "rerank-3": (0.05, "$/M tok", "P", _VOY),
    "rerank-3-lite": (0.02, "$/M tok", "P", _VOY),
    "llamaparse-plus": (0.03125, "$/page", "P", _LLA),
    "llamaparse-cost": (0.00375, "$/page", "P", _LLA),
    "ccx23": (73.49, "EUR/mo", "P", _HCL),
    "ccx33": (117.99, "EUR/mo", "P", _HCL),
    "ccx53": (453.49, "EUR/mo", "P", _HCL),
    "gex63": (999.00, "EUR/mo", "P", _HGP),
    "gex63-setup": (999.00, "EUR once", "P", _HGP),
    "runpod-5090": (1.39, "$/h", "P", _RUN),
    "runpod-pro6000": (2.69, "$/h", "P", _RUN),
    "runpod-h100": (4.39, "$/h", "P", _RUN),
    "r2-storage": (0.0185, "$/GB-mo from 2027-01-01", "P", "https://developers.cloudflare.com/r2/pricing/"),
    "usd-per-eur": (
        1.0695,
        "24 Dec 2026",
        "P",
        "https://www.ecb.europa.eu/stats/policy_and_exchange_rates/euro_reference_exchange_rates/html/eurofxref-graph-usd.en.html",
    ),
    "power": (
        0.1406,
        "$/kWh, US commercial, Oct 2026",
        "P",
        "https://www.eia.gov/electricity/monthly/epm_table_grapher.php?t=epmt_5_3",
    ),
    "rtx5090-card": (7288.90, "$ cheapest new, 15 Dec 2026", "T", "https://originalpricing.com/gpu-prices/"),
    "workstation-host": (2500.00, "$ rest of the PC", "A", ""),
    "ops-hour": (100.00, "$/h engineer time", "A", ""),
}


def price(key: str) -> float:
    return float(PRICE[key][0])


# Measured serving speed, vLLM 0.36, 1,024 tokens in / 512 out, prefix cache off (P).
# https://huggingface.co/datasets/fastgpu/llm-serving-gpu-benchmarks (CC BY 4.0, 2026-12-26)
# output tok/s at 1, 16 and 64 users, watts at 64 users, first-token ms at 1 user
SPEED = {
    ("5090", "muse-1.5"): (82.5, 821.0, 1467.8, 575, 87),
    ("4090", "muse-1.5"): (50.4, 410.7, 640.8, 412, 331),
    ("pro6000", "muse-1.5"): (76.7, 912.7, 1883.0, 537, 65),
    ("5090", "gpt-oss-20b"): (300.4, 1904.3, 4429.7, 388, 47),
    ("pro6000", "qwen4-35b"): (163.9, 905.3, 1808.0, 413, 54),
}
TOTAL_PER_OUTPUT = (1024 + 512) / 512  # C: every output token came with 2 input tokens

# Embedding speed on one H100, tok/s, from $/MTok at $2.49/h (P, arXiv 2608.12875 Table 18)
EMBED_H100 = {"qwen3-emb-0.6b": 2.49 / 3600 / 0.0039 * 1e6, "qwen3-emb-8b": 2.49 / 3600 / 0.0236 * 1e6}
CARD_VS_H100 = {"5090": 3282.9 / 5698.5, "pro6000": 3338.0 / 5698.5}  # C: Qwen3-8B at 64 users, same dataset


# --- assumptions ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Assume:
    # corpus per person; 200 people gives the brief's 2M messages and 50k documents
    msgs_pp: float = 10_000
    docs_pp: float = 250
    tickets_pp: float = 100
    prs_pp: float = 150
    tok_msg: float = 100  # track 05
    tok_doc: float = 2_000  # track 05
    tok_ticket: float = 400
    tok_pr: float = 800  # description and review, no code
    scan_share: float = 0.20  # documents that need a PDF/slide parser
    pages_doc: float = 4
    history_months: float = 24
    edit_factor: float = 1.3  # re-processing caused by edits
    claude_tok: float = 1.30  # P: newer Claude tokenizer, about +30%
    # indexing
    chunk: float = 500
    overlap: float = 1.10
    ctx_out: float = 80
    # extraction (shape from track 05 section 7)
    msgs_thread: float = 5
    prompt: float = 1_000
    thread_in: float = 800
    out_thread: float = 200
    out_doc: float = 300
    superseded_per_msg: float = 0.02
    think: float = 2.0  # billed output / visible output
    # queries
    q_pp_day: float = 10
    workdays: float = 21
    agentic_share: float = 1.0
    steps: float = 6  # P: ERB agent + BM25 used 5.79 tool calls
    prefix: float = 3_000  # system prompt and tool schemas
    question: float = 100
    result: float = 3_600  # tokens per tool result, set so the loop totals about 101k (P: ERB)
    step_out: float = 300
    evidence: float = 8_000
    answer_out: float = 500
    rerank_docs: float = 50
    cache_works: bool = True
    # local capacity
    peak_share: float = 0.20  # share of a day's queries in its busiest hour
    max_util: float = 0.70
    amort_months: float = 36
    host_watts: float = 150


@dataclass(frozen=True)
class Profile:
    name: str
    parse: str = "docling"
    ctx_llm: str = ""  # LLM context per chunk; "" = free title/section prefix
    embed: str = ""  # "" = lexical only
    rerank: str = ""
    extract: str = ""
    gate: float = 0.20  # share of threads and documents sent to extraction
    planner: str = ""  # "" = the calling agent runs the loop and pays for it
    answer: str = ""
    gpu: str = ""  # "5090" owned, "pro6000" rented by the month
    ops_h: float = 4


PROFILES = [
    Profile(
        "ceiling",
        "llamaparse-plus",
        "sonnet-5.6",
        "voyage-4-large",
        "rerank-3",
        "opus-5.6",
        1.0,
        "fable-5.2",
        "fable-5.2",
    ),
    Profile(
        "balanced",
        "llamaparse-cost",
        "",
        "voyage-4",
        "rerank-3",
        "haiku-5.5",
        0.2,
        "sonnet-5.6",
        "sonnet-5.6",
    ),
    Profile(
        "economy", "docling", "", "voyage-4-lite", "rerank-3-lite", "haiku-5.5", 0.2, "haiku-5.5", "haiku-5.5"
    ),
    Profile(
        "local-gpu",
        "docling",
        "",
        "qwen3-emb-0.6b",
        "qwen3-emb-0.6b",
        "local:muse-1.5",
        0.2,
        "local:muse-1.5",
        "local:muse-1.5",
        "5090",
        12,
    ),
    Profile(
        "local-server",
        "docling",
        "",
        "qwen3-emb-8b",
        "qwen3-emb-0.6b",
        "local:muse-1.5",
        0.2,
        "local:muse-1.5",
        "local:muse-1.5",
        "pro6000",
        12,
    ),
    Profile("lexical-only", "docling", ops_h=3),
]


# --- formulas -------------------------------------------------------------------------------------


def corpus(n: int, a: Assume) -> Numbers:
    c = dict(msgs=n * a.msgs_pp, docs=n * a.docs_pp, tickets=n * a.tickets_pp, prs=n * a.prs_pp)
    c["tokens"] = (
        c["msgs"] * a.tok_msg + c["docs"] * a.tok_doc + c["tickets"] * a.tok_ticket + c["prs"] * a.tok_pr
    )
    c["pages"] = c["docs"] * a.scan_share * a.pages_doc
    c["chunks"] = c["tokens"] * a.overlap / a.chunk
    return c


def tokmult(model: str, a: Assume) -> float:
    return a.claude_tok if model.split("-")[0] in ("fable", "opus", "sonnet", "haiku") else 1.0


def batch_cost(model: str, tin: float, tout: float, a: Assume) -> float:
    if model.startswith("local:") or not model:
        return 0.0
    pin, _, _, pout, bf, _, _ = LLM[model]
    return tokmult(model, a) * bf * (tin * pin + tout * pout) / 1e6


def extraction_tokens(c: Numbers, a: Assume, gate: float) -> tuple[float, float]:
    """Threads, documents, then a supersession check. Returns input, billed output."""
    threads = c["msgs"] / a.msgs_thread * gate
    docs = c["docs"] * gate
    pairs = c["msgs"] * a.superseded_per_msg
    tin = threads * (a.thread_in + a.prompt) + docs * (a.tok_doc + a.prompt) + pairs * 2_000
    tout = threads * a.out_thread + docs * a.out_doc + pairs * 100
    return tin, tout * a.think


def context_tokens(c: Numbers, a: Assume) -> tuple[float, float]:
    """One call per document chunk, each carrying the whole document."""
    n = c["docs"] * a.tok_doc / a.chunk
    return n * (a.tok_doc + a.chunk + 100), n * a.ctx_out


def ingest(prof: Profile, c: Numbers, a: Assume) -> Numbers:
    """Cost of pushing corpus c through the write path, by component."""
    out = {"parse": 0.0 if prof.parse == "docling" else c["pages"] * price(prof.parse)}
    ctx_in, ctx_out = context_tokens(c, a)
    out["context"] = batch_cost(prof.ctx_llm, ctx_in, ctx_out, a) if prof.ctx_llm else 0.0
    etok = c["tokens"] * a.overlap + (ctx_out if prof.ctx_llm else 0)
    hosted = prof.embed in PRICE
    out["embed"] = etok * price(prof.embed) * price("voyage-batch") / 1e6 if hosted else 0.0
    ein, eout = extraction_tokens(c, a, prof.gate)
    out["extract"] = batch_cost(prof.extract, ein, eout, a)
    return out


def loop_tokens(a: Assume) -> Numbers:
    """Agent loop with an append-only context: steps tool calls plus a closing call."""
    grow = a.result + a.step_out
    calls = a.steps + 1
    total = calls * (a.prefix + a.question) + grow * a.steps * (a.steps + 1) / 2
    new = a.question + a.steps * grow
    return dict(total=total, new=new, cached=total - new, out=calls * a.step_out)


def query(prof: Profile, a: Assume) -> Numbers:
    """Per-question cost: search (rerank), planner loop, final answer."""
    out = {"search": 0.0, "planner": 0.0, "answer": 0.0}
    searches = a.agentic_share * a.steps + (1 - a.agentic_share)
    if prof.rerank in PRICE:
        tok = a.rerank_docs * (a.question + a.chunk)
        out["search"] = searches * tok * price(prof.rerank) / 1e6
    if prof.planner and not prof.planner.startswith("local:"):
        pin, pw, pr, po, _, _, _ = LLM[prof.planner]
        t, m = loop_tokens(a), tokmult(prof.planner, a)
        cost = t["new"] * pw + t["cached"] * pr if a.cache_works else t["total"] * pin
        out["planner"] = a.agentic_share * m * (cost + t["out"] * po) / 1e6
    if prof.answer and not prof.answer.startswith("local:"):
        pin, _, _, po, _, _, _ = LLM[prof.answer]
        out["answer"] = (
            tokmult(prof.answer, a) * ((a.evidence + a.question) * pin + a.answer_out * a.think * po) / 1e6
        )
    return out


def queries_month(n: int, a: Assume) -> float:
    return n * a.q_pp_day * a.workdays


def gpu_seconds_query(prof: Profile, a: Assume) -> float:
    t = loop_tokens(a)
    tok = a.agentic_share * (t["new"] + t["out"]) + a.evidence + a.question + a.answer_out * a.think
    llm = tok / (SPEED[(prof.gpu, "muse-1.5")][1] * TOTAL_PER_OUTPUT)
    searches = a.agentic_share * a.steps + (1 - a.agentic_share)
    rr = (
        searches * a.rerank_docs * (a.question + a.chunk) / (EMBED_H100[prof.rerank] * CARD_VS_H100[prof.gpu])
    )
    return llm + rr


def local(prof: Profile, n: int, c: Numbers, a: Assume) -> Numbers:
    """GPUs needed at the busiest hour, monthly cost, and backfill hours on ONE card."""
    if not prof.gpu:
        return dict(gpus=0, month=0.0, setup=0.0, hours=0.0, sec=0.0, peak=0.0)
    sec = gpu_seconds_query(prof, a)
    peak = n * a.q_pp_day * a.peak_share * sec / 3600
    gpus = max(1, math.ceil(peak / a.max_util))
    ein, eout = extraction_tokens(c, a, prof.gate)
    llm_s = (ein + eout) / (SPEED[(prof.gpu, "muse-1.5")][2] * TOTAL_PER_OUTPUT)
    emb_s = c["tokens"] * a.overlap / (EMBED_H100[prof.embed] * CARD_VS_H100[prof.gpu])
    if prof.gpu == "5090":
        kw = (SPEED[("5090", "muse-1.5")][3] + a.host_watts) / 1000
        duty = min(1.0, queries_month(n, a) * sec / 3600 / 730 / gpus)
        month = gpus * (
            (price("rtx5090-card") + price("workstation-host")) / a.amort_months
            + (a.host_watts / 1000 + duty * (kw - a.host_watts / 1000)) * 730 * price("power")
        )
        setup = 0.0
    else:
        month = gpus * price("gex63") * price("usd-per-eur")
        setup = gpus * price("gex63-setup") * price("usd-per-eur")
    return dict(gpus=gpus, month=month, setup=setup, hours=(llm_s + emb_s) / 3600, sec=sec, peak=peak)


def infra(n: int, c: Numbers, a: Assume) -> float:
    server = "ccx23" if n <= 50 else "ccx33" if n <= 500 else "ccx53"
    gb = c["docs"] * 1.0 / 1000 + c["tokens"] * 4 / 1e9 + c["chunks"] * 6e3 / 1e9  # 1 MB per original (A)
    return price(server) * price("usd-per-eur") + 3 * gb * price(
        "r2-storage"
    )  # original plus two backups (A)


def tco(prof: Profile, n: int, a: Assume) -> dict[str, Any]:
    c = corpus(n, a)
    back = ingest(prof, c, a)
    loc = local(prof, n, c, a)
    backfill = sum(back.values()) + loc["setup"]
    incr = sum(back.values()) / a.history_months * a.edit_factor
    q = query(prof, a)
    per_q = sum(q.values())
    monthly_q = per_q * queries_month(n, a)
    inf = infra(n, c, a) + loc["month"]
    ops = prof.ops_h * price("ops-hour")
    month = incr + monthly_q + inf
    # one full re-index a year is assumed: a model or prompt change repeats the backfill
    year1 = backfill + sum(back.values()) + 12 * (month + ops)
    return dict(
        back=back,
        backfill=backfill,
        incr=incr,
        q=q,
        per_q=per_q,
        monthly_q=monthly_q,
        infra=inf,
        ops=ops,
        month=month,
        year1=year1,
        loc=loc,
        corpus=c,
    )


# --- estimates ------------------------------------------------------------------------------------

NOT_MEASURED = "not measured"
MIN_QUESTIONS = 30  # fewer say too little to stand for a product


@dataclass(frozen=True)
class Range:
    """80% of the outcomes when the uncertain inputs vary. It says nothing about quality."""

    value: float
    low: float
    high: float


@dataclass(frozen=True)
class Quality:
    """One arm of one recorded run."""

    run: str
    dataset: str
    split: str
    arm: str
    answered_by: str
    questions: int
    score: float
    low: float
    high: float


@dataclass(frozen=True)
class Estimate:
    profile: Profile
    people: int
    backfill: Range
    per_question: Range
    per_month: Range
    # The monthly bill split by who pays when each person's own agent does the searching and answering.
    ours_per_month: float
    callers_per_month: float
    quality: tuple[Quality, ...]  # empty means not measured


def profile_names() -> list[str]:
    return [p.name for p in PROFILES]


def by_name(name: str) -> Profile:
    for profile in PROFILES:
        if profile.name == name:
            return profile
    raise ValueError(f"Unknown profile {name!r}. Choose from: {', '.join(profile_names())}")


def estimate(
    profile: str = "balanced",
    people: int = 200,
    runs: Path | None = None,
    *,
    assume: Assume = Assume(),
    draws: int = 1_000,
) -> Estimate:
    """Cost of a profile, and its quality from the run files in `runs`. Repeatable for the same input."""
    if people < 1:
        raise ValueError("people must be at least 1")
    chosen = by_name(profile)
    base = tco(chosen, people, assume)
    rng = random.Random(7)

    def vary(value: float, spread: float) -> float:
        return value * math.exp(rng.gauss(0, math.log(spread) / 1.2816))  # 80% within value / or * spread

    drawn = []
    for _ in range(draws):
        a = replace(
            assume,
            tok_msg=vary(assume.tok_msg, 1.4),
            tok_doc=vary(assume.tok_doc, 1.5),
            scan_share=min(1.0, vary(assume.scan_share, 2)),
            think=max(1.0, vary(assume.think, 1.5)),
            steps=max(1.0, vary(assume.steps, 1.5)),
            result=vary(assume.result, 1.5),
            q_pp_day=vary(assume.q_pp_day, 2),
        )
        drawn.append(tco(chosen, people, a))

    def spread(field: str) -> Range:
        values = sorted(r[field] for r in drawn)
        return Range(base[field], values[int(0.1 * draws)], values[int(0.9 * draws)])

    ours = base["q"]["search"] * queries_month(people, assume) + base["incr"] + base["infra"]
    return Estimate(
        chosen,
        people,
        spread("backfill"),
        spread("per_q"),
        spread("month"),
        ours,
        base["month"] - ours,
        tuple(measured(chosen, read_runs(runs) if runs else [])),
    )


def read_runs(folder: Path) -> list[dict[str, Any]]:
    """Run files written by indexer.evals. An unreadable one is skipped with a warning."""
    runs = []
    for path in sorted(folder.glob("*.json")):
        try:
            run = json.loads(path.read_text("utf-8"))
            if run["format"] != 1:
                raise ValueError(f"format {run['format']}")
            runs.append(run)
        except (OSError, ValueError, KeyError, TypeError) as error:
            log.warning("skipped %s: %s", path, error)
    return runs


def measured(profile: Profile, runs: Sequence[dict[str, Any]]) -> list[Quality]:
    """Arms that used exactly this profile's parts: same embedder, reranker and, if it has one, same model.

    Leaking runs, incomplete arms and arms with few questions do not count. Neither do
    profiles with a part that the benchmark cannot switch on.
    """
    if profile.ctx_llm or profile.extract:
        return []
    found = []
    for run in runs:
        if any(arm["leaks"]["cases_with_leaks"] for arm in run["arms"].values()):
            continue
        for name, arm in run["arms"].items():
            config, score = arm["config"], arm["quality"].get("score")
            same = (
                (config["embedder"] or "", config["reranker"] or "") == (profile.embed, profile.rerank)
                and config["mode"] == "agent"
                and config["terms"] == "none"
                and not config["extra_tools"]
                and not config.get("search")
                and (not profile.planner or run["model"].endswith(profile.planner.replace(".", "-")))
            )
            if same and score and score["questions"] >= MIN_QUESTIONS and not arm["missing"]:
                found.append(
                    Quality(
                        run["id"],
                        run["dataset"],
                        run["split"],
                        name,
                        run["model"],
                        score["questions"],
                        score["mean"],
                        score["low"],
                        score["high"],
                    )
                )
    return found


def usd(amount: float) -> str:
    if amount >= 100:
        return f"${amount:,.0f}"
    return f"${amount:,.2f}" if amount >= 0.1 or amount == 0 else f"${amount:.4f}"


def describe(e: Estimate) -> str:
    def line(label: str, r: Range) -> str:
        return f"  {label:<14}{usd(r.value)}   (likely {usd(r.low)} to {usd(r.high)})"

    lines = [
        f"Profile {e.profile.name}, {e.people:,} people, prices read {AS_OF}",
        line("First sync", e.backfill),
        line("Per question", e.per_question),
        line("Per month", e.per_month),
        f"  Of the monthly cost, {usd(e.ours_per_month)} is this system and "
        f"{usd(e.callers_per_month)} is the model that searches and answers.",
    ]
    if not e.profile.planner:
        lines.append("  This profile has no answering model. Your own agent's model bill comes on top.")
    if not e.quality:
        lines.append(f"  Answer quality: {NOT_MEASURED}")
    for q in e.quality:
        lines.append(
            f"  Answer quality: {100 * q.score:.1f} of 100 (95% interval {100 * q.low:.1f} to "
            f"{100 * q.high:.1f}) on {q.questions} {q.split} questions of {q.dataset}, answered by "
            f"{q.answered_by}, run {q.run}"
        )
    lines.append("  Costs are estimates from assumed message, document and question volumes.")
    return "\n".join(lines)
