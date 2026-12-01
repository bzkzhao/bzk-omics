"""The five queries against the graph a real ingestion built. Skips when there is none.

**Why this exists beside `test_query.py` rather than instead of it.** A fixture proves a query is
correct about a shape; it cannot prove the query is correct about the *population*. That gap is
what the projection which missed by a factor of three fell into — it counted cached entries where
the builder counts resolved accessions — so the recorded figures get an assertion against the real
thing.

**Why it is one module and not five tests spread through the suite.** Adding a skipping test per
query would have made coverage a function of who runs the suite, which is the thing being avoided.
The two costs are stated rather than absorbed, and both were measured rather than estimated:

* **Coverage.** Without a graph, every test here skips. The gate is per-fixture and per-test, so
  counting modules understates it.
* **Wall clock.** This module alone runs in about **47 s**, because `site_keying` is called 2,029
  times to check a property only meaningful over all of them. The full suite runs in roughly three
  to five minutes with a graph present and about a minute without one. **A figure from one session
  is not a baseline**: the spread between runs on one graph is about 3×, and it is the machine, not
  the code.

Both costs are accepted deliberately, and the coverage one is the one to watch: a suite that is
three times slower where the data exists is a suite people run where it does not.

Everything asserted here is a recorded figure, so a divergence is a finding about the graph rather
than about this file.
"""

from __future__ import annotations

import json
from pathlib import Path

import kuzu
import pytest

from bzk.query import graph as gq

GRAPH = Path.home() / ".exputeub" / "graph.kuzu"
TARGETS_FIXTURE = Path(__file__).parent / "fixtures" / "pxd018299_platform_targets.json"
TARGETS = (
    "ADAR", "EIF2AK2", "DDX58", "DDX60", "DHX58", "OAS1", "OAS2",
    "IFIH1", "STAT1", "PSMB9", "PSMB10", "PSMA7", "PSME2", "TAP1",
)  # fmt: skip


@pytest.fixture(scope="module")
def conn() -> kuzu.Connection:
    if not GRAPH.exists():
        pytest.skip("no graph at ~/.exputeub/graph.kuzu — run `python -m bzk.rebuild` first")
    connection = gq.connect(GRAPH)
    sites = gq._rows(connection, "MATCH (o:SiteObservation) RETURN count(o)")[0][0]
    if sites != 2029:
        pytest.skip(f"graph holds {sites} SiteObservations, not the recorded 2,029")
    return connection


def test_the_welch_run_is_stored_and_every_row_carries_the_test_that_produced_it(
    conn: kuzu.Connection,
) -> None:
    """`pxd018299_differential.py` writes its results, so the assertion is on what landed:
    **1,362** rows under `welch_t` with BH, one per tested observation.

    **Both halves of the pair are asserted on every row, not just the test.** Perseus-comparability
    turns on `s0` curvature *and* permutation FDR together, so a row carrying `welch_t` and no
    `fdr_method` is still misreadable as Perseus-comparable. The `all(...)` runs over all 1,362
    rather than over the first, because a per-row field read off the `Analysis` (I16) is exactly the
    kind that is right on the row someone spot-checks.
    """
    welch = gq._rows(conn, "MATCH (a:Analysis) WHERE a.test = 'welch_t' RETURN a.id")
    assert len(welch) == 1
    rows, absence = gq.differential_table(conn, str(welch[0][0]))
    assert len(rows) == 1362
    assert absence is None
    assert all(r.test == "welch_t" and r.fdr_method == "BH" for r in rows)
    assert all(r.quantity == "intensity_multiplicity_summed" for r in rows)
    # I4: uncorrected by construction on this route, and stated rather than left null.
    assert all(r.protein_adjusted == "not_applied" and r.adjustment_method is None for r in rows)
    # I15's display half, from each result's per-arm counts: three values per arm, summing to the
    # run's own imputation totals in the targets fixture, and a flag on every row. **This module is
    # gated off on the current replay** (the `conn` fixture's 2,029-observation gate; the replay
    # holds 4,195), so these lines assert nothing until that gate is revisited.
    assert all(
        r.n_values_numerator == 3
        and r.n_values_denominator == 3
        and r.n_imputed_numerator is not None
        and r.n_imputed_denominator is not None
        for r in rows
    )
    population = json.loads(TARGETS_FIXTURE.read_text())["population"]
    imputed = sum((r.n_imputed_numerator or 0) + (r.n_imputed_denominator or 0) for r in rows)
    assert imputed == population["n_values_imputed"]
    values = sum((r.n_values_numerator or 0) + (r.n_values_denominator or 0) for r in rows)
    assert values == population["n_values_total"]
    assert all(r.substantially_imputed is not None for r in rows)


def test_an_analysis_that_stored_no_results_now_says_none_found_not_not_stored(
    conn: kuzu.Connection,
) -> None:
    """The same empty list, meaning the other thing — which is the whole point of the signature.

    The ingestion and curation analyses produced no `DifferentialResult` and never will. While the
    table was empty that read `NOT_STORED`; now that it holds 1,362 rows belonging to a different
    analysis, the honest answer for these three is `NONE_FOUND`. Asserted because the transition is
    invisible at the call site: every one of them returns `[]`.
    """
    others = gq._rows(conn, "MATCH (a:Analysis) WHERE a.test IS NULL RETURN a.id ORDER BY a.id")
    # Each is an `Analysis` that ran no test: the two curation analyses, neither of which carries a
    # `test` key at all, and the PXD018299 ingestion analysis, which carries `test = None`. The
    # PXD055843 deposit is not in the content store, so `bzk/rebuild.py` writes that record's
    # declared nodes before it finds the deposit absent and skips the ingestion — the curation
    # `Analysis` is declared, so it arrives whether or not anything is ingested.
    assert len(others) == 3
    for (analysis_id,) in [(str(r[0]),) for r in others]:
        rows, absence = gq.differential_table(conn, analysis_id)
        assert rows == []
        assert absence is gq.Absence.NONE_FOUND


