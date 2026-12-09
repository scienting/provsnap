# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The adapter contract suite: a scenario, and the run that checks an adapter in it.

`check_adapter` runs an adapter's four methods in a `FakeContext` and returns
every violation of the protocol's rules that it sees (ADR 0084). The rules
that the core already states are checked by the core's own functions: an
adapter's declarations by `provsnap._core.adapters.check_declarations`, a URL
planned twice by `provsnap._core.planning.check_plans`, and the accounting of
the requested IDs by `provsnap._core.planning.account_requested`. What it
checks of each batch that `normalize` yields is the engine's list of checks.
"""

import inspect
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Awaitable,
    Callable,
    Mapping,
)
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TypeGuard, cast, override

import pyarrow as pa

from provsnap._core.adapters import (
    AdapterDeclarations,
    Plan,
    RecordSetDeclaration,
    check_declarations,
    with_record_sets,
)
from provsnap._core.arrow_types import type_name_of
from provsnap._core.canonical import MAX_INTEGER, JsonValue
from provsnap._core.errors import (
    DataError,
    InternalError,
    PlanOverCeilingError,
    PluginInvalidError,
    UsageError,
)
from provsnap._core.planning import SourcePlan, account_requested, check_plans
from provsnap._core.recipe import (
    AnnotationLabels,
    Listed,
    NormalizedSource,
    Release,
    normalize_recipe,
    parse_recipe,
    recipe_files,
    resolve_pin,
)
from provsnap._core.records import check_record_id, record_object
from provsnap._core.schema import DESCRIBED_RESERVED_COLUMNS
from provsnap._core.selection import MissingReason, Pin
from provsnap._core.urls import ParsedUrl, parse_https_url
from provsnap._ports import Resolution, Retrieved, SourceAdapter
from provsnap.testing._context import AnswerMap, FakeContext, SqlRunner

__all__ = ["Scenario", "check_adapter"]

_STRING_TYPES = frozenset({"string", "list<string>"})


_METHODS = ("resolve", "plan", "fetch", "normalize")
"""The four methods of an adapter."""


class _Stopped:
    """What a call of the adapter's gives when it raised after a refusal."""


_STOPPED = _Stopped()


class _Unawaitable:
    """What a call of the adapter's gives when its method returned nothing to await."""


_UNAWAITABLE = _Unawaitable()

_OMITTED_REASONS = frozenset({"removed", "not_found", "after_pin"})
"""The reasons that a scenario without a window may give an omitted ID."""

_WINDOW_OMITTED_REASONS = _OMITTED_REASONS | {"outside_window"}
"""The reasons that a windowed scenario may give an omitted ID."""


