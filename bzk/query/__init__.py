"""The read path over Kùzu. Five questions, and no bare numbers.

Everything before this module writes. This is the first thing that reads, and the hazard specific
to a first read path is that its output *looks like an answer*: a list of rows is quotable the
moment it exists, and whatever status the ontology requires to travel with a number has to travel
with it from here, because a renderer is not the only consumer.

**Three rules.**

1. **No bare number leaves this module.** I14's display half — where assignment is `razor` or
   `leading`, views and exports name the candidate set — and ambiguity and correction status are
   visible everywhere a number appears. So a site row carries the candidate set and the confidence
   of the assignment that named it, and a differential row carries the `Analysis`'s declared
   quantity and test (I16).

2. **This module is I5's enforcement point.** **I5** and **I8**'s reachability half are
   whole-graph, query-time checks, not write-time ones, and I5's mechanism is a per-entity
   `unprovenanced` flag. It is scoped to the `prov:Entity` nodes — `Dataset`, `SiteObservation`,
   `DifferentialResult`, `Figure` — because I5 says *entity node*. Reference nodes are not
   entities and carry no such flag; claiming one for them would be a wider assertion than the
   invariant makes.

3. **An absent answer is a value, never an empty container.** The precedent is `quant_ref = NULL`:
   the node carries the reason its neighbour is missing. An empty answer can mean different things
   — `differential_table` with no `DifferentialResult` to return, `imputation_state` with no
   `Imputation` — and `refusals` cannot be answered at all, because a refusal is never written
   anywhere. An `[]` for all three would be one object standing for different facts.

   `differential_table` returns rows for an analysis that produced them and `NONE_FOUND` for one
   that produced none; `imputation_state` likewise. The answer is a claim about the analysis
   rather than about the store, which is exactly what an absence value buys and a bare `[]` would
   hide. `refusals` cannot be answered at all: a refusal is not an entity, so there is nothing for
   this module to read. It is the live case `NOT_RETAINED` has (`untested_rows` can return it as
   well, with no instance on the real graph), which keeps that value from being a member with no
   instance.

   **This rule is machine-checked across every query export.**
   `tests/test_query_absence_coverage.py` runs every query in `__all__` against a DDL-only graph
   and requires its classified answer, keyed off `__all__` so an added export is unclassified
   rather than silently exempt. The exports beyond the `Absence`-carrying ones satisfy the rule a
   different way and the classification records which:
   `site_keying` returns `None`, which is its whole return type's absence; `site_ids` and
   `analysis_ids` are enumerations, where `[]` has one reading; and `unprovenanced` and
   `gene_absence_census` key **every** category at zero rather than omitting it, so an empty
   container is never what they answer with.

**What this module does not do.** It writes no file, so **I18**'s embargo check does not land here
and is not weakened here — it belongs at the first export, report or figure-writing path. It renders
nothing, opens no HTTP port, and imports no plotting library; `api/` is its consumer.
"""

from bzk.query.graph import (
    ABSENT,
    DEFAULT_GRAPH,
    NOT_TESTED_LABEL,
    Absence,
    DifferentialRow,
    GeneSymbolAnswer,
    ImputationState,
    Provenance,
    RefusalAnswer,
    SiteKeying,
    UntestedAnswer,
    UntestedContrast,
    UntestedStatus,
    analysis_ids,
    connect,
    differential_table,
    gene_absence_census,
    gene_symbols,
    imputation_state,
    refusals,
    site_ids,
    site_keying,
    unprovenanced,
    untested_rows,
)

__all__ = [
    "ABSENT",
    "DEFAULT_GRAPH",
    "NOT_TESTED_LABEL",
    "Absence",
    "DifferentialRow",
    "GeneSymbolAnswer",
    "ImputationState",
    "Provenance",
    "RefusalAnswer",
    "SiteKeying",
    "UntestedAnswer",
    "UntestedContrast",
    "UntestedStatus",
    "analysis_ids",
    "connect",
    "differential_table",
    "gene_absence_census",
    "gene_symbols",
    "imputation_state",
    "refusals",
    "site_ids",
    "site_keying",
    "unprovenanced",
    "untested_rows",
]
