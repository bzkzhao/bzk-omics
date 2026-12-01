"""Load a `data/curation/*.json` record into a change-set.

The mapping from raw file to experimental condition is an *assertion about an experiment this
laboratory did not perform*, and it is frequently wrong. It is therefore modelled as an activity
rather than configuration: this module emits `Project → Experiment → Sample` plus the `Dataset` and
a curation `Analysis`, with every `Sample` carrying `SAMPLE_GENERATED_BY` to that `Analysis`. A
`Sample` reaching no curation activity is permanently and correctly flagged `unprovenanced`.

**Refusing is the principal behaviour, not a guard bolted on.** A node cannot be minted without its
identifying values, so the loader collects everything the curator owes and raises once, by exact
field name. Two independent layers find them:

1. the record's top-level **`pending`** object — dotted paths to values the curator has explicitly
   marked, so the refusal is by name rather than a late failure on a null, and the curator's note
   travels with it;
2. a **completeness check against `schema.IDENTITY` and `schema.ABSENCE`** — every identifying field
   of every node this module mints must be present unless `schema.ABSENCE` classifies its absence
   `determined` or `curated`. This layer does not consult the markers, which is the point: a curator
   who nulls a field without recording it must not get a null into an identifying position.

Layer 2 is what makes the marker a convenience rather than the guard. For example
`Sample.timepoint_h` is identifying and null on the six unstimulated PXD018299 samples: it is hours
*since treatment*, so an untreated arm has none, and the absence is classified as determined by
`treatment`.

**Nothing here derives a missing value.** Not a title from an accession, not a DOI from the prose in
`rationale`, not a tidied sample name from a column header. Inventing one is forbidden (real
external identifiers only) and, because all three of these are identifying or feed something
that is, an invented value silently forks an id.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bzk.adapters.base import Edge, Node, SampleMapping
from bzk.ontology import invariants, schema
from bzk.ontology.invariants import NODE_TYPE_KEY
from bzk.ontology.keys import evidence_id

# The record's *structural* keys — the ones this module reads by name as control rather than as a
# field value. The change-set's reserved-namespace rule applies to them exactly as it does to its
# own `__label__` / `id`: a structural key that is also a DDL column name makes that column
# unwritable through this path.
#
# Declared here because this is the loader's contract and there is nowhere better; guarded against
# `schema.NODE_TABLES` by `tests/test_curation_loader.py`, which also asserts each one still appears
# in a record on disk so the list cannot rot into fiction. A record carrying an undeclared key is
# refused: `KNOWN_KEYS` below composes this set with the other two places the loader reads keys, and
# `_check_known_keys` refuses any record key outside it. Declaring and reading are two sets kept in
# step by a guard rather than one accessor, so they can drift, and
# `test_the_inline_key_reads_are_all_declared` is that guard. What the guard rather than the type
# system prevents is a *read* added without a declaration.
#
# Note what is deliberately excluded: the keys of the `mapping` object are sample column headers
# (`Intensity WT_1`), which are data and may be spelled anything the search engine emits.
STRUCTURAL_KEYS: frozenset[str] = frozenset(
    {
        "pending",  # dotted paths the curator marked as owed
        "unresolved",  # values the curator could not determine
        "corrections",  # supersession notes
        "mapping",  # sample column header -> sample descriptor
        "contrasts_of_interest",
        "project",
        "experiment",
        "dataset",
        "file",
        "curated_by",
        "curated_at",
        "supersedes",
        "note",
        "synthetic",  # marks a fixture, never a real record
    }
)

# Record key -> the node field it supplies, for the flat blocks. Sample fields come from `mapping`
# and are named identically in both, so they need no table.
_DATASET_FROM_RECORD = {
    "acquisition_mode": "acquisition_mode",
    "instrument": "instrument",
    "search_engine": "search_engine",
    "search_engine_version": "search_engine_version",
}

# Every top-level key this module reads inline — by a literal `record.get(...)` in `load` or one of
# its helpers, rather than through either table above. Listed whole, overlap with `STRUCTURAL_KEYS`
# included, so this is *the keys read inline* rather than *the leftovers*, and
# `tests/test_curation_loader.py::test_the_inline_key_reads_are_all_declared` holds it to the
# module's own source so the two cannot drift.
_INLINE_KEYS: frozenset[str] = frozenset(
    {
        "accession",
        "basis",
        "confidence",
        "content_hash",
        "contrasts_of_interest",
        "dataset",
        "experiment",
        "file",
        "mapping",
        "pending",
        "project",
        "rationale",
    }
)

#: Every top-level key a record may carry — **composed from the three places the loader reads keys,
#: never restated.** A set spread across those three and written down nowhere would let a record
#: state something no line reads and see it dropped.
KNOWN_KEYS: frozenset[str] = STRUCTURAL_KEYS | frozenset(_DATASET_FROM_RECORD) | _INLINE_KEYS

# `Sample` columns the loader reads out of a `mapping` entry. `label` is not among them: it is not
# a curator-supplied field but the mapping key itself, set in `load`. `model_system` is read even
# though no record supplies it, so that a record which does supply it is not silently dropped.
_SAMPLE_FIELDS = (
    "source_type",
    "cell_line",
    "model_system",
    "organism_taxid",
    "genotype",
    "treatment",
    "timepoint_h",
    "replicate",
    "replicate_type",
    "role",
    "bait",
    "antibody",
)


class CurationError(ValueError):
    """A curation record cannot be loaded. Never downgraded to a warning."""


@dataclass(frozen=True)
class Owed:
    """One identifying value the curator still owes, named where they would edit it."""

    # The record path, as the curator would type it: 'experiment.title', or
    # "mapping['Intensity CTRL_1'].timepoint_h" for a value inside the sample mapping.
    path: str
    node: str  # the node type that cannot be keyed without it
    field: str  # the identifying column
    why: str

    def __str__(self) -> str:
        return f"{self.path} ({self.node}.{self.field}) — {self.why}"


class CurationIncomplete(CurationError):
    """Identifying values are absent and unclassified, so the nodes cannot be keyed.

    Carries every outstanding item rather than the first: a curator fixing one field should not have
    to re-run to discover the next.
    """

    def __init__(self, owed: Sequence[Owed]) -> None:
        self.owed: tuple[Owed, ...] = tuple(owed)
        self.paths: tuple[str, ...] = tuple(item.path for item in self.owed)
        listing = "\n  ".join(str(item) for item in self.owed)
        super().__init__(
            f"{len(self.owed)} identifying value(s) are missing, so no id can be minted "
            f"Supply them in the record — the loader will not derive one:\n  {listing}"
        )


class CurationInvalid(CurationError):
    """A value is present but outside a closed vocabulary."""


@dataclass(frozen=True)
class ContrastArms:
    """One contrast's arms as the loader resolved them, and the kind derived from them.

    The arms are `Sample` ids in the order the record declares their mapping keys.
    **`kind` is derived, never stored**: it is computed here from the anchor's `modality` and the
    arms' roles by `invariants.contrast_kind` (I22), and no node property or DDL column holds it.

    **`contrast_id` is the minted `Contrast` node's id these arms were resolved for**, so a consumer
    handed arms and a `Contrast` separately can refuse a pair that does not belong together
    (`site_change_set`). It is a reference, not a property: the arms stay non-identifying, and
    nothing writes this field to any node or edge — `contrast_id` is read by that check and by
    nothing else. Not the record's handle: the minted node carries no handle to compare against.
    """

    numerator: tuple[str, ...]
    denominator: tuple[str, ...]
    kind: str
    contrast_id: str


@dataclass(frozen=True)
class LoadedCuration:
    """One curation record as a change-set, plus the ids an adapter needs to attach to it."""

    nodes: list[Node]
    edges: list[Edge]
    project_id: str
    experiment_id: str
    dataset_id: str
    analysis_id: str
    sample_ids: dict[str, str]  # record mapping key (verbatim) -> Sample id
    contrasts: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    #: record contrast id (``contrasts_of_interest[].id``) -> the `Contrast` node, anchored on this
    #: record's `Experiment`. **The loader is the only place a `Contrast` is minted**: producers
    #: receive these nodes and stage them as referents.
    contrast_nodes: dict[str, Node] = field(default_factory=dict)
    #: record contrast id -> its resolved arms and derived kind. Carried beside the node rather than
    #: on it: the arms are materialised as `NUMERATOR_SAMPLE` / `DENOMINATOR_SAMPLE` edges, which
    #: are non-identifying, and never enter `props`.
    contrast_arms: dict[str, ContrastArms] = field(default_factory=dict)

    def contrast(self, contrast_id: str) -> Node:
        """The `Contrast` this record declares under `contrast_id`, or a refusal naming the ids it
        does declare — never the first entry, never one rebuilt from strings."""
        node = self.contrast_nodes.get(contrast_id)
        if node is None:
            raise CurationError(
                f"contrast {contrast_id!r} is not declared by this curation record; it declares "
                f"{sorted(self.contrast_nodes)}. A contrast's two labels are identifying "
                "and are read from the record that declares them, not supplied by a caller"
            )
        return dict(node)

    def sample_mapping(self) -> SampleMapping:
        """The handover to an `ObservationAdapter`.

        The adapter consumes this, never a configuration file. Each descriptor carries the minted
        `Sample` id and the record's mapping key, which is the column header the curation was
        written against — the adapter needs both to line a quantitative column up with a sample.
        """
        by_id = {node["id"]: node for node in self.nodes}
        samples = [
            {**by_id[sample_id], "mapping_key": key} for key, sample_id in self.sample_ids.items()
        ]
        return SampleMapping(curation_analysis_id=self.analysis_id, samples=samples)


def _node(label: str, node_id: str, props: Mapping[str, Any]) -> Node:
    """Assemble one change-set node.

    No column check here. A typo'd field would otherwise be dropped silently and change no id, but
    `bzk/ontology/store.py` enforces that for *every* producer on the write path, and a second copy
    would be two homes for one rule. A bad column surfaces at the store rather than at the loader;
    `tests/test_rebuild.py` writes this loader's output through `store.write_change_set`.
    """
    return {NODE_TYPE_KEY: label, "id": node_id, **props}


def _check_identifying(
    label: str, props: Mapping[str, Any], paths: Mapping[str, str], owed: list[Owed]
) -> None:
    """Layer 2 — every identifying field present, or its absence classified.

    Reads `schema.IDENTITY` and `schema.ABSENCE` rather than a list local to this module, so a
    field becoming identifying in the schema tightens the loader without an edit here.
    """
    for name in schema.IDENTITY[label].fields:
        if props.get(name) is not None:
            continue
        if (label, name) in schema.ABSENCE:
            continue
        owed.append(
            Owed(
                path=paths.get(name, f"{label.lower()}.{name}"),
                node=label,
                field=name,
                why=(
                    f"identifying on {label} and schema.ABSENCE classifies no absence for it, "
                    "so the null is contingent — it describes when the record was written, not the "
                    "entity. Supply the value, or classify the absence in schema.ABSENCE with what "
                    "determines it."
                ),
            )
        )


def _pending_owed(record: Mapping[str, Any]) -> list[Owed]:
    """Layer 1 — the record's own markers, which carry the consequence the curator needs to read."""
    pending = record.get("pending") or {}
    owed = []
    for path in sorted(pending):
        node, _, field_name = path.partition(".")
        owed.append(
            Owed(
                path=path, node=node.capitalize(), field=field_name or path, why=str(pending[path])
            )
        )
    return owed


