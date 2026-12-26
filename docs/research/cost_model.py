"""Parametric cost model for the context layer. Python 3.9+, stdlib only.

    python cost_model.py             all tables used in 08-cost-quality.md
    python cost_model.py estimate    only the sample product estimate

Labels: P = published (URL in table), T = published by a third party or seen only
through a reseller, A = our assumption, C = computed here.
Money is USD, excluding tax. Nothing here predicts answer quality.
"""
import math
import random
import sys
from dataclasses import dataclass, replace

AS_OF = "2026-12-26"

# --------------------------------------------------------------------------
# 1. PRICES. The only place a price may appear. All read on AS_OF.
# --------------------------------------------------------------------------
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
    "fable-5.2":       (8.00, 10.00, 0.20, 40.00, 0.5, "P", _ANT),
    "opus-5.6":        (4.00, 5.00, 0.20, 20.00, 0.5, "P", _ANT),
    "sonnet-5.6":      (2.00, 2.50, 0.10, 10.00, 0.5, "P", _ANT),
    "haiku-5.5":       (0.10, 0.125, 0.01, 0.50, 0.5, "P", _ANT),  # prompts <= 100k tokens
    "gpt-6.3-astra":   (8.00, 10.00, 0.40, 40.00, 0.5, "P", _OAI),
    "gpt-6.2-sol":     (2.00, 2.50, 0.10, 10.00, 0.5, "P", _OAI),
    "gpt-6-luna":      (0.10, 0.125, 0.01, 0.50, 0.5, "P", _OAI),
    "muse-1.5-hosted": (0.30, 0.30, 0.04, 1.20, 1.0, "T", _ORT),
}
PRICE = {
    # key: (value, unit, label, url)
    "voyage-4-large":     (0.12, "$/M tok", "P", _VOY),
    "voyage-4":           (0.06, "$/M tok", "P", _VOY),
    "voyage-4-lite":      (0.02, "$/M tok", "P", _VOY),
    "voyage-batch":       (0.67, "x list (33% off)", "P", _VOY),
    "rerank-3":           (0.05, "$/M tok", "P", _VOY),
    "rerank-3-lite":      (0.02, "$/M tok", "P", _VOY),
    "llamaparse-plus":    (0.03125, "$/page", "P", _LLA),
    "llamaparse-cost":    (0.00375, "$/page", "P", _LLA),
    "ccx23":              (73.49, "EUR/mo", "P", _HCL),
    "ccx33":              (117.99, "EUR/mo", "P", _HCL),
    "ccx53":              (453.49, "EUR/mo", "P", _HCL),
    "gex63":              (999.00, "EUR/mo", "P", _HGP),
    "gex63-setup":        (999.00, "EUR once", "P", _HGP),
    "runpod-5090":        (1.39, "$/h", "P", _RUN),
    "runpod-pro6000":     (2.69, "$/h", "P", _RUN),
    "runpod-h100":        (4.39, "$/h", "P", _RUN),
    "r2-storage":         (0.0185, "$/GB-mo from 2027-01-01", "P", "https://developers.cloudflare.com/r2/pricing/"),
    "usd-per-eur":        (1.0695, "24 Dec 2026", "P", "https://www.ecb.europa.eu/stats/policy_and_exchange_rates/euro_reference_exchange_rates/html/eurofxref-graph-usd.en.html"),
    "power":              (0.1406, "$/kWh, US commercial, Oct 2026", "P", "https://www.eia.gov/electricity/monthly/epm_table_grapher.php?t=epmt_5_3"),
    "rtx5090-card":       (7288.90, "$ cheapest new, 15 Dec 2026", "T", "https://originalpricing.com/gpu-prices/"),
    "workstation-host":   (2500.00, "$ rest of the PC", "A", ""),
    "ops-hour":           (100.00, "$/h engineer time", "A", ""),
}


def p(key):
    return PRICE[key][0]


