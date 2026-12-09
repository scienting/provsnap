# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Run the verifier as `python -m lockv1`; see `lockv1.cli`."""

import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
