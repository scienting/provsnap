# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Bounded streaming parsers for PubChem bulk FTP files (ADR 0035, ADR 0057, ADR 0104).

Parses:
- `Compound/CURRENT-Full/SDF/Compound_<start>_<end>.sdf.gz` into `CompoundRow`
  instances matching `parse_compounds_csv` so API and bulk paths yield
  identical `pubchem.compounds` records and Merkle roots.
- `Compound/Extras/CID-Date.gz`, `CID-SMILES.gz`, `CID-InChI-Key.gz`, and
  `CID-Synonym-filtered.gz` into per-CID mappings.
- `Bioassay/Extras/bioactivities.tsv.gz` into `BioactivitySummaryRow` entries
  for `pubchem.bioactivity_summaries`.
- `Bioassay/Extras/bioassays.tsv.gz` into `BioassayCatalogRow` entries for
  offline target, gene, taxonomy, and depositor AID discovery.
- NCBI `.md5` sidecar checksum files.

Every parser streams incrementally and enforces explicit per-line and
per-record byte caps (ADR 0069) so hostile or truncated streams fail loudly
with `UpstreamError`.
"""

import datetime as dt
import hashlib
import math
import re
import zlib
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import Final, Protocol

from provsnap._core.errors import UpstreamError
from provsnap.sources.pubchem.responses import CompoundRow

__all__ = [
    "BIOACTIVITIES_TSV_URL",
    "BIOASSAYS_TSV_URL",
    "CID_DATES_URL",
    "CID_INCHIKEY_URL",
    "CID_SMILES_URL",
    "CID_SYNONYMS_URL",
    "FTP_HOST",
    "MAX_SDF_LINE_BYTES",
    "MAX_SDF_RECORD_BYTES",
    "MAX_TSV_LINE_BYTES",
    "BioactivitySummaryRow",
    "BioassayCatalogRow",
    "parse_bioactivities_tsv",
    "parse_bioassays_tsv",
    "parse_cid_dates",
    "parse_cid_inchikey",
    "parse_cid_smiles",
    "parse_cid_synonyms",
    "parse_sdf_compounds",
    "sdf_chunk_url",
    "verify_ncbi_md5",
]

FTP_HOST: Final = "https://ftp.ncbi.nlm.nih.gov"
BIOACTIVITIES_TSV_URL: Final = (
    f"{FTP_HOST}/pubchem/Bioassay/Extras/bioactivities.tsv.gz"
)
BIOASSAYS_TSV_URL: Final = f"{FTP_HOST}/pubchem/Bioassay/Extras/bioassays.tsv.gz"
CID_DATES_URL: Final = f"{FTP_HOST}/pubchem/Compound/Extras/CID-Date.gz"
CID_SMILES_URL: Final = f"{FTP_HOST}/pubchem/Compound/Extras/CID-SMILES.gz"
CID_INCHIKEY_URL: Final = f"{FTP_HOST}/pubchem/Compound/Extras/CID-InChI-Key.gz"
CID_SYNONYMS_URL: Final = f"{FTP_HOST}/pubchem/Compound/Extras/CID-Synonym-filtered.gz"

MAX_SDF_LINE_BYTES: Final = 1024 * 1024
"""Maximum length of a single SDF line in bytes (1 MiB, ADR 0069)."""

MAX_SDF_RECORD_BYTES: Final = 16 * 1024 * 1024
"""Maximum length of a single SDF record in bytes (16 MiB, ADR 0069)."""

MAX_TSV_LINE_BYTES: Final = 1024 * 1024
"""Maximum length of a single bulk tab-separated line in bytes (1 MiB, ADR 0069)."""

_GZIP_MAGIC: Final = b"\x1f\x8b"
_DECOMPRESS_CHUNK: Final = 64 * 1024
_MD5_LINE: Final = re.compile(r"^([0-9a-fA-F]{32})\s+(.+)$")
_TAG_HEADER: Final = re.compile(r"^>\s*<([^>]+)>")
_REQUIRED_BIO_COLUMNS: Final = frozenset({"AID", "SID", "CID", "Activity Outcome"})
_REQUIRED_BIOASSAY_CATALOG_COLUMNS: Final = frozenset(
    {"AID", "BioAssay Name", "Source Name"}
)
_UNIT_TO_UM: Final[dict[str, float]] = {
    "uM": 1.0,
    "um": 1.0,
    "µM": 1.0,
    "μM": 1.0,
    "MICROMOLAR": 1.0,
    "nM": 1e-3,
    "nm": 1e-3,
    "NANOMOLAR": 1e-3,
    "pM": 1e-6,
    "pm": 1e-6,
    "PICOMOLAR": 1e-6,
    "fM": 1e-9,
    "fm": 1e-9,
    "FEMTOMOLAR": 1e-9,
    "mM": 1e3,
    "mm": 1e3,
    "MILLIMOLAR": 1e3,
    "M": 1e6,
    "MOLAR": 1e6,
}


@dataclass(frozen=True, slots=True, kw_only=True)
class BioactivitySummaryRow:
    """One summary row from PubChem's bulk `bioactivities.tsv.gz` (ADR 0057)."""

    aid: str
    sid: str
    cid: str | None
    row_index: int
    activity_outcome: str | None
    activity_name: str | None
    activity_qualifier: str | None
    activity_value_um: float | None
    target_accession: str | None
    target_gene_id: str | None
    tax_id: str | None
    sid_group: str | None = None
    activity_unit: str | None = None
    pmid: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class BioassayCatalogRow:
    """One catalog record from `Bioassay/Extras/bioassays.tsv.gz` (ADR 0104)."""

    aid: str
    name: str | None
    deposit_date: dt.date | None
    modify_date: dt.date | None
    source_name: str
    source_id: str | None
    substance_type: str | None
    outcome_type: str | None
    project_category: str | None
    bioassay_group: str | None
    bioassay_types: tuple[str, ...]
    protein_accessions: tuple[str, ...]
    uniprot_ids: tuple[str, ...]
    gene_ids: tuple[str, ...]
    target_tax_ids: tuple[str, ...]
    taxonomy_ids: tuple[str, ...]
    cell_ids: tuple[str, ...]
    tested_sid_count: int | None
    active_sid_count: int | None
    tested_cid_count: int | None
    active_cid_count: int | None


