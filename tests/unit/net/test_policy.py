# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the host policies, `provsnap._net.policy`.

The tests of the shipped data pin each number and each entry, because those
are what the decisions fix; every other test reads them from the policy.
"""

import math
import zoneinfo
from datetime import UTC, date, datetime, time

import pytest
from exact_errors import raises_exactly, untyped
from pydantic import ValidationError

from provsnap._core.errors import InternalError, UsageError
from provsnap._core.model import validation_message
from provsnap._net.errors import RateAboveMaximumError
from provsnap._net.policy import (
    CHEMBL_API,
    CHEMBL_FILES,
    DEFAULT,
    HUGGINGFACE_HUB,
    MIB,
    NCBI_FTP,
    POLICIES,
    PUBCHEM,
    RCSB_API,
    RCSB_FILES,
    WWPDB_FILES,
    WWPDB_VERSIONED,
    DefaultPolicy,
    GroupPolicy,
    Host,
    HostKind,
    Numbers,
    OffHours,
    PolicyTable,
    ResumeRule,
    Statement,
    ThrottleHeader,
    Timeouts,
    with_rate,
)
from provsnap._net.urls import UrlOrigin

READ = date(2026, 11, 28)


def _group(name: str = "fault", *hosts: Host, **changes: object) -> GroupPolicy:
    fields: dict[str, object] = {
        "name": name,
        "hosts": hosts or (Host(host="localhost", port=8443, kind=HostKind.API),),
        "rate": 4.0,
        "connections": 2,
    }
    fields.update(changes)
    return GroupPolicy(**untyped(fields))


def _message(build: object, root: str) -> str:
    # Build a model through a zero-argument function, and return the message
    # of the validation error it raises.
    with pytest.raises(ValidationError) as caught:
        untyped(build)()
    return validation_message(caught.value, root, inside=True)


def test_the_numbers_are_those_of_the_decisions() -> None:
    """Every default of the politeness numbers, as ADR 0064 sets them."""
    numbers = Numbers()
    assert (numbers.backoff_base, numbers.backoff_cap) == (1.0, 60.0)
    assert numbers.retry_after_max == 300.0
    assert (numbers.pause_after_429, numbers.pause_after_429_max) == (1.0, 60.0)
    assert (numbers.pause_after_503, numbers.pause_after_503_max) == (10.0, 300.0)
    assert numbers.shortest_pause == 1.0
    assert numbers.rate_at_red == 1.0
    assert numbers.rate_after_pause == 0.5
    assert numbers.recent_window == 30.0
    assert numbers.breaker_threshold == 5
    assert numbers.max_hops == 5
    assert numbers.timeouts == Timeouts(connect=10.0, read=30.0, write=30.0, pool=5.0)
    assert numbers.api_deadline == 120.0
    assert (numbers.api_max_served, numbers.api_max_decoded) == (64 * MIB, 256 * MIB)
    assert MIB == 1_048_576
    assert numbers.max_restarts == 3
    assert numbers.close_grace == 5.0
    assert numbers.keepalive_expiry == 5.0
    assert numbers.lock_retry == 0.05
    assert numbers.large_run_threshold == 100
    assert numbers.longest_pause == 300.0


@pytest.mark.parametrize(
    ("changes", "longest"),
    [
        ({"retry_after_max": 400.0}, 400.0),
        ({"pause_after_429": 1.0, "pause_after_429_max": 500.0}, 500.0),
        ({"pause_after_503_max": 600.0}, 600.0),
        ({"retry_after_max": 1.0, "pause_after_503_max": 20.0}, 60.0),
    ],
)
def test_the_longest_pause_is_the_longest_of_the_three(
    changes: dict[str, float], longest: float
) -> None:
    """A stored time further ahead than this cannot be real."""
    assert Numbers(**untyped(changes)).longest_pause == longest


def test_pubchem_is_held_below_its_stated_limit() -> None:
    """4 requests a second, never more than 5, with its throttling header."""
    assert PUBCHEM.name == "pubchem"
    assert PUBCHEM.hosts == (Host(host="pubchem.ncbi.nlm.nih.gov", kind=HostKind.API),)
    assert (PUBCHEM.rate, PUBCHEM.max_rate, PUBCHEM.connections) == (4.0, 5.0, 4)
    assert PUBCHEM.throttle_header is ThrottleHeader.X_THROTTLING_CONTROL
    assert ThrottleHeader.X_THROTTLING_CONTROL.value == "X-Throttling-Control"
    assert PUBCHEM.large_run_note == (
        "NCBI asks that a long series of requests run on weekends, or between"
        " 9 pm and 5 am US Eastern time on weekdays."
    )
    assert PUBCHEM.off_hours == OffHours(
        weekends=True, starts=time(21), ends=time(5), time_zone="America/New_York"
    )
    assert PUBCHEM.off_hours.phrases() == ("9 pm", "5 am", "weekends")
    assert PUBCHEM.safe_params == frozenset(
        {
            "heading",
            "heading_type",
            "list_return",
            "listkey",
            "listkey_count",
            "listkey_start",
            "page",
            "version",
        }
    )
    assert PUBCHEM.numbers == Numbers()
    assert [(statement.url, statement.read) for statement in PUBCHEM.statements] == [
        ("https://pubchem.ncbi.nlm.nih.gov/docs/programmatic-access", READ),
        ("https://pubchem.ncbi.nlm.nih.gov/docs/dynamic-request-throttling", READ),
        ("https://www.ncbi.nlm.nih.gov/home/about/policies/", READ),
    ]
    assert "more than 5 requests per second" in PUBCHEM.statements[0].quote
    assert "more than 100 requests" in PUBCHEM.statements[2].quote


def test_the_rcsb_apis_share_one_group() -> None:
    """Search, Data, and ModelServer, at 10 requests a second together."""
    assert RCSB_API.name == "rcsb-api"
    assert RCSB_API.hosts == (
        Host(host="search.rcsb.org", kind=HostKind.API),
        Host(host="data.rcsb.org", kind=HostKind.API),
        Host(host="models.rcsb.org", kind=HostKind.FILE, resume=ResumeRule.NEVER),
    )
    assert (RCSB_API.rate, RCSB_API.max_rate, RCSB_API.connections) == (10.0, 50.0, 4)
    assert RCSB_API.throttle_header is None
    assert RCSB_API.large_run_note is None
    assert RCSB_API.off_hours is None
    assert RCSB_API.safe_params == frozenset()
    assert RCSB_API.numbers == Numbers()
    assert [statement.url for statement in RCSB_API.statements] == [
        "https://groups.google.com/a/rcsb.org/g/api/c/gze0bmJ2QiA",
        "https://www.rcsb.org/docs/programmatic-access/web-apis-overview",
    ]
    assert "500 requests per 10 seconds" in RCSB_API.statements[0].quote


def test_the_shipped_table_holds_the_decided_groups_only() -> None:
    """PubChem, RCSB, wwPDB, Hugging Face, ChEMBL, and the default for others."""
    assert POLICIES.groups == (
        PUBCHEM,
        RCSB_API,
        RCSB_FILES,
        WWPDB_VERSIONED,
        WWPDB_FILES,
        HUGGINGFACE_HUB,
        CHEMBL_API,
        CHEMBL_FILES,
        NCBI_FTP,
    )
    assert POLICIES.default == DEFAULT
    assert (DEFAULT.rate, DEFAULT.connections, DEFAULT.numbers) == (5.0, 4, Numbers())


def test_huggingface_hub_hosts_share_one_group() -> None:
    """Hugging Face Hub API, LFS, and CDN hosts share 5 requests a second."""
    assert HUGGINGFACE_HUB.name == "huggingface-hub"
    assert (
        HUGGINGFACE_HUB.rate,
        HUGGINGFACE_HUB.max_rate,
        HUGGINGFACE_HUB.connections,
    ) == (
        5.0,
        None,
        4,
    )
    assert HUGGINGFACE_HUB.hosts == (
        Host(host="huggingface.co", kind=HostKind.FILE, resume=ResumeRule.STRONG_ETAG),
        Host(host="cdn-lfs.hf.co", kind=HostKind.FILE, resume=ResumeRule.STRONG_ETAG),
        Host(
            host="cdn-lfs-us-1.hf.co",
            kind=HostKind.FILE,
            resume=ResumeRule.STRONG_ETAG,
        ),
        Host(
            host="cdn-lfs-eu-1.hf.co",
            kind=HostKind.FILE,
            resume=ResumeRule.STRONG_ETAG,
        ),
        Host(
            host="cas-bridge.xethub.hf.co",
            kind=HostKind.FILE,
            resume=ResumeRule.STRONG_ETAG,
        ),
        Host(
            host="transfer.xethub.hf.co",
            kind=HostKind.FILE,
            resume=ResumeRule.STRONG_ETAG,
        ),
        Host(
            host="us.aws.cdn.hf.co",
            kind=HostKind.FILE,
            resume=ResumeRule.STRONG_ETAG,
        ),
        Host(
            host="eu.aws.cdn.hf.co",
            kind=HostKind.FILE,
            resume=ResumeRule.STRONG_ETAG,
        ),
    )


@pytest.mark.parametrize(
    ("origin", "group"),
    [
        (UrlOrigin("pubchem.ncbi.nlm.nih.gov"), PUBCHEM),
        (UrlOrigin("search.rcsb.org"), RCSB_API),
        (UrlOrigin("data.rcsb.org"), RCSB_API),
        (UrlOrigin("models.rcsb.org"), RCSB_API),
        (UrlOrigin("files.rcsb.org"), RCSB_FILES),
        (UrlOrigin("files-versioned.wwpdb.org"), WWPDB_VERSIONED),
        (UrlOrigin("files.wwpdb.org"), WWPDB_FILES),
        (UrlOrigin("huggingface.co"), HUGGINGFACE_HUB),
        (UrlOrigin("cdn-lfs.hf.co"), HUGGINGFACE_HUB),
        (UrlOrigin("cdn-lfs-us-1.hf.co"), HUGGINGFACE_HUB),
        (UrlOrigin("cdn-lfs-eu-1.hf.co"), HUGGINGFACE_HUB),
        (UrlOrigin("cas-bridge.xethub.hf.co"), HUGGINGFACE_HUB),
        (UrlOrigin("transfer.xethub.hf.co"), HUGGINGFACE_HUB),
        (UrlOrigin("us.aws.cdn.hf.co"), HUGGINGFACE_HUB),
        (UrlOrigin("eu.aws.cdn.hf.co"), HUGGINGFACE_HUB),
    ],
)
def test_a_listed_origin_belongs_to_its_group(
    origin: UrlOrigin, group: GroupPolicy
) -> None:
    """The lookup is by host and port."""
    assert POLICIES.group_for(origin) is group
    assert origin in group.origins


@pytest.mark.parametrize(
    ("origin", "name"),
    [
        (UrlOrigin("cdn.example.org"), "cdn.example.org_443"),
        (UrlOrigin("pubchem.ncbi.nlm.nih.gov", 8443), "pubchem.ncbi.nlm.nih.gov_8443"),
        (UrlOrigin("rcsb.org"), "rcsb.org_443"),
    ],
)
def test_an_unlisted_origin_is_a_group_of_its_own(origin: UrlOrigin, name: str) -> None:
    """It takes the default numbers, and its name holds its host and port."""
    group = POLICIES.group_for(origin)
    assert group.name == name
    assert group.origins == {origin}
    assert (group.rate, group.max_rate, group.connections) == (5.0, None, 4)
    assert group.numbers == DEFAULT.numbers
    assert group.throttle_header is None
    assert group.statements == ()
    assert group.off_hours is None
    assert POLICIES.host_for(origin) == Host(
        host=origin.host,
        port=origin.port,
        kind=HostKind.FILE,
        resume=ResumeRule.STRONG_ETAG,
    )


def test_an_origin_s_entry_comes_from_its_group() -> None:
    """The host's kind, resume rule, and mark, by origin."""
    files = Host(
        host="files.example",
        kind=HostKind.FILE,
        resume=ResumeRule.NEVER,
        named_files_only=True,
    )
    table = PolicyTable(
        groups=(_group("files", Host(host="api.example", kind=HostKind.API), files),),
        default=DEFAULT,
    )
    assert table.host_for(UrlOrigin("files.example")) is files
    assert files.origin == UrlOrigin("files.example")
    assert table.host_for(UrlOrigin("api.example")).kind is HostKind.API


