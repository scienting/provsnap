# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the rule that selects what `gc` removes, `provsnap._store.gc`.

The rule is a pure function of a listing, the referenced digests, the
wall-clock time, and the grace period, so these tests build listings in
memory and open no file, which lets the mutation run select them
(ADR 0083). Times are whole seconds, so each cut is computed here from
`datetime.timestamp` and not from the rule's own arithmetic.
"""

from collections.abc import Collection
from datetime import UTC, datetime, timedelta, timezone

import pytest
from exact_errors import raises_exactly, untyped
from hypothesis import given
from hypothesis import strategies as st

from provsnap._core.errors import InternalError
from provsnap._store.disk import FileKind, FileStatus
from provsnap._store.gc import (
    GRACE_PERIOD,
    ListedBlob,
    ListedTemporary,
    Selection,
    select_removals,
)

NOW = datetime(2026, 12, 3, 10, 15, tzinfo=UTC)
SECOND = 1_000_000_000
NOW_NS = int(NOW.timestamp()) * SECOND
CUT = int((NOW - GRACE_PERIOD).timestamp()) * SECOND
"""The time of change, in nanoseconds, at which a file is exactly as old as
the grace period."""

A = "sha256:" + "a" * 64
B = "sha256:" + "b" * 64
C = "sha256:" + "c" * 64
D = "sha256:" + "d" * 64
PARTIAL = "partial-" + "0" * 32
PUT = "put-" + "1" * 32
SNAPSHOT = "snapshot-" + "2" * 32
CATALOG = "catalog-" + "3" * 32
CATALOG_WAL = CATALOG + "-wal"


def _status(modified_ns: int, kind: FileKind = FileKind.REGULAR) -> FileStatus:
    return FileStatus(
        kind=kind,
        mode=0o444,
        owner=1000,
        size=1,
        device=1,
        inode=1,
        modified_ns=modified_ns,
        links=1,
    )


def _blob(
    digest: str, modified_ns: int, kind: FileKind = FileKind.REGULAR
) -> ListedBlob:
    return ListedBlob(raw_sha256=digest, status=_status(modified_ns, kind))


def _temporary(
    name: str, modified_ns: int, kind: FileKind = FileKind.REGULAR
) -> ListedTemporary:
    return ListedTemporary(name=name, status=_status(modified_ns, kind))


def _select(
    blobs: list[ListedBlob] | None = None,
    temporaries: list[ListedTemporary] | None = None,
    referenced: Collection[str] = frozenset(),
    now: datetime = NOW,
) -> Selection:
    return select_removals(
        blobs=blobs or [],
        temporaries=temporaries or [],
        referenced=referenced,
        now=now,
    )


def test_the_grace_period_is_fourteen_days() -> None:
    """The grace period is the store's one number for `gc` (ADR 0080)."""
    assert timedelta(days=14) == GRACE_PERIOD


# Blobs.


def test_an_unreferenced_blob_older_than_the_grace_period_goes() -> None:
    """A blob that no snapshot references and that is old enough is selected."""
    assert _select([_blob(A, CUT - 1)]) == Selection(blobs=(A,), temporaries=())


def test_a_referenced_blob_stays_however_old() -> None:
    """A blob that a snapshot references is never selected."""
    listing = [_blob(A, 0), _blob(B, CUT - SECOND)]
    assert _select(listing, referenced={A, B}).blobs == ()
    assert _select(listing, referenced=[B]).blobs == (A,)


def test_a_blob_newer_than_the_grace_period_stays() -> None:
    """A blob changed within the grace period is never selected."""
    assert _select([_blob(A, CUT + 1), _blob(B, NOW_NS)]).blobs == ()


def test_a_blob_exactly_as_old_as_the_grace_period_stays() -> None:
    """The cut is strict: a blob exactly at it stays, and one before it goes."""
    assert _select([_blob(A, CUT)]).blobs == ()
    assert _select([_blob(A, CUT), _blob(B, CUT - 1)]).blobs == (B,)