#: The keys a `contrasts_of_interest` entry may carry. `note` is not read for meaning;
#: it travels on `LoadedCuration.contrasts` with the rest of the raw entry.
CONTRAST_ENTRY_KEYS: frozenset[str] = frozenset(
    {"id", "numerator", "denominator", "numerator_samples", "denominator_samples", "note"}
)
_ARM_FIELDS: tuple[tuple[str, str], ...] = (
    ("numerator_samples", "NUMERATOR_SAMPLE"),
    ("denominator_samples", "DENOMINATOR_SAMPLE"),
)


def _check_contrast_entry_keys(record: Mapping[str, Any]) -> None:
    """Refuse a contrast entry carrying a key this module does not read.

    `_check_known_keys`' rule one level in, and for the same reason: without it a misspelled
    `numerator_sampels` would load clean and be dropped, so a contrast whose arm field was mistyped
    would be refused as *declaring no arm* — the absence reported instead of the typo beside it. Run
    second, after `_check_known_keys` and before every other check, for that reason; every entry's
    unknown keys are named in one message.
    """
    faults = [
        f"contrasts_of_interest[{i}] carries {sorted(set(entry) - CONTRAST_ENTRY_KEYS)}"
        for i, entry in enumerate(record.get("contrasts_of_interest") or ())
        if set(entry) - CONTRAST_ENTRY_KEYS
    ]
    if faults:
        raise CurationInvalid(
            f"{len(faults)} contrast entry key fault(s): " + "; ".join(faults) + ". A contrast "
            f"entry recognises {sorted(CONTRAST_ENTRY_KEYS)}; a key outside it would be dropped "
            "without a word, so it is refused rather than half-loaded."
        )