def test_a_policy_can_be_given_short_numbers() -> None:
    """A test passes its own policy rather than wait out the real numbers."""
    short = Numbers(
        shortest_pause=0.005,
        pause_after_503=0.01,
        pause_after_503_max=0.08,
        lock_retry=0.001,
    )
    group = _group(numbers=short)
    assert (group.numbers.shortest_pause, group.numbers.pause_after_503) == (
        0.005,
        0.01,
    )
    assert POLICIES.group_for(UrlOrigin("localhost", 8443)).numbers == Numbers()


@pytest.mark.parametrize("rate", [0.5, 1, 4.0, 5, 5.0])
def test_a_user_may_set_any_rate_up_to_the_maximum(rate: float) -> None:
    """Lower than the default, or higher, up to what the provider asks."""
    changed = with_rate(PUBCHEM, rate)
    assert changed.rate == rate
    assert type(changed.rate) is float
    assert changed.model_copy(update={"rate": 4.0}) == PUBCHEM
    assert PUBCHEM.rate == 4.0


@pytest.mark.parametrize(
    ("rate", "shown"), [(5.5, "5.5"), (6, "6"), (100.25, "100.25")]
)
def test_a_rate_above_the_maximum_is_refused(rate: float, shown: str) -> None:
    """Refused, never lowered, so that the user learns the limit."""
    with raises_exactly(
        RateAboveMaximumError,
        "the rate of pubchem may be at most 5 requests a second, as its provider"
        f" asks, not {shown}",
    ):
        with_rate(PUBCHEM, rate)


