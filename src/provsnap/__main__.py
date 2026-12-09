# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Run the command-line tool, as `python -m provsnap` does.

It runs the same `main` as the `provsnap` command (ADR 0012).
"""

import sys

from provsnap.cli import main

if __name__ == "__main__":
    sys.exit(main())