def _resolve_arms(
    record: Mapping[str, Any], sample_ids: Mapping[str, str]
) -> dict[str, tuple[tuple[str, ...], tuple[str, ...]]]:
    """Resolve every contrast's arms to the `Sample` ids this record minted, or refuse.

    **Exact membership in `mapping`, no normalisation**: an arm key is a mapping key verbatim, and
    a key the record does not carry names no sample this loader minted. Refused, each in its own
    words, and all of them in one message as `_check_sample_roles` does:

    - an arm field absent — every contrast declares both, with no optional form;
    - an arm that is not a list of strings, or is empty;
    - a key repeated within an arm, or absent from `mapping`;
    - a sample in both arms;
    - an entry whose `numerator` equals its `denominator`, and two entries with one
      (`numerator`, `denominator`) pair — the two labels are what `Contrast` identity is minted
      from, so either collapses what the record declares as distinct.

    Role consistency is **not** checked here. It is I22, which `invariants.validate` runs over the
    change-set this loader emits, so the table has one home.
    """
    faults: list[str] = []
    seen_pairs: dict[tuple[Any, Any], int] = {}
    arms: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {}
    for i, entry in enumerate(record.get("contrasts_of_interest") or ()):
        path = f"contrasts_of_interest[{i}]"
        pair = (entry["numerator"], entry["denominator"])
        if pair[0] == pair[1]:
            faults.append(
                f"{path}.numerator and .denominator are both {pair[0]!r}: a Contrast is minted "
                "from the two labels, so they must differ"
            )
        if pair in seen_pairs:
            faults.append(
                f"{path} repeats the (numerator, denominator) pair {pair!r} of "
                f"contrasts_of_interest[{seen_pairs[pair]}]: one pair mints one Contrast id, so "
                "the two entries would be one node"
            )
        seen_pairs.setdefault(pair, i)
        resolved: dict[str, list[str]] = {}
        for side, _rel in _ARM_FIELDS:
            keys = entry.get(side)
            if keys is None:
                faults.append(
                    f"{path}.{side} is absent: every contrast declares both arms by mapping key, "
                    "and there is no optional form"
                )
                continue
            if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
                faults.append(f"{path}.{side} = {keys!r} is not a list of mapping keys")
                continue
            if not keys:
                faults.append(f"{path}.{side} is empty: an arm with no sample compares nothing")
                continue
            repeated = sorted({k for k in keys if keys.count(k) > 1})
            if repeated:
                faults.append(
                    f"{path}.{side} names {repeated} more than once: an arm is a set of samples"
                )
            absent = sorted({k for k in keys if k not in sample_ids})
            if absent:
                faults.append(
                    f"{path}.{side} names {absent}, which are not keys of mapping: an arm key is "
                    "a mapping key verbatim, matched exactly and never normalised"
                )
            if not repeated and not absent:
                resolved[side] = keys
        if len(resolved) < len(_ARM_FIELDS):
            continue
        numerator, denominator = (resolved[side] for side, _rel in _ARM_FIELDS)
        both = sorted(set(numerator) & set(denominator))
        if both:
            faults.append(
                f"{path} puts {both} in both arms: a sample is never compared against itself"
            )
            continue
        arms[entry["id"]] = (
            tuple(sample_ids[k] for k in numerator),
            tuple(sample_ids[k] for k in denominator),
        )
    if faults:
        raise CurationInvalid(f"{len(faults)} contrast arm fault(s): " + "; ".join(faults))
    return arms


