# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Pure MLCommons Croissant 1.1 JSON-LD metadata builder.

Implements the pure metadata core of `provsnap export` (ADR 0021, ADR 0027,
ADR 0030, ADR 0100):

- Maps a verified `Lock` and its exported record-set files to a deterministic
  Croissant 1.1 `sc:Dataset` JSON-LD document (`build_croissant`).
- Maps every declared schema field type (`bool`, `int`, `float64`, `string`,
  `date32`, and `list<...>`) to Schema.org / Croissant `dataType` URIs and
  `repeated` flags (`croissant_field_type`).
- Maps SPDX license identifiers to `https://spdx.org/licenses/<ID>` URLs while
  keeping `LicenseRef-` identifiers verbatim (`spdx_license_url`).
- Emits `prov:wasDerivedFrom` listing `lock.content.parents` for derived locks.
- Serializes the JSON-LD document in canonical RFC 8785 JSON form with a
  trailing linefeed (`croissant_to_bytes`).
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final

from provsnap._core.bundles import LEGAL_DISCLAIMER
from provsnap._core.canonical import (
    DIGEST_PREFIX,
    MAX_INTEGER,
    JsonValue,
    canonical_json,
    is_digest_string,
    misuse,
)
from provsnap._core.errors import InternalError
from provsnap._core.license_ids import fold_case, is_license_id
from provsnap._core.lock import Lock
from provsnap._core.schema import RECORD_SET_NAME, Schema

__all__ = [
    "CROISSANT_CONFORMS_TO",
    "CROISSANT_DATA_TYPES",
    "ENCODING_FORMATS",
    "SPDX_URL_PREFIX",
    "ExportedFile",
    "build_croissant",
    "croissant_field_type",
    "croissant_to_bytes",
    "spdx_license_url",
]

CROISSANT_CONFORMS_TO: Final = "http://mlcommons.org/croissant/1.1"
"""The Croissant 1.1 specification URI carried in `conformsTo`."""

SPDX_URL_PREFIX: Final = "https://spdx.org/licenses/"
"""Base URL for standard SPDX license identifiers in Croissant `license`."""

ENCODING_FORMATS: Final[Mapping[str, str]] = MappingProxyType(
    {
        "parquet": "application/x-parquet",
        "csv": "text/csv",
    }
)
"""MIME encoding formats for supported export distribution formats."""

CROISSANT_DATA_TYPES: Final[Mapping[str, str]] = MappingProxyType(
    {
        "bool": "sc:Boolean",
        "int": "sc:Integer",
        "float64": "sc:Float",
        "string": "sc:Text",
        "date32": "sc:Date",
    }
)
"""Mapping from provsnap scalar schema type names to Croissant `dataType` URIs."""


def _croissant_context() -> dict[str, JsonValue]:
    return {
        "@language": "en",
        "@vocab": "https://schema.org/",
        "citeAs": "cr:citeAs",
        "column": "cr:column",
        "conformsTo": "dct:conformsTo",
        "cr": "http://mlcommons.org/croissant/",
        "data": {"@id": "cr:data", "@type": "@json"},
        "dataType": {"@id": "cr:dataType", "@type": "@vocab"},
        "dct": "http://purl.org/dc/terms/",
        "equivalentProperty": "cr:equivalentProperty",
        "examples": {"@id": "cr:examples", "@type": "@json"},
        "extract": "cr:extract",
        "field": "cr:field",
        "fileObject": "cr:fileObject",
        "fileProperty": "cr:fileProperty",
        "fileSet": "cr:fileSet",
        "format": "cr:format",
        "includes": "cr:includes",
        "isLiveDataset": "cr:isLiveDataset",
        "jsonPath": "cr:jsonPath",
        "key": "cr:key",
        "md5": "cr:md5",
        "parentField": "cr:parentField",
        "path": "cr:path",
        "prov": "http://www.w3.org/ns/prov#",
        "rai": "http://mlcommons.org/croissant/RAI/",
        "recordSet": "cr:recordSet",
        "references": "cr:references",
        "regex": "cr:regex",
        "repeated": "cr:repeated",
        "replace": "cr:replace",
        "samplingRate": "cr:samplingRate",
        "sc": "https://schema.org/",
        "separator": "cr:separator",
        "source": "cr:source",
        "subField": "cr:subField",
        "transform": "cr:transform",
    }


