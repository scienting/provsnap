# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The commands of the command-line tool.

`register` adds them to the application and to its `store` group, which
`provsnap.cli.app` hands it. Each command's callback parses nothing beyond
its arguments, and returns an `Invocation` whose work runs the engine's
coroutine through the bridge, `run_blocking`, so that a Ctrl-C cancels the
run (ADR 0009). Every setting comes from the environment that the tool
passes the work, never from an option's environment variable.

- `lock RECIPE` writes the lock, by default to `snapshot.lock` in the
  working directory, and prints the snapshot ID, the output file, the
  license verdict with its reason codes, and each healed blob. It exits 0
  whatever the verdict. `--max-requests HOST=COUNT`, repeatable, and
  `--max-bytes BYTES` set the run's ceilings. While provsnap's default
  contact is in use, it asks the user for their own.
- `verify LOCK` prints one line for each item, `ok`, `absent`, or
  `mismatch`, also when it fails; `--expect-id ID` names the snapshot ID
  that the lock must have.
- `licenses LOCK` inspects the lock's `licensing` section without opening the
  store, printing the verdict, reason codes, per-record-set license counts,
  and legal disclaimer.
- `bundle`, `sync`, `diff`, `derive`, and `export` manage portable bundles,
  upstream rebuilds, diffs, deterministic derivations, and license-gated
  exports.
- `gc` removes the blobs that no snapshot references and the temporaries,
  once each is older than `--grace-days` days.
- `store rebuild` rebuilds the catalog from the store's files, and prints
  each entry it skipped, escaped as every printed string is.

