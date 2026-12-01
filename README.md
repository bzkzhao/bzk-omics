# exputeUb

A local-first evidence graph for post-translational modification proteomics. Modification
identity is stored as an evidenced inference: a diGly site stays ambiguous between ubiquitin,
NEDD8 and ISG15 until knockout, mutant or interactome evidence resolves it, and every result traces
back to the deposited file, the search parameters and the curation record that reconstructed the
experimental design.

The repo link will be refurbished to **https://github.com/bzkzhao/exputeUb** on 1st January, 2027.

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
