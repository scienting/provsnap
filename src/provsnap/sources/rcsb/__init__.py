# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Built-in RCSB Protein Data Bank (`rcsb`) source adapter (ADR 0093, ADR 0107)."""

from provsnap.sources.rcsb.adapter import (
    ASSEMBLIES,
    BINDING_AFFINITIES,
    CITATIONS,
    ENTRIES,
    FILES,
    LIGANDS,
    NONPOLYMER_INSTANCES,
    POLYMER_ENTITIES,
    POLYMER_INSTANCES,
    RcsbAdapter,
)

__all__ = [
    "ASSEMBLIES",
    "BINDING_AFFINITIES",
    "CITATIONS",
    "ENTRIES",
    "FILES",
    "LIGANDS",
    "NONPOLYMER_INSTANCES",
    "POLYMER_ENTITIES",
    "POLYMER_INSTANCES",
    "RcsbAdapter",
]
