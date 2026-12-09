# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Build the golden lock a second time, with the independent verifier alone.

`golden.builder` builds the golden lock through provsnap's pure core. This
module builds it again from the same fixtures through `oracle.lockv1`,
which was written from the lock-v1 specification without reading provsnap,
and the standard library. It imports nothing of provsnap. Where lock-v1
states a rule, the verifier's function for that rule computes the value.
This module only walks the fixtures, in provsnap's spellings of the recipe
and the registry, and makes the planner's choices that
`tests/golden/fixtures/README.md` records, exactly as the first builder
does. A `pubchem` selection goes by its parts, through the verifier's
functions for the `pubchem` rules of "Options of the Built-in Sources" in the
lock specification. They normalize it, check it against PubChem's list of
headings, find what the parts select, and account for each part. So equal
IDs show that two implementations of lock-v1 reach the same lock from the
same recorded inputs.
"""

import json
import re
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import cast

from oracle.lockv1 import (
    Number,
    PubChemRequest,
    account_pubchem,
    check_id_file,
    check_schema,
    check_selection_parts,
    check_window,
    closed,
    content_sha256,
    data_root,
    digest,
    interval,
    jcs,
    license_root,
    licensing_id,
    normalize_ids,
    outcome,
    passes_query_sources,
    payload_text,
    pubchem_headings_read,
    pubchem_selected,
    pubchem_selection,
    query_key,
    query_names,
    query_public_year,
    query_sources,
    query_standard_values,
    rcsb_selection,
    read_lock,
    read_recipe_file,
    read_toml_1_0,
    recipe_query_text,
    record_object,
    record_sha256,
    resolve_pin,
    sequence_bytes,
    sequence_sha256,
    snapshot_id,
    source_order,
    text_from_file,
    verdict,
)
from oracle.lockv1 import account_selection as oracle_account_selection
from oracle.lockv1 import assign_license as oracle_assign_license
from oracle.lockv1.lock import STANDARD_FIELDS
from oracle.lockv1.records import Schema

FIXTURES = Path(__file__).resolve().parent / "fixtures"
"""The recorded inputs of the golden lock."""

type Json = dict[str, object]

ANNOTATIONS = "pubchem.annotations"
"""The record set whose licenses a label of a `pubchem` selection names."""

_ID_SEPARATOR = re.compile("[ \t\n\r\x0c\x0b]+")
_NUMBER_TYPES = frozenset({"int", "float64"})
_DEFAULTS: Json = {"nullable": True, "hashed": True, "role": None}


def _read(path: Path) -> Json:
    return cast("Json", json.loads(path.read_text(encoding="utf-8")))


class Fixtures:
    """The recorded inputs, read from their directory, as the verifier takes them."""

    def __init__(self, root: Path) -> None:
        """Read the JSON fixtures of a directory.

        Args:
            root: The fixtures directory.
        """
        self.root = root
        self.plan = _read(root / "plan.json")
        self.releases = _read(root / "releases.json")
        self.upstream = _read(root / "upstream.json")

    def batches(self, record_set: str) -> list[Json]:
        """Read every recorded batch of a record set, in the order of their names.

        Args:
            record_set: The record set's name.

        Returns:
            Each recorded line.
        """
        lines: list[Json] = []
        for path in sorted((self.root / "records").glob(f"{record_set}.*.jsonl")):
            text = path.read_text(encoding="utf-8")
            lines += [cast("Json", json.loads(line)) for line in text.splitlines()]
        return lines

    def description(self, record_set: str) -> Json:
        """Read a record set's schema description.

        Args:
            record_set: The record set's name.

        Returns:
            The description.
        """
        return _read(self.root / "schemas" / f"{record_set}.json")

    def record_set(self, name: str) -> Json:
        """Read the planner's choices for a record set.

        Args:
            name: The record set's name.

        Returns:
            The choices.
        """
        return cast("Json", cast("Json", self.plan["record_sets"])[name])

    def artifact(self, name: str) -> bytes:
        """Read a recorded artifact.

        Args:
            name: Its filename.

        Returns:
            Its bytes.
        """
        return (self.root / "artifacts" / name).read_bytes()


def build(root: Path = FIXTURES) -> dict[str, str]:
    """Build the golden lock with the verifier, and read it back with its reader.

    Args:
        root: The fixtures directory.

    Returns:
        The canonical text of `content` and of `licensing`, and both IDs.
    """
    fixtures = Fixtures(root)
    recipe_file = (root / "recipe.toml").read_bytes()
    identity = read_recipe_file(recipe_file)
    document = read_toml_1_0(text_from_file(recipe_file))
    tables = {
        str(table["id"]): table for table in cast("list[Json]", document["source"])
    }
    registry_file = (root / "registry.toml").read_bytes()
    registry = read_toml_1_0(text_from_file(registry_file))
    rules = cast("dict[str, Json]", registry["rules"]).values()
    labels = {
        "version": registry["version"],
        "sha256": digest(registry_file),
        "annotation_license_ids": [
            rule["license"] for rule in rules if rule["record_set"] == ANNOTATIONS
        ],
    }
    sources: list[Json] = []
    artifacts: dict[tuple[str, str], str] = {}
    entries: list[tuple[Json, Json]] = []
    for source_id in source_order(list(tables)):
        entry, record_sets = _source(
            fixtures, source_id, tables[source_id], (registry, labels)
        )
        sources.append(entry)
        for name, (schema, lines) in record_sets.items():
            plan = fixtures.record_set(name)
            digests = []
            for artifact in cast("list[str]", plan["artifacts"]):
                artifacts[source_id, artifact] = content_sha256(
                    fixtures.artifact(artifact)
                )
                digests.append(artifacts[source_id, artifact])
            entries.append(
                _record_set(fixtures, registry, name, (schema, lines), digests)
            )
    entries.sort(key=lambda pair: str(pair[0]["name"]).encode())
    content: Json = {
        "name": identity["name"],
        "version": identity["version"],
        "parents": [],
        "sources": sources,
        "artifacts": [
            {"source": source_id, "name": name, "content_sha256": found}
            for (source_id, name), found in sorted(
                artifacts.items(),
                key=lambda item: (item[0][0].encode(), item[0][1].encode()),
            )
        ],
        "record_sets": [entry for entry, _ in entries],
    }
    license_ids = [
        license_id
        for _, entry in entries
        for license_id in cast("dict[str, int]", entry["licenses"])
    ]
    licenses = cast("Mapping[str, Mapping[str, str]]", registry["licenses"])
    pairs = cast("list[list[str]]", registry["share_alike_compatible"])
    licensing: Json = {
        "registry": {"version": registry["version"], "sha256": digest(registry_file)},
        "record_sets": [entry for _, entry in entries],
        "verdict": verdict(license_ids, licenses, pairs),
    }
    lock = {
        "lock_version": 1,
        "snapshot_id": snapshot_id(content),
        "licensing_id": licensing_id(licensing),
        "content": content,
        "licensing": licensing,
        "context": fixtures.plan["context"],
    }
    parsed = read_lock((json.dumps(lock, indent=2, ensure_ascii=False) + "\n").encode())
    return {
        "snapshot_id": snapshot_id(parsed["content"]),
        "licensing_id": licensing_id(parsed["licensing"]),
        "content": jcs(parsed["content"]).decode(),
        "licensing": jcs(parsed["licensing"]).decode(),
    }


def _source(
    fixtures: Fixtures, source_id: str, table: Json, registry: tuple[Json, Json]
) -> tuple[Json, dict[str, tuple[Schema, list[Json]]]]:
    # One source of the recipe, normalized, and the records it selects.
    select = cast("Json", table.get("select", {}))
    if source_id != "pubchem":
        stated = {
            "ids": "ids" in select or "ids_file" in select,
            "window": "public" in select,
            "record_sets": "record_sets" in select,
            "files": bool(select.get("files")),
            "headings": bool(select.get("headings")),
            "queries": "query" in select,
        }
        check_selection_parts(
            source_id, [part for part, given in stated.items() if given]
        )
    window = None
    if "public" in select:
        bounds = cast("Json", select["public"])
        window = {
            name: None if bounds.get(name) is None else str(bounds[name])
            for name in ("since", "before")
        }
        check_window(window["since"], window["before"])
    as_of = table.get("as_of")
    releases = cast("list[Mapping[str, str]] | None", fixtures.releases[source_id])
    pin = resolve_pin(
        None if as_of is None else str(as_of),
        cast("str | None", table.get("release")),
        releases,
    )
    if source_id == "chembl":
        return _query_source(fixtures, select, pin, window)
    if source_id == "pubchem":
        return _pubchem_source(fixtures, select, pin, window, registry)
    tokens = _tokens(fixtures, select)
    ids = None if tokens is None else normalize_ids(source_id, tokens)
    part = rcsb_selection(
        cast("list[str] | None", select.get("record_sets")),
        cast("list[str] | None", select.get("files")),
    )
    answers = _answers(fixtures, source_id, cast("Json", fixtures.upstream[source_id]))
    accounting = oracle_account_selection(ids or [], answers, window)
    selected = set(cast("list[str]", accounting["selected"]))
    record_sets = _record_sets(
        fixtures, source_id, part, lambda _, line: line["unit"] in selected
    )
    entry = {
        "id": source_id,
        "pin": pin,
        "select": {
            "ids": ids,
            "missing": accounting["missing"],
            "record_sets": part["record_sets"],
            "window": _window(
                window,
                pin,
                accounting["excluded"],
                accession=_accession(fixtures, source_id),
            ),
            "options": part["options"],
        },
    }
    return entry, record_sets


def _tokens(fixtures: Fixtures, table: Json) -> list[str] | None:
    # The ID tokens of a table, in the recipe or in an ID file, or `None`.
    if "ids" in table:
        return cast("list[str]", table["ids"])
    if "ids_file" in table:
        text = check_id_file((fixtures.root / str(table["ids_file"])).read_bytes())
        return [token for token in _ID_SEPARATOR.split(text) if token]
    return None


def _answers(
    fixtures: Fixtures, source_id: str, statuses: Json
) -> dict[str, Mapping[str, object]]:
    # What upstream answered for each unit, with the public date of a
    # returned unit's record in the unit record set (fixtures README).
    units = {
        str(line["unit"]): cast("Json", line["record"])
        for line in fixtures.batches(_unit_set(fixtures, source_id))
    }
    answers: dict[str, Mapping[str, object]] = {}
    for unit, status in statuses.items():
        answer: Json = {"status": status}
        if status == "returned":
            record = units[unit]
            answer["_public_on"] = record["_public_on"]
            answer["_public_precision"] = record["_public_precision"]
        answers[unit] = answer
    return answers


def _unit_set(fixtures: Fixtures, source_id: str) -> str:
    return f"{source_id}.{cast('Json', fixtures.plan['units'])[source_id]}"


def _accession(fixtures: Fixtures, source_id: str) -> bool:
    # Whether the public date of the unit record set is an accession date.
    description = fixtures.description(_unit_set(fixtures, source_id))
    fields = cast("list[Json]", description["fields"])
    public_on = next(field for field in fields if field["name"] == "_public_on")
    return public_on["accession"] is True


def _record_sets(
    fixtures: Fixtures,
    source_id: str,
    part: Json,
    keep: Callable[[str, Json], bool],
) -> dict[str, tuple[Schema, list[Json]]]:
    # Each requested record set's schema, and the recorded lines it keeps.
    record_sets = {}
    for short in cast("list[str]", part["record_sets"]):
        name = f"{source_id}.{short}"
        lines = [line for line in fixtures.batches(name) if keep(short, line)]
        record_sets[name] = (check_schema(fixtures.description(name)), lines)
    return record_sets


def _pubchem_source(
    fixtures: Fixtures,
    select: Json,
    pin: Mapping[str, object],
    window: Mapping[str, str | None] | None,
    registry: tuple[Json, Json],
) -> tuple[Json, dict[str, tuple[Schema, list[Json]]]]:
    # A `pubchem` source by its parts, as `golden.builder` builds it (fixtures
    # README): each heading entry checked against PubChem's list of headings,
    # the named compounds accounted for first, the annotations, links, and
    # linked compounds that the parts select, and then each part's accounting.
    upstream = cast("Json", fixtures.upstream["pubchem"])
    listed = cast("list[Mapping[str, str]]", upstream["headings"])
    parsed, labels = registry
    table = cast("list[Mapping[str, str]]", upstream["sources"])
    part = pubchem_selection(_pubchem_parts(fixtures, select, window), labels, table)
    options = dict(cast("Json", part["options"]))
    pubchem_headings_read(options, listed)
    ids = cast("list[str] | None", part["ids"])
    answers = _answers(fixtures, "pubchem", cast("Json", upstream["compounds"]))
    named = oracle_account_selection(ids or [], answers, window)
    chosen = pubchem_selected(
        options,
        None if options["compounds"] is None else cast("list[str]", named["selected"]),
        _annotations(fixtures, parsed),
        listed,
        table,
    )
    headings = cast("Json | None", options["headings"])
    assays = cast("Json | None", options["assays"])
    no_filter: dict[str, list[str] | None] = {"exclude": None, "include": None}
    request = PubChemRequest(
        ids,
        window,
        cast("list[str] | None", chosen["linked_compounds"]),
        None if assays is None else cast("list[str]", assays["requested"]),
        no_filter
        if assays is None
        else cast("dict[str, list[str] | None]", assays["sources"]),
    )
    assay_answers = cast("dict[str, Mapping[str, object]]", upstream["assays"])
    found = account_pubchem(request, {"compounds": answers, "assays": assay_answers})
    linked = cast("Json | None", found["headings"])
    if headings is not None:
        missing = [] if linked is None else linked["missing"]
        options["headings"] = {**headings, "missing": missing}
    read = cast("Json | None", found["assays"])
    if assays is not None and read is not None:
        options["assays"] = {
            "entries": read["entries"],
            "sources": assays["sources"],
            "missing": read["missing"],
        }
    accounting = cast("Json | None", found["select"])
    kept = {
        "compounds": {
            *cast("list[str]", [] if accounting is None else accounting["selected"]),
            *cast("list[str]", [] if linked is None else linked["selected"]),
        },
        "annotations": {
            (item["heading"], item["heading_type"], item["anid"])
            for item in cast("list[Json]", chosen["annotations"])
        },
        "annotation_compound_links": {
            (item["anid"], item["cid"]) for item in cast("list[Json]", chosen["links"])
        },
        "bioactivities": {
            entry["aid"]
            for entry in cast("list[Json]", [] if read is None else read["entries"])
        },
    }
    record_sets = _record_sets(
        fixtures,
        "pubchem",
        part,
        lambda short, line: _pubchem_key(short, line) in kept[short],
    )
    entry = {
        "id": "pubchem",
        "pin": pin,
        "select": {
            "ids": ids,
            "missing": [] if accounting is None else accounting["missing"],
            "record_sets": part["record_sets"],
            "window": _window(
                window,
                pin,
                None if accounting is None else accounting["excluded"],
                accession=_accession(fixtures, "pubchem"),
            ),
            "options": options,
        },
    }
    return entry, record_sets


def _pubchem_parts(
    fixtures: Fixtures, select: Json, window: Mapping[str, str | None] | None
) -> Json:
    # The parts of a `pubchem` selection, by the verifier's names for them, from
    # provsnap's spelling of the recipe: a heading alone is the entry of that
    # heading, and the compounds and the assays are tables of their own.
    compounds = cast("Json", select.get("compounds", {}))
    assays = cast("Json", select.get("assays", {}))
    return {
        "headings": _entries(select.get("headings")),
        "linked_compounds": select.get("linked_compounds"),
        "record_sets": select.get("record_sets"),
        "ids": _tokens(fixtures, compounds),
        "compound_headings": _entries(compounds.get("headings")),
        "all_headings": compounds.get("all_headings"),
        "assays": _tokens(fixtures, assays),
        "assay_sources": assays.get("sources"),
        "window": window,
    }


def _entries(value: object) -> list[object] | None:
    if value is None:
        return None
    return [
        {"heading": item} if isinstance(item, str) else item
        for item in cast("list[object]", value)
    ]


def _annotations(fixtures: Fixtures, registry: Json) -> list[Json]:
    # Every annotation that upstream holds, with the license that the
    # registry's rules give it, the compounds that its links name, and
    # what its copies are compared by (fixtures README).
    upstream = cast("Json", fixtures.upstream["pubchem"])
    table = cast("list[Mapping[str, str]]", upstream["sources"])
    plan = fixtures.record_set(ANNOTATIONS)
    schema = check_schema(fixtures.description(ANNOTATIONS))
    links: dict[object, list[str]] = {}
    for line in fixtures.batches("pubchem.annotation_compound_links"):
        link = cast("Json", line["link"])
        links.setdefault(link["anid"], []).append(str(link["cid"]))
    columns, rules = _rules(registry, ANNOTATIONS)
    annotations = []
    for line in fixtures.batches("pubchem.annotations"):
        annotation = cast("Json", line["annotation"])
        dsn = _annotation_dsn(str(annotation["source_name"]), table)
        keys = _license_keys(line, dsn)
        annotations.append(
            annotation
            | {
                "license": oracle_assign_license(columns, rules, keys),
                "cids": links.get(annotation["anid"], []),
                "hashed": _hashed(fixtures, plan, schema, line),
                "license_keys": keys,
            }
        )
    return annotations


def _annotation_dsn(name: str, table: Sequence[Mapping[str, str]]) -> str | None:
    # The DSN of the one source to which the source table gives a display
    # name, by "Options of the Built-in Sources" in the lock specification.
    # An empty name, a name of no source, and a name of two give none.
    found = {row["dsn"] for row in table if name and row["name"] == name}
    return found.pop() if len(found) == 1 else None


def _license_keys(line: Json, dsn: str | None) -> list[Json]:
    # Each license key names the source by its DSN, or null; the fixtures
    # write each key by hand, as the value to expect.
    written = cast("list[Json]", line["keys"])
    keys = [key | {"source_name": dsn} for key in written]
    if keys != written:
        msg = f"the license keys of {line['annotation']} name another DSN"
        raise ValueError(msg)
    return keys


def _hashed(fixtures: Fixtures, plan: Json, schema: Schema, line: Json) -> Json:
    # The record object of an annotation's record without its `_id`: each
    # hashed value as "The Mapping" in the lock specification maps it.
    record = _planned(fixtures, plan, schema, cast("Json", line["record"]))
    source = {
        column: _number_text(field.type_name, record[column])
        for column, field in schema.fields.items()
    }
    mapped = record_object(schema, source)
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


def _window(
    window: Mapping[str, str | None] | None,
    pin: Mapping[str, object],
    excluded: object,
    *,
    accession: bool,
) -> Json | None:
    # The window object of a selection, with its `closed`.
    if window is None:
        return None
    as_of = pin["as_of"]
    flag = closed(
        str(pin["kind"]),
        None if as_of is None else str(as_of),
        accession=accession,
        before=window["before"],
    )
    return {
        "role": "date.public",
        "since": window["since"],
        "before": window["before"],
        "closed": flag,
        "excluded": excluded,
    }


def _query_source(
    fixtures: Fixtures,
    select: Json,
    pin: Mapping[str, object],
    window: Mapping[str, str | None] | None,
) -> tuple[Json, dict[str, tuple[Schema, list[Json]]]]:
    # A ChEMBL source from its query declarations, and its rows.
    declared = cast("list[Json]", select["query"])
    names = query_names([str(query["name"]) for query in declared])
    recorded: dict[str, Json] = {}
    record_sets: dict[str, tuple[Schema, list[Json]]] = {}
    excluded = {"imprecise": 0, "undated": 0}
    for query in declared:
        path = query.get("sql_file")
        sql = recipe_query_text(
            cast("str | None", query.get("sql")),
            None if path is None else (fixtures.root / str(path)).read_bytes(),
        )
        columns = [
            _DEFAULTS | dict(column) for column in cast("list[Json]", query["columns"])
        ]
        schema = check_schema({"fields": [*columns, *STANDARD_FIELDS]})
        name = str(query["name"])
        recorded[name] = {
            "name": name,
            "sql": sql,
            "id_prefix": query["id_prefix"],
            "key": query_key(cast("list[str]", query["key"]), columns),
            "public_year": query_public_year(
                cast("str | None", query.get("public_year")), columns
            ),
            "columns": sorted(columns, key=lambda column: str(column["name"]).encode()),
        } | query_sources(
            cast("str | None", query.get("source_column")),
            query.get("sources"),
            columns,
            cast("list[str]", cast("Json", fixtures.upstream["chembl"])["src_ids"]),
        )
        kept = []
        for line in fixtures.batches(f"chembl.{name}"):
            row = cast("Json", line["record"])
            typed = {
                str(c["name"]): _number_text(str(c["type"]), row[str(c["name"])])
                for c in columns
            }
            if not passes_query_sources(recorded[name], typed):
                # Dropped by the source filter: no candidate of the window.
                continue
            standard = query_standard_values(recorded[name], typed)
            found = "pass"
            if window is not None:
                span = interval(standard["_public_on"], standard["_public_precision"])
                found = outcome(span, window["since"], window["before"])
                if found in excluded:
                    excluded[found] += 1
            if found == "pass":
                kept.append(line | {"record": row | standard})
        record_sets[f"chembl.{name}"] = (schema, kept)
    entry = {
        "id": "chembl",
        "pin": pin,
        "select": {
            "ids": None,
            "missing": [],
            "record_sets": names,
            "window": _window(window, pin, excluded, accession=False),
            "options": {"queries": [recorded[name] for name in names]},
        },
    }
    return entry, record_sets


def _number_text(type_name: str, value: object) -> object:
    # A string in a numeric column is the source's number text, which
    # the verifier takes as a Number; a list's elements likewise.
    if isinstance(value, list):
        return [
            _number_text(type_name.removeprefix("list<").removesuffix(">"), item)
            for item in value
        ]
    if isinstance(value, str) and type_name in _NUMBER_TYPES:
        return Number(value)
    return value


def _record_set(
    fixtures: Fixtures,
    registry: Json,
    name: str,
    selected: tuple[Schema, Sequence[Json]],
    digests: Sequence[str],
) -> tuple[Json, Json]:
    # One record set's entries in content and in licensing.
    schema, lines = selected
    plan = fixtures.record_set(name)
    columns, rules = _rules(registry, name)
    rows = []
    for line in lines:
        record = _planned(fixtures, plan, schema, cast("Json", line["record"]))
        source = {
            column: _number_text(field.type_name, record[column])
            for column, field in schema.fields.items()
        }
        keys = cast("list[Mapping[str, object]]", line["keys"])
        rows.append(
            {
                "_id": record["_id"],
                "_record_sha256": record_sha256(schema, source),
                "_license": oracle_assign_license(columns, rules, keys),
            }
        )
    counts = Counter(str(row["_license"]) for row in rows)
    entry: Json = {
        "name": name,
        "tier": plan["tier"],
        "records": len(rows),
        "schema_sha256": schema.sha256,
        "root_sha256": data_root(rows),
        "inputs": plan["inputs"],
        "derived_from": [
            {"kind": "artifact", "digest": found} for found in sorted(digests)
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
        "license_root_sha256": license_root(rows),
        "licenses": dict(sorted(counts.items())),
    }
    return entry, licensing


def _rules(registry: Json, record_set: str) -> tuple[list[str], list[Json]]:
    # A record set's key columns and rules, from provsnap's registry format:
    # text in match, and null for each column that null names.
    record_sets = cast("dict[str, dict[str, list[str]]]", registry["record_sets"])
    columns = list(record_sets[record_set]["columns"])
    rules: list[Json] = []
    for rule_id, rule in cast("dict[str, Json]", registry["rules"]).items():
        if rule["record_set"] == record_set:
            key = dict(cast("Json", rule["match"])) | dict.fromkeys(
                cast("list[str]", rule.get("null", []))
            )
            rules.append({"id": rule_id, "key": key, "license": rule["license"]})
    return columns, rules


def _planned(fixtures: Fixtures, plan: Json, schema: Schema, record: Json) -> Json:
    # The values that the planner computes for a record, as `golden.builder`
    # computes them (fixtures README), through the verifier.
    record = dict(record)
    for column in cast("list[str]", plan.get("payloads", [])):
        record[column] = payload_text(str(record[column]))
    for name, field in schema.fields.items():
        if field.role == "structure.file":
            record[name] = content_sha256(
                fixtures.artifact(str(record[str(plan["described_files"])]))
            )
        elif field.role == "sequence.digest":
            record[name] = sequence_sha256(str(record["sequence"]))
            record["length"] = len(sequence_bytes(str(record["sequence"])))
    return record