@pytest.mark.parametrize("rate", [1, 10.0, 49.5, 50, 50.0])
def test_the_rcsb_apis_take_any_rate_up_to_their_stated_limit(rate: float) -> None:
    """Up to the 500 requests per 10 seconds that the RCSB states."""
    assert with_rate(RCSB_API, rate).rate == rate


@pytest.mark.parametrize(("rate", "shown"), [(50.5, "50.5"), (51, "51"), (500, "500")])
def test_a_rate_above_the_rcsb_limit_is_refused(rate: float, shown: str) -> None:
    """Refused as PubChem's is, with the same code."""
    with raises_exactly(
        RateAboveMaximumError,
        "the rate of rcsb-api may be at most 50 requests a second, as its provider"
        f" asks, not {shown}",
    ):
        with_rate(RCSB_API, rate)


def test_a_group_with_no_maximum_takes_any_rate() -> None:
    """A host that no group lists has no stated limit to hold it to."""
    unlisted = POLICIES.group_for(UrlOrigin("files.rcsb.org"))
    assert unlisted.max_rate is None
    assert with_rate(unlisted, 1000.0).rate == 1000.0


@pytest.mark.parametrize(
    ("rate", "shown"),
    [
        (0, "0"),
        (0.0, "0.0"),
        (-1.0, "-1.0"),
        (math.nan, "nan"),
        (math.inf, "inf"),
        (untyped(value=True), "a bool"),
        (untyped("4"), "a str"),
        (untyped(None), "a NoneType"),
    ],
)
def test_a_rate_is_a_positive_number(rate: float, shown: str) -> None:
    """A rate that is not a positive, finite number is the user's error."""
    with raises_exactly(
        UsageError,
        "the rate of rcsb-api must be a positive number of requests a second, not"
        f" {shown}",
    ):
        with_rate(RCSB_API, rate)


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        (
            {"backoff_base": 61.0},
            "numbers: backoff_base is 61 s, more than backoff_cap, 60 s",
        ),
        (
            {"pause_after_429": 61.0},
            "numbers: pause_after_429 is 61 s, more than pause_after_429_max, 60 s",
        ),
        (
            {"pause_after_503": 300.5},
            "numbers: pause_after_503 is 300.5 s, more than pause_after_503_max, 300 s",
        ),
        (
            {"shortest_pause": 2.0},
            "numbers: shortest_pause is 2 s, more than pause_after_429, 1 s",
        ),
        (
            {"shortest_pause": 11.0, "pause_after_429": 20.0},
            "numbers: shortest_pause is 11 s, more than pause_after_503, 10 s",
        ),
        (
            {"pause_after_429": 0.5},
            "numbers: shortest_pause is 1 s, more than pause_after_429, 0.5 s",
        ),
        (
            {"shortest_pause": 0.0},
            "numbers.shortest_pause: Input should be greater than 0",
        ),
        (
            {"recent_window": 0.0},
            "numbers.recent_window: Input should be greater than 0",
        ),
        (
            {"lock_retry": math.inf},
            "numbers.lock_retry: Input should be a finite number",
        ),
        (
            {"rate_after_pause": 0.0},
            "numbers.rate_after_pause: Input should be greater than 0",
        ),
        (
            {"rate_after_pause": 1.5},
            "numbers.rate_after_pause: Input should be less than or equal to 1",
        ),
        (
            {"breaker_threshold": 0},
            "numbers.breaker_threshold: Input should be greater than or equal to 1",
        ),
        (
            {"max_hops": -1},
            "numbers.max_hops: Input should be greater than or equal to 0",
        ),
        (
            {"max_hops": untyped("5")},
            "numbers.max_hops: Input should be a valid integer",
        ),
        ({"unknown": 1}, "numbers.unknown: Extra inputs are not permitted"),
    ],
)
def test_bad_numbers_are_refused(changes: dict[str, object], message: str) -> None:
    """A schedule whose first step passes its cap, or a number out of range."""
    assert _message(lambda: Numbers(**untyped(changes)), "numbers") == message


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        (
            {"host": "Data.rcsb.org", "kind": HostKind.API},
            "host.host: the host is not a lowercase hostname",
        ),
        (
            {"host": "192.0.2.1", "kind": HostKind.API},
            "host.host: the host is not a lowercase hostname",
        ),
        (
            {"host": "a.example", "port": 0, "kind": HostKind.API},
            "host.port: Input should be greater than or equal to 1",
        ),
        (
            {"host": "a.example", "port": 65536, "kind": HostKind.API},
            "host.port: Input should be less than or equal to 65535",
        ),
        (
            {"host": "a.example", "kind": HostKind.API, "resume": ResumeRule.NEVER},
            "host: an API host has no resume rule and serves no named files",
        ),
        (
            {"host": "a.example", "kind": HostKind.API, "named_files_only": True},
            "host: an API host has no resume rule and serves no named files",
        ),
        (
            {"host": "a.example", "kind": HostKind.FILE},
            "host: a file host states its resume rule",
        ),
        (
            {"host": "a.example", "kind": untyped("api")},
            "host.kind: Input should be an instance of HostKind",
        ),
    ],
)
def test_a_bad_host_entry_is_refused(fields: dict[str, object], message: str) -> None:
    """A host that is not canonical, a port out of range, or a mismatched kind."""
    assert _message(lambda: Host(**untyped(fields)), "host") == message