# Measured serving speed, vLLM 0.36, 1,024 tokens in / 512 out, prefix cache off (P).
# https://huggingface.co/datasets/fastgpu/llm-serving-gpu-benchmarks (CC BY 4.0, 2026-12-26)
# output tok/s at 1, 16 and 64 users, watts at 64 users, first-token ms at 1 user
SPEED = {
    ("5090", "muse-1.5"):     (82.5, 821.0, 1467.8, 575, 87),
    ("4090", "muse-1.5"):     (50.4, 410.7, 640.8, 412, 331),
    ("pro6000", "muse-1.5"):  (76.7, 912.7, 1883.0, 537, 65),
    ("5090", "gpt-oss-20b"):  (300.4, 1904.3, 4429.7, 388, 47),
    ("pro6000", "qwen4-35b"): (163.9, 905.3, 1808.0, 413, 54),
}
TOTAL_PER_OUTPUT = (1024 + 512) / 512  # C: every output token came with 2 input tokens

# Embedding speed on one H100, tok/s, from $/MTok at $2.49/h (P, arXiv 2608.12875 Table 18)
EMBED_H100 = {"qwen3-emb-0.6b": 2.49 / 3600 / 0.0039 * 1e6, "qwen3-emb-8b": 2.49 / 3600 / 0.0236 * 1e6}
CARD_VS_H100 = {"5090": 3282.9 / 5698.5, "pro6000": 3338.0 / 5698.5}  # C: Qwen3-8B at 64 users, same dataset

# CPU laptop, i5-7200U, Gemma 4 E4B Q4: prompt tok/s, output tok/s (P)
# https://aitoollabs.dev/posts/best-small-llm-for-cpu/
CPU_LAPTOP = (11.2, 3.9)
# Internal customer-built Slack apps, "about 50+ requests per minute" (P)
# https://docs.slack.dev/changelog/2025/05/29/rate-limit-changes-for-non-marketplace-apps/
SLACK_CALLS_MIN = 50
DOCLING_PAGES_PER_S = 0.60  # P: Xeon E5-2690, 4 threads, native backend, arXiv 2408.09869 Table 1


# --------------------------------------------------------------------------
# 2. ASSUMPTIONS. All A unless noted.
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class Assume:
    # corpus per person; 200 people gives the brief's 2M messages and 50k documents
    msgs_pp: float = 10_000
    docs_pp: float = 250
    tickets_pp: float = 100
    prs_pp: float = 150
    tok_msg: float = 100       # track 05
    tok_doc: float = 2_000     # track 05
    tok_ticket: float = 400
    tok_pr: float = 800        # description and review, no code
    scan_share: float = 0.20   # documents that need a PDF/slide parser
    pages_doc: float = 4
    history_months: float = 24
    edit_factor: float = 1.3   # re-processing caused by edits
    claude_tok: float = 1.30   # P: newer Claude tokenizer, about +30%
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
    think: float = 2.0         # billed output / visible output
    # queries
    q_pp_day: float = 10
    workdays: float = 21
    agentic_share: float = 1.0
    steps: float = 6           # P: ERB agent + BM25 used 5.79 tool calls
    prefix: float = 3_000      # system prompt and tool schemas
    question: float = 100
    result: float = 3_600      # tokens per tool result, set so the loop totals about 101k (P: ERB)
    step_out: float = 300
    evidence: float = 8_000
    answer_out: float = 500
    rerank_docs: float = 50
    cache_works: bool = True
    # local capacity
    peak_share: float = 0.20   # share of a day's queries in its busiest hour
    max_util: float = 0.70
    amort_months: float = 36
    host_watts: float = 150


@dataclass(frozen=True)
class Profile:
    name: str
    parse: str = "docling"
    ctx_llm: str = ""          # LLM context per chunk; "" = free title/section prefix
    embed: str = ""            # "" = lexical only
    rerank: str = ""
    extract: str = ""
    gate: float = 0.20         # share of threads and documents sent to extraction
    planner: str = ""          # "" = the calling agent runs the loop and pays for it
    answer: str = ""
    gpu: str = ""              # "5090" owned, "pro6000" rented by the month
    ops_h: float = 4


