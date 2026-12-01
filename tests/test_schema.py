"""Guards on `schema.py` and on the ids and vocabularies committed data uses against it.

The emitted DDL must actually build on the pinned Kùzu, and its relationships must obey the
structural rules below. Drift fails here loudly rather than surfacing as a wrong residue or a
silently dropped column later.
"""

from __future__ import annotations

import json
import re
import shutil
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import kuzu

from bzk.ontology import schema
from bzk.ontology.invariants import NODE_TYPE_KEY

MULTIPLICITIES = {"ONE_ONE", "ONE_MANY", "MANY_ONE", "MANY_MANY"}


def _ontology_ddl() -> str:
    return ";\n".join(schema.ddl_statements())


def _parse_ontology() -> tuple[
    dict[str, set[str]], dict[str, tuple[tuple[tuple[str, str], ...], str | None]]
]:
    """Extract {node table -> columns} and {rel table -> (src, dst, multiplicity)} from the DDL.

    Every column is declared in its table's CREATE, so there is no ALTER TABLE to account for; a
    re-introduced ALTER would surface here as a column the emitter appears to add on its own, which
    is the divergence we want to catch.
    """
    nodes: dict[str, set[str]] = {}
    # A relationship may declare several FROM/TO pairs, so every pair is captured. A
    # single-pair regex would have silently kept the first and let a second endpoint go unchecked.
    rels: dict[str, tuple[tuple[tuple[str, str], ...], str | None]] = {}
    for stmt in (s.strip() for s in _ontology_ddl().split(";") if s.strip()):
        node = re.match(r"CREATE NODE TABLE (\w+)\((.*)\)", stmt, re.DOTALL)
        if node:
            body = re.sub(r"PRIMARY KEY\s*\([^)]*\)", "", node.group(2))
            nodes[node.group(1)] = {p.split()[0] for p in body.split(",") if p.split()}
            continue
        rel = re.match(r"CREATE REL TABLE (\w+)\((.*)\)", stmt, re.DOTALL)
        if rel:
            pairs = tuple(re.findall(r"FROM (\w+) TO (\w+)", rel.group(2)))
            assert pairs, f"unparsable rel: {stmt}"
            tokens = rel.group(2).replace(",", " ").split()
            mult = next((t for t in tokens if t in MULTIPLICITIES), None)
            rels[rel.group(1)] = (pairs, mult)
    return nodes, rels


# ── one relationship per fact ───────────────────────────────────────────────────────────────────
#
# Duplicate relationships surface only when an adapter author has to choose which edge to emit,
# which is not a process that repeats reliably. An assertion closes the class; noticing it once
# does not.


#: Same-shape relationship pairs admitted as distinct facts, each with the decision that admitted
#: it. **Keyed on the pair, its endpoints and its multiplicity**: any other same-shape group fails —
#: a third `Contrast → Sample, MANY_MANY` relationship beside these two included — and a pin whose
#: pair changes shape stops matching the DDL and fails too.
PINNED_SAME_SHAPE: dict[tuple[frozenset[str], tuple[tuple[str, str], ...], str], str] = {
    (
        frozenset({"NUMERATOR_SAMPLE", "DENOMINATOR_SAMPLE"}),
        (("Contrast", "Sample"),),
        "MANY_MANY",
    ): "numerator and denominator arms are two facts",
}


def test_no_two_relationships_share_endpoints_and_multiplicity() -> None:
    """Two relationships with the same endpoints and multiplicity are one fact stored twice, kept
    in step by nothing — two readers would write queries that traverse different edges over the
    same graph.

    A same-shape group is admitted only when `PINNED_SAME_SHAPE` names exactly that group at
    exactly that shape. A pin the DDL no longer realises — one of the pair renamed, dropped or moved
    to another shape — fails as stale rather than passing by having nothing left to match.
    """
    _, rels = _parse_ontology()
    by_shape: dict[tuple[tuple[tuple[str, str], ...], str | None], list[str]] = {}
    for name, (pairs, mult) in rels.items():
        by_shape.setdefault((pairs, mult), []).append(name)
    groups = {
        (frozenset(names), pairs, mult)
        for (pairs, mult), names in by_shape.items()
        if len(names) > 1
    }
    duplicates = sorted(
        (sorted(names), pairs, mult)
        for names, pairs, mult in groups
        if (names, pairs, mult) not in PINNED_SAME_SHAPE
    )
    assert not duplicates, (
        f"relationships sharing endpoints and multiplicity: {duplicates}. Two names for one fact "
        "diverge; pick one and drop the other rather than keeping an alias — or, if they "
        "are two facts, pin the pair with the decision that says so."
    )
    stale = sorted(
        (sorted(names), pairs, mult)
        for names, pairs, mult in PINNED_SAME_SHAPE
        if (names, pairs, mult) not in groups
    )
    assert not stale, (
        f"pinned same-shape pairs the DDL no longer carries at that shape: {stale}. A pin keys on "
        "the pair, its endpoints and its multiplicity; re-decide it, don't re-key it."
    )