def test_a_file_host_may_serve_named_files_only() -> None:
    """The mark that refuses a request for a directory."""
    host = Host(
        host="ftp.example",
        kind=HostKind.FILE,
        resume=ResumeRule.NEVER,
        named_files_only=True,
    )
    assert (host.port, host.resume, host.named_files_only) == (
        443,
        ResumeRule.NEVER,
        True,
    )


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        (
            {"quote": " \n", "url": "https://a.example/", "read": READ},
            "statement.quote: the text is blank",
        ),
        (
            {"quote": "q", "url": "http://a.example/", "read": READ},
            "statement.url: the URL is not an https URL of printable ASCII",
        ),
        (
            {"quote": "q", "url": "https://a.example/a b", "read": READ},
            "statement.url: the URL is not an https URL of printable ASCII",
        ),
        (
            {"quote": "q", "url": "https://a.example/é", "read": READ},
            "statement.url: the URL is not an https URL of printable ASCII",
        ),
        (
            {"quote": "q", "url": "https://a.example/\n", "read": READ},
            "statement.url: the URL is not an https URL of printable ASCII",
        ),
        (
            {"quote": "q", "url": "https://a.example/", "read": "2026-11-28"},
            "statement.read: Input should be a valid date",
        ),
    ],
)
def test_a_bad_statement_is_refused(fields: dict[str, object], message: str) -> None:
    """A statement quotes something, from a page served over HTTPS, on a day."""
    assert _message(lambda: Statement(**untyped(fields)), "statement") == message


