# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Finding the adapter of each source that a recipe names (ADR 0031).

An adapter is either built into provsnap or a plugin. The built-in adapters
are a fixed table, `BUILT_IN_ADAPTERS`, of each source ID and a loader that
imports the adapter's module by its literal name, so that the layering
guard can check it, with the name of its class. The IDs of the built-in
adapters, and the IDs `rcsb`, `pubchem`, and `chembl` that later built-in
adapters take, are reserved (`RESERVED_IDS`). A plugin is an entry point of
the group `provsnap.sources`, whose name is the source ID that it claims.

`discover` finds the adapter of each source ID that a recipe names:

1. It lists the plugins' entry points, which imports nothing, and checks
   their claims over the names alone: a plugin that claims a reserved ID,
   and two entry points that claim one ID, fail with `plugin.id_conflict`,
   exit 2. Only the entry points of the IDs that the recipe names are
   checked, and only their distributions' metadata is read, so a broken
   plugin that the recipe does not use never stops a run.
2. A source ID with neither a built-in adapter nor a plugin fails with
   `lock.unknown_source`, exit 2, before anything is imported.
3. Only then does it import the module of each adapter that the recipe
   names, and no other. It checks the adapter's class: its declarations by
   `check_declarations`, an ID equal to the ID it was found by, hosts each
   in the canonical form of the network edge, and the four methods of the
   protocol. A plugin that fails a check fails with `plugin.invalid`, exit
   2; the same in a built-in adapter is a defect in provsnap, raised as an
   `InternalError`, exit 1. An exception that a plugin's own code raises,
   as it is imported or made, is not provsnap's, and is raised as it is: it
   ranks at the internal place, exit 1 (ADR 0070).
4. It makes each adapter by calling its class with no arguments, since an
   adapter declares itself in class attributes. It records the distribution
   that supplied it, for the lock's `context.adapters`: a plugin's own, from
   its entry point, and provsnap's for a built-in adapter. A plugin whose
   distribution has no name and version of printable ASCII, as the lock
   records them, fails with `plugin.invalid`, and so does one whose
   metadata cannot be read.

A plugin is code that the user installed and runs, with no sandbox. The
checks above keep a broken plugin from writing a lock that breaks the lock
specification, and the context keeps it to its own hosts; they do not
confine it.

A message names a source ID that the recipe or an entry point gives, and a
distribution by its name only when that is printable ASCII; it never holds
a value that a plugin declared.

`discover` imports modules, which reads the disk, so an async caller runs
it in a worker thread.
"""

import re
from collections.abc import Callable, Generator, Iterable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from importlib import import_module
from importlib.metadata import EntryPoint, entry_points, version
from types import MappingProxyType, ModuleType
from typing import Final, cast

from provsnap._core.adapters import (
    RESERVED_IDS,
    AdapterDeclarations,
    check_declarations,
    check_plugin_claims,
)
from provsnap._core.errors import (
    InternalError,
    PluginInvalidError,
    UnknownSourceError,
)
from provsnap._core.lock import Adapter
from provsnap._core.model import PRINTABLE_PATTERN
from provsnap._net.urls import origin_from_text
from provsnap._ports import SourceAdapter

__all__ = [
    "BUILT_IN_ADAPTERS",
    "ENTRY_POINT_GROUP",
    "PROVSNAP_DISTRIBUTION",
    "BuiltIn",
    "FoundAdapter",
    "discover",
]

ENTRY_POINT_GROUP: Final = "provsnap.sources"
"""The entry-point group of the plugins, each named by the source ID it claims."""

PROVSNAP_DISTRIBUTION: Final = "provsnap"
"""The distribution that supplies each built-in adapter."""

METHODS: Final = ("resolve", "plan", "fetch", "normalize")
"""The methods of the adapter protocol, which an adapter's class has."""

_PRINTABLE = re.compile(PRINTABLE_PATTERN)
_UNNAMED = "a distribution without a name of printable ASCII"


