# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Pure publication-kit builders (`references.bib` and `data_availability.md`).

Produces deterministic, copy-paste-ready publication artifacts from a verified
`Lock` for `provsnap export --paper-kit`:

- `render_bibtex`: BibTeX entries for the exact snapshot, `provsnap` itself,
  and every primary source present in `lock.content.sources`.
- `render_data_availability`: Markdown Data Availability Statement containing
  the snapshot ID, licensing ID, pinned lineage, record-set table, reproduction
  command, licensing verdict, omissions, and the legal notice.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final

from provsnap._core.bundles import LEGAL_DISCLAIMER, OmissionReason
from provsnap._core.canonical import DIGEST_PREFIX, MAX_INTEGER, misuse
from provsnap._core.errors import InternalError
from provsnap._core.license_ids import is_license_id
from provsnap._core.lock import Lock
from provsnap._core.schema import RECORD_SET_NAME
from provsnap._core.selection import Source

__all__ = [
    "PaperOmission",
    "render_bibtex",
    "render_data_availability",
]

_BIBTEX_KEY_CHARS: Final = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-"
)
_VALID_OMISSION_REASONS: Final = frozenset(
    {
        "unverified",
        "redistribution_forbidden",
        "redistribution_unknown",
        "non_commercial",
        "commercial_use_unknown",
    }
)
_BIBTEX_ESCAPE: Final[Mapping[str, str]] = MappingProxyType(
    {
        "\\": r"\textbackslash{}",
        "{": r"\{",
        "}": r"\}",
        "#": r"\#",
        "%": r"\%",
        "&": r"\&",
        "$": r"\$",
        "_": r"\_",
        "~": r"\textasciitilde{}",
        "^": r"\textasciicircum{}",
    }
)
_RCSB_BIBTEX: Final = (
    "@article{berman2000pdb,\n"
    "  author  = {Berman, Helen M. and Westbrook, John and Feng, Zukang"
    " and Gilliland, Gary and Bhat, T. N. and Weissig, Helge and"
    " Shindyalov, Ilya N. and Bourne, Philip E.},\n"
    "  title   = {The Protein Data Bank},\n"
    "  journal = {Nucleic Acids Research},\n"
    "  year    = {2000},\n"
    "  volume  = {28},\n"
    "  number  = {1},\n"
    "  pages   = {235--242},\n"
    "  doi     = {10.1093/nar/28.1.235}\n"
    "}"
)
_PUBCHEM_BIBTEX: Final = (
    "@article{kim2025pubchem,\n"
    "  author  = {Kim, Sunghwan and Chen, Jie and Cheng, Tiejun and"
    " Gindulyte, Asta and He, Jia and He, Siqian and Li, Qingliang and"
    " Shoemaker, Benjamin A. and Thiessen, Paul A. and Yu, Bo and"
    " Zaslavsky, Leonid and Zhang, Jian and Bolton, Evan E.},\n"
    "  title   = {PubChem 2025 update},\n"
    "  journal = {Nucleic Acids Research},\n"
    "  year    = {2025},\n"
    "  volume  = {53},\n"
    "  number  = {D1},\n"
    "  pages   = {D1516--D1525},\n"
    "  doi     = {10.1093/nar/gkae1059}\n"
    "}"
)
_CHEMBL_BIBTEX: Final = (
    "@article{zdrazil2024chembl,\n"
    "  author  = {Zdrazil, Barbara and Felix, Eloy and Hunter, Fiona and"
    " Manners, Emma J. and Blackshaw, James and Corbett, Sybilla and"
    " de Veij, Marleen and Ioannidis, Harris and Lopez, David Mendez and"
    " Mosquera, Juan F. and Magarinos, Maria Paula and Bosc, Nicolas and"
    ' Arcila, Ricardo and Kizil{\\"o}ren, Tevfik and Gaulton, Anna and'
    " Bento, A. Patr{\\'i}cia and Adasme, Melissa F. and Monecke, Peter"
    " and Landrum, Gregory A. and Leach, Andrew R.},\n"
    "  title   = {The ChEMBL Database in 2023: a drug discovery platform"
    " spanning multiple bioactivity data types and time periods},\n"
    "  journal = {Nucleic Acids Research},\n"
    "  year    = {2024},\n"
    "  volume  = {52},\n"
    "  number  = {D1},\n"
    "  pages   = {D1180--D1192},\n"
    "  doi     = {10.1093/nar/gkad1004}\n"
    "}"
)
_KNOWN_SOURCE_CITATIONS: Final[Mapping[str, str]] = MappingProxyType(
    {
        "rcsb": _RCSB_BIBTEX,
        "pubchem": _PUBCHEM_BIBTEX,
        "chembl": _CHEMBL_BIBTEX,
    }
)


