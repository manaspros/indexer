# Status, 27 December 2026

Every module is merged on `build/v0`. The last full test run passed (1,416 tests). Tags: `bench-before-review` (before three outside reviews) and `bench-candidate-1` (after their fixes). Nothing has run against a live Slack, GitHub or Linear account. No licence is chosen.

## Fix before the benchmark (found by the review of `81cc54b..f562c8d`)

1. **High.** `linear.py:348`: a failing `ProjectTeams` list stops every sweep, so deleted or moved issues stay readable. Always sweep team, workspace and shared-issue containers; skip only projects and what depends on them.
2. **High.** `linear.py:384`, `store.py:367`: while `Users` fails, a deactivated person keeps restricted access. Apply the account age limit to every non-local account, not only to `is_member`. Exempt accounts from `add_person` (`observed_at` 0).
3. **Medium.** `slack.py:852`, `slack.py:597`: a missed id change reopens an excluded channel. Keep `made` for vanished channels in the cursor, and store no event message for a channel the cursor doesn't know until sync has checked its former id.
4. **Medium.** `github.py:588`: a 403 from GraphQL deletes a repository's stored issues. Treat a list as closed only when the REST list or tree request itself says so.
5. **Low.** `markdown.py:49, 97, 111`: removing comments can drop the rest of a document unmarked. Expand tabs in `_offsets`; set `properties["truncated"]` when text is cut on doubt.
6. **Low.** `store.py`, `_finish_renames`: also call it when the store opens.

Reproductions: `review-diff` in the session scratchpad (temporary).

## Then

1. Merge `Manas/ctx-leaktest`, `Manas/ctx-lexical` and `Manas/ctx-evals` once their workers report. Run the full leak suite on the fixed version. Any leak blocks.
2. Tag a new candidate and rebuild its indexes.
3. Run the 150 EnterpriseSaga development questions on both versions, paired. EnterpriseRAG-Bench is the second check. Commands: `docs/benchmarks/README.md`.
4. Test the optional parts one at a time: reranker, dense, entity tools, ontology, terms as text.
5. Open the 430 sealed questions once, at the end. EnterpriseSaga states no licence: ask its authors before publishing results.

## Measured so far (prototype, no access rules, not the product)

Haiku 5.5 answering, Sonnet 5.6 judging, 143 paired development questions, all 809,170 documents: one search 16.8, repeated search by an agent 57.3, difference 40.4 (95% interval 31.1 to 49.7). Seven questions are missing because the search server connected too late.