def test_a_blob_changed_after_now_stays() -> None:
    """A time of change in the future is no age at all."""
    future = int((NOW + timedelta(days=30)).timestamp()) * SECOND
    assert _select([_blob(A, future)]).blobs == ()


@pytest.mark.parametrize("kind", [FileKind.LINK, FileKind.DIRECTORY, FileKind.OTHER])
def test_an_entry_that_is_not_a_regular_file_is_never_a_blob_to_remove(
    kind: FileKind,
) -> None:
    """A link under a blob's name is never followed or removed through."""
    listing = [_blob(A, 0, kind), _blob(B, 0)]
    assert _select(listing).blobs == (B,)


def test_the_blobs_are_sorted() -> None:
    """The selection does not depend on the listing's order."""
    listing = [_blob(C, 0), _blob(A, 0), _blob(B, CUT), _blob(D, 1)]
    assert _select(listing).blobs == (A, C, D)


# Temporary files.


@pytest.mark.parametrize("name", [PARTIAL, PUT, SNAPSHOT, CATALOG, CATALOG_WAL])
def test_an_old_temporary_file_goes(name: str) -> None:
    """Every kind of temporary file, a kept partial included, goes once old."""
    assert _select(temporaries=[_temporary(name, CUT - 1)]) == Selection(
        blobs=(), temporaries=(name,)
    )


def test_a_temporary_file_within_the_grace_period_stays() -> None:
    """A temporary file at the cut or after it is never selected."""
    listing = [_temporary(PARTIAL, CUT), _temporary(PUT, CUT + SECOND)]
    assert _select(temporaries=listing).temporaries == ()


@pytest.mark.parametrize("kind", [FileKind.LINK, FileKind.DIRECTORY, FileKind.OTHER])
def test_a_temporary_entry_that_is_not_a_regular_file_stays(kind: FileKind) -> None:
    """Only a regular file in `tmp/` is removed."""
    listing = [_temporary(PARTIAL, 0, kind), _temporary(PUT, 0)]
    assert _select(temporaries=listing).temporaries == (PUT,)


def test_the_temporary_files_are_sorted() -> None:
    """The selection does not depend on the listing's order."""
    listing = [_temporary(SNAPSHOT, 0), _temporary(PUT, CUT), _temporary(PARTIAL, 1)]
    assert _select(temporaries=listing).temporaries == (PARTIAL, SNAPSHOT)


def test_the_referenced_set_spares_no_temporary_file() -> None:
    """References name blobs alone: a temporary file goes whatever they hold."""
    listing = [_temporary(PARTIAL, 0)]
    assert _select(temporaries=listing, referenced={A}).temporaries == (PARTIAL,)


def test_blobs_and_temporary_files_are_selected_together() -> None:
    """One call selects from both listings, each by its own rule."""
    selection = _select(
        [_blob(A, 0), _blob(B, CUT + 1), _blob(C, 0)],
        [_temporary(PARTIAL, CUT - 1), _temporary(PUT, CUT + 1)],
        referenced={C},
    )
    assert selection == Selection(blobs=(A,), temporaries=(PARTIAL,))


# The time and the grace period.


def test_the_default_grace_period_is_the_store_s_own() -> None:
    """With no grace given, the rule cuts at `GRACE_PERIOD` before now."""
    listing = [_blob(A, CUT - 1), _blob(B, CUT)]
    given_explicitly = select_removals(
        blobs=listing, temporaries=[], referenced=(), now=NOW, grace=GRACE_PERIOD
    )
    assert _select(listing) == given_explicitly
    assert given_explicitly.blobs == (A,)