PROFILES = [
    Profile("ceiling", "llamaparse-plus", "sonnet-5.6", "voyage-4-large", "rerank-3",
            "opus-5.6", 1.0, "fable-5.2", "fable-5.2"),
    Profile("balanced", "llamaparse-cost", "", "voyage-4", "rerank-3",
            "haiku-5.5", 0.2, "sonnet-5.6", "sonnet-5.6"),
    Profile("economy", "docling", "", "voyage-4-lite", "rerank-3-lite",
            "haiku-5.5", 0.2, "haiku-5.5", "haiku-5.5"),
    Profile("local-gpu", "docling", "", "qwen3-emb-0.6b", "qwen3-emb-0.6b",
            "local:muse-1.5", 0.2, "local:muse-1.5", "local:muse-1.5", "5090", 12),
    Profile("local-server", "docling", "", "qwen3-emb-8b", "qwen3-emb-0.6b",
            "local:muse-1.5", 0.2, "local:muse-1.5", "local:muse-1.5", "pro6000", 12),
    Profile("lexical-only", "docling", ops_h=3),
]
COMPANIES = {"50": 50, "200": 200, "2,000": 2_000}


# --------------------------------------------------------------------------
# 3. FORMULAS
# --------------------------------------------------------------------------
def corpus(n, a):
    c = dict(msgs=n * a.msgs_pp, docs=n * a.docs_pp, tickets=n * a.tickets_pp, prs=n * a.prs_pp)
    c["tokens"] = (c["msgs"] * a.tok_msg + c["docs"] * a.tok_doc
                   + c["tickets"] * a.tok_ticket + c["prs"] * a.tok_pr)
    c["pages"] = c["docs"] * a.scan_share * a.pages_doc
    c["chunks"] = c["tokens"] * a.overlap / a.chunk
    return c


def tokmult(model, a):
    return a.claude_tok if model.split("-")[0] in ("fable", "opus", "sonnet", "haiku") else 1.0


def batch_cost(model, tin, tout, a):
    if model.startswith("local:") or not model:
        return 0.0
    pin, _, _, pout, bf, _, _ = LLM[model]
    return tokmult(model, a) * bf * (tin * pin + tout * pout) / 1e6


def extraction_tokens(c, a, gate):
    """Threads, documents, then a supersession check. Returns input, billed output."""
    threads = c["msgs"] / a.msgs_thread * gate
    docs = c["docs"] * gate
    pairs = c["msgs"] * a.superseded_per_msg
    tin = threads * (a.thread_in + a.prompt) + docs * (a.tok_doc + a.prompt) + pairs * 2_000
    tout = threads * a.out_thread + docs * a.out_doc + pairs * 100
    return tin, tout * a.think


def context_tokens(c, a):
    """One call per document chunk, each carrying the whole document."""
    n = c["docs"] * a.tok_doc / a.chunk
    return n * (a.tok_doc + a.chunk + 100), n * a.ctx_out


def ingest(prof, c, a):
    """Cost of pushing corpus c through the write path, by component."""
    out = {"parse": 0.0 if prof.parse == "docling" else c["pages"] * p(prof.parse)}
    ctx_in, ctx_out = context_tokens(c, a)
    out["context"] = batch_cost(prof.ctx_llm, ctx_in, ctx_out, a) if prof.ctx_llm else 0.0
    etok = c["tokens"] * a.overlap + (ctx_out if prof.ctx_llm else 0)
    hosted = prof.embed in PRICE
    out["embed"] = etok * p(prof.embed) * p("voyage-batch") / 1e6 if hosted else 0.0
    ein, eout = extraction_tokens(c, a, prof.gate)
    out["extract"] = batch_cost(prof.extract, ein, eout, a)
    return out


def loop_tokens(a):
    """Agent loop with an append-only context: steps tool calls plus a closing call."""
    grow = a.result + a.step_out
    calls = a.steps + 1
    total = calls * (a.prefix + a.question) + grow * a.steps * (a.steps + 1) / 2
    new = a.question + a.steps * grow
    return dict(total=total, new=new, cached=total - new, out=calls * a.step_out)