@dataclass(frozen=True, slots=True)
class BuiltIn:
    """How to load one built-in adapter.

    Attributes:
        load: Imports the adapter's module, by its literal name.
        attribute: The name of the adapter's class in that module.
    """

    load: Callable[[], ModuleType]
    attribute: str


def _chembl_module() -> ModuleType:
    return import_module("provsnap.sources.chembl")


def _fixture_module() -> ModuleType:
    return import_module("provsnap.sources.fixture")


def _huggingface_module() -> ModuleType:
    return import_module("provsnap.sources.huggingface")


def _pubchem_module() -> ModuleType:
    return import_module("provsnap.sources.pubchem")


def _rcsb_module() -> ModuleType:
    return import_module("provsnap.sources.rcsb")


BUILT_IN_ADAPTERS: Final[Mapping[str, BuiltIn]] = MappingProxyType(
    {
        "chembl": BuiltIn(_chembl_module, "ChemblAdapter"),
        "fixture": BuiltIn(_fixture_module, "FixtureAdapter"),
        "huggingface": BuiltIn(_huggingface_module, "HuggingfaceAdapter"),
        "pubchem": BuiltIn(_pubchem_module, "PubchemAdapter"),
        "rcsb": BuiltIn(_rcsb_module, "RcsbAdapter"),
    }
)
"""The built-in adapters, by source ID."""


@dataclass(frozen=True, slots=True, kw_only=True)
class FoundAdapter:
    """The adapter of one source, made and checked.

    Attributes:
        adapter: The adapter.
        declarations: Its declarations, as `check_declarations` checked them.
        provenance: Its ID and the name and version of the distribution that
            supplied it, as the lock's `context.adapters` records them.
        built_in: Whether provsnap supplies it.
    """

    adapter: SourceAdapter
    declarations: AdapterDeclarations
    provenance: Adapter
    built_in: bool

    @contextmanager
    def checking(self) -> Generator[None]:
        """Raise a break of the protocol by a built-in adapter as the defect it is.

        A plugin's break of a rule, such as a plan that the core refuses,
        stays `plugin.invalid`, exit 2; the same in a built-in adapter is a
        defect in provsnap, raised as an `InternalError` caused by it.

        Yields:
            Nothing; the block runs inside.

        Raises:
            InternalError: If the adapter is built in and the block raises a
                `PluginInvalidError`.
        """
        if not self.built_in:
            yield
            return
        try:
            yield
        except PluginInvalidError as error:
            raise _defect(self.provenance.id) from error


def discover(
    source_ids: Iterable[str],
    *,
    built_ins: Mapping[str, BuiltIn] = BUILT_IN_ADAPTERS,
) -> dict[str, FoundAdapter]:
    """Find, load, and check the adapter of each source ID that a recipe names.

    Args:
        source_ids: The source IDs that the recipe names.
        built_ins: The built-in adapters, by source ID, each a reserved ID.

    Returns:
        The adapter of each source ID, in byte order of the IDs.

    Raises:
        InternalError: If `built_ins` names an ID that is not reserved, or a
            built-in adapter is defective.
        PluginIdConflictError: If a plugin claims a reserved ID that the
            recipe names, or two entry points claim one such ID.
        UnknownSourceError: If no adapter serves a source ID.
        PluginInvalidError: If a plugin's class breaks a rule of the adapter
            protocol, or its distribution has no printable name and version.
    """
    if not set(built_ins) <= RESERVED_IDS:
        msg = "a built-in adapter's ID is a reserved ID"
        raise InternalError(msg)
    named = sorted(set(source_ids))
    # Reading a distribution's name reads its metadata, which an unrelated
    # plugin's could hold unreadable, so only the claims of the IDs that the
    # recipe names are read.
    claimed = [
        entry_point
        for entry_point in entry_points(group=ENTRY_POINT_GROUP)
        if entry_point.name in named
    ]
    check_plugin_claims(
        named, [(entry_point.name, _shown(entry_point)) for entry_point in claimed]
    )
    # The check leaves at most one entry point for each ID that the recipe
    # names.
    plugins = {entry_point.name: entry_point for entry_point in claimed}
    for source_id in named:
        if source_id not in built_ins and source_id not in plugins:
            msg = f"provsnap has no adapter for the source {source_id!r}"
            raise UnknownSourceError(msg)
    found: dict[str, FoundAdapter] = {}
    for source_id in named:
        built_in = built_ins.get(source_id)
        if built_in is None:
            found[source_id] = _plugin(source_id, plugins[source_id])
        else:
            found[source_id] = _built_in(source_id, built_in)
    return found