@pytest.mark.parametrize(
    ("build", "message"),
    [
        (
            lambda: _group(rate=6.0, max_rate=5.0),
            "group: the rate, 6 a second, is above the maximum, 5 a second",
        ),
        (
            lambda: _group(
                "twice",
                Host(host="a.example", kind=HostKind.API),
                Host(host="a.example", kind=HostKind.API),
            ),
            "group: the group twice lists one origin twice",
        ),
        (
            lambda: _group("Bad Name"),
            "group.name: String should match pattern '^[a-z0-9][a-z0-9._-]*$'",
        ),
        (
            lambda: _group(hosts=()),
            "group.hosts: Tuple should have at least 1 item after validation, not 0",
        ),
        (lambda: _group(rate=0.0), "group.rate: Input should be greater than 0"),
        (
            lambda: _group(connections=0),
            "group.connections: Input should be greater than or equal to 1",
        ),
        (
            lambda: _group(large_run_note=""),
            "group.large_run_note: the text is blank",
        ),
    ],
)
def test_a_bad_group_is_refused(build: object, message: str) -> None:
    """A rate above its maximum, a repeated origin, or a field out of range."""
    assert _message(build, "group") == message


def test_a_safe_parameter_has_a_plain_name() -> None:
    """A name that would need encoding cannot be marked safe."""
    assert _group(
        safe_params=frozenset({"page", "page_size", "a.b~-"})
    ).safe_params == {
        "page",
        "page_size",
        "a.b~-",
    }
    message = _message(lambda: _group(safe_params=frozenset({"a b"})), "group")
    assert message.startswith("group.safe_params")
    assert message.endswith(": String should match pattern '^[A-Za-z0-9._~-]+$'")