`lock` and `verify` print the store lock's notice when they must wait for
another provsnap process; `gc` and `store rebuild` never wait, and fail with
`store.locked`, exit 7, while a run holds the store.
"""

from collections.abc import Mapping, Sequence
from datetime import timedelta
from pathlib import Path
from typing import Annotated, Final

import typer

from provsnap._core.errors import UsageError
from provsnap._core.inspecting import (
    InspectReport,
    render_ascii_flow,
    render_mermaid_flow,
    report_to_json,
)
from provsnap._engine.api import (
    BundleResult,
    DeriveTransform,
    DiffReport,
    ExportResult,
    LicenseReport,
    LockResult,
    RecordSetDiffReport,
    SyncResult,
    VerifyReport,
    bundle_run,
    derive_run,
    diff_run,
    export_run,
    gc_run,
    inspect_run,
    licenses_run,
    lock_run,
    rebuild_run,
    report_of,
    sync_result_of,
    sync_run,
    verify_run,
)
from provsnap._engine.bridge import run_blocking
from provsnap._engine.locking import DEFAULT_OUTPUT
from provsnap._engine.settings import read_settings
from provsnap._engine.upkeep import GRACE_PERIOD
from provsnap._store.maintenance import Collected, Rebuilt
from provsnap.cli.output import (
    JSON_HELP,
    Invocation,
    JsonValue,
    Output,
    contact_notice,
    waiting_notice,
)

__all__ = ["register"]

_CEILING_SEPARATOR = "="


def register(app: typer.Typer, store: typer.Typer) -> None:
    """Register the commands on the application and on its `store` group.

    Args:
        app: The application, which takes `lock`, `verify`, `licenses`,
            `bundle`, `sync`, `diff`, `derive`, `export`, and `gc`.
        store: The `store` group, which takes `rebuild`.
    """
    app.command(name="lock")(lock)
    app.command(name="verify")(verify)
    app.command(name="licenses")(licenses)
    app.command(name="bundle")(bundle)
    app.command(name="sync")(sync)
    app.command(name="diff")(diff)
    app.command(name="derive")(derive)
    app.command(name="export")(export)
    app.command(name="inspect")(inspect)
    app.command(name="gc")(gc)
    store.command(name="rebuild")(rebuild)


def lock(
    recipe: Annotated[
        Path, typer.Argument(help="The recipe to lock.", show_default=False)
    ],
    *,
    output: Annotated[
        Path | None,
        typer.Option(
            "--output",
            help=f"Write the lock here, in place of {DEFAULT_OUTPUT} in the working"
            " directory.",
            show_default=False,
        ),
    ] = None,
    max_requests: Annotated[
        list[str] | None,
        typer.Option(
            "--max-requests",
            metavar="HOST=COUNT",
            help="Set the most requests that the run sends to a host, named as its"
            " adapter declares it, such as https://example.org; repeatable.",
            show_default=False,
        ),
    ] = None,
    max_bytes: Annotated[
        int | None,
        typer.Option(
            "--max-bytes",
            metavar="BYTES",
            help="Set the most bytes that each adapter's plan may declare for its"
            " files.",
            show_default=False,
        ),
    ] = None,
    json: Annotated[bool, typer.Option("--json", help=JSON_HELP)] = False,
) -> Invocation:
    """Lock a recipe: write its lock, and store its snapshot."""

    def work(out: Output, environ: Mapping[str, str]) -> None:
        settings = read_settings(environ)
        ceilings = request_ceilings(max_requests or ())
        contact_notice(out, settings)
        result = run_blocking(
            lambda: lock_run(
                recipe,
                environ=environ,
                output=output,
                max_requests=ceilings or None,
                max_bytes=max_bytes,
                notice=waiting_notice(out),
            )
        )
        out.result(lock_lines(result), lock_data(result))

    return Invocation(command="lock", json=json, work=work)


def verify(
    lock: Annotated[
        Path, typer.Argument(help="The lock to verify.", show_default=False)
    ],
    *,
    expect_id: Annotated[
        str | None,
        typer.Option(
            "--expect-id",
            metavar="ID",
            help="Fail unless the lock's snapshot ID is this one.",
            show_default=False,
        ),
    ] = None,
    json: Annotated[bool, typer.Option("--json", help=JSON_HELP)] = False,
) -> Invocation:
    """Verify a lock against the local store."""

    def work(out: Output, environ: Mapping[str, str]) -> None:
        try:
            report = run_blocking(
                lambda: verify_run(
                    lock,
                    environ=environ,
                    expect_id=expect_id,
                    notice=waiting_notice(out),
                )
            )
        except Exception as error:
            failed = report_of(error)
            if failed is not None:
                out.result(report_lines(failed), report_data(failed))
            raise
        out.result(report_lines(report), report_data(report))

    return Invocation(command="verify", json=json, work=work)


def licenses(
    lock: Annotated[
        Path, typer.Argument(help="The lock to inspect.", show_default=False)
    ],
    *,
    json: Annotated[bool, typer.Option("--json", help=JSON_HELP)] = False,
) -> Invocation:
    """Summarize the licenses, verdict, and obligations recorded in a lock."""

    def work(out: Output, environ: Mapping[str, str]) -> None:
        del environ
        report = run_blocking(lambda: licenses_run(lock))
        out.result(licenses_lines(report), licenses_data(report))

    return Invocation(command="licenses", json=json, work=work)


def bundle(
    lock: Annotated[
        Path, typer.Argument(help="The lock to bundle.", show_default=False)
    ],
    output: Annotated[
        Path, typer.Argument(help="Write the bundle zip here.", show_default=False)
    ],
    *,
    allow_noncommercial: Annotated[
        bool,
        typer.Option(
            "--allow-noncommercial",
            help="Include records whose license restricts commercial use.",
        ),
    ] = False,
    require_complete: Annotated[
        bool,
        typer.Option(
            "--require-complete",
            help="Exit 3 if the export gate omits any record.",
        ),
    ] = False,
    json: Annotated[bool, typer.Option("--json", help=JSON_HELP)] = False,
) -> Invocation:
    """Pack a verified snapshot into a portable bundle archive."""

    def work(out: Output, environ: Mapping[str, str]) -> None:
        result = run_blocking(
            lambda: bundle_run(
                lock,
                output,
                environ=environ,
                allow_noncommercial=allow_noncommercial,
                require_complete=require_complete,
                notice=waiting_notice(out),
            )
        )
        out.result(bundle_lines(result), bundle_data(result))

    return Invocation(command="bundle", json=json, work=work)


def sync(
    lock: Annotated[Path, typer.Argument(help="The lock to sync.", show_default=False)],
    *,
    from_bundle: Annotated[
        Path | None,
        typer.Option(
            "--from",
            metavar="BUNDLE",
            help="Stage, verify, and admit bytes from this portable bundle.",
            show_default=False,
        ),
    ] = None,
    expect_id: Annotated[
        str | None,
        typer.Option(
            "--expect-id",
            metavar="ID",
            help="Fail unless the lock's snapshot ID is this one.",
            show_default=False,
        ),
    ] = None,
    allow_partial: Annotated[
        bool,
        typer.Option(
            "--allow-partial",
            help="Exit 0 when a verified bundle carries a partial record set.",
        ),
    ] = False,
    json: Annotated[bool, typer.Option("--json", help=JSON_HELP)] = False,
) -> Invocation:
    """Verify and admit a snapshot from a bundle or verify the local store."""

    def work(out: Output, environ: Mapping[str, str]) -> None:
        try:
            result = run_blocking(
                lambda: sync_run(
                    lock,
                    from_bundle=from_bundle,
                    expect_id=expect_id,
                    allow_partial=allow_partial,
                    environ=environ,
                    notice=waiting_notice(out),
                )
            )
        except Exception as error:
            partial_result = sync_result_of(error)
            if partial_result is not None:
                out.result(sync_lines(partial_result), sync_data(partial_result))
            raise
        out.result(sync_lines(result), sync_data(result))

    return Invocation(command="sync", json=json, work=work)


def diff(
    lock_a: Annotated[
        Path, typer.Argument(help="The baseline lockfile.", show_default=False)
    ],
    lock_b: Annotated[
        Path, typer.Argument(help="The target lockfile.", show_default=False)
    ],
    *,
    records: Annotated[
        bool,
        typer.Option(
            "--records",
            help="Verify stored tables and report record-level _id differences.",
        ),
    ] = False,
    json: Annotated[bool, typer.Option("--json", help=JSON_HELP)] = False,
) -> Invocation:
    """Compare two snapshot lockfiles, optionally at the record level."""

    def work(out: Output, environ: Mapping[str, str]) -> None:
        report = run_blocking(
            lambda: diff_run(
                lock_a,
                lock_b,
                records=records,
                environ=environ,
                notice=waiting_notice(out),
            )
        )
        out.result(diff_lines(report), diff_data(report))

    return Invocation(command="diff", json=json, work=work)


def derive(  # noqa: PLR0913 - CLI options map directly to derivation parameters
    lock: Annotated[
        Path,
        typer.Argument(help="The parent lockfile to derive from.", show_default=False),
    ],
    *,
    transform: Annotated[
        str,
        typer.Option(
            "--transform",
            metavar="TRANSFORM",
            help=(
                "Built-in transform: license_filter, date_window,"
                " pubchem_parse_annotations, pubchem_merge_compounds,"
                " chembl_pubchem_dedup, pubchem_compound_annotations,"
                " pubchem_bioaffinity_table, rcsb_complex_table,"
                " rcsb_protein_ml_table, or rcsb_pubchem_join."
            ),
            show_default=False,
        ),
    ],
    output: Annotated[
        Path,
        typer.Option(
            "--output",
            metavar="OUT",
            help="Write the derived lockfile here.",
            show_default=False,
        ),
    ],
    record_set: Annotated[
        str | None,
        typer.Option(
            "--record-set",
            metavar="NAME",
            help="Derive only this record set; omit to derive every record set.",
            show_default=False,
        ),
    ] = None,
    since: Annotated[
        str | None,
        typer.Option(
            "--since",
            metavar="DATE",
            help="Inclusive YYYY-MM-DD lower bound for date_window.",
            show_default=False,
        ),
    ] = None,
    before: Annotated[
        str | None,
        typer.Option(
            "--before",
            metavar="DATE",
            help="Exclusive YYYY-MM-DD upper bound for date_window.",
            show_default=False,
        ),
    ] = None,
    allow_license: Annotated[
        list[str] | None,
        typer.Option(
            "--allow-license",
            metavar="ID",
            help="License ID to keep for license_filter; repeatable.",
            show_default=False,
        ),
    ] = None,
    mode: Annotated[
        str | None,
        typer.Option(
            "--mode",
            metavar="MODE",
            help="License filter mode: commercial or academic.",
            show_default=False,
        ),
    ] = None,
    chembl_aid: Annotated[
        list[str] | None,
        typer.Option(
            "--chembl-aid",
            metavar="AID",
            help=(
                "ChEMBL AID to flag for chembl_pubchem_dedup or"
                " pubchem_bioaffinity_table; repeatable."
            ),
            show_default=False,
        ),
    ] = None,
    json: Annotated[bool, typer.Option("--json", help=JSON_HELP)] = False,
) -> Invocation:
    """Derive a new deterministic snapshot lockfile from a parent lock."""

    def work(out: Output, environ: Mapping[str, str]) -> None:
        checked_transform, params = _derive_params(
            transform=transform,
            since=since,
            before=before,
            allow_license=allow_license,
            mode=mode,
            chembl_aid=chembl_aid,
        )
        result = run_blocking(
            lambda: derive_run(
                lock,
                transform=checked_transform,
                output=output,
                record_set=record_set,
                params=params,
                environ=environ,
                notice=waiting_notice(out),
            )
        )
        out.result(lock_lines(result), lock_data(result))

    return Invocation(command="derive", json=json, work=work)


def export(  # noqa: PLR0913 - CLI options map directly to export parameters
    lock: Annotated[
        Path, typer.Argument(help="The lockfile to export.", show_default=False)
    ],
    output_dir: Annotated[
        Path,
        typer.Argument(
            help="Write exported data, attribution, and Croissant metadata here.",
            show_default=False,
        ),
    ],
    *,
    fmt: Annotated[
        str,
        typer.Option(
            "--format",
            metavar="FORMAT",
            help="Distribution file format: parquet or csv.",
        ),
    ] = "parquet",
    allow_noncommercial: Annotated[
        bool,
        typer.Option(
            "--allow-noncommercial",
            help="Include records whose license restricts commercial use.",
        ),
    ] = False,
    croissant: Annotated[
        bool,
        typer.Option(
            "--croissant/--no-croissant",
            help="Write MLCommons Croissant 1.1 metadata to croissant.json.",
        ),
    ] = True,
    paper_kit: Annotated[
        bool,
        typer.Option(
            "--paper-kit/--no-paper-kit",
            help="Write references.bib and data_availability.md for manuscripts.",
        ),
    ] = False,
    include_files: Annotated[
        bool,
        typer.Option(
            "--include-files/--no-include-files",
            help=(
                "Materialize verified structure and artifact files (such as"
                " .cif.gz) under files/."
            ),
        ),
    ] = False,
    json: Annotated[bool, typer.Option("--json", help=JSON_HELP)] = False,
) -> Invocation:
    """Export a verified snapshot with license gating and Croissant metadata."""

    def work(out: Output, environ: Mapping[str, str]) -> None:
        if fmt not in {"parquet", "csv"}:
            msg = f"unsupported export format {fmt!r}; expected 'parquet' or 'csv'"
            raise UsageError(msg)
        result = run_blocking(
            lambda: export_run(
                lock,
                output_dir,
                fmt=fmt,
                allow_noncommercial=allow_noncommercial,
                croissant=croissant,
                paper_kit=paper_kit,
                include_files=include_files,
                environ=environ,
                notice=waiting_notice(out),
            )
        )
        out.result(export_lines(result), export_data(result))

    return Invocation(command="export", json=json, work=work)


def inspect(  # noqa: PLR0913 - CLI options map directly to inspection parameters
    lock: Annotated[
        Path,
        typer.Argument(help="The snapshot lockfile to inspect.", show_default=False),
    ],
    *,
    record_set: Annotated[
        str | None,
        typer.Option(
            "--record-set",
            metavar="NAME",
            help="Inspect only this record set; omit to inspect every record set.",
            show_default=False,
        ),
    ] = None,
    sample: Annotated[
        int,
        typer.Option(
            "--sample",
            metavar="N",
            min=0,
            help="Number of matching records to trace unless --all is set.",
        ),
    ] = 5,
    all_rows: Annotated[
        bool,
        typer.Option(
            "--all",
            help="Show traces for all matching rows instead of sampling.",
        ),
    ] = False,
    cid: Annotated[
        str | None,
        typer.Option(
            "--cid",
            metavar="CID",
            help="Filter record traces to this PubChem CID.",
            show_default=False,
        ),
    ] = None,
    aid: Annotated[
        str | None,
        typer.Option(
            "--aid",
            metavar="AID",
            help="Filter record traces to this PubChem BioAssay AID.",
            show_default=False,
        ),
    ] = None,
    heading: Annotated[
        str | None,
        typer.Option(
            "--heading",
            metavar="HEADING",
            help="Filter record traces to this PubChem annotation heading.",
            show_default=False,
        ),
    ] = None,
    rule: Annotated[
        str | None,
        typer.Option(
            "--rule",
            metavar="RULE",
            help="Filter record traces to this parser_rule (for example unparsed).",
            show_default=False,
        ),
    ] = None,
    raw_preview: Annotated[
        bool,
        typer.Option(
            "--raw-preview",
            help="Include decoded previews of raw upstream HTTP blobs from the store.",
        ),
    ] = False,
    diagram: Annotated[
        str,
        typer.Option(
            "--diagram",
            metavar="FORMAT",
            help="Data-flow diagram format: ascii, mermaid, or none.",
        ),
    ] = "ascii",
    report_md: Annotated[
        Path | None,
        typer.Option(
            "--report-md",
            metavar="PATH",
            help="Write a standalone Markdown inspection report with Mermaid diagram.",
            show_default=False,
        ),
    ] = None,
    report_html: Annotated[
        Path | None,
        typer.Option(
            "--report-html",
            metavar="PATH",
            help="Write a self-contained offline interactive HTML inspection page.",
            show_default=False,
        ),
    ] = None,
    source_url: Annotated[
        str | None,
        typer.Option(
            "--source-url",
            metavar="URL",
            help="GitHub blob base URL for source-code line links in HTML reports.",
            show_default=False,
        ),
    ] = None,
    json: Annotated[bool, typer.Option("--json", help=JSON_HELP)] = False,
) -> Invocation:
    """Probe lineage, transformations, parsing audits, and raw-vs-derived records."""

    def work(out: Output, environ: Mapping[str, str]) -> None:
        result = run_blocking(
            lambda: inspect_run(
                lock,
                record_set=record_set,
                sample=sample,
                all_rows=all_rows,
                cid=cid,
                aid=aid,
                heading=heading,
                rule=rule,
                raw_preview=raw_preview,
                diagram=diagram,
                report_md=report_md,
                report_html=report_html,
                source_url=source_url,
                environ=environ,
                notice=waiting_notice(out),
            )
        )
        out.result(
            inspect_lines(
                result,
                diagram=diagram,
                report_md=report_md,
                report_html=report_html,
            ),
            inspect_data(result, report_md=report_md, report_html=report_html),
        )

    return Invocation(command="inspect", json=json, work=work)


def gc(
    *,
    grace_days: Annotated[
        int,
        typer.Option(
            "--grace-days",
            metavar="N",
            min=0,
            max=timedelta.max.days,
            help="Keep each file that changed within this many days.",
        ),
    ] = GRACE_PERIOD.days,
    json: Annotated[bool, typer.Option("--json", help=JSON_HELP)] = False,
) -> Invocation:
    """Remove blobs that no snapshot uses, and old temporary files."""

    def work(out: Output, environ: Mapping[str, str]) -> None:
        collected = run_blocking(
            lambda: gc_run(environ=environ, grace=timedelta(days=grace_days))
        )
        out.result(gc_lines(collected), gc_data(collected))

    return Invocation(command="gc", json=json, work=work)


def rebuild(
    *, json: Annotated[bool, typer.Option("--json", help=JSON_HELP)] = False
) -> Invocation:
    """Rebuild the store's catalog from its files."""

    def work(out: Output, environ: Mapping[str, str]) -> None:
        rebuilt = run_blocking(lambda: rebuild_run(environ=environ))
        out.result(rebuild_lines(rebuilt), rebuild_data(rebuilt))

    return Invocation(command="store rebuild", json=json, work=work)


