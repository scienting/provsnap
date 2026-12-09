# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Bounded streaming parsers for PubChem bulk FTP files (ADR 0035, ADR 0057, ADR 0069).

Parses:
- `Compound/CURRENT-Full/SDF/Compound_<start>_<end>.sdf.gz` into `CompoundRow`
  instances matching `parse_compounds_csv` so API and bulk paths yield
  identical `pubchem.compounds` records and Merkle roots.
- `Compound/Extras/CID-Date.gz` into creation dates per CID.
- `Bioassay/Extras/bioactivities.tsv.gz` into `BioactivitySummaryRow` entries
  for `pubchem.bioactivity_summaries`.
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
    "CID_DATES_URL",
    "FTP_HOST",
    "MAX_SDF_LINE_BYTES",
    "MAX_SDF_RECORD_BYTES",
    "MAX_TSV_LINE_BYTES",
    "BioactivitySummaryRow",
    "parse_bioactivities_tsv",
    "parse_cid_dates",
    "parse_sdf_compounds",
    "sdf_chunk_url",
    "verify_ncbi_md5",
]

FTP_HOST: Final = "https://ftp.ncbi.nlm.nih.gov"
BIOACTIVITIES_TSV_URL: Final = (
    f"{FTP_HOST}/pubchem/Bioassay/Extras/bioactivities.tsv.gz"
)
CID_DATES_URL: Final = f"{FTP_HOST}/pubchem/Compound/Extras/CID-Date.gz"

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
    val = _parse_activity_value(val_raw)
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
        activity_value_um=val,
        target_accession=_tsv_cell_any(
            fields, col_index, "Protein Accession", "Target Accession"
        ),
        target_gene_id=_tsv_cell_any(fields, col_index, "Gene ID", "Target GeneID"),
        tax_id=_tsv_cell_any(fields, col_index, "Target TaxID", "TaxID"),
    )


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