@pytest.mark.parametrize(
    ("groups", "message"),
    [
        (
            (_group("one"), _group("one", Host(host="b.example", kind=HostKind.API))),
            "table: two groups are named one",
        ),
        (
            (_group("one"), _group("two")),
            "table: the group two lists an origin that another lists",
        ),
        (
            (_group("a_b"),),
            (
                "table: the group name a_b holds a character other than a"
                " lowercase letter, a digit, or a hyphen, or starts with no letter"
            ),
        ),
        (
            (_group("files.example"),),
            (
                "table: the group name files.example holds a character other"
                " than a lowercase letter, a digit, or a hyphen, or starts with no"
                " letter"
            ),
        ),
        (
            (_group("9group"),),
            (
                "table: the group name 9group holds a character other than a"
                " lowercase letter, a digit, or a hyphen, or starts with no letter"
            ),
        ),
    ],
)
def test_a_bad_table_is_refused(groups: tuple[GroupPolicy, ...], message: str) -> None:
    """Names are unique and plain, and each origin is in one group at most."""
    assert (
        _message(lambda: PolicyTable(groups=groups, default=DEFAULT), "table")
        == message
    )


def test_a_named_group_may_hold_digits_and_hyphens() -> None:
    """The names of the shipped groups are of that form."""
    table = PolicyTable(groups=(_group("rcsb-api2"),), default=DEFAULT)
    assert table.groups[0].name == "rcsb-api2"