def request_ceilings(values: Sequence[str]) -> dict[str, int]:
    """Parse the values of `--max-requests`.

    Args:
        values: Each value, `HOST=COUNT`.

    Returns:
        The count for each host, the last value for a host winning.

    Raises:
        UsageError: If a value is not a host, an equals sign, and a count of
            decimal digits.

    Examples:
        >>> request_ceilings(["https://example.org=5"])
        {'https://example.org': 5}
    """
    ceilings: dict[str, int] = {}
    for value in values:
        host, separator, count = value.rpartition(_CEILING_SEPARATOR)
        if not (host and separator and count.isascii() and count.isdecimal()):
            msg = "each --max-requests is HOST=COUNT, with COUNT in decimal digits"
            raise UsageError(msg)
        ceilings[host] = int(count)
    return ceilings


def lock_lines(result: LockResult) -> list[str]:
    """Write a lock's result as text.

    Args:
        result: The result.

    Returns:
        The lines: the snapshot ID, the output file, the verdict with its
        reason codes, and each healed blob.
    """
    reasons = f" ({', '.join(result.reason_codes)})" if result.reason_codes else ""
    return [
        f"snapshot {result.snapshot_id}",
        f"written {result.output}",
        f"verdict {result.verdict}{reasons}",
        *(f"healed {blob.raw_sha256} {blob.url}" for blob in result.healed),
    ]