def query(prof, a):
    """Per-question cost: search (rerank), planner loop, final answer."""
    out = {"search": 0.0, "planner": 0.0, "answer": 0.0}
    searches = a.agentic_share * a.steps + (1 - a.agentic_share)
    if prof.rerank in PRICE:
        tok = a.rerank_docs * (a.question + a.chunk)
        out["search"] = searches * tok * p(prof.rerank) / 1e6
    if prof.planner and not prof.planner.startswith("local:"):
        pin, pw, pr, po, _, _, _ = LLM[prof.planner]
        t, m = loop_tokens(a), tokmult(prof.planner, a)
        cost = t["new"] * pw + t["cached"] * pr if a.cache_works else t["total"] * pin
        out["planner"] = a.agentic_share * m * (cost + t["out"] * po) / 1e6
    if prof.answer and not prof.answer.startswith("local:"):
        pin, _, _, po, _, _, _ = LLM[prof.answer]
        out["answer"] = tokmult(prof.answer, a) * (
            (a.evidence + a.question) * pin + a.answer_out * a.think * po) / 1e6
    return out


def queries_month(n, a):
    return n * a.q_pp_day * a.workdays


def gpu_seconds_query(prof, a):
    t = loop_tokens(a)
    tok = a.agentic_share * (t["new"] + t["out"]) + a.evidence + a.question + a.answer_out * a.think
    llm = tok / (SPEED[(prof.gpu, "muse-1.5")][1] * TOTAL_PER_OUTPUT)
    searches = a.agentic_share * a.steps + (1 - a.agentic_share)
    rr = searches * a.rerank_docs * (a.question + a.chunk) / (EMBED_H100[prof.rerank] * CARD_VS_H100[prof.gpu])
    return llm + rr


def local(prof, n, c, a):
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
        month = gpus * ((p("rtx5090-card") + p("workstation-host")) / a.amort_months
                        + (a.host_watts / 1000 + duty * (kw - a.host_watts / 1000)) * 730 * p("power"))
        setup = 0.0
    else:
        month = gpus * p("gex63") * p("usd-per-eur")
        setup = gpus * p("gex63-setup") * p("usd-per-eur")
    return dict(gpus=gpus, month=month, setup=setup, hours=(llm_s + emb_s) / 3600, sec=sec, peak=peak)


def infra(n, c, a):
    server = "ccx23" if n <= 50 else "ccx33" if n <= 500 else "ccx53"
    gb = c["docs"] * 1.0 / 1000 + c["tokens"] * 4 / 1e9 + c["chunks"] * 6e3 / 1e9  # 1 MB per original (A)
    return p(server) * p("usd-per-eur") + 3 * gb * p("r2-storage")  # original plus two backups (A)


def tco(prof, n, a):
    c = corpus(n, a)
    back = ingest(prof, c, a)
    loc = local(prof, n, c, a)
    backfill = sum(back.values()) + loc["setup"]
    incr = sum(back.values()) / a.history_months * a.edit_factor
    q = query(prof, a)
    per_q = sum(q.values())
    monthly_q = per_q * queries_month(n, a)
    inf = infra(n, c, a) + loc["month"]
    ops = prof.ops_h * p("ops-hour")
    month = incr + monthly_q + inf
    # one full re-index a year is assumed: a model or prompt change repeats the backfill
    year1 = backfill + sum(back.values()) + 12 * (month + ops)
    return dict(back=back, backfill=backfill, incr=incr, q=q, per_q=per_q, monthly_q=monthly_q,
                infra=inf, ops=ops, month=month, year1=year1, loc=loc, corpus=c)


def paired_n(delta, discord, alpha=0.05, power=0.80):
    """Questions needed to detect a paired accuracy gap (normal approximation to McNemar)."""
    z = _z(1 - alpha / 2) + _z(power)
    return math.ceil(z * z * (discord - delta * delta) / (delta * delta))


def _z(q):
    from statistics import NormalDist
    return NormalDist().inv_cdf(q)


# --------------------------------------------------------------------------
# 4. OUTPUT
# --------------------------------------------------------------------------
def usd(x):
    return f"${x:,.0f}" if x >= 100 else f"${x:,.2f}" if x >= 0.1 or x == 0 else f"${x:.4f}"


