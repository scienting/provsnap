# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The tables' checker's command line."""

import argparse
import sys
from collections.abc import Sequence

from .check import check_tables

EXIT_PASSED = 0
EXIT_VIOLATIONS = 1


def main(argv: Sequence[str]) -> int:
    """Check the tables of one lock in one store and print every violation.

    Args:
        argv: The arguments, without the program's name.

    Returns:
        0 when the tables have no violation, and 1 when they have one or
        more. `argparse` exits with 2 for an argument that it refuses.
    """
    parser = argparse.ArgumentParser(
        prog="tablecheck",
        description=(
            "Check the record-set tables that a provsnap lock names in a store,"
            " from the outside, and run the blind verifier on what they hold."
        ),
    )
    parser.add_argument("lock", help="the lock whose record sets to check")
    parser.add_argument("store", help="the store's root directory")
    arguments = parser.parse_args(argv)
    violations = check_tables(arguments.lock, arguments.store)
    for violation in violations:
        sys.stdout.write(f"{violation}\n")
    if violations:
        count = len(violations)
        noun = "violation" if count == 1 else "violations"
        sys.stdout.write(f"tablecheck: {count} {noun}\n")
        return EXIT_VIOLATIONS
    sys.stdout.write("tablecheck: the tables have no violation\n")
    return EXIT_PASSED