def sdf_chunk_url(start_cid: int, end_cid: int) -> str:
    """Return the NCBI HTTPS URL for one 500k-compound SDF chunk.

    Args:
        start_cid: Inclusive lower CID of the chunk (e.g. `1`).
        end_cid: Inclusive upper CID of the chunk (e.g. `500000`).

    Returns:
        Canonical HTTPS URL on `ftp.ncbi.nlm.nih.gov`.
    """
    return (
        f"{FTP_HOST}/pubchem/Compound/CURRENT-Full/SDF/"
        f"Compound_{start_cid:09d}_{end_cid:09d}.sdf.gz"
    )


def verify_ncbi_md5(data: bytes, md5_text: bytes, *, filename: str) -> None:
    """Verify a downloaded bulk file against NCBI's `.md5` sidecar (ADR 0035).

    Args:
        data: Downloaded file bytes (as served).
        md5_text: Contents of the companion `.md5` file.
        filename: Expected filename recorded in the `.md5` file.

    Raises:
        UpstreamError: If the `.md5` file is malformed, names another file, or
            its digest disagrees with `data`.
    """
    try:
        decoded = md5_text.decode("ascii").strip()
    except UnicodeDecodeError:
        msg = f"NCBI MD5 file for {filename} is not valid ASCII"
        raise UpstreamError(msg) from None
    match = _MD5_LINE.fullmatch(decoded)
    if match is None:
        msg = f"NCBI MD5 file for {filename} is malformed"
        raise UpstreamError(msg)
    expected_hex = match.group(1).lower()
    listed_name = match.group(2).strip().lstrip("*")
    if listed_name != filename:
        msg = f"NCBI MD5 file names {listed_name!r}, expected {filename!r}"
        raise UpstreamError(msg)
    actual_hex = hashlib.md5(data, usedforsecurity=False).hexdigest()
    if actual_hex != expected_hex:
        msg = f"NCBI MD5 mismatch for {filename}"
        raise UpstreamError(msg)


class _Decompressor(Protocol):
    @property
    def unconsumed_tail(self) -> bytes: ...
    def decompress(self, data: bytes, /, max_length: int = ...) -> bytes: ...


def _decompress_one(decompressor: _Decompressor, data: bytes) -> Iterator[bytes]:
    out = decompressor.decompress(data, _DECOMPRESS_CHUNK)
    if out:
        yield out
    while decompressor.unconsumed_tail:
        out = decompressor.decompress(decompressor.unconsumed_tail, _DECOMPRESS_CHUNK)
        if out:
            yield out


def _iter_plain_chunks(chunks: Iterable[bytes]) -> Iterator[bytes]:
    """Yield plain bytes from raw or gzip-compressed chunks incrementally."""
    iterator = (chunk for chunk in chunks if chunk)
    first = next(iterator, b"")
    if not first:
        return
    if not first.startswith(_GZIP_MAGIC):
        yield first
        yield from iterator
        return
    decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        yield from _decompress_one(decompressor, first)
        for chunk in iterator:
            yield from _decompress_one(decompressor, chunk)
        tail = decompressor.flush()
        if tail:
            yield tail
        if not decompressor.eof:
            msg = "truncated gzip stream in PubChem bulk file"
            raise UpstreamError(msg)
    except zlib.error:
        msg = "corrupt gzip stream in PubChem bulk file"
        raise UpstreamError(msg) from None