def _check_known_keys(record: Mapping[str, Any]) -> None:
    """Refuse a record carrying a top-level key this module does not read.

    Keys are read by name — some through `STRUCTURAL_KEYS`, some through `_DATASET_FROM_RECORD`, the
    rest inline — so without this a curator writing a field this format has no place for would see
    the record load clean and the value go nowhere: a check that reports success over something it
    never looked at.

    **Refused, not warned.** The refusal names both halves — what it found and what it recognises —
    because a curator meeting it needs to know whether the key is misspelled or simply has no home
    here.

    This runs before every other check, so a misspelled `basis` is reported as the typo rather than
    as `basis=None is not in the closed enum`, which would describe the absence instead.
    """
    unknown = sorted(set(record) - KNOWN_KEYS)
    if unknown:
        raise CurationInvalid(
            f"record carries top-level key(s) {unknown} that this loader does not read, so their "
            "values would be dropped without a word. It recognises "
            f"{sorted(KNOWN_KEYS)}. A record stating something the loader discards is a claim the "
            "graph never carries, so it is refused rather than half-loaded."
        )


#: The closed `Sample.role` enum; the one `Experiment.modality` that requires a role; and the roles
#: that may carry an `antibody`. All three mirror the `Sample` DDL comment, and
#: `tests/test_curation_loader.py` holds them to it. The modality is `invariants.IP_MODALITY` rather
#: than a second literal, since I22 reads it too.
_SAMPLE_ROLES: frozenset[str] = frozenset({"ip", "no_antibody_control", "isotype_control"})
_IP_MODALITY = invariants.IP_MODALITY
_ANTIBODY_ROLES: frozenset[str] = frozenset({"ip", "isotype_control"})


