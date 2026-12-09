# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""A run's plans, checked before any planned request is sent, and the accounting of IDs.

**The ceilings** (ADR 0062). Every plan is bounded by a request ceiling for
each host and by a ceiling on the bytes of the files it downloads. Each
adapter declares the ceiling of each of its hosts and its byte ceiling, and
the caller may set either for the run, above or below the declared value, as
the flags of `lock` do. A host that two adapters of the run declare takes the
lower of their two ceilings, so that neither adapter's bound is passed.
`run_ceilings` gives each host's ceiling before the run's client is built,
since the client counts every request of the run toward it, the reads that
planning sends included.

`check_plans` then counts the requests to each host: those that planning
already sent there, as the client counted them, and those of every plan of
the run. A planned request's host is the canonical origin that the caller
computed from its URL, since the pure core parses no URL. A request whose
origin is not a host of its own adapter is counted toward no ceiling: the
adapter's context refuses it before it is sent. The bytes of a plan are the
declared sizes of its file requests, as the store's preflight counts them; a
file of unknown size counts 0 here, and an API response counts toward its
host's ceiling only. A plan over any ceiling is refused with
`plan.over_ceiling` before any planned request is sent. Its message names
each host over its ceiling with its planned and its sent requests and its
ceiling, and each plan over its byte ceiling with its bytes.

**One URL once.** No two planned requests of a run have one URL, compared by
the canonical text that the caller computed: the store would open a second
partial for the second (ADR 0075). Such plans are an adapter's defect.

**Whose defect.** A plan, or a set of records, that breaks a rule of the
adapter protocol (ADR 0031) is a defect of its adapter. For a plugin it is
`plugin.invalid`, a usage error; for a built-in adapter, whose source ID is one
of `provsnap._core.adapters.RESERVED_IDS`, it is a defect in provsnap, an
`InternalError`. The functions here raise the one that fits, so their caller
converts nothing. A rule that two adapters break together, as when both plan
one URL, is a plugin's defect when either is a plugin.

