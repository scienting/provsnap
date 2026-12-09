# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Build the golden lock from recorded inputs, with provsnap's pure core alone.

This is the replay criterion of "Determinism" in the lock specification
(`docs/spec/lock-v1.md`) and of ADR 0029: recorded inputs give byte-identical
`content` on every supported Python and on the lowest-dependency environment.
No planner exists before M2, so this module plays the planner's part over the
fixtures in `tests/golden/fixtures/`.
It normalizes the recipe, resolves each pin, and accounts for each requested
ID. A `pubchem` selection goes by its parts, as the `pubchem` rules of
"Options of the Built-in Sources" in the lock specification and ADR 0058 lay
them out. Its heading entries are checked against PubChem's list of headings,
its parts select annotations, links, and linked compounds, and each part
accounts for its own IDs. It converts the recorded records and hashes
them, takes the roots, schema hashes, and artifact digests, assigns each
record its license, and assembles `content` and `licensing`. It then writes
the whole lock, reads it back with the strict reader, and computes both IDs
over the parsed JSON. The choices that lock-v1 leaves to a planner are written
down in `tests/golden/fixtures/README.md`.

It imports nothing but the standard library and `provsnap._core`, and reads
nothing but the fixtures. Run as a script, it refuses every network call,
and either writes its result or compares the results of several
environments with each other and with `golden-ids.json`:

    python -I tests/golden/builder.py --out build/golden/py312.json
    python -I tests/golden/builder.py --compare build/golden py312 py315
