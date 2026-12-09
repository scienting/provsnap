# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for finding adapters, `provsnap._engine.discovery` (ADR 0031).

Each test installs distributions of its own on a temporary `sys.path`: a
`.dist-info` directory with its metadata and its `entry_points.txt`, beside
the plugin's module, as an installer writes them. The modules build their
adapter classes from a toy module that the test writes beside them, and a
module's name is unique to its test, so `sys.modules` shows which modules
a discovery imported. The built-in adapters are the test's own too, given
through `built_ins`, since the fixture adapter is not part of this test.
"""

import importlib
import importlib.metadata
import itertools
import os
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from importlib.metadata import Distribution, DistributionFinder, PathDistribution
from pathlib import Path
from types import ModuleType
from typing import override

import pytest
from exact_errors import raises_exactly

from provsnap._core.adapters import RESERVED_IDS
from provsnap._core.errors import (
    InternalError,
    PluginIdConflictError,
    PluginInvalidError,
    UnknownSourceError,
)
from provsnap._core.lock import Adapter
from provsnap._engine.discovery import (
    BUILT_IN_ADAPTERS,
    ENTRY_POINT_GROUP,
    PROVSNAP_DISTRIBUTION,
    BuiltIn,
    discover,
)

HOST = "https://data.example.org"

TOY = '''\
import pyarrow as pa

from provsnap._core.adapters import (
    Ceilings,
    ColumnRole,
    RecordSetDeclaration,
    SelectionRule,
)


async def _method(self, *args):
    raise NotImplementedError


def make(source_id, hosts, *, declared_id=None, methods=True, limited=None):
    """Build a toy adapter class whose class attributes declare it."""
    schema = pa.schema([
        pa.field("_id", pa.string(), nullable=False),
        pa.field("_public_on", pa.date32()),
        pa.field("_public_precision", pa.string(), nullable=False),
        pa.field("item", pa.string(), nullable=False),
    ])
    declaration = RecordSetDeclaration(
        schema=schema,
        roles={
            "_id": ColumnRole(role="key"),
            "_public_on": ColumnRole(
                role="date.public", basis="first_public", bound="exact",
                accession=True,
            ),
        },
        hashed=frozenset({"_id", "_public_on", "_public_precision", "item"}),
        id_prefix=f"{source_id}.item",
        tier="exact",
        inputs="listed",
        selected_by="item",
    )
    attributes = {
        "id": declared_id or source_id,
        "hosts": tuple(hosts),
        "normalize_version": 1,
        "record_sets": {f"{declared_id or source_id}.items": declaration},
        "selection": SelectionRule(
            parts=frozenset({"ids", "record_sets"}),
            id_pattern="^[a-z0-9]{4}$",
            default_record_sets=frozenset({"items"}),
        ),
        "ceilings": Ceilings(
            max_requests={host: 10 for host in limited or hosts}, max_bytes=1 << 20
        ),
    }
    if methods:
        for name in ("resolve", "plan", "fetch", "normalize"):
            attributes[name] = _method
    return type("Toy", (), attributes)
'''
"""The toy module that each plugin's module builds its class with."""

_TOKENS = itertools.count()


