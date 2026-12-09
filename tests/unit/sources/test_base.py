# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the adapter base class and the names of `provsnap.sources`.

The default `fetch` runs against a fake context: an API request goes through
`read_api` and a file through `download`, in plan order, one at a time, and
the first failure ends it. The module exports the protocol and its values as
the same objects that `provsnap._ports` and the core define, and no module
of the package imports the engine's layers, even for types only.
"""

import ast
import re
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from types import MappingProxyType
from typing import override

import pyarrow as pa
import pytest
from exact_errors import raises_exactly
from unit.sources.fake_context import FakeContext

import provsnap.sources
from provsnap import _ports
from provsnap._core import adapters, recipe, selection
from provsnap._core.adapters import check_declarations
from provsnap._core.errors import PluginInvalidError, UpstreamError
from provsnap.sources import (
    AdapterContext,
    BaseAdapter,
    Ceilings,
    NormalizedSource,
    Pin,
    Plan,
    PlannedRequest,
    RecordSetDeclaration,
    Resolution,
    ResponseClass,
    Retrieved,
    SelectionRule,
    SourceAdapter,
)

EXPORTS = [
    "MISSING_REASONS",
    "AdapterContext",
    "BaseAdapter",
    "Ceilings",
    "ColumnRole",
    "ContentEncoding",
    "MissingReason",
    "NormalizedSource",
    "Pin",
    "Plan",
    "PlannedRequest",
    "RecordSetDeclaration",
    "Release",
    "Resolution",
    "ResponseClass",
    "Retrieved",
    "SelectionRule",
    "SourceAdapter",
]

ORIGIN = "https://data.example.org"


class _Minimal(BaseAdapter):
    """An adapter that writes the three methods and keeps the default `fetch`."""

    @override
    async def resolve(
        self, context: AdapterContext, source: NormalizedSource
    ) -> Resolution:
        del context, source
        return Resolution(releases=None)

    @override
    async def plan(
        self, context: AdapterContext, source: NormalizedSource, pin: Pin
    ) -> Plan:
        del context, source, pin
        return Plan(requests=(), missing={})

    @override
    async def normalize(
        self, context: AdapterContext, source: NormalizedSource, retrieved: Retrieved
    ) -> AsyncIterator[tuple[str, pa.RecordBatch]]:
        del context, source, retrieved
        for pair in ():
            yield pair


def _api(path: str) -> PlannedRequest:
    return PlannedRequest(
        url=f"{ORIGIN}/{path}", response_class=ResponseClass.API, normalized=True
    )


def _file(path: str) -> PlannedRequest:
    return PlannedRequest(
        url=f"{ORIGIN}/{path}",
        response_class=ResponseClass.FILE,
        normalized=True,
        size=3,
        artifact=path,
    )


@pytest.mark.anyio
async def test_the_default_fetch_reads_an_api_request_with_its_body() -> None:
    """An `api` request goes through `read_api`, which hands back the body."""
    context = FakeContext({f"{ORIGIN}/a.json": b"{}"})
    request = _api("a.json")
    retrieved = await _Minimal().fetch(context, Plan(requests=(request,), missing={}))
    assert all(
        got is made for got, made in zip(retrieved, context.produced, strict=True)
    )
    assert retrieved[0].request is request
    assert retrieved[0].body == b"{}"
    assert context.reads == [request]


@pytest.mark.anyio
async def test_the_default_fetch_downloads_a_file_request_as_a_blob() -> None:
    """A `file` request goes through `download`, and its bytes stay a blob."""
    context = FakeContext({f"{ORIGIN}/b.gz": b"abc"})
    request = _file("b.gz")
    retrieved = await _Minimal().fetch(context, Plan(requests=(request,), missing={}))
    assert all(
        got is made for got, made in zip(retrieved, context.produced, strict=True)
    )
    assert retrieved[0].request is request
    assert retrieved[0].body is None
    assert context.blobs[retrieved[0].raw_sha256] == b"abc"


@pytest.mark.anyio
async def test_the_default_fetch_sends_the_requests_in_plan_order() -> None:
    """One retrieved artifact for each request, sent and returned in plan order."""
    requests = (_file("c.gz"), _api("a.json"), _file("b.gz"), _api("d.json"))
    context = FakeContext({request.url: request.url.encode() for request in requests})
    retrieved = await _Minimal().fetch(context, Plan(requests=requests, missing={}))
    assert context.reads == list(requests)
    assert [item.request for item in retrieved] == list(requests)
    assert all(
        got is made for got, made in zip(retrieved, context.produced, strict=True)
    )


@pytest.mark.anyio
async def test_a_failed_request_ends_the_default_fetch() -> None:
    """The first failure is raised as it is, and no later request is sent."""
    requests = (_api("a.json"), _file("b.gz"), _api("c.json"))
    failure = UpstreamError("the host answered 503 after every retry")
    context = FakeContext(
        {
            requests[0].url: b"{}",
            requests[1].url: failure,
            requests[2].url: b"{}",
        }
    )
    with raises_exactly(UpstreamError, "the host answered 503 after every retry"):
        await _Minimal().fetch(context, Plan(requests=requests, missing={}))
    assert context.reads == list(requests[:2])


def test_the_base_class_leaves_three_methods_to_the_subclass() -> None:
    """`fetch` has a default; `resolve`, `plan`, and `normalize` do not."""
    assert BaseAdapter.__abstractmethods__ == {"resolve", "plan", "normalize"}
    adapter: SourceAdapter = _Declared()
    assert check_declarations(_Declared).id == adapter.id


def test_a_subclass_that_leaves_out_a_declaration_is_refused() -> None:
    """The base class annotates the declarations and assigns none of them."""
    with raises_exactly(
        PluginInvalidError, "the adapter class lacks its declaration id"
    ):
        check_declarations(_Minimal)


class _Declared(_Minimal):
    """The minimal adapter with its six declarations."""

    id = "demo"
    hosts = (ORIGIN,)
    normalize_version = 1
    record_sets: Mapping[str, RecordSetDeclaration] = MappingProxyType(
        {
            "demo.items": RecordSetDeclaration(
                schema=pa.schema(
                    [
                        pa.field("_id", pa.string(), nullable=False),
                        pa.field("_public_on", pa.date32()),
                        pa.field("_public_precision", pa.string(), nullable=False),
                    ]
                ),
                roles={
                    "_id": adapters.ColumnRole(role="key"),
                    "_public_on": adapters.ColumnRole(
                        role="date.public",
                        basis="created",
                        bound="exact",
                        accession=True,
                    ),
                },
                hashed=frozenset({"_id", "_public_on", "_public_precision"}),
                id_prefix="demo.item",
                tier="forward",
                inputs="observed",
                selected_by=None,
            )
        }
    )
    selection = SelectionRule(
        parts=frozenset({"record_sets"}),
        id_pattern=None,
        default_record_sets=frozenset({"items"}),
    )
    ceilings = Ceilings(max_requests={ORIGIN: 1}, max_bytes=0)


def test_the_module_exports_the_protocol_and_its_values() -> None:
    """`__all__` is the committed list, and each name is the defining module's own."""
    assert provsnap.sources.__all__ == EXPORTS
    defined_in = {
        "AdapterContext": _ports,
        "Resolution": _ports,
        "SourceAdapter": _ports,
        "NormalizedSource": recipe,
        "Release": recipe,
        "Pin": selection,
        "BaseAdapter": provsnap.sources,
    }
    for name in EXPORTS:
        home = defined_in.get(name, adapters)
        assert getattr(provsnap.sources, name) is getattr(home, name), name


