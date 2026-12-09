# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Built-in RCSB Protein Data Bank (`rcsb`) source adapter (ADR 0093)."""

from provsnap.sources.rcsb.adapter import (
    ENTRIES,
    FILES,
    LIGANDS,
    POLYMER_ENTITIES,
    RcsbAdapter,
)

__all__ = [
    "ENTRIES",
    "FILES",
    "LIGANDS",
    "POLYMER_ENTITIES",
    "RcsbAdapter",
]
