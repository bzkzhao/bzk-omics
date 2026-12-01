# exputeUb

A local-first evidence graph for post-translational modification proteomics. Modification
identity is stored as an evidenced inference: a diGly site stays ambiguous between ubiquitin,
NEDD8 and ISG15 until knockout, mutant or interactome evidence resolves it, and every result traces
back to the deposited file, the search parameters and the curation record that reconstructed the
experimental design.

The repo link will be refurbished to **https://github.com/bzkzhao/exputeUb** on 1st January, 2027.

## Architecture and Offerings

```
PRIDE ──► raw store ──► adapters ──► resolver ──► graph store ◄── curation records
          (SHA-256)     (MaxQuant,   (UniProt     (Kùzu + DuckDB)
                         Perseus)     pins)              │
                                                         ├──► statistics ──► results
                                                         └──► read layer ──► Streamlit UI
```

The graph is derived, not authoritative: `bzk.rebuild` drops it and regenerates it from the raw
store and the committed curation records. Those records are the only input that cannot be
recomputed.

| Stage | Module | Offers |
|---|---|---|
| Retrieval | `bzk/sources`, `bzk/provenance` | Fetches PRIDE deposits into a content-addressed store, so every curation record cites exactly the bytes it was built from |
| Ingestion | `bzk/adapters` | Adapters for MaxQuant GlyGly site tables, MaxQuant `proteinGroups.txt` and Perseus output. They emit measured values and nulls, and record rows that can't be ingested as refusals rather than dropping them |
| Resolution | `bzk/resolve` | Pins each UniProt accession to a sequence version and validates site positions against it, isoforms included. `bzk.drift` re-checks the pinned archive |
| Curation | `bzk/curation` | Loads the records of experimental design, sample roles and contrasts, so the human judgement behind each result is explicit |
| Storage | `bzk/ontology`, `bzk/quant` | A Kùzu evidence graph with schema invariants checked on write, and quantitative values in DuckDB. Modifier identity stays ambiguous until evidence resolves it |
| Statistics | `bzk/stats`, `bzk/analysis` | Pluggable tests: Welch t with Benjamini–Hochberg FDR, Perseus-style S0, ANOVA with Tukey HSD, and downshifted-normal imputation. Every result records the test, quantity, imputation and seed that produced it |
| Reproduction | `bzk/sources/pxd*` | Traces each published claim for PXD018299 and PXD026748 to the pipeline stage that keeps or loses it, and runs the PXD032267 gate against its registered parameters |
| Read layer and UI | `bzk/query`, `bzk/ui` | Queries return every number with its candidate set, assignment confidence and provenance, and say explicitly when a value is absent. A local Streamlit app shows site provenance, gene symbols, and differential results with their refusals and imputation state |

## Install

Requires Python 3.12 and [uv](https://docs.astral.sh/uv/).

```sh
uv sync --frozen
```

## Run

```sh
.venv/bin/python -m bzk.rebuild               # drop and rebuild the graph from data/curation/
.venv/bin/python -m bzk.drift                 # re-validate the pinned sequence archive against UniProt
.venv/bin/streamlit run bzk/ui/app.py         # browse the graph (localhost only)
```

Derived stores (`graph.kuzu`, `quant.duckdb`) and the content-addressed deposit cache live under
`~/.exputeub/`. Deposits are fetched from PRIDE on first use and are never committed. The first
rebuild from an empty cache downloads the deposits and takes considerably longer than later ones.

`bzk.rebuild` exits 1 when a curation record names a deposit that could not be ingested.

## Layout

| Path | Contents |
|---|---|
| `bzk/` | The pipeline: source fetchers, adapters, curation loader, ontology and store, statistics, query, UI |
| `data/curation/` | Curation, analysis and resolution records. These hold human judgement and cannot be regenerated, so they are committed |
| `walk/` | Registered parameters and published tables read by the PXD032267 gate (`bzk.sources.pxd032267_gate`) |
| `tests/` | Test suite and fixtures |

## Test

```sh
.venv/bin/python -m pytest
```

## Version

**v0.1** (`0.1.0`)

- Four curation records (PXD018299, PXD026748 diGly and shotgun, PXD055843) rebuild into one graph
  of 4,195 site observations and 4,768 protein-group observations, with 48 rows recorded as
  refusals.
- Ingests MaxQuant site and protein-group tables. PXD055843's supplementary spreadsheet has no
  adapter yet, so a full rebuild reports one deposit as not ingested and exits 1.
- Differential analysis runs Welch t with Benjamini–Hochberg FDR, Perseus-style S0, ANOVA with
  Tukey HSD, and downshifted-normal imputation, each recorded on the result it produced.
- Published claims for PXD018299 and PXD026748 are traced stage by stage through the pipeline, and
  the PXD032267 gate runs against its registered parameters.
- Read-only local interface: a Streamlit app with three panels (site provenance, gene symbols,
  differential results) and no export.