def lock_data(result: LockResult) -> JsonValue:
    """Write a lock's result as JSON.

    Args:
        result: The result.

    Returns:
        The object.
    """
    return {
        "snapshot_id": result.snapshot_id,
        "output": str(result.output),
        "verdict": result.verdict,
        "reason_codes": list(result.reason_codes),
        "healed": [
            {"url": blob.url, "raw_sha256": blob.raw_sha256} for blob in result.healed
        ],
    }


def report_lines(report: VerifyReport) -> list[str]:
    """Write a report as text.

    Args:
        report: The report.

    Returns:
        The lines: the snapshot ID, the store, and one line for each item,
        its status, kind, digest, and name.
    """
    return [
        f"snapshot {report.snapshot_id}",
        f"store {report.store}",
        *(
            f"{item.status} {item.kind} {item.digest} {item.name}"
            + ("" if item.code is None else f" ({item.code})")
            for item in report.items
        ),
    ]


def report_data(report: VerifyReport) -> JsonValue:
    """Write a report as JSON.

    Args:
        report: The report.

    Returns:
        The object.
    """
    return {
        "snapshot_id": report.snapshot_id,
        "store": str(report.store),
        "items": [
            {
                "kind": str(item.kind),
                "name": item.name,
                "digest": item.digest,
                "status": str(item.status),
                "code": item.code,
            }
            for item in report.items
        ],
    }