@dataclass
class Site:
    """A directory on `sys.path` where a test installs its distributions."""

    path: Path
    token: str

    def module(self, stem: str, body: str) -> str:
        """Write a module of the test's own, and give its unique name.

        Args:
            stem: What the module is for.
            body: Its source, after the import of the toy module.

        Returns:
            The module's name.
        """
        name = f"provsnap_test_{stem}_{self.token}"
        toy = f"provsnap_test_toy_{self.token}"
        (self.path / f"{name}.py").write_text(f"from {toy} import make\n{body}\n")
        return name

    def plugin(
        self,
        source_id: str,
        *,
        distribution: str = "demo-plugin",
        version: str = "1.0",
        body: str | None = None,
        target: str | None = None,
    ) -> str:
        """Install a distribution with one plugin, and give its module's name.

        Its `.dist-info` directory is named for the module, and
        `metadata` gives the path of its metadata.

        Args:
            source_id: The ID that its entry point claims.
            distribution: The distribution's name.
            version: Its version.
            body: The plugin module's source after the toy import; by default
                one that builds a valid adapter class for `source_id`.
            target: The entry point's object, by default the module's `Adapter`.

        Returns:
            The plugin module's name.
        """
        stem = f"{source_id}_{len(list(self.path.glob('*.dist-info')))}"
        source = body or f"Adapter = make({source_id!r}, [{HOST!r}])"
        name = self.module(stem, source)
        info = self.path / f"{stem}_{self.token}-{version}.dist-info"
        info.mkdir()
        (info / "METADATA").write_text(
            f"Metadata-Version: 2.1\nName: {distribution}\nVersion: {version}\n"
        )
        (info / "entry_points.txt").write_text(
            f"[{ENTRY_POINT_GROUP}]\n{source_id} = {target or f'{name}:Adapter'}\n"
        )
        return name

    def built_in(
        self, source_id: str, body: str, attribute: str = "Adapter"
    ) -> BuiltIn:
        """Write a built-in adapter's module, loaded only when discovery asks.

        Args:
            source_id: The adapter's ID.
            body: The module's source after the toy import.
            attribute: The name of its class.

        Returns:
            The table entry that loads it.
        """
        name = self.module(f"builtin_{source_id}", body)
        return BuiltIn(lambda: importlib.import_module(name), attribute)

    def metadata(self, module: str, version: str = "1.0") -> Path:
        """Give the path of the metadata of the distribution of a plugin.

        Args:
            module: The plugin module's name, as `plugin` gives it.
            version: The distribution's version.

        Returns:
            The path of its `METADATA`.
        """
        stem = module.removeprefix("provsnap_test_")
        return self.path / f"{stem}-{version}.dist-info" / "METADATA"


class Recorded(PathDistribution):
    """A distribution on disk that records the name of each file read from it."""

    def __init__(self, path: Path) -> None:
        """Record the reads of a `.dist-info` directory.

        Args:
            path: The directory.
        """
        super().__init__(path)
        self.reads: list[str] = []

    @override
    def read_text(self, filename: str | os.PathLike[str]) -> str | None:
        """Record the name, and read the file.

        Args:
            filename: The file's name in the directory.

        Returns:
            Its text, or `None` when it is absent.
        """
        self.reads.append(str(filename))
        return super().read_text(filename)


class Finder(DistributionFinder):
    """Finds one distribution when every distribution is listed."""

    def __init__(self, distribution: Distribution) -> None:
        """Find one distribution.

        Args:
            distribution: The distribution.
        """
        self._distribution = distribution

    @override
    def find_distributions(
        self, context: DistributionFinder.Context | None = None
    ) -> Iterator[Distribution]:
        """Give the distribution, unless one is looked up by its name.

        Args:
            context: What the caller looks for.

        Yields:
            The distribution, when no name is asked for.
        """
        if context is None or context.name is None:
            yield self._distribution


@pytest.fixture
def site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Site]:
    """A directory on `sys.path`, with the toy module and no distribution yet."""
    token = f"{next(_TOKENS)}"
    (tmp_path / f"provsnap_test_toy_{token}.py").write_text(TOY)
    monkeypatch.syspath_prepend(str(tmp_path))
    before = set(sys.modules)
    yield Site(tmp_path, token)
    for name in set(sys.modules) - before:
        if name.startswith("provsnap_test_"):
            del sys.modules[name]


def _fixture(site: Site, body: str | None = None) -> dict[str, BuiltIn]:
    host = "https://fixtures.provsnap.invalid"
    return {
        "fixture": site.built_in(
            "fixture", body or f"Adapter = make('fixture', [{host!r}])"
        )
    }


def _loaded(name: str) -> bool:
    return name in sys.modules