def test_a_policy_cannot_change() -> None:
    """Every model is frozen, and refuses a member it does not declare."""
    with pytest.raises(ValidationError) as caught:
        untyped(PUBCHEM).rate = 5.0
    assert validation_message(caught.value, "group") == "rate: Instance is frozen"
    assert _message(
        lambda: DefaultPolicy(**untyped({"rate": 5.0, "connections": 4, "extra": 1})),
        "default",
    ) == ("default.extra: Extra inputs are not permitted")


WINDOW = OffHours(
    weekends=True, starts=time(21), ends=time(5), time_zone="America/New_York"
)
"""NCBI's off-hours window, for the tests below."""


@pytest.mark.parametrize(
    ("hours", "phrases"),
    [
        (WINDOW, ("9 pm", "5 am", "weekends")),
        (
            OffHours(
                weekends=False, starts=time(0), ends=time(12, 30), time_zone="Etc/UTC"
            ),
            ("12 am", "12:30 pm"),
        ),
        (
            OffHours(
                weekends=True, starts=time(13, 5), ends=time(11, 59), time_zone="A/B"
            ),
            ("1:05 pm", "11:59 am", "weekends"),
        ),
    ],
)
def test_the_window_says_what_a_note_must(
    hours: OffHours, phrases: tuple[str, ...]
) -> None:
    """Each time as a clock reads it, and the weekends when they count."""
    assert hours.phrases() == phrases


def test_a_note_comes_with_its_window() -> None:
    """A group may hold both, when its note states the window."""
    group = _group(
        large_run_note="Run on weekends, or from 9 pm to 5 am.", off_hours=WINDOW
    )
    assert group.off_hours == WINDOW


@pytest.mark.parametrize(
    ("build", "message"),
    [
        (
            lambda: _group(large_run_note="Run at night."),
            "group: a large-run note and an off-hours window come together",
        ),
        (
            lambda: _group(off_hours=WINDOW),
            "group: a large-run note and an off-hours window come together",
        ),
        (
            lambda: _group(
                large_run_note="Run on weekends, or at 9 pm.", off_hours=WINDOW
            ),
            (
                "group: the large-run note does not state the off-hours window:"
                " it lacks 5 am"
            ),
        ),
        (
            lambda: _group(large_run_note="Run at night.", off_hours=WINDOW),
            (
                "group: the large-run note does not state the off-hours window:"
                " it lacks 9 pm, 5 am, weekends"
            ),
        ),
        (
            lambda: OffHours(
                weekends=True,
                starts=time(5),
                ends=time(5),
                time_zone="America/New_York",
            ),
            "group: the off-hours window starts when it ends",
        ),
        (
            lambda: OffHours(
                weekends=True,
                starts=time(21, tzinfo=UTC),
                ends=time(5),
                time_zone="America/New_York",
            ),
            "group: the off-hours times hold no time zone of their own",
        ),
        (
            lambda: OffHours(
                weekends=True,
                starts=time(21),
                ends=time(5, tzinfo=UTC),
                time_zone="America/New_York",
            ),
            "group: the off-hours times hold no time zone of their own",
        ),
        (
            lambda: OffHours(
                weekends=True, starts=time(21), ends=time(5), time_zone="US Eastern"
            ),
            (
                "group.time_zone: String should match pattern"
                " '^[A-Za-z_]+(/[A-Za-z0-9_+-]+)+$'"
            ),
        ),
    ],
)
def test_a_window_and_its_note_must_agree(build: object, message: str) -> None:
    """Neither comes alone, the note states the window, and the window is real."""
    assert _message(build, "group") == message