def test_the_module_says_that_a_plugin_runs_with_no_sandbox() -> None:
    """The adapter author's documentation states what installing a plugin means."""
    text = re.sub(r"\s+", " ", provsnap.sources.__doc__ or "")
    assert "A plugin is code the user runs, with the user's privileges" in text
    assert "and with no sandbox." in text
    assert "provisional until provsnap 0.1" in text


FORBIDDEN = (
    "httpx2",
    "provsnap._engine",
    "provsnap._net",
    "provsnap._store",
    "provsnap.cli",
    "provsnap.testing",
    "sqlite3",
)


def _imported(tree: ast.Module) -> list[str]:
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            names.append(node.module)
            names.extend(f"{node.module}.{alias.name}" for alias in node.names)
    return names


def test_no_module_of_the_package_imports_the_engine_layers() -> None:
    """Types come from the ports and the core, under `TYPE_CHECKING` as well."""
    package = Path(provsnap.sources.__file__).parent
    modules = sorted(package.rglob("*.py"))
    assert len(modules) >= 4
    for module in modules:
        tree = ast.parse(module.read_text(encoding="utf-8"))
        for name in _imported(tree):
            assert not any(
                name == layer or name.startswith(f"{layer}.") for layer in FORBIDDEN
            ), (module.name, name)