@dataclass(frozen=True, slots=True, kw_only=True)
class ExportedFile:
    """Metadata of one exported record-set file in an export directory.

    Attributes:
        record_set: Full record-set name (`<source>.<short>`).
        filename: Relative filename inside the export directory.
        sha256: Digest string (`sha256:<64-hex>`) of the exported file bytes.
        content_size: Byte length of the exported file.
        schema: Checked `Schema` description of the record set.
        rows: Number of rows written to the exported file.
        licenses: Distinct license IDs carried by rows written to the file.
    """

    record_set: str
    filename: str
    sha256: str
    content_size: int
    schema: Schema
    rows: int
    licenses: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        """Validate every field of the exported file metadata."""
        if (
            type(self.record_set) is not str
            or RECORD_SET_NAME.fullmatch(self.record_set) is None
        ):
            msg = f"{self.record_set!r} is not a record-set name"
            raise InternalError(msg)
        if type(self.filename) is not str or not self.filename or "/" in self.filename:
            msg = f"{self.filename!r} is not a plain export filename"
            raise InternalError(msg)
        if not is_digest_string(self.sha256):
            msg = f"{self.sha256!r} is not a sha256 digest string"
            raise InternalError(msg)
        if type(self.content_size) is not int or not (
            0 <= self.content_size <= MAX_INTEGER
        ):
            msg = (
                "content_size must be a non-negative integer, not"
                f" {self.content_size!r}"
            )
            raise InternalError(msg)
        if type(self.schema) is not Schema:
            raise misuse(self.schema, "a checked Schema")
        if type(self.rows) is not int or not (0 <= self.rows <= MAX_INTEGER):
            msg = f"rows must be a non-negative integer, not {self.rows!r}"
            raise InternalError(msg)
        if type(self.licenses) is not tuple:
            raise misuse(self.licenses, "a tuple of license IDs")
        for license_id in self.licenses:
            if not is_license_id(license_id):
                msg = f"{license_id!r} is not a valid license ID"
                raise InternalError(msg)

    @property
    def hex_sha256(self) -> str:
        """Return the bare 64-character lowercase hexadecimal SHA-256 digest."""
        return self.sha256.removeprefix(DIGEST_PREFIX)


def spdx_license_url(license_id: str) -> str:
    """Convert a license ID to its Croissant `license` URL or `LicenseRef-` ID.

    Standard SPDX identifiers become `https://spdx.org/licenses/<ID>`.
    `LicenseRef-` identifiers have no SPDX URL and are returned verbatim.

    Args:
        license_id: Validated SPDX or `LicenseRef-` identifier.

    Returns:
        The URL or verbatim `LicenseRef-` identifier.

    Raises:
        InternalError: If `license_id` is not a valid license ID.
    """
    if not is_license_id(license_id):
        msg = f"{license_id!r} is not a valid license ID"
        raise InternalError(msg)
    if fold_case(license_id).startswith("licenseref-"):
        return license_id
    return f"{SPDX_URL_PREFIX}{license_id}"


def croissant_field_type(type_name: str) -> tuple[str, bool]:
    """Map a provsnap schema type name to a Croissant `(dataType, repeated)` pair.

    Args:
        type_name: One of provsnap's ten schema type names (`bool`, `int`,
            `float64`, `string`, `date32`, or `list<...>` of one of them).

    Returns:
        A `(data_type, repeated)` tuple where `data_type` is a Schema.org
        Croissant type URI and `repeated` is `True` for list types.

    Raises:
        InternalError: If `type_name` is not a supported provsnap type name.
    """
    if type(type_name) is not str:
        raise misuse(type_name, "a schema type name as a string")
    if type_name.startswith("list<") and type_name.endswith(">"):
        inner = type_name[5:-1]
        mapped = CROISSANT_DATA_TYPES.get(inner)
        if mapped is None:
            msg = f"unsupported list element type {inner!r} for Croissant"
            raise InternalError(msg)
        return mapped, True
    mapped = CROISSANT_DATA_TYPES.get(type_name)
    if mapped is None:
        msg = f"unsupported schema type {type_name!r} for Croissant"
        raise InternalError(msg)
    return mapped, False


