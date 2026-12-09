# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Run the tables' checker as a program: `python -m tablecheck LOCK STORE`."""

import sys

from .cli import main

sys.exit(main(sys.argv[1:]))
