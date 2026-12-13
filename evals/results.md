# Eval results

Run on 2026-12-13 over 86 labelled cases (fictional companies). Models: none. OpenAI cost: USD 0.0000.
Run again with `radar eval`. Cases are in `evals/cases/`.

## Summary

| Section | Metric | Result |
| --- | --- | --- |
| detect | Accuracy | 100% (20/20) |
| detect | Cosmetic filter precision (dropped diffs that were cosmetic) | 100% (10/10) |
| detect | Real changes kept (recall) | 100% (10/10) |
| detect | Cosmetic diffs dropped | 100% (10/10) |
| classify | (skipped) | needs OPENAI_API_KEY in .env and models.small |
| cluster | (skipped) | needs OPENAI_API_KEY in .env and models.small |
| relevance | (skipped) | needs OPENAI_API_KEY in .env and models.small |

## Detect (20 cases)

No misses.