def _check_sample_roles(modality: Any, samples: Mapping[str, Mapping[str, Any]]) -> None:
    """Refuse a sample whose `role`, `bait` or `antibody` is inconsistent with the others.

    `role` and `bait` are identifying and their absences are classified `determined` — by
    `Experiment.modality` and by `role` respectively. Layer 2 only asks whether an absence is
    classified, not whether its determiner holds, so without this a null `role` in an `ip_ms`
    experiment would load and mint the same id as a sample the record never meant. The other
    `determined` rows are not checked here.

    `bait` must be a `uniprot:` CURIE because that is the only protein CURIE the platform mints, and
    `antibody` is NULL unless `role` is `ip` or `isotype_control`: a sample with no antibody in its
    pull-down has none, and an isotype control's reagent is the same kind of fact as an IP's.
    Every fault in every sample is reported in one message, so a curator sees the
    whole of it at once.
    """
    roles = sorted(_SAMPLE_ROLES)
    faults: list[str] = []
    for key, sample in samples.items():
        path = f"mapping[{key!r}]"
        role, bait, antibody = sample.get("role"), sample.get("bait"), sample.get("antibody")
        if role is not None and role not in _SAMPLE_ROLES:
            faults.append(f"{path}.role = {role!r} is not in the closed enum {roles}")
        if role is not None and modality != _IP_MODALITY:
            faults.append(
                f"{path}.role = {role!r} but experiment.modality = {modality!r}: role is NULL "
                f"unless modality = {_IP_MODALITY!r}"
            )
        if role is None and modality == _IP_MODALITY:
            faults.append(
                f"{path}.role = None but experiment.modality = {_IP_MODALITY!r}, which requires a "
                f"role, one of {roles}"
            )
        if bait is not None and role != "ip":
            faults.append(
                f"{path}.bait = {bait!r} but role = {role!r}: bait is NULL unless role = 'ip'"
            )
        if bait is None and role == "ip":
            faults.append(
                f"{path}.bait = None but role = 'ip': bait is identifying, and its absence is "
                "classified only where role is not 'ip'"
            )
        if bait is not None and not (isinstance(bait, str) and bait.startswith("uniprot:")):
            faults.append(f"{path}.bait = {bait!r} is not a uniprot: CURIE")
        if antibody is not None and role not in _ANTIBODY_ROLES:
            faults.append(
                f"{path}.antibody = {antibody!r} but role = {role!r}: antibody is NULL unless "
                f"role is one of {sorted(_ANTIBODY_ROLES)}"
            )
    if faults:
        raise CurationInvalid(f"{len(faults)} sample role fault(s): " + "; ".join(faults))