def table(title, head, rows):
    print(f"\n## {title}")
    rows = [[str(v) for v in r] for r in rows]
    w = [max(len(x) for x in col) for col in zip(head, *rows)]
    for r in [head] + rows:
        print("  ".join(v.ljust(k) for v, k in zip(r, w)).rstrip())


def by_name(name):
    return next(x for x in PROFILES if x.name == name)


def report():
    a = Assume()
    print(f"Cost model, prices read {AS_OF}")
    table("0. Corpora (A, C)", ["people", "messages", "docs", "tickets", "PRs", "tokens", "pages", "chunks", "queries/mo"],
          [[k, *(f"{corpus(n, a)[x]:,.0f}" for x in ("msgs", "docs", "tickets", "prs")),
            f"{corpus(n, a)['tokens'] / 1e6:,.0f}M", f"{corpus(n, a)['pages']:,.0f}",
            f"{corpus(n, a)['chunks']:,.0f}", f"{queries_month(n, a):,.0f}"] for k, n in COMPANIES.items()])

    for k, n in COMPANIES.items():
        rows = []
        for pr in PROFILES:
            r = tco(pr, n, a)
            rows.append([pr.name, usd(r["backfill"]), usd(r["incr"]), usd(r["per_q"]), usd(r["monthly_q"]),
                         usd(r["infra"]), usd(r["month"]), usd(r["ops"]), usd(r["year1"])])
        table(f"1. {k} people", ["profile", "backfill", "incr/mo", "per query", "queries/mo", "infra/mo",
                                 "total/mo", "ops/mo (A)", "year 1 incl ops + 1 re-index"], rows)

    table("2. Backfill by component, 200 people", ["profile", "parse", "context", "embed", "extract"],
          [[pr.name, *(usd(v) for v in tco(pr, 200, a)["back"].values())] for pr in PROFILES])
    table("3. Per query by component", ["profile", "search", "planner", "answer"],
          [[pr.name, *(f"${v:.4f}" for v in query(pr, a).values())] for pr in PROFILES])
    t = loop_tokens(a)
    print(f"   loop: {t['total']:,.0f} input tokens per question, {t['new']:,.0f} new, "
          f"{t['cached']:,.0f} cached, {t['out']:,.0f} output")
    sw = [[m, usd(sum(query(replace(by_name('balanced'), planner=m, answer=m), a).values())),
           usd(sum(query(replace(by_name('balanced'), planner=m, answer=m), a).values()) * queries_month(200, a))]
          for m in LLM]
    table("4. Planner and answer model swap, 200 people", ["model", "per query", "queries/mo"], sw)

    rows = []
    for pr in PROFILES[:3]:
        for k, n in COMPANIES.items():
            r = tco(pr, n, a)
            own = r["q"]["search"] * queries_month(n, a) + r["incr"] + r["infra"]
            rows.append([pr.name, k, usd(own), usd(r["month"] - own)])
    table("4b. Who pays, per month, if the caller's agent runs the loop",
          ["profile", "people", "context layer", "caller's model bill"], rows)

    rows = []
    for name in ("local-gpu", "local-server"):
        for k, n in COMPANIES.items():
            L = tco(by_name(name), n, a)["loc"]
            rows.append([name, k, L["gpus"], f"{L['sec']:.1f}", f"{L['peak']:.2f}", f"{L['hours']:,.0f}", usd(L["month"])])
    table("5. Local capacity", ["profile", "people", "GPUs", "GPU-s/query", "busy-hour load", "backfill h, 1 card", "GPU $/mo"], rows)

    c = corpus(200, a)
    ein, eout = extraction_tokens(c, a, 0.2)
    print(f"\n## 6. Gated extraction for 200 people: {ein / 1e6:,.0f}M input, {eout / 1e6:,.0f}M billed output")
    print(f"   laptop CPU (measured i5-7200U): {(ein / CPU_LAPTOP[0] + eout / CPU_LAPTOP[1]) / 86400:,.0f} days; "
          f"a laptop 5x faster (A): {(ein / CPU_LAPTOP[0] + eout / CPU_LAPTOP[1]) / 86400 / 5:,.0f} days")
    for k, n in COMPANIES.items():
        calls = corpus(n, a)["msgs"] / a.msgs_thread  # one conversations.replies call per thread
        print(f"   Slack thread fetch, {k} people: {calls:,.0f} calls at {SLACK_CALLS_MIN}/min = {calls / SLACK_CALLS_MIN / 1440:,.1f} days")
    for g, h in (("5090", "runpod-5090"), ("pro6000", "runpod-pro6000")):
        hrs = (ein + eout) / (SPEED[(g, "muse-1.5")][2] * TOTAL_PER_OUTPUT) / 3600
        print(f"   {g} with Muse Glimmer 1.5: {hrs:,.1f} h, {usd(hrs * p(h))} rented on RunPod")
    for m in ("haiku-5.5", "sonnet-5.6", "opus-5.6"):
        print(f"   {m} batch: {usd(batch_cost(m, ein, eout, a))}")
    print(f"   Docling on 4 CPU threads: {c['pages'] / DOCLING_PAGES_PER_S / 3600:,.0f} h for {c['pages']:,.0f} pages")

    print("\n## 7. Owned RTX 5090 against an API, extraction token mix")
    hour = (p("rtx5090-card") + p("workstation-host")) / a.amort_months / 730
    kw = (SPEED[("5090", "muse-1.5")][3] + a.host_watts) / 1000
    run = kw * p("power")
    mtok = SPEED[("5090", "muse-1.5")][2] * TOTAL_PER_OUTPUT * 3600 / 1e6
    share_out = eout / (ein + eout)
    print(f"   hardware ${hour:.3f}/h whether used or not, power ${run:.3f}/h when busy, {mtok:.1f}M total tokens/h")
    for u in (1.0, 0.25, 0.05):
        print(f"   at {u:.0%} use: ${(hour / u + run) / mtok:.3f} per 1M mixed tokens")
    for m, batch in (("haiku-5.5", True), ("haiku-5.5", False), ("muse-1.5-hosted", False), ("sonnet-5.6", True)):
        pin, _, _, po, bf, _, _ = LLM[m]
        api = tokmult(m, a) * (bf if batch else 1) * ((1 - share_out) * pin + share_out * po)
        need = hour / (api * mtok - run) if api * mtok > run else float("inf")
        print(f"   {m}{' batch' if batch else ''}: ${api:.3f} per 1M; owned card is cheaper above {need:.0%} use")

    base = by_name("balanced")
    b0 = tco(base, 200, a)["year1"]
    tests = [
        ("queries per person per day 2 / 40", dict(q_pp_day=2), dict(q_pp_day=40)),
        ("planner+answer model haiku / fable", "haiku-5.5", "fable-5.2"),
        ("agentic share 0.2 / 1.0", dict(agentic_share=0.2), {}),
        ("tool calls per question 3 / 12", dict(steps=3), dict(steps=12)),
        ("tokens per tool result 1.2k / 8k", dict(result=1200), dict(result=8000)),
        ("prompt cache works / never hits", {}, dict(cache_works=False)),
        ("billed/visible output 1x / 4x", dict(think=1), dict(think=4)),
        ("messages per person 3k / 30k", dict(msgs_pp=3000), dict(msgs_pp=30000)),
        ("documents needing a parser 5% / 60%", dict(scan_share=.05), dict(scan_share=.6)),
        ("extraction gate 5% / 100%", 0.05, 1.0),
    ]
    rows = []
    for label, lo, hi in tests:
        vals = []
        for x in (lo, hi):
            pr, aa = base, a
            if isinstance(x, str):
                pr = replace(base, planner=x, answer=x)
            elif isinstance(x, float):
                pr = replace(base, gate=x)
            else:
                aa = replace(a, **x)
            vals.append(tco(pr, 200, aa)["year1"])
        rows.append((abs(vals[1] - vals[0]), [label, usd(vals[0]), usd(vals[1])]))
    rows.sort(key=lambda r: -r[0])
    table(f"8. Sensitivity, balanced, 200 people, year 1 (base {usd(b0)})", ["driver low / high", "low", "high"], [r for _, r in rows])

    table("9. Questions needed for a paired comparison (80% power)",
          ["gap", "arms disagree on", "one test", "10 tests (Bonferroni)"],
          [[f"{d:.0%}", f"{x:.0%}", f"{paired_n(d, x):,}", f"{paired_n(d, x, 0.05 / 10):,}"]
           for d in (.03, .05, .10) for x in (.10, .20)])

    judge = tokmult("opus-5.6", a) * (3_000 * 4 + 600 * 20) / 1e6
    full, plan = 3 ** 8, 1 + 16 + 16 + 6
    print(f"\n## 10. Experiment budget, 600 questions per configuration, judge {usd(judge)} per answer (A, C)")
    for name in ("ceiling", "balanced", "economy"):
        per = tco(by_name(name), 200, a)["per_q"] + judge
        print(f"   priced at {name}: {usd(per)} per graded question; full {full:,}-cell grid {usd(full * 600 * per)}; "
              f"{plan}-run plan {usd(plan * 600 * per)}")

    check()