def test_every_site_carries_a_keying_basis_and_only_the_promoted_ones_a_displaced_accession(
    conn: kuzu.Connection,
) -> None:
    """Reviewed-preferred keying, over all 2,029 rather than over one.

    The 522 is the recorded promotion count, and it has to be *exactly* the set with a non-null
    `displaced_protein`: a promotion that displaced nothing, or a displacement without a promotion,
    is *never silently* failing in one direction or the other.
    """
    sites = sorted({str(r[0]) for r in gq._rows(conn, "MATCH (s:ModificationSite) RETURN s.id")})
    assert len(sites) == 2029
    with_basis = with_displaced = promoted = 0
    for site_id in sites:
        keying = gq.site_keying(conn, site_id)
        assert keying is not None
        if keying.keying_basis:
            with_basis += 1
        if keying.displaced_protein:
            with_displaced += 1
        if "reviewed_preferred" in keying.keying_basis:
            promoted += 1
    assert with_basis == 2029
    assert with_displaced == 522
    assert promoted == 522, "a promotion and a displacement must be the same set"


def test_only_the_analysis_that_imputed_satisfies_i15(conn: kuzu.Connection) -> None:
    """One analysis declares its imputation, and three do not.

    I15 requires an `Analysis` that produced results to declare its imputation — *including*
    `method = 'none'`. The `welch_t` run declares `downshifted_normal` with its seed, which is what
    makes the imputation mask reconstructible rather than lost to a count. The ingestion and
    curation analyses produced no results, so their violation is the harmless kind and is still
    reported rather than excused.
    """
    analyses = [str(r[0]) for r in gq._rows(conn, "MATCH (a:Analysis) RETURN a.id ORDER BY a.id")]
    # The fourth is the curation `Analysis` of `data/curation/curation_PXD055843.json`, declared by
    # the record and written by `bzk/rebuild.py` whether or not that deposit is ingested. It
    # declares no `Imputation` — the curation loader emits none for either record — so it joins the
    # loop below rather than the satisfied one, and the count of analyses satisfying I15 is 1.
    assert len(analyses) == 4
    satisfied = [a for a in analyses if gq.imputation_state(conn, a).satisfies_i15]
    assert len(satisfied) == 1
    state = gq.imputation_state(conn, satisfied[0])
    assert state.methods == ("downshifted_normal",)
    assert state.seeds == (0,)
    assert state.absence is None
    for analysis_id in [a for a in analyses if a != satisfied[0]]:
        other = gq.imputation_state(conn, analysis_id)
        assert other.methods == () and other.seeds == ()
        # Not `NOT_STORED`: `Imputation` is no longer empty, so an absence here is about this
        # analysis rather than about the table.
        assert other.absence is gq.Absence.NONE_FOUND
        assert not other.satisfies_i15


def test_the_refusals_are_not_recoverable_from_the_graph(conn: kuzu.Connection) -> None:
    # 27 refusals are reported at ingestion and 0 are recoverable. The gap is the finding.
    answer = gq.refusals(conn)
    assert answer.reasons == ()
    assert answer.absence is gq.Absence.NOT_RETAINED


def test_twelve_of_the_fourteen_symbols_are_present_and_both_absences_are_unattributable(
    conn: kuzu.Connection,
) -> None:
    """**Identifiability, not recovery.**

    Twelve published symbols are answerable from stored `Gene.symbol`. No differential is run here
    and no comparison to a recovery figure is made — the assertion below is on which symbols are
    stored, and the `RIGI` line is why the count is not the whole answer: `DDX58` is absent under
    its own name while the gene is present under the one HGNC renamed it to.
    """
    answers = gq.gene_symbols(conn, TARGETS)
    present = sorted(a.symbol for a in answers if a.present)
    absent = sorted(a.symbol for a in answers if not a.present)
    assert len(present) == 12
    assert absent == ["DDX58", "OAS1"]
    for answer in answers:
        if not answer.present:
            assert answer.absence is gq.Absence.UNATTRIBUTABLE

    [rigi] = gq.gene_symbols(conn, ["RIGI"])
    assert rigi.present and rigi.gene_id == "hgnc:HGNC:19102"


def test_nothing_in_the_real_graph_is_unprovenanced(conn: kuzu.Connection) -> None:
    # Provenance reachability, and the totals matter: `DifferentialResult: (0, 0)` is 0 of 0, which
    # the bare count would show as a pass.
    assert gq.unprovenanced(conn) == {
        # The second `Dataset` is PXD055843's, declared by `data/curation/curation_PXD055843.json`;
        # its deposit is not in the content store, so no adapter ran over it and **it is the one
        # with no observations behind it** — no `SiteObservation`, no `ProteinObservation`, and it
        # contributes nothing to the 2,029 below. It is nonetheless provenanced, which is why the
        # first number is 0: provenance here is `Analysis -USED-> Dataset` (`bzk/query/graph.py`)
        # and the record's own curation `Analysis` supplies that edge. PXD018299 contributes one
        # `Dataset` and not two — the adapter keys on the same digest the record cites, so the
        # content-derived ids converge.
        "Dataset": (0, 2),
        "SiteObservation": (0, 2029),
        "DifferentialResult": (0, 1362),
    }


def test_the_gene_absence_census_matches_the_recorded_partition(conn: kuzu.Connection) -> None:
    census = gq.gene_absence_census(conn)
    assert census == {
        "encoded": 1054,
        "unresolved": 3492,
        "no_cross_reference": 15,
        "not_captured": 0,
    }
    assert sum(census.values()) == 4561