def _iter_bounded_lines(
    chunks: Iterable[bytes], *, max_line_bytes: int, what: str
) -> Iterator[bytes]:
    """Yield lines from `chunks`, rejecting any line longer than `max_line_bytes`."""
    buf = bytearray()
    for plain in _iter_plain_chunks(chunks):
        start = 0
        length = len(plain)
        while start < length:
            nl = plain.find(b"\n", start)
            if nl == -1:
                segment = plain[start:]
                if len(buf) + len(segment) > max_line_bytes:
                    msg = (
                        f"PubChem {what} line exceeds maximum length of"
                        f" {max_line_bytes} bytes"
                    )
                    raise UpstreamError(msg)
                buf.extend(segment)
                break
            segment = plain[start : nl + 1]
            if len(buf) + len(segment) > max_line_bytes:
                msg = (
                    f"PubChem {what} line exceeds maximum length of"
                    f" {max_line_bytes} bytes"
                )
                raise UpstreamError(msg)
            buf.extend(segment)
            yield bytes(buf)
            buf.clear()
            start = nl + 1
    if buf:
        yield bytes(buf)


def _decode_sdf_line(raw_line: bytes) -> str:
    try:
        return raw_line.decode("utf-8").rstrip("\r\n")
    except UnicodeDecodeError:
        msg = "PubChem SDF stream contains invalid UTF-8"
        raise UpstreamError(msg) from None


def _update_sdf_tag_state(
    line: str, current_tag: str | None, tag_values: dict[str, list[str]]
) -> str | None:
    header = _TAG_HEADER.match(line)
    if header is not None:
        tag_name = str(header.group(1)).strip()
        tag_values.setdefault(tag_name, [])
        return tag_name
    if current_tag is not None:
        if line == "":
            return None
        tag_values[current_tag].append(line)
    return current_tag


def parse_sdf_compounds(
    chunks: Iterable[bytes],
    *,
    wanted_cids: frozenset[str] | None = None,
    max_line_bytes: int = MAX_SDF_LINE_BYTES,
    max_record_bytes: int = MAX_SDF_RECORD_BYTES,
) -> dict[str, CompoundRow]:
    """Parse PubChem bulk SDF chunks into `CompoundRow` objects (ADR 0035, ADR 0069).

    Args:
        chunks: Raw or gzipped byte chunks of a PubChem SDF file.
        wanted_cids: Optional set of canonical CID strings to keep; `None`
            keeps every compound in the stream.
        max_line_bytes: Hard cap on any single line length.
        max_record_bytes: Hard cap on any single SDF record size.

    Returns:
        Mapping from canonical CID string to `CompoundRow`.

    Raises:
        UpstreamError: If any line or record exceeds its cap, if the stream
            ends mid-record without `$$$$`, or if a required field is invalid.
    """
    rows: dict[str, CompoundRow] = {}
    record_bytes = 0
    in_record = False
    current_tag: str | None = None
    tag_values: dict[str, list[str]] = {}

    for raw_line in _iter_bounded_lines(
        chunks, max_line_bytes=max_line_bytes, what="SDF"
    ):
        record_bytes += len(raw_line)
        if record_bytes > max_record_bytes:
            msg = f"PubChem SDF record exceeds maximum size of {max_record_bytes} bytes"
            raise UpstreamError(msg)
        line = _decode_sdf_line(raw_line)

        if line == "$$$$":
            if not in_record and not tag_values:
                msg = "PubChem SDF contains an empty record before $$$$"
                raise UpstreamError(msg)
            row = _compound_from_sd_tags(tag_values)
            if wanted_cids is None or row.cid in wanted_cids:
                rows[row.cid] = row
            record_bytes = 0
            in_record = False
            current_tag = None
            tag_values = {}
            continue

        if line or in_record:
            in_record = True
        current_tag = _update_sdf_tag_state(line, current_tag, tag_values)

    if in_record or tag_values:
        msg = "PubChem SDF stream ended without $$$$ record terminator"
        raise UpstreamError(msg)

    return rows


def _tag_str(tags: dict[str, list[str]], *names: str) -> str | None:
    for name in names:
        lines = tags.get(name)
        if lines is not None and len(lines) > 0:
            text = "\n".join(lines).strip()
            if text:
                return text
    return None


def _tag_float(tags: dict[str, list[str]], *names: str) -> float | None:
    text = _tag_str(tags, *names)
    if text is None:
        return None
    try:
        value = float(text)
    except ValueError:
        msg = f"PubChem SDF tag {names[0]} is not a valid float"
        raise UpstreamError(msg) from None
    if not math.isfinite(value):
        msg = f"PubChem SDF tag {names[0]} is not finite"
        raise UpstreamError(msg)
    return value