def bundle_lines(result: BundleResult) -> list[str]:
    """Write a bundle result as text.

    Args:
        result: The bundle result.

    Returns:
        The lines summarizing the archive and each record set.
    """
    status = "complete" if result.complete else "partial"
    lines = [
        f"snapshot {result.snapshot_id}",
        f"written {result.output}",
        f"status {status}",
    ]
    for rs in result.manifest.record_sets:
        lines.append(
            f"record_set {rs.name} {rs.mode} {rs.bundled_rows}/{rs.total_rows}"
        )
        lines.extend(
            f"omitted {rs.name} {om.count} {om.license} ({om.reason})"
            for om in rs.omissions
        )
    return lines


def bundle_data(result: BundleResult) -> JsonValue:
    """Write a bundle result as JSON.

    Args:
        result: The bundle result.

    Returns:
        The JSON object.
    """
    return {
        "snapshot_id": result.snapshot_id,
        "licensing_id": result.licensing_id,
        "output": str(result.output),
        "complete": result.complete,
        "blobs": list(result.manifest.blobs),
        "record_sets": [
            {
                "name": rs.name,
                "mode": rs.mode,
                "complete": rs.complete,
                "total_rows": rs.total_rows,
                "bundled_rows": rs.bundled_rows,
                "omissions": [
                    {
                        "license": om.license,
                        "count": om.count,
                        "reason": om.reason,
                    }
                    for om in rs.omissions
                ],
            }
            for rs in result.manifest.record_sets
        ],
    }


def sync_lines(result: SyncResult) -> list[str]:
    """Write a sync result as text.

    Args:
        result: The sync result.

    Returns:
        The lines summarizing the store and each record set.
    """
    lines = [
        f"snapshot {result.snapshot_id}",
        f"store {result.store}",
    ]
    for rs in result.record_sets:
        if rs.complete:
            lines.append(
                f"verified {rs.name}: {rs.synced_rows} of {rs.total_rows} rows"
            )
        else:
            lines.append(
                f"verified, partial: {rs.synced_rows} of {rs.total_rows} rows"
                f" ({rs.name})"
            )
    return lines


