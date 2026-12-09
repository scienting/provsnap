# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
r"""The command line of the verifier: `python -m lockv1`.

Run it from the directory that holds the `lockv1` package:

    python -m lockv1 snapshot.lock \
        --record-set rcsb.entries entries.schema.json entries.jsonl \
        --artifact chembl chembl_37_sqlite.tar.gz chembl_37_sqlite.tar.gz

It prints a JSON report and exits with 0 when every record set was given and
every recomputed digest matches. It exits with 4 for an integrity failure,
which is a mismatched ID or any other recomputed digest that differs, and with 2
for an input that is rejected, unreadable, or missing.

This is the verifier role of "Conformance" and "Exit Codes" in the lock
specification (`docs/spec/lock-v1.md`): a program other than provsnap reports
the conditions in its own way, so these exit codes are the verifier's own.
"""

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from .errors import LockV1Error
from .values import read_schema
from .verify import RecordSetInput, read_json_lines, verify_lock

INPUT_ERROR = 2
"""The exit status for a rejected, unreadable, or missing input."""

INTEGRITY_FAILURE = 4
"""The exit status for a digest that does not match, either ID included."""

_ID_MISMATCHES = frozenset({"lock.snapshot_id_mismatch", "lock.licensing_id_mismatch"})


def main(argv: Sequence[str] | None = None) -> int:
    """Verify a lock from files named on the command line.

    Args:
        argv: The arguments after the program name; `sys.argv` when omitted.

    Returns:
        The exit status.
    """
    parser = argparse.ArgumentParser(
        prog="python -m lockv1",
        description="Recompute every digest of a provsnap lock-v1 lock from its data.",
    )
    parser.add_argument("lock", type=Path, help="the snapshot.lock file")
    parser.add_argument(
        "--record-set",
        nargs=3,
        action="append",
        default=[],
        metavar=("NAME", "SCHEMA", "RECORDS"),
        help="a record set's name, schema description (JSON), and records (JSON Lines)",
    )
    parser.add_argument(
        "--artifact",
        nargs=3,
        action="append",
        default=[],
        metavar=("SOURCE", "NAME", "FILE"),
        help="a pinned artifact's source ID, file name, and bytes",
    )
    parser.add_argument(
        "--described-file",
        action="append",
        default=[],
        type=Path,
        metavar="FILE",
        help="a file that a record pins through a structure.file column",
    )
    args = parser.parse_args(argv)
    try:
        record_sets = {
            name: RecordSetInput(
                read_schema(Path(schema).read_bytes()),
                read_json_lines(Path(records).read_bytes()),
            )
            for name, schema, records in args.record_set
        }
        artifacts = {
            (source, name): Path(file).read_bytes()
            for source, name, file in args.artifact
        }
        described = [path.read_bytes() for path in args.described_file]
        report = verify_lock(args.lock.read_bytes(), record_sets, artifacts, described)
    except LockV1Error as error:
        _write({"ok": False, "error": error.code, "detail": error.detail})
        return INTEGRITY_FAILURE if error.code in _ID_MISMATCHES else INPUT_ERROR
    except (OSError, ValueError) as error:
        _write({"ok": False, "error": type(error).__name__, "detail": str(error)})
        return INPUT_ERROR
    _write(report.as_json())
    if report.mismatches:
        return INTEGRITY_FAILURE
    return 0 if report.ok else INPUT_ERROR


def _write(value: object) -> None:
    """Print a report as JSON."""
    sys.stdout.write(json.dumps(value, indent=2, sort_keys=True) + "\n")
