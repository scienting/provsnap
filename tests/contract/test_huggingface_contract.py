# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Contract suite tests for `HuggingfaceAdapter` through `check_adapter`."""

import hashlib
import json

import pytest

from provsnap._core.recipe import Release
from provsnap.sources.huggingface import HuggingfaceAdapter
from provsnap.sources.huggingface.adapter import (
    commits_url,
    resolve_url,
    revision_url,
    tree_url,
)
from provsnap.testing import Scenario, check_adapter

IRIS_SHA = "0bda0ce801be0fa2f464ff845a9d5ceae99aad7d"
IRIS_EARLIER_SHA = "fca6366ef8bb9931c2284f475fec7d5cd270c6df"
MODEL_SHA = "71034c5d8bde858ff824298bdedc65515b97d2b9"
MODEL_EARLIER_SHA = "914a3832e3d85d1fad25be459c785ca159d3c87a"


def _jbytes(obj: object) -> bytes:
    return json.dumps(obj).encode("utf-8")


@pytest.mark.anyio
async def test_huggingface_adapter_contract_dataset_repo_by_sha() -> None:
    """Dataset repository pinned by exact commit SHA passes with zero violations."""
    recipe = f"""\
name = "hf-contract-dataset"
version = "1"

[[source]]
id = "huggingface"
release = "{IRIS_SHA}"

[source.select]
ids = ["dataset:scikit-learn/iris"]
record_sets = ["repositories", "files"]
"""
    source = Scenario.source_from_recipe(HuggingfaceAdapter, recipe)
    csv_bytes = b"sepal_length,species\n5.1,Iris-setosa\n"
    readme_bytes = b"# Iris Dataset\n"
    answers: dict[str, bytes] = {
        commits_url("dataset", "scikit-learn", "iris"): _jbytes(
            [
                {"id": IRIS_SHA, "date": "2022-06-20T14:17:01.000Z"},
                {"id": IRIS_EARLIER_SHA, "date": "2022-06-20T14:10:39.000Z"},
            ]
        ),
        revision_url("dataset", "scikit-learn", "iris", IRIS_SHA): _jbytes(
            {
                "id": "scikit-learn/iris",
                "sha": IRIS_SHA,
                "createdAt": "2022-06-20T14:10:10.000Z",
                "lastModified": "2022-06-20T14:17:01.000Z",
                "gated": False,
                "cardData": {"license": "cc0-1.0"},
                "tags": ["license:cc0-1.0"],
            }
        ),
        tree_url("dataset", "scikit-learn", "iris", IRIS_SHA): _jbytes(
            [
                {"type": "directory", "path": "docs", "oid": "1" * 40, "size": 0},
                {
                    "type": "file",
                    "path": "Iris.csv",
                    "oid": "2" * 40,
                    "size": len(csv_bytes),
                },
                {
                    "type": "file",
                    "path": "docs/read me.md",
                    "oid": "3" * 40,
                    "size": len(readme_bytes),
                },
            ]
        ),
        resolve_url("dataset", "scikit-learn", "iris", IRIS_SHA, "Iris.csv"): csv_bytes,
        resolve_url(
            "dataset", "scikit-learn", "iris", IRIS_SHA, "docs/read me.md"
        ): readme_bytes,
    }
    scenario = Scenario(
        source=source,
        releases=(
            Release(release=IRIS_SHA, date="2022-06-20"),
            Release(release=IRIS_EARLIER_SHA, date="2022-06-20"),
        ),
        answers=answers,
    )
    violations = await check_adapter(HuggingfaceAdapter, scenario)
    assert violations == []


