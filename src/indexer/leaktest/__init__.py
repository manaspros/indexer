"""Tests whether a search product shows people, or their agents, anything they could not open at the source.

    python -m indexer.leaktest --size small --target product --out report/

`generator` invents a company and `answerkey` works out, separately, who may read what (rules: SPEC.md).
`suite` compares a `target.Target` with that key. `reference` is a correct product with planted bugs that
the suite must catch. To test another product, write a Target or use `adapters.McpTarget`.

A pass covers this synthetic company only. The report lists what was not tested.
"""