def sync_data(result: SyncResult) -> JsonValue:
    """Write a sync result as JSON.

    Args:
        result: The sync result.

    Returns:
        The JSON object.
    """
    return {
        "snapshot_id": result.snapshot_id,
        "licensing_id": result.licensing_id,
        "store": str(result.store),
        "source": result.source,
        "partial": result.partial,
        "admitted_blobs": result.admitted_blobs,
        "admitted_tables": result.admitted_tables,
        "record_sets": [
            {
                "name": rs.name,
                "mode": rs.mode,
                "complete": rs.complete,
                "total_rows": rs.total_rows,
                "synced_rows": rs.synced_rows,
                "omissions": [
                    {
                        "license": om.license,
                        "count": om.count,
                        "reason": om.reason,
                    }
                    for om in rs.omissions
                ],
            }
            for rs in result.record_sets
        ],
    }


def gc_lines(collected: Collected) -> list[str]:
    """Write what `gc` removed as text.

    Args:
        collected: What was removed.

    Returns:
        A line of counts, then one line for each blob and temporary file.
    """
    return [
        (
            f"removed {len(collected.blobs)} blobs and"
            f" {len(collected.temporaries)} temporary files"
        ),
        *(f"blob {raw}" for raw in collected.blobs),
        *(f"temporary {name}" for name in collected.temporaries),
    ]


def gc_data(collected: Collected) -> JsonValue:
    """Write what `gc` removed as JSON.

    Args:
        collected: What was removed.

    Returns:
        The object.
    """
    return {"blobs": list(collected.blobs), "temporaries": list(collected.temporaries)}


def rebuild_lines(rebuilt: Rebuilt) -> list[str]:
    """Write what the rebuild did as text.

    Args:
        rebuilt: What the rebuild did.

    Returns:
        A line of counts, then one line for each entry skipped, with its
        reason.
    """
    return [
        (
            f"indexed {rebuilt.indexed} blobs, {rebuilt.record_sets} record sets,"
            f" and {rebuilt.snapshots} snapshots"
        ),
        *(f"skipped {entry.path} ({entry.reason})" for entry in rebuilt.skipped),
    ]


def rebuild_data(rebuilt: Rebuilt) -> JsonValue:
    """Write what the rebuild did as JSON.

    Args:
        rebuilt: What the rebuild did.

    Returns:
        The object.
    """
    return {
        "blobs": rebuilt.indexed,
        "record_sets": rebuilt.record_sets,
        "snapshots": rebuilt.snapshots,
        "skipped": [
            {"path": str(entry.path), "reason": str(entry.reason)}
            for entry in rebuilt.skipped
        ],
    }


_NO_OPTION_DERIVE_TRANSFORMS: Final[Mapping[str, DeriveTransform]] = {
    "pubchem_parse_annotations": "pubchem_parse_annotations",
    "pubchem_merge_compounds": "pubchem_merge_compounds",
    "pubchem_compound_annotations": "pubchem_compound_annotations",
    "rcsb_complex_table": "rcsb_complex_table",
    "rcsb_protein_ml_table": "rcsb_protein_ml_table",
    "rcsb_pubchem_join": "rcsb_pubchem_join",
}
_CHEMBL_AID_DERIVE_TRANSFORMS: Final[Mapping[str, DeriveTransform]] = {
    "chembl_pubchem_dedup": "chembl_pubchem_dedup",
    "pubchem_bioaffinity_table": "pubchem_bioaffinity_table",
}


def _reject_extra_options(options: tuple[object, ...], message: str) -> None:
    if any(opt is not None for opt in options):
        raise UsageError(message)


def _derive_params(  # noqa: PLR0913 - CLI transform option validation
    *,
    transform: str,
    since: str | None,
    before: str | None,
    allow_license: list[str] | None,
    mode: str | None,
    chembl_aid: list[str] | None = None,
) -> tuple[DeriveTransform, dict[str, object]]:
    if transform == "license_filter":
        _reject_extra_options(
            (since, before, chembl_aid),
            "--since, --before, and --chembl-aid do not apply to license_filter",
        )
        params: dict[str, object] = {}
        if allow_license is not None:
            params["allowed_licenses"] = list(allow_license)
        if mode is not None:
            params["mode"] = mode
        return "license_filter", params
    if transform == "date_window":
        _reject_extra_options(
            (allow_license, mode, chembl_aid),
            "--allow-license, --mode, and --chembl-aid do not apply to date_window",
        )
        return "date_window", {"since": since, "before": before}
    aid_opt = _CHEMBL_AID_DERIVE_TRANSFORMS.get(transform)
    if aid_opt is not None:
        _reject_extra_options(
            (since, before, allow_license, mode),
            f"--transform {transform} takes no filter or window options",
        )
        aid_params: dict[str, object] = {}
        if chembl_aid is not None:
            aid_params["chembl_aids"] = list(chembl_aid)
        return aid_opt, aid_params
    no_opt = _NO_OPTION_DERIVE_TRANSFORMS.get(transform)
    if no_opt is not None:
        _reject_extra_options(
            (since, before, allow_license, mode, chembl_aid),
            f"--transform {transform} takes no filter, window, or AID options",
        )
        return no_opt, {}
    msg = (
        f"unknown derivation transform {transform!r}; expected 'license_filter',"
        " 'date_window', 'pubchem_parse_annotations', 'pubchem_merge_compounds',"
        " 'chembl_pubchem_dedup', 'pubchem_compound_annotations',"
        " 'pubchem_bioaffinity_table', 'rcsb_complex_table',"
        " 'rcsb_protein_ml_table', or 'rcsb_pubchem_join'"
    )
    raise UsageError(msg)