@pytest.mark.anyio
async def test_huggingface_adapter_contract_model_repo_by_as_of_with_lfs() -> None:
    """Model repository pinned by `as_of` with an LFS file passes cleanly."""
    recipe = """\
name = "hf-contract-model"
version = "1"

[[source]]
id = "huggingface"
as_of = 2024-04-08

[source.select]
ids = ["model:hf-internal-testing/tiny-random-gpt2"]
"""
    source = Scenario.source_from_recipe(HuggingfaceAdapter, recipe)
    config_bytes = b'{"model_type":"gpt2"}\n'
    weights_bytes = b"safetensors-binary-payload"
    weights_sha256 = hashlib.sha256(weights_bytes).hexdigest()
    answers: dict[str, bytes] = {
        commits_url("model", "hf-internal-testing", "tiny-random-gpt2"): _jbytes(
            [
                {"id": MODEL_SHA, "date": "2024-04-08T18:00:37.000Z"},
                {"id": MODEL_EARLIER_SHA, "date": "2024-04-05T08:20:36.000Z"},
            ]
        ),
        revision_url(
            "model", "hf-internal-testing", "tiny-random-gpt2", MODEL_SHA
        ): _jbytes(
            {
                "id": "hf-internal-testing/tiny-random-gpt2",
                "sha": MODEL_SHA,
                "createdAt": "2022-03-02T23:29:05.000Z",
                "lastModified": "2024-04-08T18:00:37.000Z",
                "gated": False,
                "tags": ["transformers", "safetensors"],
            }
        ),
        tree_url(
            "model", "hf-internal-testing", "tiny-random-gpt2", MODEL_SHA
        ): _jbytes(
            [
                {
                    "type": "file",
                    "path": "config.json",
                    "oid": "4" * 40,
                    "size": len(config_bytes),
                },
                {
                    "type": "file",
                    "path": "model.safetensors",
                    "oid": "5" * 40,
                    "size": len(weights_bytes),
                    "lfs": {
                        "oid": weights_sha256,
                        "size": len(weights_bytes),
                        "pointerSize": 131,
                    },
                },
            ]
        ),
        resolve_url(
            "model",
            "hf-internal-testing",
            "tiny-random-gpt2",
            MODEL_SHA,
            "config.json",
        ): config_bytes,
        resolve_url(
            "model",
            "hf-internal-testing",
            "tiny-random-gpt2",
            MODEL_SHA,
            "model.safetensors",
        ): weights_bytes,
    }
    scenario = Scenario(
        source=source,
        releases=(
            Release(release=MODEL_EARLIER_SHA, date="2024-04-05"),
            Release(release=MODEL_SHA, date="2024-04-08"),
        ),
        answers=answers,
    )
    violations = await check_adapter(HuggingfaceAdapter, scenario)
    assert violations == []


@pytest.mark.anyio
async def test_huggingface_adapter_contract_missing_repo() -> None:
    """Missing 404 repository under rolling pin accounts as `not_found` cleanly."""
    recipe = """\
name = "hf-contract-missing"
version = "1"

[[source]]
id = "huggingface"

[source.select]
ids = ["dataset:scikit-learn/iris", "model:org/does-not-exist"]
"""
    source = Scenario.source_from_recipe(HuggingfaceAdapter, recipe)
    csv_bytes = b"a,b\n1,2\n"
    answers: dict[str, bytes] = {
        commits_url("dataset", "scikit-learn", "iris"): _jbytes(
            [{"id": IRIS_SHA, "date": "2022-06-20T14:17:01.000Z"}]
        ),
        revision_url("dataset", "scikit-learn", "iris", IRIS_SHA): _jbytes(
            {
                "id": "scikit-learn/iris",
                "sha": IRIS_SHA,
                "createdAt": "2022-06-20T14:10:10.000Z",
                "lastModified": "2022-06-20T14:17:01.000Z",
                "gated": False,
                "cardData": {"license": "cc0-1.0"},
            }
        ),
        tree_url("dataset", "scikit-learn", "iris", IRIS_SHA): _jbytes(
            [
                {
                    "type": "file",
                    "path": "Iris.csv",
                    "oid": "2" * 40,
                    "size": len(csv_bytes),
                }
            ]
        ),
        resolve_url("dataset", "scikit-learn", "iris", IRIS_SHA, "Iris.csv"): csv_bytes,
    }
    scenario = Scenario(
        source=source,
        releases=None,
        answers=answers,
        omitted={"model:org/does-not-exist": "not_found"},
    )
    violations = await check_adapter(HuggingfaceAdapter, scenario)
    assert violations == []