def check():
    """Reproduce track 05's published totals, then test internal invariants."""
    a = replace(Assume(), claude_tok=1.0, think=1.0)
    ein, eout = extraction_tokens(dict(msgs=1e6, docs=5e4), a, 0.2)
    assert (round(ein / 1e6), round(eout / 1e6)) == (142, 13)
    h, s = batch_cost("haiku-5.5", ein, eout, a), batch_cost("sonnet-5.6", ein, eout, a)
    assert round(h, 2) == 10.35 and round(s) == 207
    b = Assume()
    h2, s2 = batch_cost("haiku-5.5", *extraction_tokens(dict(msgs=1e6, docs=5e4), b, 0.2), b), \
        batch_cost("sonnet-5.6", *extraction_tokens(dict(msgs=1e6, docs=5e4), b, 0.2), b)
    print(f"\n## 11. Track 05 option A: reproduced {usd(h)} Haiku, {usd(s)} Sonnet; "
          f"with +30% tokenizer and 2x billed output {usd(h2)} and {usd(s2)}")
    c = corpus(200, b)
    assert c["msgs"] == 2e6 and c["docs"] == 5e4
    t = loop_tokens(b)
    assert abs(t["new"] + t["cached"] - t["total"]) < 1e-6 and 95e3 < t["total"] < 110e3
    assert paired_n(.10, .20) == 150 or abs(paired_n(.10, .20) - 150) <= 2
    print("   checks passed")