def _built_in(source_id: str, built_in: BuiltIn) -> FoundAdapter:
    try:
        module = built_in.load()
        adapter_class = getattr(module, built_in.attribute, None)
        if adapter_class is None:
            msg = f"the module of the built-in adapter {source_id} lacks its class"
            raise InternalError(msg)
        declarations = _checked(source_id, adapter_class)
    except PluginInvalidError as error:
        raise _defect(source_id) from error
    provenance = Adapter(
        id=source_id,
        distribution=PROVSNAP_DISTRIBUTION,
        version=version(PROVSNAP_DISTRIBUTION),
    )
    return FoundAdapter(
        adapter=_make(adapter_class),
        declarations=declarations,
        provenance=provenance,
        built_in=True,
    )


def _plugin(source_id: str, entry_point: EntryPoint) -> FoundAdapter:
    name, number = _distribution(entry_point)
    if name is None or number is None:
        msg = (
            f"the plugin for the source ID {source_id} comes from no distribution"
            " with a name and a version of printable ASCII"
        )
        raise PluginInvalidError(msg)
    adapter_class = entry_point.load()
    declarations = _checked(source_id, adapter_class)
    provenance = Adapter(id=source_id, distribution=name, version=number)
    return FoundAdapter(
        adapter=_make(adapter_class),
        declarations=declarations,
        provenance=provenance,
        built_in=False,
    )


def _checked(source_id: str, adapter_class: object) -> AdapterDeclarations:
    declarations = check_declarations(adapter_class)
    if declarations.id != source_id:
        msg = f"the adapter found for the source ID {source_id} declares another ID"
        raise PluginInvalidError(msg)
    if any(origin_from_text(host) is None for host in declarations.hosts):
        msg = (
            f"the adapter {source_id} declares a host that is not the canonical"
            " text of an origin"
        )
        raise PluginInvalidError(msg)
    for method in METHODS:
        if not callable(getattr(adapter_class, method, None)):
            msg = f"the adapter {source_id} lacks its method {method}"
            raise PluginInvalidError(msg)
    return declarations


def _make(adapter_class: object) -> SourceAdapter:
    # `check_declarations` has checked that it is a class.
    if not isinstance(adapter_class, type):
        msg = "an adapter is a class"
        raise InternalError(msg)
    return cast("SourceAdapter", adapter_class())


def _defect(source_id: str) -> InternalError:
    return InternalError(
        f"the built-in adapter {source_id} breaks a rule of the adapter protocol"
    )


def _distribution(entry_point: EntryPoint) -> tuple[str | None, str | None]:
    # The name and version of the entry point's distribution, each kept only
    # when the lock can record it: printable ASCII.
    dist = entry_point.dist
    if dist is None:
        return None, None
    try:
        name, number = dist.name, dist.version
    except (KeyError, OSError, ValueError):
        # A field that the metadata lacks raises `KeyError` on the newer
        # minors, and is `None` on the older ones. Metadata that cannot be
        # read, such as text that is not UTF-8, which raises
        # `UnicodeDecodeError`, gives neither.
        return None, None
    return _printable(name), _printable(number)


def _shown(entry_point: EntryPoint) -> str:
    # A distribution as a message names it: never text that is not printable
    # ASCII.
    name, _ = _distribution(entry_point)
    return _UNNAMED if name is None else name


def _printable(text: object) -> str | None:
    if type(text) is str and _PRINTABLE.fullmatch(text) is not None:
        return text
    return None