def _tag_int(tags: dict[str, list[str]], *names: str) -> int | None:
    text = _tag_str(tags, *names)
    if text is None:
        return None
    try:
        return int(text)
    except ValueError:
        msg = f"PubChem SDF tag {names[0]} is not a valid integer"
        raise UpstreamError(msg) from None


def _compound_from_sd_tags(tags: dict[str, list[str]]) -> CompoundRow:
    cid = _tag_str(tags, "PUBCHEM_COMPOUND_CID")
    if cid is None or not cid.isdigit() or cid == "0":
        msg = "PubChem SDF record is missing a valid PUBCHEM_COMPOUND_CID"
        raise UpstreamError(msg)
    canonical_cid = str(int(cid))
    return CompoundRow(
        cid=canonical_cid,
        molecular_formula=_tag_str(tags, "PUBCHEM_MOLECULAR_FORMULA"),
        molecular_weight=_tag_str(tags, "PUBCHEM_MOLECULAR_WEIGHT"),
        smiles=_tag_str(tags, "PUBCHEM_SMILES", "PUBCHEM_OPENEYE_ISO_SMILES"),
        connectivity_smiles=_tag_str(
            tags, "PUBCHEM_CONNECTIVITY_SMILES", "PUBCHEM_OPENEYE_CAN_SMILES"
        ),
        inchi=_tag_str(tags, "PUBCHEM_IUPAC_INCHI"),
        inchikey=_tag_str(tags, "PUBCHEM_IUPAC_INCHIKEY"),
        exact_mass=_tag_str(tags, "PUBCHEM_EXACT_MASS"),
        xlogp=_tag_float(tags, "PUBCHEM_XLOGP3", "PUBCHEM_XLOGP3_AA"),
        tpsa=_tag_float(tags, "PUBCHEM_CACTVS_TPSA"),
        complexity=_tag_float(tags, "PUBCHEM_CACTVS_COMPLEXITY"),
        charge=_tag_int(tags, "PUBCHEM_TOTAL_CHARGE"),
        h_bond_donor_count=_tag_int(tags, "PUBCHEM_CACTVS_HBOND_DONOR"),
        h_bond_acceptor_count=_tag_int(tags, "PUBCHEM_CACTVS_HBOND_ACCEPTOR"),
        rotatable_bond_count=_tag_int(tags, "PUBCHEM_CACTVS_ROTATABLE_BOND"),
        heavy_atom_count=_tag_int(tags, "PUBCHEM_HEAVY_ATOM_COUNT"),
        iupac_name=_tag_str(tags, "PUBCHEM_IUPAC_NAME"),
        monoisotopic_mass=_tag_str(tags, "PUBCHEM_MONOISOTOPIC_WEIGHT"),
        isotope_atom_count=_tag_int(tags, "PUBCHEM_ISOTOPIC_ATOM_COUNT"),
        defined_atom_stereo_count=_tag_int(tags, "PUBCHEM_ATOM_DEF_STEREO_COUNT"),
        undefined_atom_stereo_count=_tag_int(tags, "PUBCHEM_ATOM_UDEF_STEREO_COUNT"),
        defined_bond_stereo_count=_tag_int(tags, "PUBCHEM_BOND_DEF_STEREO_COUNT"),
        undefined_bond_stereo_count=_tag_int(tags, "PUBCHEM_BOND_UDEF_STEREO_COUNT"),
        covalent_unit_count=_tag_int(tags, "PUBCHEM_COMPONENT_COUNT"),
        fingerprint_2d=_tag_str(tags, "PUBCHEM_CACTVS_SUBSKEYS"),
    )


def parse_cid_dates(
    chunks: Iterable[bytes],
    *,
    wanted_cids: frozenset[str] | None = None,
    max_line_bytes: int = MAX_TSV_LINE_BYTES,
) -> dict[str, dt.date]:
    """Parse PubChem `Compound/Extras/CID-Date.gz` into creation dates.

    Args:
        chunks: Raw or gzipped byte chunks of `CID-Date.gz`.
        wanted_cids: Optional set of canonical CID strings to keep.
        max_line_bytes: Hard cap on any single line length.

    Returns:
        Mapping from canonical CID string to `datetime.date`.

    Raises:
        UpstreamError: If any line is malformed or exceeds `max_line_bytes`.
    """
    dates_map: dict[str, dt.date] = {}
    for raw_line in _iter_bounded_lines(
        chunks, max_line_bytes=max_line_bytes, what="CID-Date"
    ):
        try:
            line = raw_line.decode("ascii").strip()
        except UnicodeDecodeError:
            msg = "PubChem CID-Date stream contains non-ASCII bytes"
            raise UpstreamError(msg) from None
        if not line:
            continue
        parts = line.split("\t")
        if len(parts) != 2 or not parts[0].isdigit():  # noqa: PLR2004 - two TSV columns
            msg = "PubChem CID-Date line is malformed"
            raise UpstreamError(msg)
        cid = str(int(parts[0]))
        if wanted_cids is not None and cid not in wanted_cids:
            continue
        try:
            dates_map[cid] = dt.date.fromisoformat(parts[1])
        except ValueError:
            msg = "PubChem CID-Date contains an invalid ISO date"
            raise UpstreamError(msg) from None
    return dates_map


