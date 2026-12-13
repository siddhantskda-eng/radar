# Evals

`radar eval` (run from the repository root) runs these labelled cases through Radar's real
code and writes [results.md](results.md). The cases describe fictional companies on
`.example` domains.

| File | Cases | What runs | Model calls |
| --- | --- | --- | --- |
| `cases/detect.yaml` | 20 | normalize, diff and the cosmetic filter on before/after text | none |
| `cases/classify.yaml` | 40 | the classify stage (prompt, schema, evidence check) | small model |
| `cases/cluster.yaml` | 16 | the cluster stage (shared names, embeddings) | embedding model |
| `cases/relevance.yaml` | 10 | the score stage against one product profile | small model |

The model-backed sections run each stage on a temporary database, so they measure what
Radar does. They need `OPENAI_API_KEY` and `models.small` (and `models.embedding` for
embeddings in clustering); without them only detection runs. A full run costs a few cents
at small-model prices; the cost is in the results. Run one section with
`radar eval --only classify`.

**Metrics.** Detection: accuracy, the cosmetic filter's precision (how many of the diffs
it drops really were cosmetic) and recall of real changes. Classification: type accuracy
with noise as a type, per-type and macro F1, evidence side, and groundedness (kept events
whose quote appears word for word in the source text). Clustering: pairwise precision and
recall against the stories in the cases. Relevance: how many of the human top five the
scores put in the top five.

**Adding cases.** Add to the YAML files, keep companies fictional, and label what a person
watching the competitor would want, not what the code currently does. When you change
detection rules or prompts because of a case, say so in the results: those cases no longer
measure unseen data.

**History.** The first detection run scored 80% (16/20): the filter treated a removed free
tier, a removed feature, a new partner name and a new region as cosmetic. Three rules fixed
it (a whole line with a number, a whole sentence, a new capitalized name).
