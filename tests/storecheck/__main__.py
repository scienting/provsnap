# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Run the store checker as a program: `python -m storecheck STORE`."""

import sys

from .cli import main

sys.exit(main(sys.argv[1:]))