def test_a_grace_period_given_moves_the_cut() -> None:
    """A shorter grace period removes what is older than it."""
    hour_old = int((NOW - timedelta(hours=1)).timestamp()) * SECOND
    listing = [_blob(A, hour_old - 1), _blob(B, hour_old)]
    temporaries = [_temporary(PARTIAL, hour_old - 1), _temporary(PUT, hour_old)]
    selection = select_removals(
        blobs=listing,
        temporaries=temporaries,
        referenced=(),
        now=NOW,
        grace=timedelta(hours=1),
    )
    assert selection == Selection(blobs=(A,), temporaries=(PARTIAL,))


def test_a_grace_period_of_zero_removes_what_changed_before_now() -> None:
    """A grace period of zero is allowed: what changed at or after now stays."""
    selection = select_removals(
        blobs=[_blob(A, NOW_NS - 1), _blob(B, NOW_NS)],
        temporaries=[],
        referenced=(),
        now=NOW,
        grace=timedelta(0),
    )
    assert selection.blobs == (A,)


def test_the_cut_counts_microseconds_exactly() -> None:
    """A wall-clock time with microseconds moves the cut by exactly as many."""
    now = NOW + timedelta(microseconds=7)
    cut = CUT + 7_000
    listing = [_blob(A, cut - 1), _blob(B, cut)]
    assert _select(listing, now=now).blobs == (A,)


def test_the_wall_clock_s_zone_does_not_matter() -> None:
    """The same instant in another zone gives the same cut."""
    elsewhere = NOW.astimezone(timezone(timedelta(hours=-5)))
    listing = [_blob(A, CUT - 1), _blob(B, CUT)]
    assert _select(listing, now=elsewhere).blobs == (A,)


def test_a_wall_clock_before_the_epoch_still_cuts() -> None:
    """The arithmetic holds for any instant, before 1970 included."""
    now = datetime(1969, 12, 31, 23, 59, 59, tzinfo=UTC)
    cut = int((now - GRACE_PERIOD).timestamp()) * SECOND
    assert _select([_blob(A, cut - 1), _blob(B, cut)], now=now).blobs == (A,)


# Misuse by provsnap's own code.


@pytest.mark.parametrize(
    "digest", ["sha256:" + "A" * 64, "a" * 64, "sha256:" + "a" * 63, untyped(None)]
)
def test_a_listed_blob_must_name_a_digest(digest: str) -> None:
    """A listed blob is named by a digest string."""
    with raises_exactly(
        InternalError, "a listed blob's raw_sha256 must be a digest string"
    ):
        _blob(digest, 0)


def test_a_listed_blob_must_have_a_status() -> None:
    """A listed blob carries what `lstat` said of it."""
    with raises_exactly(InternalError, "a listed blob's status is a FileStatus"):
        ListedBlob(raw_sha256=A, status=untyped(0))


@pytest.mark.parametrize(
    "name", ["partial-" + "0" * 31, "store.lock", "../" + PARTIAL, untyped(None)]
)
def test_a_listed_temporary_file_must_have_a_temporary_name(name: str) -> None:
    """A listed temporary file has a name of the temporary files' grammar."""
    with raises_exactly(
        InternalError, "a listed temporary file must have a temporary file's name"
    ):
        _temporary(name, 0)


def test_a_listed_temporary_file_must_have_a_status() -> None:
    """A listed temporary file carries what `lstat` said of it."""
    with raises_exactly(
        InternalError, "a listed temporary file's status is a FileStatus"
    ):
        ListedTemporary(name=PARTIAL, status=untyped(None))


def test_the_listing_of_blobs_holds_listed_blobs() -> None:
    """A listing of blobs holds `ListedBlob` entries and nothing else."""
    with raises_exactly(
        InternalError, "gc's listing of blobs holds ListedBlob entries"
    ):
        _select([untyped(_temporary(PARTIAL, 0))])


def test_the_listing_of_temporary_files_holds_listed_temporary_files() -> None:
    """A listing of temporary files holds `ListedTemporary` entries alone."""
    with raises_exactly(
        InternalError, "gc's listing of temporary files holds ListedTemporary entries"
    ):
        _select(temporaries=[untyped(_blob(A, 0))])