def test_the_built_in_table_names_the_fixture_adapter_by_strings() -> None:
    """It holds the built-in adapters, each reserved, importing nothing until asked."""
    assert set(BUILT_IN_ADAPTERS) == {
        "chembl",
        "fixture",
        "huggingface",
        "pubchem",
        "rcsb",
    }
    assert set(BUILT_IN_ADAPTERS) <= RESERVED_IDS
    assert BUILT_IN_ADAPTERS["chembl"].attribute == "ChemblAdapter"
    assert BUILT_IN_ADAPTERS["fixture"].attribute == "FixtureAdapter"
    assert BUILT_IN_ADAPTERS["huggingface"].attribute == "HuggingfaceAdapter"
    assert BUILT_IN_ADAPTERS["pubchem"].attribute == "PubchemAdapter"
    assert BUILT_IN_ADAPTERS["rcsb"].attribute == "RcsbAdapter"
    assert ENTRY_POINT_GROUP == "provsnap.sources"


def test_a_named_plugin_is_loaded_with_its_distribution(site: Site) -> None:
    """Its entry point's distribution is recorded for `context.adapters`."""
    module = site.plugin("demo", distribution="demo-plugin", version="1.0")
    found = discover(["demo"], built_ins={})
    assert list(found) == ["demo"]
    demo = found["demo"]
    assert demo.provenance == Adapter(
        id="demo", distribution="demo-plugin", version="1.0"
    )
    assert not demo.built_in
    assert demo.declarations.id == "demo"
    assert demo.declarations.hosts == (HOST,)
    assert type(demo.adapter) is sys.modules[module].Adapter


def test_listing_imports_nothing_and_only_named_adapters_load(site: Site) -> None:
    """A plugin that the recipe does not name is never imported, broken or not."""
    demo = site.plugin("demo")
    broken = site.plugin(
        "broken", distribution="broken-plugin", body="raise RuntimeError('canary')"
    )
    rcsb = site.plugin("rcsb", distribution="squatter")
    built_ins = _fixture(site)
    found = discover(["fixture"], built_ins=built_ins)
    assert list(found) == ["fixture"]
    assert not any(_loaded(name) for name in (demo, broken, rcsb))
    found = discover(["fixture", "demo", "fixture"], built_ins=built_ins)
    assert list(found) == ["demo", "fixture"]
    assert _loaded(demo)
    assert not _loaded(broken)


def test_a_built_in_adapter_is_provsnap_s_own(site: Site) -> None:
    """Its distribution is provsnap, with provsnap's installed version."""
    found = discover(["fixture"], built_ins=_fixture(site))["fixture"]
    assert found.built_in
    assert found.provenance == Adapter(
        id="fixture",
        distribution=PROVSNAP_DISTRIBUTION,
        version=importlib.metadata.version("provsnap"),
    )


@pytest.mark.parametrize("claimed", ["fixture", "rcsb"])
def test_a_plugin_that_claims_a_reserved_id_conflicts(site: Site, claimed: str) -> None:
    """Exit 2, over the names alone: neither module is imported."""
    module = site.plugin(claimed, distribution="squatter")
    built_ins = _fixture(site)
    with raises_exactly(
        PluginIdConflictError,
        f"the source ID {claimed} is reserved for a built-in adapter, and a"
        " plugin claims it, from squatter",
    ):
        discover([claimed], built_ins=built_ins)
    assert not _loaded(module)
    assert not _loaded(f"provsnap_test_builtin_fixture_{site.token}")


def test_two_plugins_that_claim_one_id_conflict(site: Site) -> None:
    """Each distribution is named, one without a printable name as such."""
    first = site.plugin("demo", distribution="b-plugin")
    second = site.plugin("demo", distribution="a-plugin")
    third = site.plugin("demo", distribution="c\x1bplugin")
    with raises_exactly(
        PluginIdConflictError,
        "two plugins or more claim the source ID demo, from a distribution"
        " without a name of printable ASCII, a-plugin, b-plugin",
    ):
        discover(["demo"], built_ins={})
    assert not any(_loaded(name) for name in (first, second, third))