def estimate(profile="balanced", people=200, draws=5_000, seed=7):
    """Sample product output. Ranges come from input uncertainty only, never from quality."""
    rng = random.Random(seed)
    base, pr = Assume(), by_name(profile)

    def ln(x, spread):  # about 80% of draws fall within x/spread .. x*spread
        return x * math.exp(rng.gauss(0, math.log(spread) / 1.2816))
    back, month, perq = [], [], []
    for _ in range(draws):
        a = replace(base, tok_msg=ln(100, 1.4), tok_doc=ln(2000, 1.5), scan_share=min(1, ln(.2, 2)),
                    think=max(1, ln(2, 1.5)), steps=max(1, ln(6, 1.5)), result=ln(3600, 1.5), q_pp_day=ln(10, 2))
        r = tco(pr, people, a)
        back.append(r["backfill"]); month.append(r["month"]); perq.append(r["per_q"])

    def rngs(v):
        v = sorted(v)
        return f"{usd(v[int(.1 * draws)])} to {usd(v[int(.9 * draws)])}"
    r = tco(pr, people, base)
    print(f"\n## 12. Sample estimate: profile {profile}, {people} people, prices {AS_OF}")
    print(f"   backfill      {usd(r['backfill'])}   (80% range {rngs(back)})")
    print(f"   per question  {usd(r['per_q'])}   (80% range {rngs(perq)})")
    print(f"   per month     {usd(r['month'])}   (80% range {rngs(month)})")
    print(f"   of which: questions {usd(r['monthly_q'])}, new data {usd(r['incr'])}, servers {usd(r['infra'])}")


if __name__ == "__main__":
    if sys.argv[1:] != ["estimate"]:
        report()
    estimate()