def parse_bioactivities_tsv(
    chunks: Iterable[bytes],
    *,
    wanted_aids: frozenset[str],
    max_line_bytes: int = MAX_TSV_LINE_BYTES,
) -> list[BioactivitySummaryRow]:
    """Stream PubChem `Bioassay/Extras/bioactivities.tsv.gz` filtered to `wanted_aids`.

    Args:
        chunks: Raw or gzipped byte chunks of `bioactivities.tsv.gz`.
        wanted_aids: Canonical AID strings to retain.
        max_line_bytes: Hard cap on any single line length.

    Returns:
        List of `BioactivitySummaryRow` entries matching `wanted_aids`.

    Raises:
        UpstreamError: If the header lacks required columns, a line exceeds
            `max_line_bytes`, or a numeric field is malformed.
    """
    lines = _iter_bounded_lines(
        chunks, max_line_bytes=max_line_bytes, what="bioactivities TSV"
    )
    try:
        header_raw = next(lines)
    except StopIteration:
        msg = "PubChem bioactivities TSV is empty"
        raise UpstreamError(msg) from None
    try:
        header = header_raw.decode("utf-8").rstrip("\r\n").split("\t")
    except UnicodeDecodeError:
        msg = "PubChem bioactivities TSV header is not valid UTF-8"
        raise UpstreamError(msg) from None
    col_index = {name.strip(): idx for idx, name in enumerate(header)}
    if not col_index.keys() >= _REQUIRED_BIO_COLUMNS:
        msg = "PubChem bioactivities TSV lacks required columns"
        raise UpstreamError(msg)

    out: list[BioactivitySummaryRow] = []
    per_aid_seq: dict[str, int] = {}
    for raw_line in lines:
        row = _parse_bioactivity_tsv_row(raw_line, col_index, wanted_aids, per_aid_seq)
        if row is not None:
            out.append(row)
    return out


def _parse_bioactivity_tsv_row(
    raw_line: bytes,
    col_index: dict[str, int],
    wanted_aids: frozenset[str],
    per_aid_seq: dict[str, int],
) -> BioactivitySummaryRow | None:
    try:
        text = raw_line.decode("utf-8").rstrip("\r\n")
    except UnicodeDecodeError:
        msg = "PubChem bioactivities TSV contains invalid UTF-8"
        raise UpstreamError(msg) from None
    if not text:
        return None
    fields = text.split("\t")
    aid_raw = _tsv_cell(fields, col_index, "AID")
    if aid_raw is None or not aid_raw.isdigit():
        msg = "PubChem bioactivities TSV row has an invalid AID"
        raise UpstreamError(msg)
    aid = str(int(aid_raw))
    if aid not in wanted_aids:
        return None
    sid_raw = _tsv_cell(fields, col_index, "SID")
    if sid_raw is None or not sid_raw.isdigit():
        msg = "PubChem bioactivities TSV row has an invalid SID"
        raise UpstreamError(msg)
    cid_raw = _tsv_cell(fields, col_index, "CID")
    cid = str(int(cid_raw)) if cid_raw is not None and cid_raw.isdigit() else None
    val_raw = _tsv_cell_any(fields, col_index, "Activity Value", "Activity Value [uM]")
    raw_unit = _tsv_cell(fields, col_index, "Activity Unit")
    val = _parse_activity_value(val_raw)
    unit = raw_unit
    if unit is None and val is not None and "Activity Value [uM]" in col_index:
        unit = "uM"
    val_um = _convert_to_um(val, unit)
    idx = per_aid_seq.get(aid, 0) + 1
    per_aid_seq[aid] = idx
    return BioactivitySummaryRow(
        aid=aid,
        sid=str(int(sid_raw)),
        cid=cid,
        row_index=idx,
        activity_outcome=_tsv_cell(fields, col_index, "Activity Outcome"),
        activity_name=_tsv_cell(fields, col_index, "Activity Name"),
        activity_qualifier=_tsv_cell(fields, col_index, "Activity Qualifier"),
        activity_value_um=val_um,
        target_accession=_tsv_cell_any(
            fields, col_index, "Protein Accession", "Target Accession"
        ),
        target_gene_id=_tsv_cell_any(fields, col_index, "Gene ID", "Target GeneID"),
        tax_id=_tsv_cell_any(fields, col_index, "Target TaxID", "TaxID"),
        sid_group=_tsv_cell(fields, col_index, "SID Group"),
        activity_unit=unit,
        pmid=_tsv_cell(fields, col_index, "PMID"),
    )