@dataclass(frozen=True, slots=True, kw_only=True)
class PaperOmission:
    """One export-gate omission group reported in `data_availability.md`.

    Attributes:
        record_set: Full record-set name (`<source>.<short>`).
        license: Validated license ID of the omitted rows.
        count: Number of omitted rows, at least 1.
        reason: Export-gate omission reason.
    """

    record_set: str
    license: str
    count: int
    reason: OmissionReason

    def __post_init__(self) -> None:
        """Validate every field of an omission summary."""
        if (
            type(self.record_set) is not str
            or RECORD_SET_NAME.fullmatch(self.record_set) is None
        ):
            msg = f"{self.record_set!r} is not a record-set name"
            raise InternalError(msg)
        if not is_license_id(self.license):
            msg = f"{self.license!r} is not a valid license ID"
            raise InternalError(msg)
        if type(self.count) is not int or not (1 <= self.count <= MAX_INTEGER):
            msg = f"count must be a positive integer, not {self.count!r}"
            raise InternalError(msg)
        if self.reason not in _VALID_OMISSION_REASONS:
            msg = f"reason must be an OmissionReason, not {self.reason!r}"
            raise InternalError(msg)


def _escape_bibtex(text: str) -> str:
    return "".join(_BIBTEX_ESCAPE.get(ch, ch) for ch in text)


def _bibtex_key(text: str) -> str:
    return "".join(ch if ch in _BIBTEX_KEY_CHARS else "_" for ch in text)


def _describe_pin(source: Source) -> str:
    parts = [f"kind={source.pin.kind}"]
    if source.pin.release is not None:
        parts.append(f"release={source.pin.release}")
    if source.pin.as_of is not None:
        parts.append(f"as_of={source.pin.as_of}")
    return ", ".join(parts)


def render_bibtex(lock: Lock) -> str:
    """Render deterministic BibTeX entries for a snapshot and its sources.

    Args:
        lock: Verified snapshot lockfile.

    Returns:
        UTF-8 BibTeX text ending with a single linefeed.

    Raises:
        InternalError: If `lock` is not a `Lock`.
    """
    if type(lock) is not Lock:
        raise misuse(lock, "a Lock")

    short_id = lock.snapshot_id.removeprefix(DIGEST_PREFIX)[:12]
    year = lock.context.created_at[:4]
    title = _escape_bibtex(f"Provsnap Snapshot: {lock.content.name}")
    version = _escape_bibtex(lock.content.version)
    tool_version = _escape_bibtex(lock.context.tool.version)
    note = _escape_bibtex(
        f"Snapshot ID: {lock.snapshot_id}; "
        f"Licensing ID: {lock.licensing_id}; "
        f"Created: {lock.context.created_at}"
    )

    entries: list[str] = [
        "\n".join(
            [
                f"@misc{{provsnap_{short_id},",
                f"  title        = {{{title}}},",
                f"  version      = {{{version}}},",
                f"  year         = {{{year}}},",
                "  howpublished = {Provsnap lockfile},",
                f"  note         = {{{note}}}",
                "}",
            ]
        ),
        "\n".join(
            [
                "@software{provsnap,",
                "  author  = {{Scienting}},",
                (
                    "  title   = {provsnap: Rebuild, verify, and cite the exact"
                    " datasets behind your scientific results},"
                ),
                f"  version = {{{tool_version}}},",
                f"  year    = {{{year}}},",
                "  url     = {https://github.com/scienting/provsnap}",
                "}",
            ]
        ),
    ]

    for source in sorted(lock.content.sources, key=lambda item: item.id):
        known = _KNOWN_SOURCE_CITATIONS.get(source.id)
        if known is not None:
            entries.append(known)
        else:
            key = _bibtex_key(f"source_{source.id}")
            src_title = _escape_bibtex(f"{source.id} dataset snapshot")
            pin_note = _escape_bibtex(f"Pinned via provsnap ({_describe_pin(source)})")
            entries.append(
                "\n".join(
                    [
                        f"@misc{{{key},",
                        f"  title = {{{src_title}}},",
                        f"  year  = {{{year}}},",
                        f"  note  = {{{pin_note}}}",
                        "}",
                    ]
                )
            )

    return "\n\n".join(entries) + "\n"


