# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The built-in Hugging Face Hub source adapter (ADR 0097)."""

from provsnap.sources.huggingface.adapter import (
    FILES,
    REPOSITORIES,
    HuggingfaceAdapter,
)

__all__ = ["FILES", "REPOSITORIES", "HuggingfaceAdapter"]