MONDAY = date(2026, 11, 30)
WEDNESDAY = date(2026, 12, 2)
FRIDAY = date(2026, 12, 4)
SATURDAY = date(2026, 12, 5)
SUNDAY = date(2026, 12, 6)
"""One week's days, from a Monday, for the tests of the window."""


def _at(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime.combine(day, time(hour, minute))


def test_the_days_are_what_they_say() -> None:
    """The tests below rest on these days of the week."""
    assert [
        day.isoweekday() for day in (MONDAY, WEDNESDAY, FRIDAY, SATURDAY, SUNDAY)
    ] == [
        1,
        3,
        5,
        6,
        7,
    ]


@pytest.mark.parametrize(
    ("moment", "inside"),
    [
        (_at(MONDAY, 0), True),
        (_at(MONDAY, 3), True),
        (_at(MONDAY, 4, 59), True),
        (_at(MONDAY, 5), False),
        (_at(MONDAY, 12), False),
        (_at(MONDAY, 20, 59), False),
        (_at(MONDAY, 21), True),
        (_at(WEDNESDAY, 23, 59), True),
        (_at(FRIDAY, 21), True),
        (_at(FRIDAY, 20, 59), False),
        (_at(SATURDAY, 0), True),
        (_at(SATURDAY, 12), True),
        (_at(SUNDAY, 12), True),
        (_at(SUNDAY, 23, 59), True),
    ],
)
def test_the_nightly_window_holds_every_night(
    moment: datetime, *, inside: bool
) -> None:
    """Early Monday is inside, as is every weekday's night and all the weekend."""
    assert WINDOW.covers(moment) is inside


@pytest.mark.parametrize(
    ("moment", "inside"),
    [
        (_at(SATURDAY, 12), False),
        (_at(SUNDAY, 2), True),
        (_at(MONDAY, 0, 59), False),
        (_at(MONDAY, 1), True),
        (_at(MONDAY, 3, 59), True),
        (_at(MONDAY, 4), False),
    ],
)
def test_a_window_may_lie_within_one_night(moment: datetime, *, inside: bool) -> None:
    """With no weekends, and a window from 1 am to 4 am, only those hours count."""
    hours = OffHours(weekends=False, starts=time(1), ends=time(4), time_zone="Etc/UTC")
    assert hours.covers(moment) is inside


@pytest.mark.parametrize(
    "moment",
    [
        datetime.combine(MONDAY, time(3), tzinfo=UTC),
        untyped(MONDAY),
        untyped(time(3)),
        untyped("2026-11-30T03:00"),
    ],
)
def test_the_window_takes_a_naive_local_moment(moment: datetime) -> None:
    """An aware moment, a day, or a time of day alone is misuse."""
    with raises_exactly(
        InternalError, "the off-hours window takes a naive local datetime"
    ):
        WINDOW.covers(moment)


def test_every_shipped_window_names_a_real_zone() -> None:
    """The zone loads from the time-zone database, which only this test reads.

    The model checks a zone's name by its form alone, so that importing
    provsnap never needs the database.
    """
    windows = [group.off_hours for group in POLICIES.groups if group.off_hours]
    assert windows
    for window in windows:
        assert zoneinfo.ZoneInfo(window.time_zone).key == window.time_zone