def diff_lines(report: DiffReport) -> list[str]:
    """Write a diff report as text.

    Args:
        report: The diff report.

    Returns:
        The lines summarizing snapshot IDs, record-set status, and record diffs.
    """
    lines = [
        f"change {report.change}",
        f"snapshot_a {report.snapshot_id_a}",
        f"snapshot_b {report.snapshot_id_b}",
        f"licensing_a {report.licensing_id_a}",
        f"licensing_b {report.licensing_id_b}",
        *(f"added_record_set {name}" for name in report.added_record_sets),
        *(f"removed_record_set {name}" for name in report.removed_record_sets),
    ]
    for rs in report.changed_record_sets:
        summary = f"changed {rs.name} {rs.change} {rs.records_a}->{rs.records_b}"
        if rs.records_compared:
            summary += (
                f" (+{len(rs.added)} -{len(rs.removed)}"
                f" ~{len(rs.changed)} !{len(rs.license_changed)})"
            )
        lines.append(summary)
    lines.extend(
        f"unchanged {rs.name} {rs.records_a}" for rs in report.unchanged_record_sets
    )
    return lines


def _record_set_diff_data(rs: RecordSetDiffReport) -> dict[str, JsonValue]:
    return {
        "name": rs.name,
        "change": str(rs.change),
        "records_a": rs.records_a,
        "records_b": rs.records_b,
        "root_changed": rs.root_changed,
        "license_root_changed": rs.license_root_changed,
        "schema_changed": rs.schema_changed,
        "records_compared": rs.records_compared,
        "added": list[JsonValue](rs.added),
        "removed": list[JsonValue](rs.removed),
        "changed": list[JsonValue](rs.changed),
        "license_changed": list[JsonValue](rs.license_changed),
    }


def diff_data(report: DiffReport) -> JsonValue:
    """Write a diff report as JSON.

    Args:
        report: The diff report.

    Returns:
        The JSON object.
    """
    return {
        "change": str(report.change),
        "equal": report.equal,
        "snapshot_id_a": report.snapshot_id_a,
        "snapshot_id_b": report.snapshot_id_b,
        "licensing_id_a": report.licensing_id_a,
        "licensing_id_b": report.licensing_id_b,
        "added_record_sets": list[JsonValue](report.added_record_sets),
        "removed_record_sets": list[JsonValue](report.removed_record_sets),
        "changed_record_sets": [
            _record_set_diff_data(rs) for rs in report.changed_record_sets
        ],
        "unchanged_record_sets": [
            _record_set_diff_data(rs) for rs in report.unchanged_record_sets
        ],
    }


def licenses_lines(report: LicenseReport) -> list[str]:
    """Write a license report as text.

    Args:
        report: The license report.

    Returns:
        Lines summarizing snapshot ID, verdict, reason codes, per-record-set
        license counts, and the legal disclaimer.
    """
    verdict = report.verdict
    if report.reason_codes:
        verdict = f"{verdict} ({', '.join(report.reason_codes)})"
    lines = [
        f"snapshot {report.snapshot_id}",
        f"licensing {report.licensing_id}",
        f"registry {report.registry_version} {report.registry_sha256}",
        f"verdict {verdict}",
        f"commercial_use {report.commercial_use}",
        f"share_alike {report.share_alike}",
    ]
    for rs in report.record_sets:
        if rs.counts:
            breakdown = ", ".join(
                f"{license_id}={count}" for license_id, count in rs.counts.items()
            )
            lines.append(f"record_set {rs.name} {rs.records} ({breakdown})")
        else:
            lines.append(f"record_set {rs.name} {rs.records} (empty)")
    lines.append(f"disclaimer {report.disclaimer}")
    return lines


def licenses_data(report: LicenseReport) -> JsonValue:
    """Write a license report as JSON.

    Args:
        report: The license report.

    Returns:
        The JSON object.
    """
    return {
        "snapshot_id": report.snapshot_id,
        "licensing_id": report.licensing_id,
        "registry": {
            "version": report.registry_version,
            "sha256": report.registry_sha256,
        },
        "verdict": report.verdict,
        "commercial_use": report.commercial_use,
        "share_alike": report.share_alike,
        "reason_codes": list[JsonValue](report.reason_codes),
        "record_sets": [
            {
                "name": rs.name,
                "records": rs.records,
                "license_root_sha256": rs.license_root_sha256,
                "licenses": dict[str, JsonValue](rs.counts),
            }
            for rs in report.record_sets
        ],
        "disclaimer": report.disclaimer,
    }