"""

import argparse
import json
import platform
import sys
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path
from typing import cast

from provsnap._core.artifacts import content_sha256
from provsnap._core.canonical import (
    JsonValue,
    canonical_json,
    licensing_id,
    snapshot_id,
)
from provsnap._core.dates import (
    Outcome,
    Window,
    closed_value,
    count_excluded,
    public_interval,
    window_outcome,
)
from provsnap._core.filters import SourceFilter
from provsnap._core.json_text import payload_text
from provsnap._core.licensing import (
    Mode,
    Registry,
    assign_license,
    compute_verdict,
    read_registry,
)
from provsnap._core.merkle import data_root, license_root
from provsnap._core.model import thaw_object
from provsnap._core.pubchem import (
    Annotation,
    AssayAnswer,
    Heading,
    PubchemRequest,
    SourceRow,
    Upstream,
    account_pubchem,
    annotation_dsn,
    dsns_of_names,
    headings_read,
    select_annotations,
)
from provsnap._core.queries import Query, query_schema, query_standard_values
from provsnap._core.reader import parse_lock_text, read_lock
from provsnap._core.recipe import (
    Listed,
    NormalizedSource,
    Release,
    annotation_labels,
    normalize_recipe,
    parse_recipe,
    recipe_files,
    resolve_pin,
    select_value,
)
from provsnap._core.records import record_object, record_sha256
from provsnap._core.schema import Schema, parse_schema
from provsnap._core.selection import (
    CompoundsPart,
    WholeHeadings,
    account_selection,
)
from provsnap._core.sequences import canonical_sequence, sequence_sha256
from provsnap._core.values import convert_source_value

FIXTURES = Path(__file__).resolve().parent / "fixtures"
"""The recorded inputs of the golden lock."""

GOLDEN_IDS = Path(__file__).resolve().parent / "golden-ids.json"
"""The committed IDs that every environment must reproduce."""

DEPENDENCIES = (
    "pydantic",
    "pydantic-core",
    "rfc8785",
    "pyarrow",
    "anyio",
    "httpx2",
    "truststore",
    "typer",
)
"""The runtime dependencies whose versions each result states: the `py312-min`
environment pins them to their floors."""

type Json = dict[str, object]
type RecordSets = dict[str, tuple[Schema, list[Json]]]
"""Each requested record set of a source: its schema, and its selected lines."""


@dataclass(frozen=True, slots=True)
class Golden:
    """What a builder makes of the fixtures.

    Attributes:
        content: The canonical bytes of the lock's `content`.
        licensing: The canonical bytes of its `licensing`.
        snapshot_id: `digest(JCS(content))`, over the parsed lock.
        licensing_id: `digest(JCS(licensing))`, over the parsed lock.
        lock: The whole lockfile, which the strict reader accepted.
    """

    content: bytes
    licensing: bytes
    snapshot_id: str
    licensing_id: str
    lock: bytes

    def report(self) -> dict[str, str]:
        """Write the result in the form that environments compare.

        Returns:
            Both IDs, and both canonical texts.
        """
        return {
            "snapshot_id": self.snapshot_id,
            "licensing_id": self.licensing_id,
            "content": self.content.decode(),
            "licensing": self.licensing.decode(),
        }


@dataclass(frozen=True, slots=True)
class Fixtures:
    """The recorded inputs, read from their directory.

    Attributes:
        root: The fixtures directory.
        plan: The planner's choices, from `plan.json`.
        releases: The releases that each source reports, from
            `releases.json`.
        upstream: What upstream answered for each requested ID, from
            `upstream.json`.
    """

    root: Path
    plan: Json
    releases: Json
    upstream: Json

    @classmethod
    def read(cls, root: Path) -> "Fixtures":
        """Read the JSON fixtures of a directory.

        Args:
            root: The fixtures directory.

        Returns:
            The fixtures.
        """
        return cls(
            root,
            read_json(root / "plan.json"),
            read_json(root / "releases.json"),
            read_json(root / "upstream.json"),
        )

    def batches(self, record_set: str) -> list[Json]:
        """Read every recorded batch of a record set, in the order of their names.

        Args:
            record_set: The record set's name.

        Returns:
            Each recorded line: its `record`, its `keys`, and for a source
            with an ID list its `unit`.
        """
        lines: list[Json] = []
        for path in sorted((self.root / "records").glob(f"{record_set}.*.jsonl")):
            text = path.read_text(encoding="utf-8")
            lines += [cast("Json", json.loads(line)) for line in text.splitlines()]
        return lines

    def description(self, record_set: str) -> Json:
        """Read the schema description of a record set.

        Args:
            record_set: The record set's name.

        Returns:
            The description, `{"fields": [...]}`.
        """
        return read_json(self.root / "schemas" / f"{record_set}.json")

    def record_set(self, name: str) -> Json:
        """Read the planner's choices for one record set.

        Args:
            name: The record set's name.

        Returns:
            Its tier, inputs, pinned artifacts, transform, and the values
            that the planner computes for its records.
        """
        return cast("Json", cast("Json", self.plan["record_sets"])[name])

    def unit_set(self, source_id: str) -> str:
        """Name the record set that holds one record per selection unit.

        Args:
            source_id: A source with an ID list.

        Returns:
            The record set's name.
        """
        return f"{source_id}.{cast('Json', self.plan['units'])[source_id]}"

    def artifact(self, name: str) -> bytes:
        """Read the bytes of a recorded artifact.

        Args:
            name: Its filename.

        Returns:
            Its bytes.
        """
        return (self.root / "artifacts" / name).read_bytes()


def json_value(value: object) -> JsonValue:
    """Take a value that this module built from JSON as a JSON value.

    Args:
        value: A value of only JSON types.

    Returns:
        The same value.
    """
    return cast("JsonValue", value)


def objects(value: JsonValue) -> list[dict[str, JsonValue]]:
    """Take a JSON array of objects as a list of them.

    Args:
        value: The array.

    Returns:
        Its objects.
    """
    assert isinstance(value, list)
    return [item for item in value if isinstance(item, dict)]


def read_json(path: Path) -> Json:
    """Read a JSON fixture.

    Args:
        path: The file.

    Returns:
        Its object.
    """
    return cast("Json", json.loads(path.read_text(encoding="utf-8")))


def build(root: Path = FIXTURES) -> Golden:
    """Build the golden lock from its fixtures.

    Args:
        root: The fixtures directory.

    Returns:
        The lock, its canonical sections, and its two IDs.
    """
    fixtures = Fixtures.read(root)
    recipe = parse_recipe((root / "recipe.toml").read_bytes())
    files = {path: (root / path).read_bytes() for path in recipe_files(recipe)}
    registry, reference = read_registry((root / "registry.toml").read_bytes())
    labels = annotation_labels(registry, reference)
    normalized = normalize_recipe(recipe, files, labels, _listed(fixtures))
    sources: list[Json] = []
    artifacts: dict[tuple[str, str], str] = {}
    entries: list[tuple[Json, Json]] = []
    for source in normalized.sources:
        pin = _pin(fixtures, source)
        if source.id == "chembl":
            select, record_sets = _query_source(fixtures, source, pin)
        elif source.id == "pubchem":
            select, record_sets = _pubchem_source(fixtures, registry, source, pin)
        else:
            select, record_sets = _listed_source(fixtures, source, pin)
        sources.append({"id": source.id, "pin": pin, "select": select})
        for name, (schema, lines) in record_sets.items():
            plan = fixtures.record_set(name)
            digests = []
            for artifact in cast("list[str]", plan["artifacts"]):
                digest = content_sha256([fixtures.artifact(artifact)])
                artifacts[source.id, artifact] = digest
                digests.append(digest)
            entries.append(
                _record_set(fixtures, registry, name, (schema, lines), digests)
            )
    entries.sort(key=lambda pair: str(pair[0]["name"]).encode())
    license_ids = [
        license_id
        for _, entry in entries
        for license_id in cast("dict[str, int]", entry["licenses"])
    ]
    content: Json = {
        "name": normalized.name,
        "version": normalized.version,
        "parents": [],
        "sources": sources,
        "artifacts": [
            {"source": source_id, "name": name, "content_sha256": digest}
            for (source_id, name), digest in sorted(artifacts.items())
        ],
        "record_sets": [entry for entry, _ in entries],
    }
    verdict = compute_verdict(license_ids, registry, mode=Mode.REDISTRIBUTION)
    licensing: Json = {
        "registry": reference.model_dump(mode="json"),
        "record_sets": [entry for _, entry in entries],
        "verdict": verdict.model_dump(mode="json"),
    }
    return written(content, licensing, cast("Json", fixtures.plan["context"]))


def _listed(fixtures: Fixtures) -> Listed:
    # What upstream lists for the source filters: PubChem's source table,
    # and the `src_id` values of the pinned ChEMBL release.
    pubchem = cast("Json", fixtures.upstream["pubchem"])
    chembl = cast("Json", fixtures.upstream["chembl"])
    return Listed.model_validate(
        {"pubchem_sources": pubchem["sources"], "chembl_src_ids": chembl["src_ids"]}
    )


def _pin(fixtures: Fixtures, source: NormalizedSource) -> dict[str, JsonValue]:
    # The pin, resolved against the release history that the fixtures record.
    known = cast("list[Json] | None", fixtures.releases[source.id])
    releases = (
        None if known is None else [Release.model_validate(entry) for entry in known]
    )
    return resolve_pin(source.as_of, source.release, releases)


def _closed(
    pin: Mapping[str, JsonValue], window: Window | None, *, accession: bool
) -> bool | None:
    # `closed`, for a selection with a window.
    if window is None:
        return None
    as_of = pin["as_of"]
    return closed_value(
        str(pin["kind"]),
        None if as_of is None else str(as_of),
        window,
        accession=accession,
    )


def _outcomes(
    fixtures: Fixtures,
    source_id: str,
    answers: Mapping[str, str],
    window: Window | None,
) -> dict[str, Outcome] | None:
    # The outcome of each returned unit against the window, by the public date
    # of its record in the unit record set (fixtures README).
    if window is None:
        return None
    units = {
        str(line["unit"]): cast("Json", line["record"])
        for line in fixtures.batches(fixtures.unit_set(source_id))
    }
    return {
        unit: window_outcome(
            public_interval(record["_public_on"], record["_public_precision"]),
            window,
        )
        for unit, record in units.items()
        if answers.get(unit) == "returned"
    }


def _listed_source(
    fixtures: Fixtures, source: NormalizedSource, pin: Mapping[str, JsonValue]
) -> tuple[dict[str, JsonValue], RecordSets]:
    # A source with an ID list: its units are the IDs, whose public dates are
    # those of their records in the unit record set (fixtures README).
    window = None if source.window is None else source.window.window()
    answers = cast("dict[str, str]", fixtures.upstream[source.id])
    outcomes = _outcomes(fixtures, source.id, answers, window)
    accounting = account_selection(source.ids or (), answers, outcomes)
    accession = _accession(fixtures.description(fixtures.unit_set(source.id)))
    select = select_value(
        source,
        missing=accounting.missing,
        excluded=accounting.excluded,
        closed=_closed(pin, window, accession=accession),
    )
    selected = set(accounting.selected)
    return select, _record_sets(
        fixtures, source, lambda _, line: line["unit"] in selected
    )


def _record_sets(
    fixtures: Fixtures, source: NormalizedSource, keep: Callable[[str, Json], bool]
) -> RecordSets:
    # Each requested record set's schema, and the recorded lines it keeps.
    record_sets: RecordSets = {}
    for short in source.record_sets:
        name = f"{source.id}.{short}"
        lines = [line for line in fixtures.batches(name) if keep(short, line)]
        record_sets[name] = (
            parse_schema(json_value(fixtures.description(name))),
            lines,
        )
    return record_sets


def _pubchem_source(
    fixtures: Fixtures,
    registry: Registry,
    source: NormalizedSource,
    pin: Mapping[str, JsonValue],
) -> tuple[dict[str, JsonValue], RecordSets]:
    # A `pubchem` source by its parts (fixtures README). Each heading entry is
    # checked against PubChem's list of headings. The named compounds are
    # accounted for first, because the named-compound part selects the
    # annotations of the selected ones; the parts then select annotations,
    # links, and linked compounds; and every part is accounted for at last.
    upstream = cast("Json", fixtures.upstream["pubchem"])
    listed = [
        Heading.model_validate(item)
        for item in cast("list[Json]", upstream["headings"])
    ]
    options = thaw_object(source.options)
    whole, named = _pubchem_parts(options)
    headings_read(whole, named, listed)
    window = None if source.window is None else source.window.window()
    compounds = cast("dict[str, str]", upstream["compounds"])
    outcomes = _outcomes(fixtures, "pubchem", compounds, window)
    selected = account_selection(source.ids or (), compounds, outcomes).selected
    chosen = select_annotations(
        whole,
        named,
        None if named is None else selected,
        _annotations(fixtures, registry),
        Upstream.model_validate({"headings": listed, "sources": upstream["sources"]}),
    )
    assays = options["assays"]
    requested, sources = None, {"exclude": None, "include": None}
    if isinstance(assays, dict):
        requested, sources = assays["requested"], assays["sources"]
    request = PubchemRequest.model_validate(
        {
            "ids": source.ids,
            "linked": chosen.linked_compounds,
            "assays": requested,
            "sources": SourceFilter.model_validate(sources),
        }
    )
    answers = cast("dict[str, Json]", upstream["assays"])
    parts = account_pubchem(
        request,
        compounds,
        outcomes,
        {aid: AssayAnswer.model_validate(answer) for aid, answer in answers.items()},
    )
    accession = _accession(fixtures.description(fixtures.unit_set("pubchem")))
    named_accounting = parts.select
    select = select_value(
        source,
        missing=() if named_accounting is None else named_accounting.missing,
        excluded=None if named_accounting is None else named_accounting.excluded,
        closed=_closed(pin, window, accession=accession),
        parts=parts,
    )
    kept = {
        "compounds": {
            *(() if named_accounting is None else named_accounting.selected),
            *(() if parts.headings is None else parts.headings.selected),
        },
        "annotations": set(chosen.annotations),
        "annotation_compound_links": {(anid, cid) for *_, anid, cid in chosen.links},
        "bioactivities": {
            entry.aid
            for entry in (() if parts.assays is None else parts.assays.entries)
        },
    }
    return select, _record_sets(
        fixtures, source, lambda short, line: _pubchem_key(short, line) in kept[short]
    )


def _pubchem_parts(
    options: Mapping[str, JsonValue],
) -> tuple[WholeHeadings | None, CompoundsPart | None]:
    # The whole-heading part and the named-compound part, as a recipe fixes
    # them.
    headings, compounds = options["headings"], options["compounds"]
    whole = None
    if isinstance(headings, dict):
        whole = WholeHeadings.model_validate(
            {
                "entries": headings["entries"],
                "linked_compounds": headings["linked_compounds"],
            }
        )
    named = None
    if isinstance(compounds, dict):
        named = CompoundsPart.model_validate(compounds)
    return whole, named


def _annotations(fixtures: Fixtures, registry: Registry) -> list[Annotation]:
    # Every annotation that upstream holds, with the license that the
    # registry's rules give it, the compounds that its links name, and
    # what its copies are compared by (fixtures README).
    upstream = cast("Json", fixtures.upstream["pubchem"])
    rows = cast("list[Json]", upstream["sources"])
    dsns = dsns_of_names(SourceRow.model_validate(row) for row in rows)
    plan = fixtures.record_set("pubchem.annotations")
    schema = parse_schema(json_value(fixtures.description("pubchem.annotations")))
    links: dict[int, list[str]] = {}
    for line in fixtures.batches("pubchem.annotation_compound_links"):
        link = cast("Json", line["link"])
        links.setdefault(cast("int", link["anid"]), []).append(str(link["cid"]))
    annotations = []
    for line in fixtures.batches("pubchem.annotations"):
        annotation = cast("Json", line["annotation"])
        dsn = annotation_dsn(str(annotation["source_name"]), dsns)
        keys = _license_keys(line, dsn)
        assigned = assign_license(registry, "pubchem.annotations", keys)
        annotations.append(
            Annotation.model_validate(
                annotation
                | {
                    "license": assigned.license,
                    "cids": links.get(cast("int", annotation["anid"]), []),
                    "hashed": _hashed(fixtures, plan, schema, line),
                    "license_keys": keys,
                }
            )
        )
    return annotations


def _license_keys(line: Json, dsn: str | None) -> list[Json]:
    # Each license key names the source by the DSN that the source table
    # gives the annotation's display name, or null. The fixtures write each
    # key by hand, as the value to expect.
    written = cast("list[Json]", line["keys"])
    keys = [key | {"source_name": dsn} for key in written]
    if keys != written:
        msg = f"the license keys of {line['annotation']} name another DSN"
        raise ValueError(msg)
    return keys


def _hashed(
    fixtures: Fixtures, plan: Json, schema: Schema, line: Json
) -> dict[str, JsonValue]:
    # The record object of an annotation's record without its `_id`: each
    # hashed value as "The Mapping" in the lock specification maps it under
    # its column's type, and not as the source spells it.
    record = _planned(fixtures, plan, schema, cast("Json", line["record"]))
    typed = {
        field.name: convert_source_value(field.type_name, record[field.name])
        for field in schema.fields
    }
    mapped = record_object(schema, typed)
    return {name: value for name, value in mapped.items() if name != "_id"}


def _pubchem_key(short: str, line: Json) -> object:
    # What identifies a recorded line among what the parts keep.
    if short == "compounds":
        return line["unit"]
    if short == "annotations":
        annotation = cast("Json", line["annotation"])
        return (annotation["heading"], annotation["heading_type"], annotation["anid"])
    if short == "annotation_compound_links":
        link = cast("Json", line["link"])
        return (link["anid"], link["cid"])
    return line["assay"]


def _accession(description: Json) -> bool:
    # Whether a record set's public date is an accession date.
    fields = cast("list[Json]", description["fields"])
    return (
        next(field for field in fields if field["name"] == "_public_on")["accession"]
        is True
    )


def _query_source(
    fixtures: Fixtures, source: NormalizedSource, pin: Mapping[str, JsonValue]
) -> tuple[dict[str, JsonValue], RecordSets]:
    # A ChEMBL source: each query's rows are its selection units, and each
    # row's standard values follow from its columns. A row that the source
    # filter drops is no candidate of the window.
    window = None if source.window is None else source.window.window()
    queries = objects(thaw_object(source.options)["queries"])
    record_sets: RecordSets = {}
    outcomes: list[Outcome] = []
    for query in queries:
        name = f"{source.id}.{query['name']}"
        columns = objects(query["columns"])
        rows = Query.model_validate(query)
        kept = []
        for line in fixtures.batches(name):
            row = cast("Json", line["record"])
            typed = {
                str(c["name"]): convert_source_value(
                    str(c["type"]), row[str(c["name"])]
                )
                for c in columns
            }
            if not rows.passes(typed):
                continue
            key_columns = query["key"]
            assert isinstance(key_columns, list)
            key = [str(column) for column in key_columns]
            year = query["public_year"]
            standard = query_standard_values(
                str(query["id_prefix"]), key, None if year is None else str(year), typed
            )
            found = Outcome.PASS
            if window is not None:
                interval = public_interval(
                    standard["_public_on"], standard["_public_precision"]
                )
                found = window_outcome(interval, window)
                outcomes.append(found)
            if found is Outcome.PASS:
                kept.append(line | {"record": row | standard})
        record_sets[name] = (query_schema(columns), kept)
    excluded = None if window is None else count_excluded(outcomes)
    select = select_value(
        source,
        missing=[],
        excluded=excluded,
        closed=_closed(pin, window, accession=False),
    )
    return select, record_sets


def _record_set(
    fixtures: Fixtures,
    registry: Registry,
    name: str,
    selected: tuple[Schema, Sequence[Json]],
    digests: Sequence[str],
) -> tuple[Json, Json]:
    # One record set's entries in content and in licensing.
    schema, lines = selected
    plan = fixtures.record_set(name)
    hashes: list[tuple[object, object]] = []
    licenses: list[tuple[object, object]] = []
    for line in lines:
        record = _planned(fixtures, plan, schema, cast("Json", line["record"]))
        typed = {
            field.name: convert_source_value(field.type_name, record[field.name])
            for field in schema.fields
        }
        keys = cast("list[Mapping[str, object]]", line["keys"])
        hashes.append((typed["_id"], record_sha256(schema, typed)))
        licenses.append((typed["_id"], assign_license(registry, name, keys).license))
    counts = Counter(str(license_id) for _, license_id in licenses)
    entry: Json = {
        "name": name,
        "tier": plan["tier"],
        "records": len(lines),
        "schema_sha256": schema.sha256,
        "root_sha256": data_root(hashes),
        "inputs": plan["inputs"],
        "derived_from": [
            {"kind": "artifact", "digest": digest} for digest in sorted(digests)
        ],
        "transform": {
            "id": plan["transform"],
            "version": 1,
            "params": {},
            "seed": None,
            "tools": [],
        },
        "recompute": "exact",
        "excluded": None,
    }
    licensing: Json = {
        "name": name,
        "license_root_sha256": license_root(licenses),
        "licenses": dict(sorted(counts.items())),
    }
    return entry, licensing


def _planned(fixtures: Fixtures, plan: Json, schema: Schema, record: Json) -> Json:
    # The values that the planner computes for a record (fixtures README):
    # the canonical text of a nested payload, the `content_sha256` of a
    # described file, and the digest and length of a sequence.
    record = dict(record)
    for column in cast("list[str]", plan.get("payloads", [])):
        record[column] = payload_text(str(record[column]))
    for field in schema.fields:
        if field.role == "structure.file":
            record[field.name] = content_sha256(
                [fixtures.artifact(str(record[str(plan["described_files"])]))]
            )
        elif field.role == "sequence.digest":
            record[field.name] = sequence_sha256(record["sequence"])
            record["length"] = len(canonical_sequence(record["sequence"]))
    return record


def written(content: Json, licensing: Json, context: Json) -> Golden:
    """Write the whole lock, read it back strictly, and take both IDs.

    Args:
        content: The lock's `content`.
        licensing: Its `licensing`.
        context: Its `context`, which neither ID covers.

    Returns:
        The canonical bytes of both sections and both IDs, each computed over
        the JSON parsed from the written file.
    """
    lock = {
        "lock_version": 1,
        "snapshot_id": snapshot_id(json_value(content)),
        "licensing_id": licensing_id(json_value(licensing)),
        "content": content,
        "licensing": licensing,
        "context": context,
    }
    data = (json.dumps(lock, indent=2, ensure_ascii=False) + "\n").encode()
    read_lock(data)
    parsed = cast("dict[str, JsonValue]", parse_lock_text(data))
    return Golden(
        content=canonical_json(parsed["content"]),
        licensing=canonical_json(parsed["licensing"]),
        snapshot_id=snapshot_id(parsed["content"]),
        licensing_id=licensing_id(parsed["licensing"]),
        lock=data,
    )


def _refuse_network(event: str, _: tuple[object, ...]) -> None:
    # An audit hook: the builder is hermetic, so any socket use is a defect.
    if event.startswith("socket."):
        msg = f"the golden builder makes no network call, but {event} was raised"
        raise RuntimeError(msg)


def versions() -> dict[str, str]:
    """Name the Python and the runtime dependencies of this environment.

    Returns:
        Each one's version. The golden build must not depend on any of them,
        so they are printed beside each result and never compared.
    """
    found = {"python": platform.python_version()}
    for name in DEPENDENCIES:
        try:
            found[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            found[name] = "absent"
    return found


def compare(directory: Path, environments: Sequence[str]) -> list[str]:
    """Compare the results of the environments with each other and with the IDs.

    Args:
        directory: Where each environment wrote its result, as
            `<environment>.json`.
        environments: The environments that must each have written one; at
            least one.

    Returns:
        Each difference; none when every environment gave the same content,
        licensing, and IDs, byte for byte, and those IDs are the committed
        ones.
    """
    expected = read_json(GOLDEN_IDS)
    problems = [] if environments else ["no environment to compare was named"]
    results: dict[str, bytes] = {}
    for environment in environments:
        path = directory / f"{environment}.json"
        if not path.is_file():
            problems.append(f"{environment}: wrote no result")
            continue
        written = read_json_bytes(path.read_bytes())
        found = cast("Json", written["result"])
        results[environment] = json.dumps(found, sort_keys=True).encode()
        stated = cast("Json", written["versions"])
        listed = ", ".join(f"{name} {version}" for name, version in stated.items())
        ids = f"{found['snapshot_id']} {found['licensing_id']}"
        sys.stdout.write(f"{environment}: {ids} ({listed})\n")
        problems += [
            f"{environment}: {member} is {found[member]}, not {expected[member]}"
            for member in ("snapshot_id", "licensing_id")
            if found[member] != expected[member]
        ]
    first = next(iter(results.items()), None)
    problems += [
        f"{environment}: its result differs from {first[0]}'s"
        for environment, data in results.items()
        if first is not None and data != first[1]
    ]
    return problems


def read_json_bytes(data: bytes) -> Json:
    """Read a result that an environment wrote.

    Args:
        data: The result's bytes.

    Returns:
        Its object.
    """
    return cast("Json", json.loads(data))


def main(arguments: Sequence[str] | None = None) -> int:
    """Write this environment's result, or compare the results of all of them.

    Args:
        arguments: The command-line arguments, without the program's name.

    Returns:
        The exit code: 0, or 1 when the results differ.
    """
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--out", type=Path, help="write this environment's result here")
    group.add_argument(
        "--compare", type=Path, help="compare the results in this directory"
    )
    parser.add_argument(
        "environments", nargs="*", help="with --compare, the environments to compare"
    )
    options = parser.parse_args(arguments)
    sys.addaudithook(_refuse_network)
    if options.compare is not None:
        problems = compare(options.compare, options.environments)
        for problem in problems:
            sys.stderr.write(f"golden-ids: {problem}\n")
        return 1 if problems else 0
    written = {"result": build().report(), "versions": versions()}
    report = json.dumps(written, indent=2, sort_keys=True, ensure_ascii=True) + "\n"
    options.out.parent.mkdir(parents=True, exist_ok=True)
    options.out.write_text(report, encoding="ascii")
    return 0


if __name__ == "__main__":
    sys.exit(main())