def _valid_answer_key(key: object) -> bool:
    return type(key) is str or (
        type(key) is tuple
        and len(key) == 2  # noqa: PLR2004 - `(url, body)`
        and type(key[0]) is str
        and type(key[1]) is bytes
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class Scenario:
    """What upstream holds for one run of the contract suite.

    Attributes:
        source: The recipe's source, normalized as a run normalizes it;
            `Scenario.source_from_recipe` builds one from a recipe's text.
            The suite does not check a source built otherwise against the
            adapter's declarations.
        releases: The release listing: the releases that upstream lists, or
            `None` for a source without releases. The pin comes from it and
            from what `source` states, as "The Pin" in the lock specification
            resolves one.
        answers: The bytes that the fake context answers for each URL (a
            string) or read-only POST request (a `(url, body)` pair).
        omitted: The requested IDs whose record the answers leave out, each
            mapped to the reason that the accounting must give it in
            `select.missing`: `removed`, `not_found`, `after_pin`, or (when
            `source.window` is set) `outside_window`. Every other requested
            ID must be answered by a record.
        pin: The resolved pin, which `plan` is given; not given.

    Raises:
        UsageError: If a field is of the wrong type, or an omitted ID is not
            one that the source requests or has a reason that does not fit.
        InvalidPinError: If the source's `as_of` or `release` does not fit
            the release listing.
    """

    source: NormalizedSource
    releases: tuple[Release, ...] | None
    answers: AnswerMap
    omitted: Mapping[str, MissingReason] = field(default_factory=dict)
    sql_runner: SqlRunner | None = None
    pin: Pin = field(init=False, repr=False, compare=False)

    __hash__ = None
    """Not hashable: it holds a mapping, which is not."""

    def __post_init__(self) -> None:
        """Check the fields, and resolve the pin."""
        if type(self.source) is not NormalizedSource:
            msg = "a scenario's source is a NormalizedSource"
            raise UsageError(msg)
        if self.releases is not None and (
            type(self.releases) is not tuple
            or not all(type(release) is Release for release in self.releases)
        ):
            msg = "a scenario's releases are None or a tuple of Release"
            raise UsageError(msg)
        if not isinstance(self.answers, Mapping) or not all(
            _valid_answer_key(key) and type(body) is bytes
            for key, body in self.answers.items()
        ):
            msg = "a scenario's answers map each URL, a string, to its bytes"
            raise UsageError(msg)
        requested = frozenset(self.source.ids or ())
        allowed_reasons = (
            _WINDOW_OMITTED_REASONS
            if self.source.window is not None
            else _OMITTED_REASONS
        )
        if not isinstance(self.omitted, Mapping) or not all(
            one in requested and reason in allowed_reasons
            for one, reason in self.omitted.items()
        ):
            msg = (
                "a scenario's omitted IDs map IDs that its source requests to the"
                " reason removed, not_found, or after_pin"
            )
            raise UsageError(msg)
        object.__setattr__(self, "answers", MappingProxyType(dict(self.answers)))
        object.__setattr__(self, "omitted", MappingProxyType(dict(self.omitted)))
        pin = resolve_pin(self.source.as_of, self.source.release, self.releases)
        object.__setattr__(self, "pin", Pin.model_validate(pin))

    @override
    def __repr__(self) -> str:
        """Show the scenario's sizes, and no byte of an answer.

        Returns:
            The class name, the source's ID, and the number of releases,
            answers, and omitted IDs.
        """
        releases = "no releases" if self.releases is None else len(self.releases)
        return (
            f"Scenario({self.source.id}, releases {releases}, answers"
            f" {len(self.answers)}, omitted {len(self.omitted)})"
        )

    @classmethod
    def source_from_recipe(
        cls,
        adapter_class: type[SourceAdapter],
        recipe: str,
        *,
        files: Mapping[str, bytes] | None = None,
        labels: AnnotationLabels | None = None,
        listed: Listed | None = None,
    ) -> NormalizedSource:
        """Normalize a recipe's one source with an adapter's declarations.

        It reads the text of a recipe with one source, the adapter's, and
        normalizes it through the core with the adapter's checked
        declarations, as a run does. So a scenario built on its result holds
        a source that a run could produce: IDs that keep the selection rule's
        grammar, sorted and each once, and the record sets that the selection
        names or the defaults.

        Args:
            adapter_class: The adapter's class, whose declarations the source
                is normalized by.
            recipe: The text of a recipe, as its file holds it, with one
                `[[source]]` table, whose `id` is the adapter's.
            files: The bytes of each file that the recipe names, such as an
                `ids_file`, by its path as the recipe writes it; `None` for
                none.
            labels: Optional `AnnotationLabels` for `pubchem` label filters.
            listed: Optional `Listed` upstream source tables for `pubchem` or
                `chembl` source filters.

        Returns:
            The normalized source, as a scenario takes it.

        Raises:
            UsageError: If `recipe` is not text, `files` does not map strings
                to `bytes`, the recipe holds another source than the
                adapter's or more than one, or it names a file that `files`
                lacks.
            PluginInvalidError: If the adapter's declarations break a rule of
                the protocol.
            ProvsnapError: Each error with which a run refuses the recipe,
                such as an `InvalidRecipeError` or an
                `InvalidSelectionIdError`.
        """
        declarations = check_declarations(adapter_class)
        if type(recipe) is not str:
            msg = "a scenario's recipe is the text of a recipe"
            raise UsageError(msg)
        given = {} if files is None else files
        if not isinstance(given, Mapping) or not all(
            type(path) is str and type(data) is bytes for path, data in given.items()
        ):
            msg = "a recipe's files map each path, a string, to its bytes"
            raise UsageError(msg)
        parsed = parse_recipe(recipe)
        if len(parsed.source) != 1 or parsed.source[0].id != declarations.id:
            msg = f"a scenario's recipe holds one source, {declarations.id}"
            raise UsageError(msg)
        if not set(recipe_files(parsed)) <= given.keys():
            msg = "the recipe names a file that the files given do not hold"
            raise UsageError(msg)
        normalized = normalize_recipe(
            parsed,
            dict(given),
            labels=labels,
            listed=listed,
            declared={declarations.id: declarations},
        )
        return normalized.sources[0]


async def check_adapter(
    adapter_class: type[SourceAdapter], scenario: Scenario
) -> list[str]:
    """Run an adapter through its four methods in a fake context, and check it.

    The suite checks the class's declarations and its four methods first,
    and stops there when one is missing or a declaration breaks a rule.
    Otherwise, it makes the adapter with no argument and a `FakeContext`
    bound to its declared hosts and the scenario's answers. It then calls
    `resolve`, `plan` with the scenario's pin, `fetch` with the plan, and
    `normalize` once for each retrieved artifact that the context made and
    whose request is marked for normalizing. Last, it accounts the source's
    requested IDs from the plan's missing IDs and the records.

    What a method gives is checked as the engine checks it, and a wrong one
    is a violation. A `plan` that gives no `Plan`, or a `fetch` that gives
    other than its plan's artifacts in order, ends the run, and a `normalize`
    that yields other than pairs ends that artifact's records. A method that
    raises after its context refused a URL ends what depends on it in the
    same way, and `resolve` ends nothing. An error that the adapter raises for
    any other reason is no violation of the protocol's rules, and propagates.

    Args:
        adapter_class: The adapter's class, whose class attributes declare
            it.
        scenario: What upstream holds, for the adapter's source.

    Returns:
        Each violation, a string that starts with the rule's name and a
        colon, in the order found; none for an adapter that passes.

    Raises:
        UsageError: If `scenario` is not a `Scenario`, or is for another
            source than the adapter's.
    """
    if type(scenario) is not Scenario:
        msg = "check_adapter takes a Scenario"
        raise UsageError(msg)
    try:
        declarations = check_declarations(adapter_class)
    except PluginInvalidError as error:
        return [f"declaration: {error}"]
    lacking = [
        f"missing_method: the adapter class lacks its method {name}"
        for name in _METHODS
        if not callable(getattr(adapter_class, name, None))
    ]
    if lacking:
        return lacking
    source = scenario.source
    if declarations.id != source.id:
        msg = (
            f"the scenario is for the source {source.id}, and the adapter declares"
            f" {declarations.id}"
        )
        raise UsageError(msg)
    adapter = adapter_class()
    run = _Run(
        FakeContext(
            hosts=declarations.hosts,
            answers=scenario.answers,
            sql_runner=scenario.sql_runner,
        )
    )
    dynamic_fn = getattr(adapter, "record_sets_for", None)
    if callable(dynamic_fn):
        try:
            declarations = with_record_sets(declarations, dynamic_fn(source))
        except PluginInvalidError as error:
            return [f"declaration: {error}"]
    await _run_methods(run, adapter, declarations, scenario)
    return run.violations


async def _run_methods(
    run: "_Run",
    adapter: SourceAdapter,
    declarations: AdapterDeclarations,
    scenario: Scenario,
) -> None:
    # The four methods in turn, each checked, and then the accounting.
    context = run.context
    source = scenario.source
    resolution = await run.call(lambda: adapter.resolve(context, source))
    run.add(_resolved(resolution, scenario.releases))
    plan = await _planned(run, adapter, scenario)
    if plan is None:
        return
    run.add(_planned_twice(source, declarations, plan))
    fetched = await _fetched(run, adapter, plan)
    if fetched is None:
        return
    batches = _Batches(declarations, source, run.add)
    for index, retrieved in enumerate(fetched):
        if not context.produced(retrieved):
            batches.complete = False
            run.add(
                f"foreign_retrieved: fetch returns, at its index {index}, a"
                " retrieved artifact that its context did not produce"
            )
        elif retrieved.request is not None and retrieved.request.normalized:
            ended = await run.call(
                _normalizing(adapter, context, source, (index, retrieved), batches)
            )
            if isinstance(ended, _Stopped):
                batches.complete = False
    for violation in _accounting(source, declarations, plan, batches, scenario):
        run.add(violation)


def _resolved(resolution: object, releases: tuple[Release, ...] | None) -> str | None:
    # What `resolve` gave, checked against the scenario's release listing,
    # from which the run would resolve its pin.
    if isinstance(resolution, _Stopped):
        return None
    if isinstance(resolution, _Unawaitable):
        return "resolve_result: resolve returns something that cannot be awaited"
    # Each shape is tested by exact type, as the engine tests it, so that an
    # instance of a subclass is refused here as in a run.
    if type(resolution) is not Resolution:
        return (
            "resolve_result: awaiting resolve gives something other than a Resolution"
        )
    if _listing(resolution.releases) != _listing(releases):
        return (
            "resolve_result: awaiting resolve gives releases other than the"
            " scenario's release listing"
        )
    return None


def _listing(releases: tuple[Release, ...] | None) -> list[tuple[str, str]] | None:
    # A release listing in a fixed order, since the order in which upstream
    # lists its releases says nothing.
    if releases is None:
        return None
    return sorted((release.release, release.date) for release in releases)


async def _planned(
    run: "_Run", adapter: SourceAdapter, scenario: Scenario
) -> Plan | None:
    # The plan, or `None` when `plan` gave none, which ends the run.
    given = await run.call(
        lambda: adapter.plan(run.context, scenario.source, scenario.pin)
    )
    if type(given) is Plan:
        return given
    if isinstance(given, _Unawaitable):
        run.add("plan_result: plan returns something that cannot be awaited")
    elif not isinstance(given, _Stopped):
        run.add("plan_result: awaiting plan gives something other than a Plan")
    return None


async def _fetched(
    run: "_Run", adapter: SourceAdapter, plan: Plan
) -> tuple[Retrieved, ...] | None:
    # What `fetch` returned, when it is a tuple of one retrieved artifact for
    # each planned request, in plan order, each with its request, as the
    # engine takes it; `None` otherwise, which ends the run.
    returned = await run.call(lambda: adapter.fetch(run.context, plan))
    if isinstance(returned, _Stopped):
        return None
    if isinstance(returned, _Unawaitable):
        run.add("fetch_result: fetch returns something that cannot be awaited")
        return None
    if (
        type(returned) is tuple
        and len(returned) == len(plan.requests)
        and all(
            type(item) is Retrieved and item.request == request
            for item, request in zip(returned, plan.requests, strict=True)
        )
    ):
        return cast("tuple[Retrieved, ...]", returned)
    run.add(
        "fetch_result: awaiting fetch gives something other than a tuple of one"
        " retrieved artifact for each planned request, in plan order, each with"
        " its request"
    )
    return None


class _Run:
    """The violations of one run of the suite, in the order found."""

    def __init__(self, context: FakeContext) -> None:
        self.context = context
        self.violations: list[str] = []

    def add(self, violation: str | None) -> None:
        if violation is not None:
            self.violations.append(violation)

    async def call[T](
        self, make: Callable[[], Awaitable[T]]
    ) -> T | _Stopped | _Unawaitable:
        """Await one call of the adapter's, and take the context's refusals.

        Returns:
            What the call returned, `_UNAWAITABLE` when the method returned
            nothing to await, or `_STOPPED` when it raised after its context
            refused a URL, so that what depends on it does not run.
        """
        seen = len(self.context.violations)
        try:
            awaitable = make()
            if not inspect.isawaitable(awaitable):
                return _UNAWAITABLE
            return await awaitable
        except Exception:
            if len(self.context.violations) == seen:
                raise
            return _STOPPED
        finally:
            self.violations.extend(self.context.violations[seen:])


class _Batches:
    """The checks of the batches that `normalize` yields, and the IDs they answer.

    Each batch is checked as the engine checks it. Its record-set name is a
    declared one, it holds no reserved column but the three that a
    description holds, and its schema is the declared one, its metadata
    aside, as the engine compares it. Every column passes Arrow's full
    validation, each record's values keep the core's rules, and each `_id`
    keeps its
    grammar and the declared prefix and is not one that the record set
    already holds.
    """

    def __init__(
        self,
        declarations: AdapterDeclarations,
        source: NormalizedSource,
        add: Callable[[str], None],
    ) -> None:
        self._declared = declarations.record_sets
        self._requested = frozenset(
            f"{source.id}.{short}" for short in source.record_sets
        )
        self._add = add
        self._ids: dict[str, set[str]] = {}
        self.found: list[object] = []
        # Whether every record of the requested record sets was read, so that
        # a requested ID that no record answers is known to be unanswered.
        self.complete = True

    async def check_all(self, index: int, make: Callable[[], object]) -> None:
        """Check what one call of `normalize` yields, pair by pair."""
        pairs = make()
        if not isinstance(pairs, AsyncIterator):
            # A coroutine that is never awaited would warn when collected.
            if inspect.iscoroutine(pairs):
                pairs.close()
            self.complete = False
            self._add(
                f"normalize_result: normalize gives, for the retrieved artifact"
                f" {index}, something other than an asynchronous iterator"
            )
            return
        try:
            number = 0
            async for pair in pairs:
                if not _is_pair(pair):
                    self.complete = False
                    self._add(
                        f"normalize_result: the item {number} that normalize yields"
                        f" for the retrieved artifact {index} is not a pair of a"
                        " record-set name and a record batch"
                    )
                    return
                name, batch = pair
                self._check(
                    f"the batch {number} of the retrieved artifact {index}",
                    name,
                    batch,
                )
                number += 1
        finally:
            if isinstance(pairs, AsyncGenerator):
                await pairs.aclose()

    def _check(self, where: str, name: str, batch: pa.RecordBatch) -> None:
        if name not in self._declared:
            self._add(
                f"undeclared_record_set: {where} names a record set that the adapter"
                " does not declare"
            )
            return
        if name not in self._requested:
            self._add(
                f"unrequested_record_set: {where} names a record set that the"
                " adapter declares and the selection does not request"
            )
            return
        declaration = self._declared[name]
        where = f"{where}, of {name},"
        if not self._schema_matches(where, declaration, batch):
            self.complete = False
            return
        valid = self._valid_columns(where, declaration, batch)
        broken: list[int] = []
        if "_id" in valid:
            ids = batch.column("_id").to_pylist()
            broken = self._check_ids(where, name, declaration, ids)
        if len(valid) == len(declaration.schema):
            self._check_values(where, declaration, batch, frozenset(broken))
        column = declaration.selected_by
        if column is not None and column in valid:
            self.found.extend(batch.column(column).to_pylist())
        elif column is not None:
            self.complete = False

    def _schema_matches(
        self, where: str, declaration: RecordSetDeclaration, batch: pa.RecordBatch
    ) -> bool:
        # Whether the batch's schema is the declared one. A reserved column of
        # the engine's is reported as such, and does not also count as a
        # schema that is not the declared one.
        schema = batch.schema
        for position in reversed(range(len(schema))):
            column = schema.field(position).name
            if column.startswith("_") and column not in DESCRIBED_RESERVED_COLUMNS:
                schema = schema.remove(position)
        if len(schema) != len(batch.schema):
            self._add(
                f"reserved_column: {where} holds a column that starts with _ other"
                " than _id, _public_on, and _public_precision"
            )
        if schema.equals(declaration.schema):
            return True
        self._add(f"schema_mismatch: {where} has a schema that is not the declared one")
        return False

    def _valid_columns(
        self, where: str, declaration: RecordSetDeclaration, batch: pa.RecordBatch
    ) -> set[str]:
        # Each column that passes Arrow's full validation, as the engine
        # validates every batch; a cheap validation skips the UTF-8 of strings
        # and the order of a list's offsets. A column that fails it is never
        # read.
        valid: set[str] = set()
        for column in declaration.schema:
            try:
                batch.column(column.name).validate(full=True)
            except pa.ArrowInvalid:
                if type_name_of(column.type) in _STRING_TYPES:
                    self._add(
                        f"invalid_string: {where} has a column {column.name} whose"
                        " strings fail Arrow's full validation"
                    )
                else:
                    self._add(
                        f"invalid_column: {where} has a column {column.name} that"
                        " fails Arrow's full validation"
                    )
                continue
            valid.add(column.name)
        return valid

    def _check_ids(
        self,
        where: str,
        name: str,
        declaration: RecordSetDeclaration,
        ids: list[object],
    ) -> list[int]:
        # Each `_id` against its grammar, the declared prefix, and the record
        # set's earlier `_id` values; the rows of those that break the first
        # two.
        checked = [
            (row, _checked_id(value, declaration)) for row, value in enumerate(ids)
        ]
        broken = [row for row, value in checked if value is None]
        if broken:
            self._add(
                f"invalid_id: {where} holds an _id that breaks the grammar of an _id"
                f" or the prefix {declaration.id_prefix}, at {_rows(broken)}"
            )
        held = self._ids.setdefault(name, set())
        repeated: list[int] = []
        for row, value in checked:
            if value is not None:
                if value in held:
                    repeated.append(row)
                held.add(value)
        if repeated:
            self._add(
                f"duplicate_id: {where} holds an _id that an earlier record of {name}"
                f" holds, at {_rows(repeated)}"
            )
        return broken

    def _check_values(
        self,
        where: str,
        declaration: RecordSetDeclaration,
        batch: pa.RecordBatch,
        skipped: frozenset[int],
    ) -> None:
        # The core's checks of each record's values, which the engine runs on
        # every record before it hashes it: one violation for each condition,
        # by its code, with its rows and never a value. A row whose `_id`
        # broke is reported once, as an invalid `_id`.
        names = declaration.schema.names
        columns = [batch.column(name).to_pylist() for name in names]
        rows: dict[str, list[int]] = {}
        for row, values in enumerate(zip(*columns, strict=True)):
            if row in skipped:
                continue
            record = dict(zip(names, values, strict=True))
            try:
                record_object(declaration.description, record)
            except DataError as error:
                rows.setdefault(error.code, []).append(row)
        for code, broken in rows.items():
            self._add(
                f"record_value: {where} holds a record whose values break the rule"
                f" {code}, at {_rows(broken)}"
            )


def _checked_id(value: object, declaration: RecordSetDeclaration) -> str | None:
    # The `_id` when it keeps its grammar and the declared prefix, else `None`.
    try:
        checked = check_record_id(value)
    except DataError:
        return None
    return checked if checked.partition(":")[0] == declaration.id_prefix else None


def _rows(rows: list[int]) -> str:
    if len(rows) == 1:
        return f"row {rows[0]}"
    return f"{len(rows)} rows, the first row {rows[0]}"


def _normalizing(
    adapter: SourceAdapter,
    context: FakeContext,
    source: NormalizedSource,
    retrieved: tuple[int, Retrieved],
    batches: _Batches,
) -> Callable[[], Awaitable[None]]:
    # The call of `normalize` for one retrieved artifact, by its index in what
    # `fetch` returned, with its batches checked as they arrive.
    index, artifact = retrieved

    async def normalize() -> None:
        await batches.check_all(
            index, lambda: adapter.normalize(context, source, artifact)
        )

    return normalize


def _is_pair(item: object) -> TypeGuard[tuple[str, pa.RecordBatch]]:
    # A pair of a record-set name and a record batch, as `normalize` yields.
    # The tuple and the name are of the exact type, as the engine takes them:
    # neither a named tuple nor a member of a string enumeration. The batch is
    # tested with `isinstance`, as the engine tests it. No adapter can make a
    # usable instance of a subclass of `RecordBatch`, so the two tests differ
    # only for a proxy whose `__class__` reports `RecordBatch`, which both
    # accept.
    return (
        type(item) is tuple
        and len(item) == 2  # noqa: PLR2004 - a pair
        and type(item[0]) is str
        and isinstance(item[1], pa.RecordBatch)
    )


def _planned_twice(
    source: NormalizedSource, declarations: AdapterDeclarations, plan: Plan
) -> str | None:
    # The planner's check that no URL is planned twice, comparing canonical
    # URLs through `provsnap._core.urls` as the engine does. The plan's
    # missing IDs are left to the accounting. The ceilings are set as high as
    # a run can set them, since a plan over a declared ceiling breaks no rule
    # of the protocol: a run's flags may raise the ceiling. A plan over even
    # those has planned no URL twice, as the planner checks the URLs first.
    declared_hosts = frozenset(declarations.hosts)
    urls: list[str] = []
    origins: list[str] = []
    for request in plan.requests:
        parsed = parse_https_url(request.url)
        if isinstance(parsed, ParsedUrl):
            urls.append(parsed.text)
            origin = str(parsed.origin)
            origins.append(origin if origin in declared_hosts else "")
        else:
            urls.append(request.url)
            origins.append("")
    planned = SourcePlan(
        source=source,
        declarations=declarations,
        plan=Plan(requests=plan.requests, missing={}),
        origins=tuple(origins),
        urls=tuple(urls),
    )
    try:
        check_plans(
            (planned,),
            max_requests=dict.fromkeys(declarations.hosts, MAX_INTEGER),
            max_bytes=MAX_INTEGER,
        )
    except PlanOverCeilingError:
        return None
    except (PluginInvalidError, InternalError) as error:
        return f"duplicate_url: {error}"
    return None


def _accounting(
    source: NormalizedSource,
    declarations: AdapterDeclarations,
    plan: Plan,
    batches: _Batches,
    scenario: Scenario,
) -> list[str]:
    # The core's accounting of the requested IDs, checked both ways against
    # the scenario: each omitted ID is missing with its reason, and each other
    # requested ID is answered. An ID that the plan did not report missing is
    # known to be unanswered only when every record was read.
    accession = any(
        decl.roles["_public_on"].accession is True
        for decl in declarations.record_sets.values()
    )
    try:
        select = account_requested(
            source,
            plan.missing,
            batches.found,
            pin=scenario.pin,
            excluded=plan.excluded,
            accession=accession,
            parts=plan.parts,
        )
    except (PluginInvalidError, InternalError) as error:
        return [f"unaccounted_id: {error}"]
    # `select_value` writes `missing` as a list of objects with `id` and
    # `reason`.
    listed: dict[str, str] = {}
    for entry in cast("list[JsonValue]", select["missing"]):
        member = cast("dict[str, JsonValue]", entry)
        listed[str(member["id"])] = str(member["reason"])
    violations: list[str] = []
    omitted = scenario.omitted
    for one in source.ids or ():
        reason = listed.get(one)
        expected = omitted.get(one)
        if expected is None:
            if reason is not None and (batches.complete or one in plan.missing):
                violations.append(
                    f"unaccounted_id: the requested ID {one}, whose record the"
                    " scenario's answers hold, is in select.missing with the reason"
                    f" {reason}"
                )
        elif reason is None:
            violations.append(
                f"unaccounted_id: the requested ID {one}, whose record the"
                " scenario's answers leave out, is not in select.missing"
            )
        elif reason != expected:
            violations.append(
                f"unaccounted_id: the requested ID {one} is in select.missing with"
                f" the reason {reason}, and the scenario gives {expected}"
            )
    return violations