def test_a_source_with_no_adapter_is_unknown_before_any_import(site: Site) -> None:
    """`lock.unknown_source`, exit 2, also for a reserved ID with no adapter yet."""
    demo = site.plugin("demo")
    for source_id in ("nothing", "rcsb"):
        with raises_exactly(
            UnknownSourceError,
            f"provsnap has no adapter for the source {source_id!r}",
        ):
            discover(["demo", source_id], built_ins={})
    assert not _loaded(demo)


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (
            f"Adapter = make('demo', ['https://Data.example.org'], limited=[{HOST!r}])",
            (
                "the adapter demo declares its hosts as a tuple of distinct"
                " https://<host> or https://<host>:<port>"
            ),
        ),
        (
            "Adapter = make('demo', ['https://data.example.org:443'])",
            (
                "the adapter demo declares a host that is not the canonical text of an"
                " origin"
            ),
        ),
        (
            f"Adapter = make('demo', [{HOST!r}], declared_id='other')",
            "the adapter found for the source ID demo declares another ID",
        ),
        (
            f"Adapter = make('demo', [{HOST!r}], methods=False)",
            "the adapter demo lacks its method resolve",
        ),
        (
            "def Adapter():\n    pass",
            "an adapter is a class whose class attributes declare it",
        ),
    ],
    ids=["host-case", "host-default-port", "another-id", "no-methods", "not-a-class"],
)
def test_a_broken_plugin_is_invalid(site: Site, body: str, message: str) -> None:
    """`plugin.invalid`, exit 2, never echoing what it declared."""
    site.plugin("demo", body=body)
    with raises_exactly(PluginInvalidError, message):
        discover(["demo"], built_ins={})