def test_no_relationship_is_the_exact_reverse_of_another() -> None:
    """A reverse relationship buys nothing in a graph database — Cypher traverses
    `<-[:REPORTS_SITE]-` perfectly well — so it is duplication with no upside, and it lets two
    observation grains anchor identity on opposite directions of one fact.

    Single-pair relationships only: a multi-pair `REL TABLE` has no single reverse, and
    inventing a rule for one would be guessing at a case that does not exist.
    """
    _, rels = _parse_ontology()
    single = {name: pairs[0] for name, (pairs, _) in rels.items() if len(pairs) == 1}
    offenders = sorted(
        {
            tuple(sorted((a, b)))
            for a, pa in single.items()
            for b, pb in single.items()
            if a < b and pa == tuple(reversed(pb))
        }
    )
    assert not offenders, (
        f"relationships declared in both directions: {offenders}. Keep the direction the other "
        "grain already uses and drop the reverse."
    )


def test_no_relationship_role_admits_two_labels_that_can_share_an_id() -> None:
    """No relationship role may admit two labels that share an id space.

    An edge names its endpoints by bare id. That is unambiguous only because no relationship has a
    *role* — source or destination — that two id-sharing labels could both fill: the pair the
    schema declares picks the reading. `Protein` and `Modifier` are the id-sharing pair, both keyed
    bare `uniprot:{accession}`, which is how ISG15 is `uniprot:P05161` under both.

    No relationship admits both in one role, so bare ids resolve. That is a property of this DDL,
    not a guarantee of the format, and this fails the day a relationship is added that breaks it —
    at which point edges need to carry an endpoint label.
    """
    # The labels keyed bare `uniprot:{accession}` (`bzk.ontology.keys`), and so able to collide.
    collide = {"Protein", "Modifier"}
    assert {"Protein", "Modifier"} <= collide, f"expected the known pair, found {collide}"

    _, rels = _parse_ontology()
    for name, (pairs, _) in rels.items():
        for role, index in (("source", 0), ("destination", 1)):
            labels = {pair[index] for pair in pairs}
            ambiguous = labels & collide
            assert len(ambiguous) <= 1, (
                f"{name}'s {role} admits {sorted(ambiguous)}, which share the `uniprot:` id space "
                "— an edge naming that endpoint by bare id would be ambiguous."
            )


def _walk_nodes(obj: object) -> Iterator[dict[str, Any]]:
    """Yield every dict carrying an 'id' and a node-type key — the node shape, wherever nested."""
    if isinstance(obj, dict):
        if "id" in obj and NODE_TYPE_KEY in obj:
            yield obj
        for value in obj.values():
            yield from _walk_nodes(value)
    elif isinstance(obj, list):
        for item in obj:
            yield from _walk_nodes(item)


def test_reference_ids_on_disk_are_canonical() -> None:
    """Key canonicalization, checked against committed data.

    Two spellings of one key are two nodes for one fact — identity fragmentation mirrored into the
    reference half, sitting under every observation. Unimod is the sole modification authority
    in a key; PSI-MOD is a cross-reference only.
    """
    prefixes = schema.CURIE_PREFIXES
    root = Path(__file__).resolve().parents[1]
    seen = 0
    for folder in ("tests/fixtures", "data/curation"):
        for path in (root / folder).rglob("*.json"):
            for node in _walk_nodes(json.loads(path.read_text())):
                label, node_id = node.get(NODE_TYPE_KEY), node.get("id", "")
                if label not in {"Protein", "ProteinSequence", "ModificationSite", "Modifier"}:
                    continue
                seen += 1
                prefix = node_id.split(":", 1)[0]
                assert prefix in prefixes, f"{node_id}: prefix {prefix!r} not in the CURIE map"
                assert prefix == prefix.lower(), f"{node_id}: CURIE prefix must be lowercase"
                # The local part. The *accession* segment is pinned at UniProt's uppercase casing;
                # the rest of a composed id is not uppercase and must not be asserted to be — `#sv4`
                # and the trailing `unimod:` are both lowercase. So the assertion is scoped to the
                # segment before the first `#`, and it generalises only to authorities whose
                # casing the key rules fix, which is UniProt alone.
                accession = node_id.split(":", 1)[1].split("#", 1)[0]
                assert accession == accession.upper(), (
                    f"{node_id}: accession segment {accession!r} is not uppercase"
                )
                if label == "ProteinSequence":
                    sv = re.search(r"#sv(\d+)$", node_id)
                    assert sv, f"{node_id}: ProteinSequence id must end in #sv<n>"
                    assert not sv.group(1).startswith("0"), f"{node_id}: #sv must be unpadded"
                if label == "ModificationSite":
                    m = re.search(r"#([A-Za-z])(\d+)#(\w+):", node_id)
                    assert m, f"{node_id}: ModificationSite id does not match the key template"
                    assert m.group(1).isupper(), f"{node_id}: residue must be uppercase"
                    assert m.group(3) == "unimod", (
                        f"{node_id}: modification must be keyed on unimod; "
                        f"{m.group(3)!r} is a cross-reference only"
                    )
    assert seen, "no reference ids found — guard would be vacuous"
    # Stated rather than implied: `seen` is 8. This scans committed JSON, not the graph, so it is a
    # weak net — it catches a canonicalization defect only where a fixture happens to carry the
    # shape. It is not coverage of the class, and the per-clause guards in `tests/test_keys.py` are
    # what actually enforce the key rules at the point of construction.