def _convert_to_um(val: float | None, unit: str | None) -> float | None:
    if val is None:
        return None
    if unit is None:
        return val
    factor = _UNIT_TO_UM.get(unit)
    if factor is None:
        return None
    converted = val * factor
    return converted if math.isfinite(converted) else None


def _parse_activity_value(val_raw: str | None) -> float | None:
    if val_raw is None:
        return None
    try:
        parsed = float(val_raw)
    except ValueError:
        msg = "PubChem bioactivities TSV has a non-numeric Activity Value"
        raise UpstreamError(msg) from None
    if not math.isfinite(parsed):
        msg = "PubChem bioactivities TSV has a non-finite Activity Value"
        raise UpstreamError(msg)
    return parsed


def _tsv_cell(fields: list[str], col_index: dict[str, int], name: str) -> str | None:
    idx = col_index.get(name)
    if idx is None or idx >= len(fields):
        return None
    value = fields[idx].strip()
    return value or None


def _tsv_cell_any(
    fields: list[str], col_index: dict[str, int], *names: str
) -> str | None:
    for name in names:
        value = _tsv_cell(fields, col_index, name)
        if value is not None:
            return value
    return None


def _parse_compact_date(raw: str | None) -> dt.date | None:
    if raw is None:
        return None
    if len(raw) == 8 and raw.isdigit():  # noqa: PLR2004 - YYYYMMDD
        try:
            return dt.date(int(raw[0:4]), int(raw[4:6]), int(raw[6:8]))
        except ValueError:
            msg = f"PubChem bioassays TSV holds an invalid date: {raw!r}"
            raise UpstreamError(msg) from None
    try:
        return dt.date.fromisoformat(raw)
    except ValueError:
        msg = f"PubChem bioassays TSV holds an invalid date: {raw!r}"
        raise UpstreamError(msg) from None


def _split_tsv_list(raw: str | None) -> tuple[str, ...]:
    if raw is None:
        return ()
    parts = [p.strip() for p in re.split(r"[;|,]", raw) if p.strip()]
    return tuple(dict.fromkeys(parts))


def _opt_tsv_int(fields: list[str], col_index: dict[str, int], name: str) -> int | None:
    raw = _tsv_cell(fields, col_index, name)
    if raw is None:
        return None
    try:
        return int(raw)
    except ValueError:
        msg = f"PubChem bioassays TSV column {name} holds a non-integer value"
        raise UpstreamError(msg) from None


@dataclass(frozen=True, slots=True, kw_only=True)
class _BioassayFilters:
    aids: frozenset[str] | None
    sources: frozenset[str] | None
    uniprots: frozenset[str] | None
    gene_ids: frozenset[str] | None
    tax_ids: frozenset[str] | None


def _bioassay_matches_targets(  # noqa: PLR0913 - target filter fields
    filters: _BioassayFilters,
    *,
    protein_accs: tuple[str, ...],
    uniprots: tuple[str, ...],
    gene_ids: tuple[str, ...],
    target_tax_ids: tuple[str, ...],
    taxonomy_ids: tuple[str, ...],
) -> bool:
    if filters.uniprots is not None and not (
        filters.uniprots.intersection(uniprots)
        or filters.uniprots.intersection(protein_accs)
    ):
        return False
    if filters.gene_ids is not None and not filters.gene_ids.intersection(gene_ids):
        return False
    return filters.tax_ids is None or bool(
        filters.tax_ids.intersection(target_tax_ids)
        or filters.tax_ids.intersection(taxonomy_ids)
    )