def test_an_unrelated_plugin_s_metadata_is_never_read(
    site: Site, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Metadata that is not UTF-8 stops no run that names another source."""
    info = tmp_path / "elsewhere" / "unrelated_plugin-1.0.dist-info"
    info.mkdir(parents=True)
    (info / "METADATA").write_bytes(
        b"Metadata-Version: 2.1\nName: unrelated-\xffplugin\nVersion: 1.0\n"
    )
    (info / "entry_points.txt").write_text(
        f"[{ENTRY_POINT_GROUP}]\nunrelated = provsnap_test_absent:Adapter\n"
    )
    unrelated = Recorded(info)
    monkeypatch.setattr(sys, "meta_path", [*sys.meta_path, Finder(unrelated)])
    site.plugin("demo")
    assert list(discover(["demo"], built_ins={})) == ["demo"]
    with raises_exactly(
        UnknownSourceError, "provsnap has no adapter for the source 'nothing'"
    ):
        discover(["nothing"], built_ins={})
    assert "entry_points.txt" in unrelated.reads
    assert "METADATA" not in unrelated.reads


def _not_utf_8(metadata: Path) -> None:
    metadata.write_bytes(
        b"Metadata-Version: 2.1\nName: demo-\xffplugin\nVersion: 1.0\n"
    )


def _a_link_loop(metadata: Path) -> None:
    metadata.unlink()
    metadata.symlink_to(metadata)


@pytest.mark.parametrize(
    "spoil", [_not_utf_8, _a_link_loop], ids=["not-utf-8", "link-loop"]
)
def test_a_plugin_whose_metadata_cannot_be_read_is_invalid(
    site: Site, spoil: Callable[[Path], None]
) -> None:
    """Its distribution has no name that the lock can record, before an import."""
    module = site.plugin("demo")
    spoil(site.metadata(module))
    with raises_exactly(
        PluginInvalidError,
        "the plugin for the source ID demo comes from no distribution with a name"
        " and a version of printable ASCII",
    ):
        discover(["demo"], built_ins={})
    assert not _loaded(module)


@pytest.mark.parametrize(
    ("distribution", "version"),
    [("demo plugin", "1.0"), ("demo-plugin", "1.0 beta")],
)
def test_a_plugin_whose_distribution_cannot_be_recorded_is_invalid(
    site: Site, distribution: str, version: str
) -> None:
    """The lock records a name and a version of printable ASCII, before an import."""
    module = site.plugin("demo", distribution=distribution, version=version)
    with raises_exactly(
        PluginInvalidError,
        "the plugin for the source ID demo comes from no distribution with a name"
        " and a version of printable ASCII",
    ):
        discover(["demo"], built_ins={})
    assert not _loaded(module)


def test_a_plugin_s_own_exception_is_raised_as_it_is(site: Site) -> None:
    """It is not provsnap's error, and ranks at the internal place, exit 1."""
    site.plugin("demo", body="raise RuntimeError('the plugin failed')")
    with pytest.raises(RuntimeError, match=r"^the plugin failed$"):
        discover(["demo"], built_ins={})
    site.plugin(
        "other",
        distribution="other-plugin",
        body=(
            f"class Adapter(make('other', [{HOST!r}])):\n"
            "    def __init__(self):\n"
            "        raise LookupError('made badly')"
        ),
    )
    with pytest.raises(LookupError, match=r"^made badly$"):
        discover(["other"], built_ins={})


@pytest.mark.parametrize(
    ("body", "attribute"),
    [
        ("Adapter = make('fixture', ['https://Fixtures.provsnap.invalid'])", "Adapter"),
        (
            (
                "from provsnap._core.errors import PluginInvalidError\n"
                "raise PluginInvalidError('a plan refused while importing')"
            ),
            "Adapter",
        ),
    ],
    ids=["declaration", "import"],
)
def test_a_broken_built_in_adapter_is_a_defect(
    site: Site, body: str, attribute: str
) -> None:
    """What would be `plugin.invalid` in a plugin is exit 1, caused by it."""
    built_ins = {"fixture": site.built_in("fixture", body, attribute)}
    caught: list[InternalError] = []
    with raises_exactly(
        InternalError,
        "the built-in adapter fixture breaks a rule of the adapter protocol",
    ):
        try:
            discover(["fixture"], built_ins=built_ins)
        except InternalError as error:
            caught.append(error)
            raise
    assert [type(error.__cause__) for error in caught] == [PluginInvalidError]


def test_a_built_in_module_without_its_class_is_a_defect(site: Site) -> None:
    """The table names the class as a string, which the module must define."""
    built_ins = {"fixture": site.built_in("fixture", "Other = 1", "FixtureAdapter")}
    with raises_exactly(
        InternalError, "the module of the built-in adapter fixture lacks its class"
    ):
        discover(["fixture"], built_ins=built_ins)


def test_a_built_in_adapter_has_a_reserved_id() -> None:
    """A table entry under any other ID is a defect."""

    def load() -> ModuleType:
        raise AssertionError

    with raises_exactly(InternalError, "a built-in adapter's ID is a reserved ID"):
        discover(["demo"], built_ins={"demo": BuiltIn(load, "Adapter")})


def _plan_refused() -> None:
    msg = "the plan requests one URL twice"
    raise PluginInvalidError(msg)


@pytest.mark.parametrize("built_in", [True, False])
def test_checking_raises_a_built_in_s_break_as_a_defect(
    site: Site,
    built_in: bool,  # noqa: FBT001 - a parameter of the test
) -> None:
    """A plugin's break stays `plugin.invalid`; a built-in adapter's is exit 1."""
    site.plugin("demo")
    found = discover(["demo", "fixture"], built_ins=_fixture(site))
    adapter = found["fixture" if built_in else "demo"]
    with adapter.checking():
        pass
    check: Callable[[], None] = _plan_refused
    if built_in:
        with (
            raises_exactly(
                InternalError,
                "the built-in adapter fixture breaks a rule of the adapter protocol",
            ),
            adapter.checking(),
        ):
            check()
    else:
        with (
            raises_exactly(PluginInvalidError, "the plan requests one URL twice"),
            adapter.checking(),
        ):
            check()