def _curation_analysis(record: Mapping[str, Any]) -> dict[str, Any]:
    """The curation `Analysis`, with the loader's defaults."""
    basis = record.get("basis")
    confidence = record.get("confidence")
    if basis not in schema.CURATION_BASIS:
        raise CurationInvalid(
            f"basis={basis!r} is not in the closed enum {sorted(schema.CURATION_BASIS)}. "
            "It is identifying on Analysis, so a misspelling forks an id rather than failing."
        )
    expected = schema.CURATION_BASIS[basis]
    if confidence != expected:
        raise CurationInvalid(
            f"basis={basis!r} carries confidence {expected!r} in schema.CURATION_BASIS, but the "
            f"record states {confidence!r}. A design read from a paper is `inferred`; only SDRF or "
            "the submitters themselves make it `authoritative`."
        )
    return {
        "kind": "curation",
        "basis": basis,
        "confidence": confidence,
        "rationale": record.get("rationale"),
        # `parameters_observed = true` is the ONE case that defaults true: the curation
        # act is performed *for* the platform and this JSON record **is** the artifact, so the
        # platform observes the whole of what the analysis consists of. An analysis_*.json record
        # transcribing a notebook run defaults FALSE — that split is platform-executed vs not.
        "parameters_observed": True,
        # A curation analysis consumes no quantity (I16 skips it; the absence is classified), and
        # applied no filters — which is a value, not an absence, so an empty list and not a null.
        # `filters_applied`'s absence is not classified, so a null here would be refused.
        "quantity": None,
        "filters_applied": [],
    }