def _source_and_record_lines(lock: Lock) -> list[str]:
    lines: list[str] = []
    if lock.content.sources:
        lines.extend(["## Pinned Sources", ""])
        lines.extend(
            f"- `{source.id}` ({_describe_pin(source)})"
            for source in sorted(lock.content.sources, key=lambda item: item.id)
        )
        lines.append("")
    else:
        lines.extend(["## Derived Lineage", ""])
        lines.extend(
            f"- Parent snapshot: `{parent}`" for parent in lock.content.parents
        )
        lines.append("")

    lines.extend(
        [
            "## Record Sets",
            "",
            "| Record Set | Tier | Records | Root SHA-256 |",
            "| --- | --- | ---: | --- |",
        ]
    )
    lines.extend(
        f"| `{rs.name}` | `{rs.tier}` | {rs.records} | `{rs.root_sha256}` |"
        for rs in lock.content.record_sets
    )
    lines.append("")
    return lines


def _licensing_and_omission_lines(
    lock: Lock, checked_omissions: Sequence[PaperOmission]
) -> list[str]:
    verdict = lock.licensing.verdict
    lines: list[str] = [
        "## Licensing Summary",
        "",
        f"- Verdict: `{verdict.verdict}`",
        f"- Commercial use: `{verdict.commercial_use}`",
        f"- Share-alike: `{verdict.share_alike}`",
        f"- License registry version: `{lock.licensing.registry.version}`",
    ]
    if verdict.reason_codes:
        codes = ", ".join(f"`{code}`" for code in verdict.reason_codes)
        lines.append(f"- Reason codes: {codes}")
    lines.append("")

    if checked_omissions:
        lines.extend(
            [
                "### Omitted Rows in This Export",
                "",
                (
                    "The license export gate omitted the following rows from the "
                    "redistributed files; re-sync from upstream with the lockfile "
                    "above to obtain the full snapshot locally where permitted:"
                ),
                "",
            ]
        )
        lines.extend(
            f"- `{om.record_set}`: {om.count} row(s) under `{om.license}` ({om.reason})"
            for om in checked_omissions
        )
        lines.append("")
    return lines


def render_data_availability(
    lock: Lock,
    *,
    omissions: Sequence[PaperOmission] = (),
    lock_filename: str = "snapshot.lock",
) -> str:
    """Render a copy-paste Markdown Data Availability Statement for a snapshot.

    Args:
        lock: Verified snapshot lockfile.
        omissions: Export-gate omission groups recorded during export.
        lock_filename: Filename of the lockfile to mention in commands.

    Returns:
        UTF-8 Markdown text ending with a single linefeed.

    Raises:
        InternalError: If `lock` is not a `Lock`, an omission has the wrong
            type, or `lock_filename` is empty.
    """
    if type(lock) is not Lock:
        raise misuse(lock, "a Lock")
    if type(lock_filename) is not str or not lock_filename:
        msg = "lock_filename must be a non-empty string"
        raise InternalError(msg)

    checked_omissions: list[PaperOmission] = []
    for item in omissions:
        if type(item) is not PaperOmission:
            raise misuse(item, "a PaperOmission")
        checked_omissions.append(item)
    checked_omissions.sort(
        key=lambda item: (item.record_set, item.license, item.reason)
    )

    lines: list[str] = [
        "# Data Availability Statement",
        "",
        (
            f"The dataset `{lock.content.name}` (version `{lock.content.version}`) "
            "is pinned with a cryptographic `provsnap` lockfile "
            f"(`{lock_filename}`). "
            f"Its content digest is `{lock.snapshot_id}` and its licensing "
            f"digest is `{lock.licensing_id}`."
        ),
        "",
        "## Reproduction",
        "",
        "To reproduce and verify this exact snapshot locally:",
        "",
        "```bash",
        f"provsnap sync {lock_filename} --expect-id {lock.snapshot_id}",
        "```",
        "",
        *_source_and_record_lines(lock),
        *_licensing_and_omission_lines(lock, checked_omissions),
        "## Notice",
        "",
        LEGAL_DISCLAIMER,
        "",
    ]
    return "\n".join(lines)
