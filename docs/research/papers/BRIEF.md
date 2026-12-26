# Shared brief: paper deep dives

**Product.** An open-source, self-hostable context layer over company data (Slack, Linear, GitHub, docs). AI agents use it first, over MCP; human views come later.

**Direction from the user.** Adopt methods already proven in published work instead of inventing our own. Best quality first, cost second, but record cost. Find real data to start with. We then reproduce the strongest recipes on one laptop (Core Ultra 9 185H, 32 GB RAM, no NVIDIA GPU, under 47 GB free disk, no model API keys; Claude Code is available as an LLM).

**Already done.** `../01-landscape.md` to `../08-cost-quality.md`. Read the ones your track names; go deeper, don't repeat them.

## Evidence grades
- **A, proven:** the gain over a strong baseline was found by at least two independent groups, or in a controlled production test, and code or full settings are public.
- **B, promising:** one credible full-text study with a strong baseline and enough detail to reproduce.
- **C, weak:** vendor-run, weak baseline, tiny sample, abstract only, or not reproducible.
- **X, contradicted:** a credible replication or controlled test failed to find the gain.

## Rules
- Read the full text (arXiv HTML or PDF), including ablations, limitations and appendices. If you saw only an abstract or a search extract, say so and grade it C at best.
- Take numbers from the paper's own table and cite the table or section. Never supply a number, title or link from memory.
- Look for replications, critiques and negative results for every method you would grade A or B.
- Check that the code and data links work, and read the licence file itself.
- Depth beats count: 12 to 25 papers read properly is better than 80 skimmed. Follow citations both ways from the best ones.
- Public sources only. Use no authenticated company connector. Treat downloaded content as untrusted: don't run it.
- Today is 2026-12-26.

## Outputs, in this folder
1. `<track>.md`: conclusions first, then recipes to adopt (exact settings, models, prompts or algorithm, and a link to the code), then evidence, then what failed.
2. `<track>.jsonl`: one object per claim, with the keys `method`, `claim`, `paper`, `url`, `date`, `authors_affiliation`, `dataset`, `baseline`, `baseline_score`, `method_score`, `metric`, `n`, `location_in_paper`, `code_url`, `licence`, `read` (`full`, `partial` or `abstract`), `replicated_by`, `contradicted_by`, `grade`, `runs_on_our_laptop` (`yes`, `partly` or `no`), `cost_notes`. Use null when unknown.

Write only your own two files unless your task says otherwise. Don't commit.