def build_croissant(
    lock: Lock,
    exported_files: Sequence[ExportedFile],
    *,
    distribution_format: str,
) -> dict[str, JsonValue]:
    """Build a deterministic MLCommons Croissant 1.1 JSON-LD document.

    Args:
        lock: The verified snapshot lockfile.
        exported_files: Metadata for every exported record-set file.
        distribution_format: Export format, `"parquet"` or `"csv"`.

    Returns:
        A JSON-native dictionary conforming to Croissant 1.1.

    Raises:
        InternalError: If `lock` is not a `Lock`, `distribution_format` is
            unsupported, an exported file has the wrong type, or two files
            name the same record set.
    """
    if type(lock) is not Lock:
        raise misuse(lock, "a Lock")
    encoding_format = ENCODING_FORMATS.get(distribution_format)
    if encoding_format is None:
        msg = (
            f"unsupported Croissant distribution format {distribution_format!r};"
            " expected 'parquet' or 'csv'"
        )
        raise InternalError(msg)

    seen_sets: set[str] = set()
    checked: list[ExportedFile] = []
    for item in exported_files:
        if type(item) is not ExportedFile:
            raise misuse(item, "an ExportedFile")
        if item.record_set in seen_sets:
            msg = f"duplicate exported file for record set {item.record_set!r}"
            raise InternalError(msg)
        seen_sets.add(item.record_set)
        checked.append(item)
    checked.sort(key=lambda item: item.record_set)

    licenses: list[JsonValue] = list[JsonValue](
        sorted(
            {
                spdx_license_url(license_id)
                for item in checked
                for license_id in item.licenses
            }
        )
    )

    distribution: list[JsonValue] = []
    record_sets: list[JsonValue] = []
    for item in checked:
        file_id = f"file/{item.record_set}"
        distribution.append(
            {
                "@type": "cr:FileObject",
                "@id": file_id,
                "name": item.filename,
                "contentUrl": item.filename,
                "encodingFormat": encoding_format,
                "sha256": item.hex_sha256,
                "contentSize": f"{item.content_size} B",
            }
        )
        fields: list[JsonValue] = []
        for field in item.schema.fields:
            data_type, repeated = croissant_field_type(field.type_name)
            entry: dict[str, JsonValue] = {
                "@type": "cr:Field",
                "@id": f"{item.record_set}/{field.name}",
                "name": field.name,
                "dataType": data_type,
                "source": {
                    "fileObject": {"@id": file_id},
                    "extract": {"column": field.name},
                },
            }
            if repeated:
                entry["repeated"] = True
            fields.append(entry)
        record_sets.append(
            {
                "@type": "cr:RecordSet",
                "@id": item.record_set,
                "name": item.record_set,
                "key": {"@id": f"{item.record_set}/_id"},
                "field": fields,
            }
        )

    document: dict[str, JsonValue] = {
        "@context": _croissant_context(),
        "@type": "sc:Dataset",
        "conformsTo": CROISSANT_CONFORMS_TO,
        "name": lock.content.name,
        "version": lock.content.version,
        "identifier": lock.snapshot_id,
        "description": f"Provsnap snapshot {lock.snapshot_id}. {LEGAL_DISCLAIMER}",
        "citeAs": (
            f"Provsnap snapshot {lock.content.name} {lock.content.version}"
            f" ({lock.snapshot_id})."
        ),
        "datePublished": lock.context.created_at[:10],
        "isLiveDataset": False,
        "license": licenses,
        "distribution": distribution,
        "recordSet": record_sets,
    }
    if lock.content.parents:
        document["prov:wasDerivedFrom"] = list(lock.content.parents)
    return document


def croissant_to_bytes(document: Mapping[str, JsonValue]) -> bytes:
    """Serialize a Croissant 1.1 JSON-LD document as canonical JSON bytes.

    Args:
        document: The JSON-LD document returned by `build_croissant`.

    Returns:
        UTF-8 canonical JSON (RFC 8785) followed by a single linefeed.

    Raises:
        InternalError: If `document` is not a mapping.
    """
    if not isinstance(document, Mapping):
        raise misuse(document, "a Croissant JSON-LD mapping")
    return canonical_json(dict(document)) + b"\n"
