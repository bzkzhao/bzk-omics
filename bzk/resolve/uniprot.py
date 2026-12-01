"""UniProt resolution — isoform-aware.

Isoform sites such as ``P09914-2:376`` and ``P62195-2:47`` resolve against the isoform's own
sequence, where an isoform-stripping resolver fails them. Three properties matter:

1. **The ``sequence_source`` guard is inside the module.** An isoform whose sequence could not be
   fetched must not carry the *canonical* sequence in its ``sequence`` field, leaving callers safe
   only if they check ``sequence_source`` before reading it. Here that is impossible to get wrong:
   when the requested isoform's sequence is unavailable, ``sequence`` is
   ``None``. A caller that forgets the guard and validates a position gets a crash on ``None`` —
   never a silent match against the canonical sequence, which for a K-GG site mostly returns K.

2. **A persistent cache split by whether a field bears on identity.** The *snapshot*,
   ``entry/{canonical}.json``, is keyed on the base accession and is overwritten by every re-fetch.
   The *archive* is keyed on the full accession and version — ``P09914-2#sv2.txt`` for the
   sequence, ``P09914-2#sv2.meta.json`` for the pin — and is written once and never overwritten
   (cached under the full form, never collapsed to canonical).

   The immutable key needs the sequence version, which is only known after the entry fetch — but
   it need not be *known* if it can be *recovered*, and putting the pin in the tier the version
   already keys makes it recoverable by glob. So ``resolve`` reads ``sequence_version``,
   ``entry_type`` and ``reviewed`` from the pin and only ``gene``, ``last_seq_update`` and
   ``hgnc_id`` from the snapshot. The tiers do not merge; the identity-bearing half does not live
   in the mutable one. ``fetched_at`` records when a record was **fetched** and nothing reads it;
   it is not an *access* clock.

3. **The isoform ``sequence_version`` source is explicit.** It is taken from the parent entry's
   ``entryAudit.sequenceVersion``: UniProt versions the canonical entry, and the isoform FASTA
   carries no independent version.

Network access is injectable (``session``) so the logic is testable offline; drift detection
(a stored sequence that UniProt has since amended) is `rebuild.py`'s job, not this module's.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, fields, replace
from datetime import UTC, datetime
from pathlib import Path

import requests

from bzk.http import RestSession
from bzk.ontology.keys import KeyError_, check_accession_case

UNIPROT_REST = "https://rest.uniprot.org/uniprotkb"
DEFAULT_CACHE_DIR = Path.home() / ".exputeub" / "cache" / "uniprot"
TIMEOUT = 30


def _now() -> str:
    """UTC timestamp recording when an entry was fetched."""
    return datetime.now(UTC).isoformat()


#: Sentinel for `hgnc_id` meaning *this record predates the field*, as distinct from `None`, which
#: means *captured, and UniProt reports no HGNC cross-reference*. The two
#: are distinguishable on disk — a pre-widening file has no `hgnc_id` key, a post-widening one has
#: `"hgnc_id": null` — and `_load_entry` is what collapsed them, filling both from the default.
#: Measured before the field was added, which is why the default is this and not `None`.
NOT_CAPTURED = "\x00not-captured"

#: Sentinel for *UniProt reported more than one HGNC cross-reference for this accession*. Kept
#: distinct from `None` for the reason `NOT_CAPTURED` is: an absence with three different causes
#: that reads as one is the defect `Protein.gene_absence` exists to prevent. Taking the **first**
#: match and discarding the rest would be a silent decision in a field that becomes a primary key.
#: Measured 0 of 198 entries fetched, so the guard is prospective; a second cross-reference is
#: refused whenever it arrives, whatever its rate.
AMBIGUOUS = "\x00ambiguous"


@dataclass(frozen=True)
class Resolution:
    """The outcome of resolving one accession. ``sequence`` matches ``requested`` or is ``None``.

    Invariant: ``sequence`` is only ever the sequence of the *requested* accession (canonical for a
    canonical request, the isoform's for an isoform request) or ``None`` — never the canonical
    sequence standing in for an isoform whose own sequence could not be retrieved.
    """

    status: str  # 'ok' | 'not_found' | 'network_error' | 'http_<code>'
    requested: str
    canonical: str
    isoform: str | None
    is_isoform: bool
    reviewed: bool | None
    entry_type: str
    sequence: str | None
    sequence_version: int | None
    last_seq_update: str | None
    gene: str | None
    sequence_source: str  # 'canonical' | 'isoform' | 'isoform_unavailable' | 'isoform_fetch_failed'
    #: The HGNC cross-reference, or one of the two non-values. `None` means UniProt reports none;
    #: `NOT_CAPTURED` means this snapshot predates the field; `AMBIGUOUS` means UniProt reported
    #: several and the builder must refuse rather than pick. Three distinguishable absences, which
    #: `Protein.gene_absence` is what makes readable at the node.
    hgnc_id: str | None = NOT_CAPTURED


@dataclass(frozen=True)
class _Entry:
    """Canonical-entry metadata, as cached in the **snapshot** tier (keyed on the base accession).

    Snapshot, not archive: this file is overwritten on every re-fetch. `sequence_version`,
    `entry_type` and `reviewed` come from the write-once pin beside the sequence, and `sequence`
    from the sequence file itself.

    **The rule is that a snapshot field may not reach the composition of a composed key**, directly
    or by selection. `Gene.id` reads `hgnc_id` from here and is still within the rule: it is
    authority-assigned — it *is* HGNC's identifier, CURIE-prefixed — which is not composition.
    """

    status: str
    entry_type: str = ""
    reviewed: bool = False
    sequence: str = ""
    sequence_version: int | None = None
    last_seq_update: str | None = None
    gene: str | None = None
    fetched_at: str | None = None  # when this record was FETCHED — not when it was last read
    hgnc_id: str | None = NOT_CAPTURED  # `NOT_CAPTURED` for a file written before the field


@dataclass(frozen=True)
class _Pin:
    """The identity-bearing half, written once per `{canonical}#sv{n}` and never overwritten.

    `sequence_version` is not a field: it is the key, which is what lets it be recovered by glob
    without being known in advance. That breaks a circularity — the immutable key needs a version
    only the fetch can reveal — by putting the pin in the tier the version already keys rather than
    beside the snapshot.
    """

    entry_type: str
    reviewed: bool


def _entry_path(cache_dir: Path, canonical: str) -> Path:
    return cache_dir / "entry" / f"{canonical}.json"


def _pin_path(cache_dir: Path, canonical: str, sv: int) -> Path:
    return cache_dir / "seq" / f"{canonical}#sv{sv}.meta.json"


def _pin_put(cache_dir: Path, canonical: str, sv: int | None, entry: _Entry) -> None:
    """Write the pin if it is absent. A given `{canonical}#sv{n}` is never overwritten.

    Deliberately the same shape as `_seq_cache_put`, and beside it in the same directory, because
    it is the same discipline over the same key.
    """
    if sv is None or entry.status != "ok":
        return
    path = _pin_path(cache_dir, canonical, sv)
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(asdict(_Pin(entry.entry_type, entry.reviewed))))


def _pin_get(cache_dir: Path, canonical: str) -> tuple[int, _Pin] | None:
    """Recover the pinned version and its metadata, or `None` if nothing is pinned.

    The selection rule, and its behaviour at every size the archive can present it with:
    **0 matches** — nothing pinned, the caller falls through to the snapshot and the network.
    **1 match** — use it. **≥2 matches** — refuse. Two
    captures mean the archive holds two versions of one accession and nothing on disk says which is
    authoritative; taking the newest would silently reinstate the overwrite this arrangement exists
    to remove, and taking the oldest would be a guess wearing a rule's clothes. The ≥2 branch is
    unreachable from the current archive (every one of its 2,845 accessions has exactly one
    version), so it is exercised synthetically in `tests/test_resolve.py` rather than by the corpus.
    """
    found = sorted((cache_dir / "seq").glob(f"{canonical}#sv*.meta.json"))
    if not found:
        return None
    if len(found) > 1:
        raise KeyError_(
            f"{canonical} has {len(found)} pinned sequence versions — "
            f"{[p.name for p in found]}. A rebuild cannot choose between them: nothing on disk "
            "names which capture the graph was built against, and picking one would be the "
            "overwrite this tier exists to prevent"
        )
    path = found[0]
    sv = int(path.name.rsplit("#sv", 1)[1].split(".", 1)[0])
    return sv, _Pin(**json.loads(path.read_text()))


def _seq_path(cache_dir: Path, accession: str, sv: int) -> Path:
    # Full accession, never collapsed to canonical: P09914-2#sv2.txt
    return cache_dir / "seq" / f"{accession}#sv{sv}.txt"


def _fetch_entry(session: RestSession, canonical: str) -> _Entry:
    """Fetch canonical-entry metadata from the JSON endpoint."""
    try:
        r = session.get(f"{UNIPROT_REST}/{canonical}.json", timeout=TIMEOUT)
    except requests.RequestException:
        return _Entry(status="network_error")
    if r.status_code == 404:
        return _Entry(status="not_found")
    if r.status_code != 200:
        return _Entry(status=f"http_{r.status_code}")

    d = r.json()
    entry_type = str(d.get("entryType", ""))
    lower = entry_type.lower()
    genes = d.get("genes") or [{}]
    # `None`, never `NOT_CAPTURED`: this payload *was* read, so an absent cross-reference is a fact
    # about the entry rather than about the cache. Sampled coverage is 40/40 Swiss-Prot, 37/40
    # TrEMBL and 0 of 78 inactive.
    #
    # **Several matches are `AMBIGUOUS`, not the first one.** Taking the first and discarding the
    # rest would be a silent decision in a field that is the whole of a `Gene`'s primary key. 0 of
    # 198 entries carried more than one, so this is prospective.
    hgnc_ids = [
        str(x["id"])
        for x in (d.get("uniProtKBCrossReferences") or [])
        if x.get("database") == "HGNC" and x.get("id")
    ]
    hgnc = hgnc_ids[0] if len(hgnc_ids) == 1 else (AMBIGUOUS if hgnc_ids else None)
    return _Entry(
        status="ok",
        entry_type=entry_type,
        reviewed="reviewed" in lower and "unreviewed" not in lower,
        sequence=str(d.get("sequence", {}).get("value", "")),
        sequence_version=d.get("entryAudit", {}).get("sequenceVersion"),
        last_seq_update=d.get("entryAudit", {}).get("lastSequenceUpdateDate"),
        gene=(genes[0].get("geneName", {}) or {}).get("value"),
        fetched_at=_now(),
        hgnc_id=hgnc,
    )


def _load_entry(cache_dir: Path, canonical: str, *, refresh: bool, session: RestSession) -> _Entry:
    """The snapshot tier: return the cached record, or fetch and cache it. Errors are never cached.

    Cache loading is tolerant of format drift: unknown keys are dropped and a record that cannot be
    reconstructed (a field removed, the file corrupt) is treated as a miss and refetched, rather
    than raising ``TypeError`` on every stale file the first time ``_Entry`` changes shape.

    **A defaulted field is not enough, and the loader is where that is fixed.** A default of
    ``None`` for ``hgnc_id`` would load every file written before the field existed with the field
    ``None`` and fetch nothing, so those entries would sit permanently at *no HGNC id* when they
    mean *never captured*, and coverage would become a function of which accessions happened to be
    re-resolved. The distinction is present on disk (no key at all, against ``"hgnc_id": null``),
    so the default is ``NOT_CAPTURED`` and a record carrying it is treated as a miss — an
    incremental backfill rather than a silent no-op. It is affordable because no identity-bearing
    field lives in this file: the refetch it provokes rewrites nothing an id depends on.
    """
    path = _entry_path(cache_dir, canonical)
    if not refresh and path.exists():
        try:
            data = json.loads(path.read_text())
            known = {f.name for f in fields(_Entry)}
            cached = _Entry(**{k: v for k, v in data.items() if k in known})
            if cached.hgnc_id != NOT_CAPTURED:
                return cached
        except (json.JSONDecodeError, TypeError, ValueError):
            pass  # incompatible or corrupt cache → refetch below
    entry = _fetch_entry(session, canonical)
    if entry.status == "ok":
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(asdict(entry)))
    return entry


def _seq_cache_get(cache_dir: Path, accession: str, sv: int | None) -> str | None:
    if sv is None:
        return None
    path = _seq_path(cache_dir, accession, sv)
    return path.read_text() if path.exists() else None


def _seq_cache_put(cache_dir: Path, accession: str, sv: int | None, sequence: str) -> None:
    """Tier 2: write a sequence immutably. A given full accession + version is never overwritten."""
    if sv is None or not sequence:
        return
    path = _seq_path(cache_dir, accession, sv)
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(sequence)


def _isoform_sequence(
    session: RestSession, cache_dir: Path, requested: str, sv: int | None
) -> tuple[str | None, str]:
    """Fetch the isoform sequence from the FASTA endpoint at its full accession (never stripped).

    Returns ``(None, source)`` when the isoform sequence cannot be retrieved — the guard that keeps
    the canonical sequence from silently standing in for the isoform's.
    """
    cached = _seq_cache_get(cache_dir, requested, sv)
    if cached is not None:
        return cached, "isoform"
    try:
        f = session.get(f"{UNIPROT_REST}/{requested}.fasta", timeout=TIMEOUT)
    except requests.RequestException:
        return None, "isoform_fetch_failed"
    if f.status_code == 200 and f.text.startswith(">"):
        seq = "".join(f.text.split("\n")[1:]).strip()
        if seq:
            _seq_cache_put(cache_dir, requested, sv, seq)
            return seq, "isoform"
    return None, "isoform_unavailable"


def resolve(
    accession: str,
    *,
    cache_dir: Path = DEFAULT_CACHE_DIR,
    refresh: bool = False,
    session: RestSession | None = None,
) -> Resolution:
    """Resolve an accession to its sequence and metadata, honouring isoform suffixes.

    Isoform accessions are fetched at their full accession via the FASTA endpoint and never
    stripped to canonical. Pass ``refresh=True`` to bypass **both** the snapshot and the pin (used
    by `bzk/drift.py`, into a throwaway directory).

    **The pin wins over the snapshot on every field that reaches a composed key.** Where a pin
    exists, ``sequence_version``, ``entry_type`` and ``reviewed`` come from it;
    the snapshot supplies ``gene``, ``last_seq_update`` and ``hgnc_id``. That ordering is the whole
    of the guarantee: the snapshot may be overwritten by any re-fetch, and it cannot move a
    ``ModificationSite`` key, a ``ProteinSequence`` id, or — through the reviewed-preferred
    promotion — which protein a site is keyed against.

    **It can move a `Gene`, and that is permitted rather than overlooked.** ``Gene.id`` is derived
    from ``hgnc_id``. An authority-assigned id may read from the snapshot because a change to it
    re-keys nothing: it swaps which ``Gene`` node exists and which ``ENCODES`` edge points at it,
    moves no existing id, cascades into no evidence digest, and changes a visible count.
    """
    sess = session if session is not None else requests.Session()
    # The accession-casing rule, enforced here as well as in `keys.protein_key`, because both
    # cache tiers below build their paths from this string verbatim: `entry/{canonical}.json` and
    # `seq/{accession}#sv{n}.txt`. Canonical there means isoform-stripped, not case-folded, so
    # without this a casing departure forks the sequence archive and the drift receipt's digest as
    # well as the graph — and forks them differently by platform, since a case-insensitive volume
    # would hand both spellings one cache file while the graph still minted two ids. Checked before
    # `requested` is used for anything, so no path is built and no file is written on the way out.
    requested = check_accession_case(str(accession).strip())
    is_isoform = "-" in requested
    canonical = requested.split("-", 1)[0]
    isoform = requested.split("-", 1)[1] if is_isoform else None

    pinned = None if refresh else _pin_get(cache_dir, canonical)
    entry = _load_entry(cache_dir, canonical, refresh=refresh, session=sess)
    if pinned is not None and entry.status == "ok":
        # The pin overrides, rather than the snapshot being consulted only on a pin miss: a
        # snapshot is still needed for `gene` and `hgnc_id`, so both are read and the pinned
        # fields are the ones that survive the merge. `sequence` follows `sequence_version` — the
        # archived bytes at the pinned version, not whatever today's payload carries — because a
        # sequence amended at an unchanged version is exactly the drift to detect.
        sv_pinned, pin = pinned
        archived = _seq_cache_get(cache_dir, canonical, sv_pinned)
        entry = replace(
            entry,
            sequence_version=sv_pinned,
            entry_type=pin.entry_type,
            reviewed=pin.reviewed,
            sequence=archived if archived is not None else entry.sequence,
        )
    if entry.status != "ok":
        return Resolution(
            status=entry.status,
            requested=requested,
            canonical=canonical,
            isoform=isoform,
            is_isoform=is_isoform,
            reviewed=None,
            entry_type="",
            sequence=None,
            sequence_version=None,
            last_seq_update=None,
            gene=None,
            sequence_source="none",
            hgnc_id=NOT_CAPTURED,
        )

    sv = entry.sequence_version
    if not refresh:
        # Written after the status check and before anything is returned, so a pin exists for every
        # accession this function has ever resolved successfully — including one resolved only as
        # an isoform, whose canonical sequence would otherwise never be archived. Write-once, so
        # this is a no-op on all but the first call.
        _pin_put(cache_dir, canonical, sv, entry)
        _seq_cache_put(cache_dir, canonical, sv, entry.sequence)
    if isoform is None:
        sequence: str | None = entry.sequence or None
        source = "canonical"
        _seq_cache_put(cache_dir, canonical, sv, entry.sequence)
    else:
        sequence, source = _isoform_sequence(sess, cache_dir, requested, sv)

    return Resolution(
        status="ok",
        requested=requested,
        canonical=canonical,
        isoform=isoform,
        is_isoform=is_isoform,
        reviewed=entry.reviewed,
        entry_type=entry.entry_type,
        sequence=sequence,
        sequence_version=sv,
        last_seq_update=entry.last_seq_update,
        gene=entry.gene,
        sequence_source=source,
        hgnc_id=entry.hgnc_id,
    )


def validate_position(resolution: Resolution, position: int | None, *, expected: str = "K") -> str:
    """Check that ``position`` (1-based) holds ``expected`` in the resolved sequence.

    ``expected`` defaults to K for the diGly K-ε-GG remnant. Returns one of: ``ok``,
    ``wrong_residue``, ``out_of_range``, ``isoform_unavailable`` (an isoform whose own sequence
    could not be retrieved), ``no_sequence`` (a resolved canonical entry that carries no sequence),
    or the resolution's failure status. Never validates against a canonical sequence standing in
    for an isoform.
    """
    if resolution.status != "ok":
        return resolution.status
    seq = resolution.sequence
    if seq is None:
        if resolution.sequence_source in ("isoform_unavailable", "isoform_fetch_failed"):
            return "isoform_unavailable"
        return "no_sequence"  # canonical entry resolved but carries an empty sequence
    if position is None or position < 1 or position > len(seq):
        return "out_of_range"
    return "ok" if seq[position - 1] == expected else "wrong_residue"


def keying_dates(canonicals: list[str], cache_dir: Path = DEFAULT_CACHE_DIR) -> dict[str, object]:
    """When the cache that keyed these accessions was written, read from disk and nothing else.

    **Two clocks, reported separately, because they answer different questions.**
    *Pin written* is the modification time of `{canonical}#sv{n}.meta.json`, which `_pin_put`
    writes once and never overwrites: it is when the identity-bearing half, the sequence version an
    id is keyed on, was captured. *Snapshot fetched* is the `fetched_at` field of the entry file,
    which is overwritten on every refetch, so it can be later than the pin
    and says when the snapshot was last refreshed, not when the key was fixed. The pin carries no
    timestamp field, so its date is a filesystem time and is labelled as one: copying the cache
    without preserving times would move it, and that is why it is reported beside the field rather
    than in place of it.

    Read-only. An accession with no pin, or with no entry, or with an entry that has no
    `fetched_at`, is counted rather than skipped, so the dates never describe fewer accessions
    than the counts say. Two or more pins for one accession are counted as `multiply_pinned`
    rather than raised, because this reports and `_pin_get` is where that refusal belongs.
    """
    pins: list[str] = []
    fetched: list[str] = []
    counts = {"unpinned": 0, "multiply_pinned": 0, "no_entry": 0, "entry_without_fetched_at": 0}
    unique = sorted(set(canonicals))
    for canonical in unique:
        found = sorted((cache_dir / "seq").glob(f"{canonical}#sv*.meta.json"))
        if not found:
            counts["unpinned"] += 1
        elif len(found) > 1:
            counts["multiply_pinned"] += 1
        else:
            pins.append(datetime.fromtimestamp(found[0].stat().st_mtime, UTC).isoformat())
        entry = _entry_path(cache_dir, canonical)
        if not entry.exists():
            counts["no_entry"] += 1
            continue
        try:
            stamp = json.loads(entry.read_text()).get("fetched_at")
        except (json.JSONDecodeError, AttributeError):
            stamp = None
        if stamp:
            fetched.append(str(stamp))
        else:
            counts["entry_without_fetched_at"] += 1
    return {
        "accessions": len(unique),
        "pin_written_earliest": min(pins) if pins else None,
        "pin_written_latest": max(pins) if pins else None,
        "pin_clock": "filesystem modification time of the pin file",
        "snapshot_fetched_earliest": min(fetched) if fetched else None,
        "snapshot_fetched_latest": max(fetched) if fetched else None,
        **counts,
    }