def _parse_bioassay_catalog_row(
    raw_line: bytes,
    col_index: dict[str, int],
    filters: _BioassayFilters,
) -> BioassayCatalogRow | None:
    try:
        text = raw_line.decode("utf-8").rstrip("\r\n")
    except UnicodeDecodeError:
        msg = "PubChem bioassays TSV contains invalid UTF-8"
        raise UpstreamError(msg) from None
    if not text:
        return None
    fields = text.split("\t")
    aid_raw = _tsv_cell(fields, col_index, "AID")
    if aid_raw is None or not aid_raw.isdigit() or aid_raw == "0":
        msg = "PubChem bioassays TSV row has an invalid AID"
        raise UpstreamError(msg)
    aid = str(int(aid_raw))
    source_name = _tsv_cell(fields, col_index, "Source Name") or ""
    if (filters.aids is not None and aid not in filters.aids) or (
        filters.sources is not None and source_name not in filters.sources
    ):
        return None
    protein_accs = _split_tsv_list(_tsv_cell(fields, col_index, "Protein Accessions"))
    uniprots = _split_tsv_list(
        _tsv_cell_any(fields, col_index, "UniProts IDs", "UniProt IDs")
    )
    gene_ids = _split_tsv_list(_tsv_cell(fields, col_index, "Gene IDs"))
    target_tax_ids = _split_tsv_list(_tsv_cell(fields, col_index, "Target TaxIDs"))
    taxonomy_ids = _split_tsv_list(_tsv_cell(fields, col_index, "Taxonomy IDs"))
    if not _bioassay_matches_targets(
        filters,
        protein_accs=protein_accs,
        uniprots=uniprots,
        gene_ids=gene_ids,
        target_tax_ids=target_tax_ids,
        taxonomy_ids=taxonomy_ids,
    ):
        return None
    return BioassayCatalogRow(
        aid=aid,
        name=_tsv_cell(fields, col_index, "BioAssay Name"),
        deposit_date=_parse_compact_date(_tsv_cell(fields, col_index, "Deposit Date")),
        modify_date=_parse_compact_date(_tsv_cell(fields, col_index, "Modify Date")),
        source_name=source_name,
        source_id=_tsv_cell(fields, col_index, "Source ID"),
        substance_type=_tsv_cell(fields, col_index, "Substance Type"),
        outcome_type=_tsv_cell(fields, col_index, "Outcome Type"),
        project_category=_tsv_cell(fields, col_index, "Project Category"),
        bioassay_group=_tsv_cell(fields, col_index, "BioAssay Group"),
        bioassay_types=_split_tsv_list(_tsv_cell(fields, col_index, "BioAssay Types")),
        protein_accessions=protein_accs,
        uniprot_ids=uniprots,
        gene_ids=gene_ids,
        target_tax_ids=target_tax_ids,
        taxonomy_ids=taxonomy_ids,
        cell_ids=_split_tsv_list(_tsv_cell(fields, col_index, "Cell IDs")),
        tested_sid_count=_opt_tsv_int(fields, col_index, "Number of Tested SIDs"),
        active_sid_count=_opt_tsv_int(fields, col_index, "Number of Active SIDs"),
        tested_cid_count=_opt_tsv_int(fields, col_index, "Number of Tested CIDs"),
        active_cid_count=_opt_tsv_int(fields, col_index, "Number of Active CIDs"),
    )


def parse_bioassays_tsv(  # noqa: PLR0913 - explicit offline catalog filters
    chunks: Iterable[bytes],
    *,
    wanted_aids: frozenset[str] | None = None,
    wanted_sources: frozenset[str] | None = None,
    wanted_uniprots: frozenset[str] | None = None,
    wanted_gene_ids: frozenset[str] | None = None,
    wanted_tax_ids: frozenset[str] | None = None,
    max_line_bytes: int = MAX_TSV_LINE_BYTES,
) -> list[BioassayCatalogRow]:
    """Stream PubChem `Bioassay/Extras/bioassays.tsv.gz` with optional filters.

    Enables offline AID discovery by depositor, UniProt accession, NCBI Gene ID,
    or target NCBI Taxonomy ID before constructing an explicit
    `[source.select.assays]` recipe (ADR 0104).

    Args:
        chunks: Raw or gzipped byte chunks of `bioassays.tsv.gz`.
        wanted_aids: Optional set of canonical AID strings to retain.
        wanted_sources: Optional set of exact `Source Name` strings to retain.
        wanted_uniprots: Optional set of UniProt accessions; keeps assays whose
            `UniProts IDs` or `Protein Accessions` intersect this set.
        wanted_gene_ids: Optional set of NCBI Gene IDs to intersect with `Gene IDs`.
        wanted_tax_ids: Optional set of NCBI Taxonomy IDs to intersect with
            `Target TaxIDs` or `Taxonomy IDs`.
        max_line_bytes: Hard cap on any single line length.

    Returns:
        Matching `BioassayCatalogRow` entries in file order.

    Raises:
        UpstreamError: If the header lacks required columns, a line exceeds
            `max_line_bytes`, or a numeric/date field is malformed.
    """
    lines = _iter_bounded_lines(
        chunks, max_line_bytes=max_line_bytes, what="bioassays TSV"
    )
    try:
        header_raw = next(lines)
    except StopIteration:
        msg = "PubChem bioassays TSV is empty"
        raise UpstreamError(msg) from None
    try:
        header = header_raw.decode("utf-8").rstrip("\r\n").split("\t")
    except UnicodeDecodeError:
        msg = "PubChem bioassays TSV header is not valid UTF-8"
        raise UpstreamError(msg) from None
    col_index = {name.strip(): idx for idx, name in enumerate(header)}
    if not col_index.keys() >= _REQUIRED_BIOASSAY_CATALOG_COLUMNS:
        msg = "PubChem bioassays TSV lacks required columns"
        raise UpstreamError(msg)

    filters = _BioassayFilters(
        aids=wanted_aids,
        sources=wanted_sources,
        uniprots=wanted_uniprots,
        gene_ids=wanted_gene_ids,
        tax_ids=wanted_tax_ids,
    )
    out: list[BioassayCatalogRow] = []
    for raw_line in lines:
        row = _parse_bioassay_catalog_row(raw_line, col_index, filters)
        if row is not None:
            out.append(row)
    return out