def test_pending_markers_point_at_values_that_are_actually_pending() -> None:
    """A curation record's `pending` marker must agree with the record.

    The marker exists so the loader can refuse by field name rather than failing late on a null.
    A marker and the value it describes are two homes for one fact, so they can drift: the risk is
    a value being filled while its marker stays, after which the loader refuses a record that is
    actually ready. Every listed path must therefore resolve to a null.

    The converse — a null that no marker names — is NOT checkable here, because legitimate nulls
    exist (`Sample.timepoint_h` is null wherever `treatment = 'none'`, an absence that is
    determined). Only the loader, which knows which record fields become which identifying node
    fields, can close that direction.

    Scans `tests/fixtures/` as well as `data/curation/`: no real record carries a marker, so the
    synthetic pending record is what keeps the non-vacuity assertion satisfiable. A guard whose
    subject matter is *records that are not finished yet* cannot rely on one being unfinished.
    """
    root = Path(__file__).resolve().parents[1]
    checked = 0
    for path in [
        *(root / "data/curation").rglob("*.json"),
        *(root / "tests/fixtures").rglob("*.json"),
    ]:
        record = json.loads(path.read_text())
        for dotted, why in record.get("pending", {}).items():
            checked += 1
            cursor: object = record
            for part in dotted.split("."):
                assert isinstance(cursor, dict) and part in cursor, (
                    f"{path.name}: pending path {dotted!r} does not exist in the record"
                )
                cursor = cursor[part]
            assert cursor is None, (
                f"{path.name}: {dotted!r} is marked pending but holds {cursor!r} — remove it from "
                "`pending` once supplied, or the loader will refuse a record that is ready"
            )
            assert why.strip(), f"{path.name}: pending {dotted!r} carries no note"
    assert checked, "no pending markers found — guard would be vacuous"


def test_quantity_values_are_in_enum() -> None:
    """Every Analysis.quantity on disk must be in the closed enum `schema.QUANTITY_VALUES`.

    quantity is an identifying field; two spellings of one quantity mint two Analysis
    ids for one fact. This checks fixtures and curation records honour the closed vocabulary.
    """

    def quantities(obj: object) -> Iterator[str]:
        if isinstance(obj, dict):
            for k, v in obj.items():
                if k == "quantity" and isinstance(v, str):
                    yield v
                else:
                    yield from quantities(v)
        elif isinstance(obj, list):
            for item in obj:
                yield from quantities(item)

    root = Path(__file__).resolve().parents[1]
    seen = 0
    for folder in ("tests/fixtures", "data/curation"):
        for path in (root / folder).rglob("*.json"):
            for q in quantities(json.loads(path.read_text())):
                seen += 1
                assert q in schema.QUANTITY_VALUES, (
                    f"{path.name}: quantity {q!r} not in closed enum {sorted(schema.QUANTITY_VALUES)}"
                )
    assert seen, "no quantity values found — guard would be vacuous"


def test_schema_builds_on_kuzu() -> None:
    tmp = tempfile.mkdtemp(prefix="schema_test_")
    try:
        conn = kuzu.Connection(kuzu.Database(str(Path(tmp) / "g.kuzu")))
        schema.create_schema(conn)
        result = conn.execute("CALL SHOW_TABLES() RETURN name")
        # kuzu types both of these as unions — `execute` returns a list only for a multi-statement
        # query, and `get_next` a dict only in a different result mode. Asserted rather than cast:
        # a cast would hide it if kuzu ever did return the other arm here.
        assert isinstance(result, kuzu.QueryResult)
        built = set()
        while result.has_next():
            row = result.get_next()
            assert isinstance(row, list)
            built.add(row[0])
        assert built == schema.table_names()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
