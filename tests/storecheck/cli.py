# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The store checker's command line."""

import argparse
import sys
from collections.abc import Sequence

from .check import Temporary, check_store

EXIT_PASSED = 0
EXIT_VIOLATIONS = 1


def main(argv: Sequence[str]) -> int:
    """Check one store directory and print every violation.

    Args:
        argv: The arguments, without the program's name.

    Returns:
        0 when the store has no violation, and 1 when it has one or more.
        `argparse` exits with 2 for an argument that it refuses.
    """
    parser = argparse.ArgumentParser(
        prog="storecheck",
        description="Check a provsnap store directory at rest, from the outside.",
    )
    parser.add_argument("store", help="the store's root directory")
    parser.add_argument(
        "--shared",
        action="store_true",
        help="the store is declared shared, so that its group may write it",
    )
    parser.add_argument(
        "--temporary",
        action="append",
        default=[],
        choices=[kind.value for kind in Temporary],
        help="a kind of temporary file that tmp/ may hold; may be repeated",
    )
    parser.add_argument(
        "--root-created",
        action="store_true",
        help="provsnap created the root, so it must have the directories' mode",
    )
    arguments = parser.parse_args(argv)
    violations = check_store(
        arguments.store,
        shared=arguments.shared,
        temporaries=[Temporary(kind) for kind in arguments.temporary],
        root_created=arguments.root_created,
    )
    for violation in violations:
        sys.stdout.write(f"{violation}\n")
    if violations:
        count = len(violations)
        noun = "violation" if count == 1 else "violations"
        sys.stdout.write(f"storecheck: {count} {noun}\n")
        return EXIT_VIOLATIONS
    sys.stdout.write("storecheck: the store has no violation\n")
    return EXIT_PASSED