def parse_cid_smiles(
    chunks: Iterable[bytes],
    *,
    wanted_cids: frozenset[str] | None = None,
    max_line_bytes: int = MAX_TSV_LINE_BYTES,
) -> dict[str, str]:
    """Stream PubChem `Compound/Extras/CID-SMILES.gz` into `{cid: smiles}`."""
    out: dict[str, str] = {}
    for raw_line in _iter_bounded_lines(
        chunks, max_line_bytes=max_line_bytes, what="CID-SMILES"
    ):
        try:
            line = raw_line.decode("utf-8").rstrip("\r\n")
        except UnicodeDecodeError:
            msg = "PubChem CID-SMILES stream contains invalid UTF-8"
            raise UpstreamError(msg) from None
        if not line:
            continue
        parts = line.split("\t")
        if len(parts) != 2 or not parts[0].isdigit() or parts[0] == "0":  # noqa: PLR2004
            msg = "PubChem CID-SMILES line is malformed"
            raise UpstreamError(msg)
        cid = str(int(parts[0]))
        if wanted_cids is not None and cid not in wanted_cids:
            continue
        out[cid] = parts[1].strip()
    return out


def parse_cid_inchikey(
    chunks: Iterable[bytes],
    *,
    wanted_cids: frozenset[str] | None = None,
    max_line_bytes: int = MAX_TSV_LINE_BYTES,
) -> dict[str, tuple[str, str]]:
    """Stream `Compound/Extras/CID-InChI-Key.gz` into `{cid: (inchi, inchikey)}`."""
    out: dict[str, tuple[str, str]] = {}
    for raw_line in _iter_bounded_lines(
        chunks, max_line_bytes=max_line_bytes, what="CID-InChI-Key"
    ):
        try:
            line = raw_line.decode("utf-8").rstrip("\r\n")
        except UnicodeDecodeError:
            msg = "PubChem CID-InChI-Key stream contains invalid UTF-8"
            raise UpstreamError(msg) from None
        if not line:
            continue
        parts = line.split("\t")
        if len(parts) != 3 or not parts[0].isdigit() or parts[0] == "0":  # noqa: PLR2004
            msg = "PubChem CID-InChI-Key line is malformed"
            raise UpstreamError(msg)
        cid = str(int(parts[0]))
        if wanted_cids is not None and cid not in wanted_cids:
            continue
        out[cid] = (parts[1].strip(), parts[2].strip())
    return out


def parse_cid_synonyms(
    chunks: Iterable[bytes],
    *,
    wanted_cids: frozenset[str] | None = None,
    max_per_cid: int | None = None,
    max_line_bytes: int = MAX_TSV_LINE_BYTES,
) -> dict[str, tuple[str, ...]]:
    """Stream `Compound/Extras/CID-Synonym-filtered.gz` into `{cid: (synonyms...)}`."""
    grouped: dict[str, list[str]] = {}
    for raw_line in _iter_bounded_lines(
        chunks, max_line_bytes=max_line_bytes, what="CID-Synonym"
    ):
        try:
            line = raw_line.decode("utf-8").rstrip("\r\n")
        except UnicodeDecodeError:
            msg = "PubChem CID-Synonym stream contains invalid UTF-8"
            raise UpstreamError(msg) from None
        if not line:
            continue
        parts = line.split("\t", 1)
        if len(parts) != 2 or not parts[0].isdigit() or parts[0] == "0":  # noqa: PLR2004
            msg = "PubChem CID-Synonym line is malformed"
            raise UpstreamError(msg)
        cid = str(int(parts[0]))
        if wanted_cids is not None and cid not in wanted_cids:
            continue
        syn = parts[1].strip()
        if not syn:
            continue
        bucket = grouped.setdefault(cid, [])
        if max_per_cid is None or len(bucket) < max_per_cid:
            bucket.append(syn)
    return {cid: tuple(syns) for cid, syns in grouped.items()}