**The accounting** ("`select`" in the lock specification). Every ID that a
selection requests is in `select.ids`, and either a record answers it or it
is in `select.missing` with its reason. An ID that `plan` reported missing
has the reason the plan gave, and any other ID that no record answers is
`not_found`. A record answers an ID through the column that its record set
declares as `selected_by`. A string value answers the ID that it equals
exactly, and a null answers none. Any other value, such as a date or an
integer, is the adapter's defect, since a selection ID is a string, whatever
the column's type. A message names a source, a host, or the
index of a request, and never an ID or a URL, which may come from a file of
the user's or hold a query value that is the user's.
"""

import hashlib
import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType

from provsnap._core import dates
from provsnap._core.adapters import (
    RESERVED_IDS,
    AdapterDeclarations,
    Plan,
    ResponseClass,
)
from provsnap._core.canonical import MAX_INTEGER, JsonValue
from provsnap._core.errors import (
    InternalError,
    PlanOverCeilingError,
    PluginInvalidError,
    ProvsnapError,
    UsageError,
)
from provsnap._core.model import PRINTABLE_PATTERN
from provsnap._core.pubchem import PubchemAccounting
from provsnap._core.recipe import NormalizedSource, select_value
from provsnap._core.selection import Missing, MissingReason, Pin, account_selection

__all__ = [
    "SourcePlan",
    "account_requested",
    "adapter_defect",
    "check_plans",
    "run_ceilings",
]

_LOCK_ID = re.compile(PRINTABLE_PATTERN, re.ASCII)


def adapter_defect(message: str, *sources: str) -> ProvsnapError:
    """Build the error of a defect of one adapter, or of two together.

    Args:
        message: What is wrong, naming the source or sources.
        *sources: The source ID of each adapter whose defect it is.

    Returns:
        A `PluginInvalidError` when any of the adapters is a plugin, and an
        `InternalError` when every one is built in: a defect in provsnap.
    """
    if any(source not in RESERVED_IDS for source in sources):
        return PluginInvalidError(message)
    return InternalError(message)


@dataclass(frozen=True, slots=True, kw_only=True)
class SourcePlan:
    """One adapter's plan, with what the caller parsed from each request's URL.

    Attributes:
        source: The normalized source that the plan is for.
        declarations: The adapter's checked declarations.
        plan: The plan that the adapter's `plan` returned.
        origins: The canonical origin of each request's URL, in the order of
            the plan's requests.
        urls: The canonical text of each request's URL, by which the store
            opens a download, in the same order.
    """

    source: NormalizedSource
    declarations: AdapterDeclarations
    plan: Plan
    origins: tuple[str, ...]
    urls: tuple[str, ...]

    __hash__ = None
    """Not hashable: its plan and its declarations are not."""

    def __post_init__(self) -> None:
        """Check that the parts belong together.

        Raises:
            InternalError: If a part is of the wrong type, or if the source and
                the declarations name two sources. Or if the origins, or the
                URLs, are not one string for each request.
        """
        if (
            type(self.source) is not NormalizedSource
            or type(self.declarations) is not AdapterDeclarations
            or type(self.plan) is not Plan
        ):
            msg = "a source's plan holds its source, its declarations, and its plan"
            raise InternalError(msg)
        if self.declarations.id != self.source.id:
            msg = (
                f"the plan of {self.source.id} is given the declarations of"
                f" {self.declarations.id}"
            )
            raise InternalError(msg)
        count = len(self.plan.requests)
        for parsed in (self.origins, self.urls):
            if (
                type(parsed) is not tuple
                or len(parsed) != count
                or not all(type(text) is str for text in parsed)
            ):
                msg = (
                    f"the plan of {self.source.id} is given one origin and one URL"
                    " for each of its requests"
                )
                raise InternalError(msg)


def run_ceilings(
    declarations: Iterable[AdapterDeclarations],
    *,
    max_requests: Mapping[str, int] | None = None,
) -> Mapping[str, int]:
    """Give the request ceiling of each host of a run, for its client.

    Each host's ceiling is the one that its adapter declares, the lower of
    two where two adapters of the run declare the host, unless the run sets
    it.

    Args:
        declarations: The checked declarations of each adapter of the run.
        max_requests: The request ceiling that the run sets for a host, by
            the host as the adapters declare it, in place of the declared
            ceiling; `None` for none.

    Returns:
        The request ceiling of each host that an adapter of the run declares,
        sorted by host.

    Raises:
        UsageError: If a ceiling that the run sets is not an integer from 0 to
            2^53 - 1, or is set for a host that no adapter of the run declares.
    """
    declared: dict[str, int] = {}
    for adapter in declarations:
        for host, ceiling in adapter.ceilings.max_requests.items():
            declared[host] = min(ceiling, declared.get(host, ceiling))
    ceilings = {**declared, **_set_ceilings(max_requests, declared)}
    return MappingProxyType(dict(sorted(ceilings.items())))


def check_plans(
    plans: Sequence[SourcePlan],
    *,
    max_requests: Mapping[str, int] | None = None,
    max_bytes: int | None = None,
    sent: Mapping[str, int] | None = None,
) -> Mapping[str, int]:
    """Check a run's plans before any planned request is sent.

    The ceilings that the caller sets are checked first, then each plan
    against the protocol's rules, in the order of the source IDs, and then the
    plans of the run together against the ceilings.

    Args:
        plans: The plan of each source of the run, each source once.
        max_requests: The request ceiling that the run sets for a host, as
            `run_ceilings` takes it.
        max_bytes: The byte ceiling that the run sets for every plan, in place
            of each adapter's declared one; `None` to keep those.
        sent: The requests that planning already sent to each host, as the
            run's client counted them; `None` for none.

    Returns:
        The request ceiling of each host, as `run_ceilings` gives it.

    Raises:
        UsageError: If a ceiling that the run sets is not an integer from 0 to
            2^53 - 1, or is set for a host that no adapter of the run declares.
        PluginInvalidError: If a plugin's plan reports a missing ID that its
            selection does not request, or that no lock can hold. Or if it
            reports an ID outside a window while the selection has none. Or if
            it plans one URL twice, or a URL that another plan of the run
            plans.
        PlanOverCeilingError: If the requests to a host, or a plan's bytes,
            exceed the ceiling.
        InternalError: If `plans` names one source twice, or `sent` does not
            give a count from 0 to 2^53 - 1 for hosts of the run only. Or if a
            built-in adapter's plan breaks a rule that a plugin's would break
            with `PluginInvalidError`.
    """
    ordered = sorted(plans, key=lambda planned: planned.source.id)
    ids = [planned.source.id for planned in ordered]
    if len(set(ids)) != len(ids):
        msg = "a run's plans name each source once"
        raise InternalError(msg)
    ceilings = run_ceilings(
        (planned.declarations for planned in ordered), max_requests=max_requests
    )
    if max_bytes is not None and not _is_count(max_bytes):
        msg = f"a byte ceiling is an integer from 0 to {MAX_INTEGER}"
        raise UsageError(msg)
    already = dict(sent or {})
    if not all(
        host in ceilings and _is_count(count) for host, count in already.items()
    ):
        msg = "the requests sent while planning are a count for each host of the run"
        raise InternalError(msg)
    requested: dict[tuple[str, bytes | None], tuple[str, int]] = {}
    for planned in ordered:
        _check_missing(planned.source, planned.plan.missing)
        if planned.plan.excluded is not None and planned.source.window is None:
            msg = (
                f"the plan of {planned.source.id} reports window exclusions, and its"
                " selection has no window"
            )
            raise adapter_defect(msg, planned.source.id)
        _check_urls(planned, requested)
    over = _over_hosts(ordered, ceilings, already) + _over_bytes(ordered, max_bytes)
    if over:
        msg = f"the plans exceed their ceilings: {'; '.join(over)}"
        raise PlanOverCeilingError(msg)
    return ceilings


def _is_count(value: object) -> bool:
    return type(value) is int and 0 <= value <= MAX_INTEGER


def _set_ceilings(
    max_requests: Mapping[str, int] | None, declared: Mapping[str, int]
) -> dict[str, int]:
    # The ceilings that the run sets, each for a host that the run declares,
    # checked in the caller's order.
    chosen: dict[str, int] = dict(max_requests or {})
    for host, ceiling in chosen.items():
        if not _is_count(ceiling):
            msg = f"a request ceiling is an integer from 0 to {MAX_INTEGER}"
            raise UsageError(msg)
        if host not in declared:
            msg = (
                f"a request ceiling is set for {host!r}, which no adapter of the"
                " run declares"
            )
            raise UsageError(msg)
    return chosen


def _check_missing(source: NormalizedSource, missing: Mapping[str, str]) -> None:
    # The missing IDs that a plan reports, against the selection it is for.
    # A set, so that each ID is looked up once, not compared with every ID.
    requested = None if source.ids is None else frozenset(source.ids)
    for token, reason in missing.items():
        if requested is not None and token not in requested:
            msg = (
                f"the plan of {source.id} reports a missing ID that its selection"
                " does not request"
            )
            raise adapter_defect(msg, source.id)
        if _LOCK_ID.fullmatch(token) is None:
            msg = (
                f"the plan of {source.id} reports a missing ID that is not 1 to 255"
                " printable ASCII characters with no space"
            )
            raise adapter_defect(msg, source.id)
        if reason == "outside_window" and source.window is None:
            msg = (
                f"the plan of {source.id} reports an ID outside a window, and its"
                " selection has none"
            )
            raise adapter_defect(msg, source.id)


def _check_urls(
    planned: SourcePlan,
    requested: dict[tuple[str, bytes | None], tuple[str, int]],
) -> None:
    # Each `(url, body_sha256)` once in the run. Distinct POST bodies to one
    # API endpoint are distinct requests; identical GETs or POSTs are refused.
    source = planned.source.id
    for index, (url, request) in enumerate(
        zip(planned.urls, planned.plan.requests, strict=True)
    ):
        body_key = (
            None if request.body is None else hashlib.sha256(request.body).digest()
        )
        key = (url, body_key)
        earlier = requested.get(key)
        if earlier is None:
            requested[key] = (source, index)
            continue
        first, at = earlier
        if first == source:
            msg = (
                f"the plan of {source} requests one URL twice: requests {at} and"
                f" {index}"
            )
            raise adapter_defect(msg, source)
        msg = (
            f"the plans of {first} and {source} request one URL: request {at} of"
            f" {first} and request {index} of {source}"
        )
        raise adapter_defect(msg, first, source)


def _over_hosts(
    plans: Sequence[SourcePlan], ceilings: Mapping[str, int], sent: Mapping[str, int]
) -> list[str]:
    # Each host whose requests in the run, those sent while planning and those
    # planned, exceed its ceiling. A planned request to a host that its own
    # adapter does not declare is counted toward none.
    planned = Counter(
        origin
        for one in plans
        for origin in one.origins
        if origin in one.declarations.hosts
    )
    over: list[str] = []
    for host in sorted(planned.keys() | sent.keys()):
        count = planned[host] + sent.get(host, 0)
        if count > ceilings[host]:
            over.append(
                f"{host} would get {_requests(count)}, {planned[host]} planned and"
                f" {sent.get(host, 0)} sent while planning, over its ceiling of"
                f" {ceilings[host]}"
            )
    return over


def _requests(count: int) -> str:
    return "1 request" if count == 1 else f"{count} requests"


def _over_bytes(plans: Sequence[SourcePlan], max_bytes: int | None) -> list[str]:
    # Each plan whose files declare more bytes than its ceiling.
    over: list[str] = []
    for planned in plans:
        ceiling = planned.declarations.ceilings.max_bytes
        if max_bytes is not None:
            ceiling = max_bytes
        total = sum(
            request.size or 0
            for request in planned.plan.requests
            if request.response_class is ResponseClass.FILE
        )
        if total > ceiling:
            over.append(
                f"the plan of {planned.source.id} declares {total} bytes of files,"
                f" over its ceiling of {ceiling}"
            )
    return over


def account_requested(  # noqa: PLR0913 - keyword options for windowed and pubchem selections
    source: NormalizedSource,
    missing: Mapping[str, MissingReason],
    found: Iterable[object],
    *,
    pin: Pin | None = None,
    excluded: dates.Excluded | None = None,
    accession: bool = False,
    parts: PubchemAccounting | None = None,
) -> dict[str, JsonValue]:
    """Account a source's selection from its plan and its records.

    Every requested ID is accounted for: a record answers it, or its plan
    reported it missing with a reason, or it is `not_found`. With no ID list,
    the selection discovers its IDs, and `select.missing` holds what the plan
    reported. When the source has a window, `pin` is required so the window's
    `closed` flag can be computed from the pin and `accession`, and `excluded`
    records candidates excluded as `imprecise` or `undated`. For `pubchem`,
    `parts` supplies the three-part accounting from `account_pubchem`.

    Args:
        source: The normalized source.
        missing: The IDs that the source's plan reported missing, with their
            reasons: the plan's `missing`.
        found: The value of the `selected_by` column of each record of the
            source's requested record sets that declare one, in any order.
        pin: The resolved pin, required when `source.window` is present.
        excluded: The window's excluded counts, or `None` for zero counts when
            `source.window` is present.
        accession: Whether the source's `_public_on` date is an accession
            date, used for `select.window.closed`.
        parts: For `pubchem`, the `PubchemAccounting` of its parts; `None` for
            any other source.

    Returns:
        The source's `select` object, as `provsnap._core.recipe.select_value`
        builds it.

    Raises:
        PluginInvalidError: If a plugin's plan reports a missing ID that the
            selection does not request, that is not an ID that a lock can
            hold, or that is outside a window when the selection has none. Or
            if a value of its records is neither a string nor null, a record
            answers an ID that the plan reports missing, or a record answers
            an ID that the selection does not request.
        InternalError: If the source has a window without a `Pin`, or `excluded`
            is given without a window, or `parts` does not match whether the
            source is `pubchem`, or a built-in adapter breaks a rule that a
            plugin would break with `PluginInvalidError`.
    """
    window_excluded, closed = _window_fields(source, pin, excluded, accession=accession)
    _check_missing(source, missing)
    answered = _collect_answered(source.id, found)
    if not answered.isdisjoint(missing):
        msg = f"a record of {source.id} answers an ID that its plan reports missing"
        raise adapter_defect(msg, source.id)
    if parts is not None and source.id == "pubchem":
        entries = () if parts.select is None else parts.select.missing
        pubchem_excluded = None if parts.select is None else parts.select.excluded
        return select_value(
            source,
            missing=entries,
            excluded=pubchem_excluded,
            closed=closed,
            parts=parts,
        )
    if source.ids is None:
        entries = _reconcile_missing(missing, has_window=source.window is not None)
    else:
        if not answered.issubset(source.ids):
            msg = (
                f"a record of {source.id} answers an ID that its selection does"
                " not request"
            )
            raise adapter_defect(msg, source.id)
        entries = _reconcile_ids(
            source.ids, answered, missing, has_window=source.window is not None
        )
    return select_value(
        source,
        missing=entries,
        excluded=window_excluded,
        closed=closed,
        parts=parts,
    )


def _window_fields(
    source: NormalizedSource,
    pin: Pin | None,
    excluded: dates.Excluded | None,
    *,
    accession: bool,
) -> tuple[dates.Excluded | None, bool | None]:
    if source.window is None:
        if excluded is not None:
            msg = "a selection with no window has no excluded counts"
            raise InternalError(msg)
        return None, None
    if type(pin) is not Pin:
        msg = "the accounting of a windowed selection requires its resolved pin"
        raise InternalError(msg)
    if excluded is not None and type(excluded) is not dates.Excluded:
        msg = "window excluded counts must be an Excluded or None"
        raise InternalError(msg)
    window = dates.parse_window(source.window.since, source.window.before)
    closed = dates.closed_value(pin.kind, pin.as_of, window, accession=accession)
    window_excluded = (
        dates.Excluded(imprecise=0, undated=0) if excluded is None else excluded
    )
    return window_excluded, closed


def _collect_answered(source_id: str, found: Iterable[object]) -> set[str]:
    answered: set[str] = set()
    for value in found:
        if value is None:
            continue
        if type(value) is not str:
            msg = (
                f"a record of {source_id} answers a selection ID with a value that"
                " is not a string"
            )
            raise adapter_defect(msg, source_id)
        answered.add(value)
    return answered


def _reconcile_missing(
    missing: Mapping[str, MissingReason], *, has_window: bool
) -> tuple[Missing, ...]:
    if not has_window:
        return account_selection(missing, missing, None).missing
    answers: dict[str, str] = {}
    outcomes: dict[str, dates.Outcome] = {}
    for one, reason in missing.items():
        if reason == "outside_window":
            answers[one] = "returned"
            outcomes[one] = dates.Outcome.OUTSIDE
        else:
            answers[one] = reason
    return account_selection(missing, answers, outcomes).missing


def _reconcile_ids(
    ids: tuple[str, ...],
    answered: set[str],
    missing: Mapping[str, MissingReason],
    *,
    has_window: bool,
) -> tuple[Missing, ...]:
    if not has_window:
        answers = {
            one: "returned" if one in answered else missing.get(one, "omitted")
            for one in ids
        }
        return account_selection(ids, answers, None).missing
    answers = {}
    outcomes: dict[str, dates.Outcome] = {}
    for one in ids:
        if one in answered:
            answers[one] = "returned"
            outcomes[one] = dates.Outcome.PASS
        else:
            reason = missing.get(one, "omitted")
            if reason == "outside_window":
                answers[one] = "returned"
                outcomes[one] = dates.Outcome.OUTSIDE
            else:
                answers[one] = reason
    return account_selection(ids, answers, outcomes).missing