def load(record: Mapping[str, Any]) -> LoadedCuration:
    """Build the change-set, or raise `CurationIncomplete` / `CurationInvalid`.

    Vocabulary is checked before completeness so a misspelled `basis` is reported as the wrong value
    it is, rather than surfacing as a missing one. **Unknown keys are checked before either**, since
    a misspelled key name is otherwise reported as the absence of the key it was meant to be.
    """
    _check_known_keys(record)
    _check_contrast_entry_keys(record)
    analysis_props = _curation_analysis(record)

    project = {"title": (record.get("project") or {}).get("title")}
    experiment_block = record.get("experiment") or {}
    experiment = {
        "title": experiment_block.get("title"),
        "modality": experiment_block.get("modality"),
        "organism_taxid": experiment_block.get("organism_taxid"),
    }
    dataset = {
        # `label` is writable because the node-type discriminator is `__label__`. It carries the
        # recorded filename, not a composed sentence: the loader emits values the record holds and
        # does not write display prose of its own.
        "label": record.get("file"),
        "content_hash": record.get("content_hash"),
        "external_accession": record.get("accession") or record.get("dataset"),
        **{col: record.get(key) for key, col in _DATASET_FROM_RECORD.items()},
    }
    mapping: dict[str, dict[str, Any]] = dict(record.get("mapping") or {})
    samples = {
        # `label` is the mapping key verbatim — the column header this curation was written
        # against, un-normalised. Tidying `KO_1_181212063719` is the adapter's job; doing it here
        # would add information the record does not carry. Non-identifying, so it moves no id.
        key: {"label": key, **{name: entry.get(name) for name in _SAMPLE_FIELDS}}
        for key, entry in mapping.items()
    }
    _check_sample_roles(experiment["modality"], samples)

    # Both layers run over everything before anything is raised, so one pass tells the curator the
    # whole of what is outstanding. Markers first: their notes are richer than layer 2's generic
    # reason, and de-duplicating by path keeps a marked field from being reported twice.
    owed = _pending_owed(record)
    marked = {item.path for item in owed}
    unmarked: list[Owed] = []
    _check_identifying("Project", project, {"title": "project.title"}, unmarked)
    _check_identifying(
        "Experiment",
        experiment,
        {name: f"experiment.{name}" for name in experiment},
        unmarked,
    )
    _check_identifying("Dataset", dataset, {"content_hash": "content_hash"}, unmarked)
    _check_identifying("Analysis", analysis_props, {}, unmarked)
    for key, props in samples.items():
        _check_identifying(
            "Sample", props, {name: f"mapping[{key!r}].{name}" for name in _SAMPLE_FIELDS}, unmarked
        )
    owed += [item for item in unmarked if item.path not in marked]
    if owed:
        raise CurationIncomplete(owed)

    project_id = evidence_id("Project", project)
    experiment_id = evidence_id("Experiment", experiment, {"Project": project_id})
    dataset_id = evidence_id("Dataset", dataset)
    analysis_id = evidence_id("Analysis", analysis_props, {"Dataset": dataset_id})
    sample_ids = {
        key: evidence_id("Sample", props, {"Experiment": experiment_id})
        for key, props in samples.items()
    }

    nodes: list[Node] = [
        _node("Project", project_id, project),
        _node("Experiment", experiment_id, experiment),
        _node("Dataset", dataset_id, dataset),
        _node("Analysis", analysis_id, analysis_props),
    ]
    nodes += [_node("Sample", sample_ids[key], props) for key, props in samples.items()]

    # The record's contrasts are materialised here and nowhere else, anchored on this record's
    # `Experiment`. Each entry needs a record-local `id` (the handle an analysis record names) and
    # both labels; a duplicate handle would make that name ambiguous, so it is refused rather than
    # resolved to whichever entry came last.
    contrast_nodes: dict[str, Node] = {}
    for i, entry in enumerate(record.get("contrasts_of_interest") or ()):
        missing = [k for k in ("id", "numerator", "denominator") if not entry.get(k)]
        if missing:
            raise CurationInvalid(
                f"contrasts_of_interest[{i}] lacks {missing}: a contrast is keyed by its two labels "
                "and named by its id"
            )
        if entry["id"] in contrast_nodes:
            raise CurationInvalid(
                f"contrasts_of_interest declares id {entry['id']!r} twice; an analysis record names "
                "a contrast by this id, so it must pick out one entry"
            )
        props = {"numerator": entry["numerator"], "denominator": entry["denominator"]}
        contrast_id = evidence_id("Contrast", props, {"Experiment": experiment_id})
        contrast_nodes[entry["id"]] = _node(
            "Contrast",
            contrast_id,
            {**props, "label": f"{entry['numerator']} vs {entry['denominator']}"},
        )
    nodes += list(contrast_nodes.values())
    # The arms go on the entry and into `LoadedCuration`, never into `props` above. `props` is
    # what the `Contrast` id is minted from, so an arm reaching it would re-mint every contrast —
    # and every result anchored on one — for a fact the arm edges already carry.
    arms = _resolve_arms(record, sample_ids)

    edges: list[Edge] = [
        {"type": "CONTAINS", "from": project_id, "to": experiment_id},
        {"type": "USED", "from": analysis_id, "to": dataset_id},
    ]
    for node in contrast_nodes.values():
        edges.append({"type": "CONTRAST_IN_EXPERIMENT", "from": node["id"], "to": experiment_id})
    # The arms, materialised as two non-identifying relationships. Written here and
    # nowhere else; a producer stages its `Contrast` as a referent without them.
    for handle, (numerator, denominator) in arms.items():
        contrast_id = contrast_nodes[handle]["id"]
        for (_side, rel), members in zip(_ARM_FIELDS, (numerator, denominator), strict=True):
            edges += [{"type": rel, "from": contrast_id, "to": sid} for sid in members]
    for sample_id in sample_ids.values():
        edges.append({"type": "PERFORMED_ON", "from": experiment_id, "to": sample_id})
        edges.append({"type": "PRODUCED", "from": sample_id, "to": dataset_id})
        edges.append({"type": "SAMPLE_GENERATED_BY", "from": sample_id, "to": analysis_id})

    # The loader's output is held to the same contract as an adapter's. Running it here rather
    # than at the call site means a record can never be half-written into the graph. This is also
    # where I22 is enforced at mint: the change-set carries both arms' samples
    # and the anchor's `modality`, which no producer's does.
    invariants.validate(nodes, edges)
    by_id = {node["id"]: node for node in nodes}
    modality = experiment["modality"]
    contrast_arms = {
        handle: ContrastArms(
            numerator=numerator,
            denominator=denominator,
            kind=invariants.contrast_kind(
                contrast_nodes[handle]["id"],
                modality,
                [by_id[sid] for sid in numerator],
                [by_id[sid] for sid in denominator],
            ),
            contrast_id=str(contrast_nodes[handle]["id"]),
        )
        for handle, (numerator, denominator) in arms.items()
    }

    return LoadedCuration(
        nodes=nodes,
        edges=edges,
        project_id=project_id,
        experiment_id=experiment_id,
        dataset_id=dataset_id,
        analysis_id=analysis_id,
        sample_ids=sample_ids,
        # The raw entries, kept for the notes and ids a caller may report; the nodes are below.
        contrasts=tuple(record.get("contrasts_of_interest") or ()),
        contrast_nodes=contrast_nodes,
        contrast_arms=contrast_arms,
    )


def load_path(path: Path) -> LoadedCuration:
    """Load one record from disk. The filename is not read for meaning — the record states its own
    accession and digest, and a name is not an identifier."""
    return load(json.loads(path.read_text()))