def export_lines(result: ExportResult) -> list[str]:
    """Write an export result as text.

    Args:
        result: The export result.

    Returns:
        The lines summarizing exported files, omissions, and Croissant output.
    """
    lines = [
        f"snapshot {result.snapshot_id}",
        f"output_dir {result.output_dir}",
        f"format {result.format}",
        *(
            f"exported {item.record_set} {item.filename} {item.rows} {item.sha256}"
            for item in result.files
        ),
        *(
            f"omitted {om.record_set} {om.count} {om.license} ({om.reason})"
            for om in result.omissions
        ),
    ]
    if result.croissant_path is not None:
        lines.append(f"croissant {result.croissant_path}")
    if result.references_path is not None:
        lines.append(f"references {result.references_path}")
    if result.data_availability_path is not None:
        lines.append(f"data_availability {result.data_availability_path}")
    lines.extend(f"materialized {path}" for path in result.materialized_files)
    return lines


def export_data(result: ExportResult) -> JsonValue:
    """Write an export result as JSON.

    Args:
        result: The export result.

    Returns:
        The JSON object.
    """
    return {
        "snapshot_id": result.snapshot_id,
        "licensing_id": result.licensing_id,
        "output_dir": str(result.output_dir),
        "format": result.format,
        "croissant_path": (
            None if result.croissant_path is None else str(result.croissant_path)
        ),
        "references_path": (
            None if result.references_path is None else str(result.references_path)
        ),
        "data_availability_path": (
            None
            if result.data_availability_path is None
            else str(result.data_availability_path)
        ),
        "materialized_files": [str(path) for path in result.materialized_files],
        "files": [
            {
                "record_set": item.record_set,
                "filename": item.filename,
                "sha256": item.sha256,
                "content_size": item.content_size,
                "rows": item.rows,
                "licenses": list(item.licenses),
            }
            for item in result.files
        ],
        "omissions": [
            {
                "record_set": om.record_set,
                "license": om.license,
                "count": om.count,
                "reason": om.reason,
            }
            for om in result.omissions
        ],
    }


def _inspect_trace_lines(report: InspectReport) -> list[str]:
    lines = [
        f"traces {len(report.traces)}/{report.total_matching_rows}"
        + (" (truncated; pass --all for every row)" if report.truncated else "")
    ]
    for trace in report.traces:
        lines.append(f"record {trace.record_id} [{trace.license_id}]")
        if trace.raw_url is not None:
            lines.append(f"  raw_url {trace.raw_url}")
        lines.append(f"  raw {trace.raw_fields}")
        if trace.transformed_fields:
            lines.append(f"  transformed {trace.transformed_fields}")
        if trace.raw_artifact_preview is not None:
            lines.append(f"  raw_preview {trace.raw_artifact_preview}")
    return lines


def inspect_lines(
    report: InspectReport,
    *,
    diagram: str = "ascii",
    report_md: Path | None = None,
    report_html: Path | None = None,
) -> list[str]:
    """Write an inspection report as readable terminal lines."""
    reasons = f" ({', '.join(report.reason_codes)})" if report.reason_codes else ""
    lines = [
        f"snapshot {report.snapshot_id}",
        f"name {report.name}",
        f"verdict {report.verdict}{reasons}",
        f"lineage {len(report.lineage)} snapshot(s)",
    ]
    if report_md is not None:
        lines.append(f"report_md {report_md}")
    if report_html is not None:
        lines.append(f"report_html {report_html}")
    if diagram == "ascii":
        lines.extend(render_ascii_flow(report))
    elif diagram == "mermaid":
        lines.append("MERMAID")
        lines.extend(render_mermaid_flow(report).splitlines())
    for pa_a in report.parse_audits:
        pct = f"{pa_a.parse_rate * 100:.1f}%"
        lines.append(
            f"parse_audit {pa_a.record_set} parsed={pa_a.parsed_rows}/"
            f"{pa_a.total_rows} ({pct}) unparsed={pa_a.unparsed_rows}"
            f" pointers={pa_a.pointer_rows}"
        )
        lines.extend(
            f"  heading {h.heading}: {h.parsed}/{h.total}"
            f" ({h.parse_rate * 100:.1f}%) unparsed={h.unparsed}"
            for h in pa_a.by_heading
        )
    for ba_a in report.bioaffinity_audits:
        lines.append(
            f"bioaffinity_audit {ba_a.record_set} rows={ba_a.total_rows}"
            f" p_activity={ba_a.with_p_activity}"
            f" range=[{ba_a.p_activity_min}, {ba_a.p_activity_max}]"
            f" median={ba_a.p_activity_median} pmid={ba_a.with_pmid}"
            f" pdb={ba_a.with_pdb_id} chembl_dup={ba_a.chembl_duplicates}"
        )
        lines.extend(
            f"  target_resolution {res}: {cnt}"
            for res, cnt in ba_a.by_target_resolution
        )
    lines.extend(_inspect_trace_lines(report))
    return lines


def inspect_data(
    report: InspectReport,
    *,
    report_md: Path | None = None,
    report_html: Path | None = None,
) -> JsonValue:
    """Write an inspection report as a JSON object."""
    payload = report_to_json(report)
    if isinstance(payload, dict):
        if report_md is not None:
            payload["report_md"] = str(report_md)
        if report_html is not None:
            payload["report_html"] = str(report_html)
    return payload