def test_a_listing_that_names_a_blob_twice_is_refused() -> None:
    """A stale copy listed beside its blob could otherwise have the blob removed."""
    with raises_exactly(InternalError, "gc's listing of blobs names one blob twice"):
        _select([_blob(A, NOW_NS), _blob(B, 0), _blob(A, 0)])


def test_a_listing_that_names_a_temporary_file_twice_is_refused() -> None:
    """No walk of `tmp/` lists one name twice, so a repeat is a defect."""
    with raises_exactly(
        InternalError, "gc's listing of temporary files names one file twice"
    ):
        _select(temporaries=[_temporary(PARTIAL, NOW_NS), _temporary(PARTIAL, 0)])


@pytest.mark.parametrize(
    "referenced", [{A, "sha256:" + "B" * 64}, [A, untyped(None)], untyped("sha256:")]
)
def test_each_referenced_digest_must_be_a_digest(referenced: Collection[str]) -> None:
    """The referenced set holds digest strings, checked before any blob."""
    with raises_exactly(
        InternalError,
        "each raw_sha256 that a snapshot references must be a digest string",
    ):
        _select(referenced=referenced)


@pytest.mark.parametrize(
    "now",
    [datetime(2026, 12, 3), untyped("2026-12-03"), untyped(None)],  # noqa: DTZ001 - a naive time is the case
)
def test_the_wall_clock_time_must_be_aware(now: datetime) -> None:
    """The wall-clock time is an aware `datetime`, as the `Clock` port gives it."""
    with raises_exactly(InternalError, "gc's wall-clock time is an aware datetime"):
        _select(now=now)


@pytest.mark.parametrize(
    "grace", [timedelta(microseconds=-1), untyped(14), untyped(None)]
)
def test_the_grace_period_must_be_a_timedelta_of_zero_or_more(
    grace: timedelta,
) -> None:
    """A negative grace period, or one that is not a `timedelta`, is misuse."""
    with raises_exactly(
        InternalError, "gc's grace period is a timedelta of zero or more"
    ):
        select_removals(blobs=[], temporaries=[], referenced=(), now=NOW, grace=grace)


# The rule as a whole.

_DIGESTS = st.sampled_from([A, B, C, D])
_TIMES = st.integers(min_value=CUT - 2, max_value=CUT + 2) | st.integers(
    min_value=0, max_value=2 * CUT
)
_KINDS = st.sampled_from(list(FileKind))
_NAMES = st.sampled_from([PARTIAL, PUT, SNAPSHOT, CATALOG, CATALOG_WAL])


@given(
    blobs=st.lists(
        st.tuples(_DIGESTS, _TIMES, _KINDS), unique_by=lambda entry: entry[0]
    ),
    temporaries=st.lists(
        st.tuples(_NAMES, _TIMES, _KINDS), unique_by=lambda entry: entry[0]
    ),
    referenced=st.frozensets(_DIGESTS),
)
def test_the_selection_is_exactly_the_old_unreferenced_regular_files(
    blobs: list[tuple[str, int, FileKind]],
    temporaries: list[tuple[str, int, FileKind]],
    referenced: frozenset[str],
) -> None:
    """Nothing referenced, recent, or other than a regular file is ever selected.

    A walk lists each path once, so each listing names each digest or name
    once.
    """
    selection = _select(
        [_blob(*entry) for entry in blobs],
        [_temporary(*entry) for entry in temporaries],
        referenced=referenced,
    )
    assert set(selection.blobs) == {
        digest
        for digest, modified_ns, kind in blobs
        if digest not in referenced and modified_ns < CUT and kind is FileKind.REGULAR
    }
    assert set(selection.temporaries) == {
        name
        for name, modified_ns, kind in temporaries
        if modified_ns < CUT and kind is FileKind.REGULAR
    }
    assert list(selection.blobs) == sorted(set(selection.blobs))
    assert list(selection.temporaries) == sorted(set(selection.temporaries))
