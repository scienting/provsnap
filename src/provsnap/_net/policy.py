# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Host policies as data, keyed by limit group.

ADR 0033, Network Politeness, keeps the policies as data: a limit group is
the set of origins for which one operator states one limit, such as PubChem
or the RCSB's Search and Data APIs, which share one rate. Each group states
its origins, each an API host or a file host (ADR 0032), with the resume
rule of each file host and whether it serves named files only (ADR 0061).
It states its rate and, where its provider states one, the most a user may
set (ADR 0060), and its connection cap. It also states the throttling
header it sends and the query parameters that are safe to write unredacted
(ADR 0065). Last come the note for a large run, with the off-hours window it
states held as data, the provider statements it rests on, and its `Numbers`.

`Numbers` holds the politeness numbers of ADR 0064, the defaults of every
group. The product and the tests read each of them from a group's policy,
and a test that needs a short one passes a policy of its own. Burst
tolerance is zero everywhere and is not a setting (ADR 0033).

A host with no entry is a group of its own, named for its host and port.
It takes the default rate, connections, and numbers. It is a file host that
resumes with a strong ETag, and it is not marked as serving named files
only.

Every model is strict and frozen, and the shipped table, `POLICIES`, is
validated when this module is imported, so a bad entry fails the gate and
not a run. It holds the entries that a decision fixes and no others; each
adapter's milestone proposes its own hosts.
"""

import math
import re
from datetime import date, datetime, time
from enum import StrEnum
from typing import Annotated, Self

from pydantic import AfterValidator, Field, model_validator

from provsnap._core.errors import InternalError, UsageError
from provsnap._core.model import Model, rule_error
from provsnap._net.errors import RateAboveMaximumError
from provsnap._net.urls import DEFAULT_PORT, MAX_PORT, UrlOrigin, is_hostname

MIB = 1024 * 1024
"""The bytes in a MiB, 1024 times 1024."""

GROUP_NAME_PATTERN = r"^[a-z0-9][a-z0-9._-]*$"
"""The name of any limit group, which also names its host-lock file."""

NAMED_GROUP_PATTERN = r"^[a-z][a-z0-9-]*$"
"""The name of a group that a policy table lists. It holds no `_` and no
dot, so it can never equal the name of a host's own group."""

_NAMED_GROUP = re.compile(NAMED_GROUP_PATTERN)
_HTTPS_URL = re.compile(r"https://[!-~]+")

SAFE_PARAMETER_PATTERN = r"^[A-Za-z0-9._~-]+$"
"""A query parameter's name that a policy may mark safe."""

Seconds = Annotated[float, Field(gt=0, allow_inf_nan=False)]
"""A positive, finite number of seconds."""

Rate = Annotated[float, Field(gt=0, allow_inf_nan=False)]
"""A positive, finite rate, in requests a second."""

Count = Annotated[int, Field(ge=0)]
"""A count, zero or more."""

PositiveCount = Annotated[int, Field(ge=1)]
"""A count, one or more."""


def _hostname(value: str) -> str:
    if not is_hostname(value):
        message = "the host is not a lowercase hostname"
        raise rule_error(message)
    return value


def _https_url(value: str) -> str:
    if _HTTPS_URL.fullmatch(value) is None:
        message = "the URL is not an https URL of printable ASCII"
        raise rule_error(message)
    return value


def _not_blank(value: str) -> str:
    if not value.strip():
        message = "the text is blank"
        raise rule_error(message)
    return value


class Timeouts(Model):
    """The four timeouts of one exchange, in seconds (ADR 0064).

    Attributes:
        connect: To open a connection.
        read: Between two reads of the response.
        write: Between two writes of the request.
        pool: To wait for a pooled connection.
    """

    connect: Seconds = 10.0
    read: Seconds = 30.0
    write: Seconds = 30.0
    pool: Seconds = 5.0


class Numbers(Model):
    """The politeness numbers of one limit group (ADR 0064).

    The defaults are those of every group.

    Attributes:
        backoff_base: The bound of the first backoff before a retry, which
            doubles with each attempt up to `backoff_cap`. The wait before
            attempt `n + 1` is drawn uniformly from zero to that bound.
        backoff_cap: The largest bound of a backoff.
        retry_after_max: The longest `Retry-After` that is waited out, on a
            429, a 503, or a redirect; a longer one fails its request.
        pause_after_429: The pause of the group after its first 429, which
            doubles with each consecutive 429 of the group.
        pause_after_429_max: The longest pause after a 429.
        pause_after_503: The pause of the group after its first 503 or Black
            status, which doubles with each consecutive one.
        pause_after_503_max: The longest pause after a 503 or Black status.
        shortest_pause: The shortest pause of the group, whatever drew it, a
            stated `Retry-After` of less, zero included, among them
            (ADR 0064). It is not more than either schedule's first pause.
        rate_at_red: The most requests a second that the group may be sent
            while its worst recent throttling status is Red. It caps the rate
            and never raises it: the rate in force is the lower of the two,
            so a rate that a user set below it stays as it is.
        rate_after_pause: What the rate is multiplied by for `recent_window`
            seconds after a pause ends, in the run that saw the response.
        recent_window: How long a throttling status stays recent, in seconds,
            which is also how long the rate stays lowered after a pause.
        breaker_threshold: The count of consecutive failed attempts to the
            group at which its circuit breaker opens.
        max_hops: The most redirect hops that one request follows.
        timeouts: The four timeouts of one exchange.
        api_deadline: The overall deadline of an API request, in seconds from
            its admission.
        api_max_served: The largest API response body, as served, in bytes.
        api_max_decoded: The largest API response body, decoded, in bytes.
        max_restarts: The most times that one download restarts from zero.
        close_grace: How long a canceled run gives its connections to close,
            in seconds.
        keepalive_expiry: How long a connection that is kept alive may stay
            idle before it is closed, in seconds.
        lock_retry: How long a process waits before it tries a busy host lock
            again, in seconds.
        large_run_threshold: The count of planned requests above which a run
            is given the group's large-run note.
    """

    backoff_base: Seconds = 1.0
    backoff_cap: Seconds = 60.0
    retry_after_max: Seconds = 300.0
    pause_after_429: Seconds = 1.0
    pause_after_429_max: Seconds = 60.0
    pause_after_503: Seconds = 10.0
    pause_after_503_max: Seconds = 300.0
    shortest_pause: Seconds = 1.0
    rate_at_red: Rate = 1.0
    rate_after_pause: Annotated[float, Field(gt=0, le=1)] = 0.5
    recent_window: Seconds = 30.0
    breaker_threshold: PositiveCount = 5
    max_hops: Count = 5
    timeouts: Timeouts = Timeouts()
    api_deadline: Seconds = 120.0
    api_max_served: PositiveCount = 64 * MIB
    api_max_decoded: PositiveCount = 256 * MIB
    max_restarts: Count = 3
    close_grace: Seconds = 5.0
    keepalive_expiry: Seconds = 5.0
    lock_retry: Seconds = 0.05
    large_run_threshold: Count = 100

    @model_validator(mode="after")
    def _check_schedules(self) -> Self:
        schedules = (
            ("backoff_base", self.backoff_base, "backoff_cap", self.backoff_cap),
            (
                "pause_after_429",
                self.pause_after_429,
                "pause_after_429_max",
                self.pause_after_429_max,
            ),
            (
                "pause_after_503",
                self.pause_after_503,
                "pause_after_503_max",
                self.pause_after_503_max,
            ),
            (
                "shortest_pause",
                self.shortest_pause,
                "pause_after_429",
                self.pause_after_429,
            ),
            (
                "shortest_pause",
                self.shortest_pause,
                "pause_after_503",
                self.pause_after_503,
            ),
        )
        for first_name, first, last_name, last in schedules:
            if first > last:
                message = (
                    f"{first_name} is {first:g} s, more than {last_name}, {last:g} s"
                )
                raise rule_error(message)
        return self

    @property
    def longest_pause(self) -> float:
        """The longest pause that any rule can draw, in seconds."""
        return max(
            self.retry_after_max, self.pause_after_429_max, self.pause_after_503_max
        )


class HostKind(StrEnum):
    """What a host serves, which sets the encodings it may send (ADR 0032)."""

    API = "api"
    """An API host, which may be asked for `Accept-Encoding: gzip`."""

    FILE = "file"
    """A file host, which is always asked for `Accept-Encoding: identity`."""


class ResumeRule(StrEnum):
    """When a download from a file host may resume (ADR 0033)."""

    STRONG_ETAG = "strong_etag"
    """Only when the response that began it carried a strong ETag."""

    NEVER = "never"
    """Never: the download restarts from zero every time."""


class ThrottleHeader(StrEnum):
    """A throttling header that a provider sends, by its name (ADR 0060)."""

    X_THROTTLING_CONTROL = "X-Throttling-Control"
    """PubChem's, with its Request Count, Request Time, and Service status."""


class Host(Model):
    """One origin of a limit group.

    Attributes:
        host: The hostname, in lowercase.
        port: The port.
        kind: Whether it is an API host or a file host.
        resume: For a file host, when a download may resume; `None` for an
            API host.
        named_files_only: For a file host, whether it serves only files that
            the provider publishes by name, so that a request for a directory
            is refused (ADR 0061).
    """

    host: Annotated[str, AfterValidator(_hostname)]
    port: Annotated[int, Field(ge=1, le=MAX_PORT)] = DEFAULT_PORT
    kind: HostKind
    resume: ResumeRule | None = None
    named_files_only: bool = False

    @model_validator(mode="after")
    def _check_kind(self) -> Self:
        if self.kind is HostKind.API and (
            self.resume is not None or self.named_files_only
        ):
            message = "an API host has no resume rule and serves no named files"
            raise rule_error(message)
        if self.kind is HostKind.FILE and self.resume is None:
            message = "a file host states its resume rule"
            raise rule_error(message)
        return self

    @property
    def origin(self) -> UrlOrigin:
        """The host with its port, as an origin."""
        return UrlOrigin(self.host, self.port)


class Statement(Model):
    """A provider's statement that a policy rests on.

    Attributes:
        quote: The statement, quoted.
        url: Where it was read.
        read: The day it was read.
    """

    quote: Annotated[str, AfterValidator(_not_blank)]
    url: Annotated[str, AfterValidator(_https_url)]
    read: date


class OffHours(Model):
    """When a provider asks that a long series of requests run (ADR 0060).

    The window is all of every Saturday and Sunday, if `weekends`, and the
    hours from `starts` to `ends` of every night, past midnight when `ends`
    is the earlier, each read in `time_zone`. The nightly hours belong to
    every night, the weekend's included, so the early hours of Monday lie
    inside the window, as NCBI's wording, between 9 pm and 5 am Eastern Time
    on weekdays, reads. `covers` holds that rule; whether a run starts
    inside the window is the planner's to ask.

    Attributes:
        weekends: Whether Saturday and Sunday are off-hours all day.
        starts: When each night's off-hours start, with no time zone of its
            own.
        ends: When they end, with no time zone of its own.
        time_zone: The IANA name of the zone that both times are read in,
            such as `America/New_York`.
    """

    weekends: bool
    starts: time
    ends: time
    time_zone: Annotated[str, Field(pattern=r"^[A-Za-z_]+(/[A-Za-z0-9_+-]+)+$")]

    @model_validator(mode="after")
    def _check_window(self) -> Self:
        if self.starts.tzinfo is not None or self.ends.tzinfo is not None:
            message = "the off-hours times hold no time zone of their own"
            raise rule_error(message)
        if self.starts == self.ends:
            message = "the off-hours window starts when it ends"
            raise rule_error(message)
        return self

    def covers(self, moment: datetime) -> bool:
        """Say whether a moment of local time in `time_zone` lies in the window.

        Args:
            moment: The moment, as the clock of `time_zone` reads it, with no
                time zone of its own. Its day of the week and its time of day
                are read from it, so no caller numbers the days.

        Returns:
            Whether its day is a weekend day and weekends are off-hours, or its
            time of day lies in the nightly hours, the start included and the
            end left out.

        Raises:
            InternalError: If the moment holds a time zone of its own, as an
                aware time read in another zone would.
        """
        if type(moment) is not datetime or moment.tzinfo is not None:
            msg = "the off-hours window takes a naive local datetime"
            raise InternalError(msg)
        if self.weekends and moment.isoweekday() in _WEEKEND:
            return True
        clock = moment.time()
        if self.starts < self.ends:
            return self.starts <= clock < self.ends
        return clock >= self.starts or clock < self.ends

    def phrases(self) -> tuple[str, ...]:
        """Return what a note about the window must say, in a person's words.

        Returns:
            Each time as a clock reads it, such as `9 pm` or `5:30 am`, and
            `weekends` if they are off-hours.
        """
        times = (_clock(self.starts), _clock(self.ends))
        return (*times, "weekends") if self.weekends else times


_WEEKEND = frozenset({6, 7})
"""Saturday and Sunday, as `datetime.date.isoweekday` numbers them."""


def _clock(moment: time) -> str:
    hour = moment.hour % 12 or 12
    minutes = f":{moment.minute:02}" if moment.minute else ""
    half = "am" if moment.hour < 12 else "pm"  # noqa: PLR2004 - noon divides the day
    return f"{hour}{minutes} {half}"


class GroupPolicy(Model):
    """The policy of one limit group.

    Attributes:
        name: The group's name, which also names its host-lock file.
        hosts: Its origins.
        rate: Its rate, in requests a second, shared by every origin of the
            group and every run of the user.
        max_rate: The most that a user may set, where the provider states a
            limit that a decision makes a maximum; `None` otherwise.
        connections: The most connections that one client holds to the group.
        throttle_header: The throttling header that the group's provider
            sends, or `None`.
        safe_params: The query parameters whose values may be written
            unredacted.
        large_run_note: What a run that plans more than the group's
            `large_run_threshold` requests is told, or `None`. It states the
            group's off-hours window, which comes with it.
        off_hours: When the provider asks that a long series of requests
            run, as data, or `None` when the group has no large-run note.
        statements: The provider statements that the policy rests on.
        numbers: The politeness numbers.
    """

    name: Annotated[str, Field(pattern=GROUP_NAME_PATTERN)]
    hosts: Annotated[tuple[Host, ...], Field(min_length=1)]
    rate: Rate
    max_rate: Rate | None = None
    connections: PositiveCount
    throttle_header: ThrottleHeader | None = None
    safe_params: frozenset[Annotated[str, Field(pattern=SAFE_PARAMETER_PATTERN)]] = (
        frozenset()
    )
    large_run_note: Annotated[str, AfterValidator(_not_blank)] | None = None
    off_hours: OffHours | None = None
    statements: tuple[Statement, ...] = ()
    numbers: Numbers = Numbers()

    @model_validator(mode="after")
    def _check_group(self) -> Self:
        if self.max_rate is not None and self.rate > self.max_rate:
            message = (
                f"the rate, {self.rate:g} a second, is above the maximum,"
                f" {self.max_rate:g} a second"
            )
            raise rule_error(message)
        if len(self.origins) < len(self.hosts):
            message = f"the group {self.name} lists one origin twice"
            raise rule_error(message)
        if (self.large_run_note is None) != (self.off_hours is None):
            message = "a large-run note and an off-hours window come together"
            raise rule_error(message)
        if self.large_run_note is not None and self.off_hours is not None:
            missing = [
                phrase
                for phrase in self.off_hours.phrases()
                if phrase not in self.large_run_note
            ]
            if missing:
                message = (
                    "the large-run note does not state the off-hours window:"
                    f" it lacks {', '.join(missing)}"
                )
                raise rule_error(message)
        return self

    @property
    def origins(self) -> frozenset[UrlOrigin]:
        """The group's origins."""
        return frozenset(host.origin for host in self.hosts)


class DefaultPolicy(Model):
    """The policy of a host that no group lists (ADR 0033).

    Attributes:
        rate: The rate of each such host, in requests a second.
        connections: The most connections that one client holds to it.
        numbers: The politeness numbers.
    """

    rate: Rate
    connections: PositiveCount
    numbers: Numbers = Numbers()

    def group(self, origin: UrlOrigin) -> GroupPolicy:
        """Return the group of its own that an unlisted origin forms.

        Args:
            origin: The origin.

        Returns:
            The group, named `<host>_<port>`, whose one origin is a file host
            that resumes with a strong ETag.
        """
        return GroupPolicy(
            name=f"{origin.host}_{origin.port}",
            hosts=(
                Host(
                    host=origin.host,
                    port=origin.port,
                    kind=HostKind.FILE,
                    resume=ResumeRule.STRONG_ETAG,
                ),
            ),
            rate=self.rate,
            connections=self.connections,
            numbers=self.numbers,
        )


class PolicyTable(Model):
    """Every listed limit group, and the policy of every other host.

    Attributes:
        groups: The listed groups, each named by `NAMED_GROUP_PATTERN`, with
            no origin in two of them.
        default: The policy of every origin that no group lists.
    """

    groups: tuple[GroupPolicy, ...]
    default: DefaultPolicy

    @model_validator(mode="after")
    def _check_table(self) -> Self:
        names: set[str] = set()
        origins: set[UrlOrigin] = set()
        for group in self.groups:
            if _NAMED_GROUP.fullmatch(group.name) is None:
                message = (
                    f"the group name {group.name} holds a character other than a"
                    " lowercase letter, a digit, or a hyphen, or starts with no letter"
                )
                raise rule_error(message)
            if group.name in names:
                message = f"two groups are named {group.name}"
                raise rule_error(message)
            if not group.origins.isdisjoint(origins):
                message = f"the group {group.name} lists an origin that another lists"
                raise rule_error(message)
            names.add(group.name)
            origins |= group.origins
        return self

    def group_for(self, origin: UrlOrigin) -> GroupPolicy:
        """Return the policy of the group that an origin belongs to.

        Args:
            origin: The origin.

        Returns:
            The listed group that holds it, or else its own group under the
            default policy.
        """
        for group in self.groups:
            if origin in group.origins:
                return group
        return self.default.group(origin)

    def host_for(self, origin: UrlOrigin) -> Host:
        """Return the entry of an origin, from the group it belongs to.

        Args:
            origin: The origin.

        Returns:
            Its entry, which says whether it is an API host or a file host.
        """
        group = self.group_for(origin)
        return next(host for host in group.hosts if host.origin == origin)


def with_rate(group: GroupPolicy, rate: float) -> GroupPolicy:
    """Return a group's policy with the rate that a user set.

    A user may set any rate up to the group's maximum, whether it is lower
    than the default or higher. A rate above the maximum is refused, not
    lowered, so that the user learns the limit (ADR 0060).

    Args:
        group: The group's policy.
        rate: The rate, in requests a second.

    Returns:
        The policy with that rate.

    Raises:
        UsageError: If the rate is not a positive, finite number.
        RateAboveMaximumError: If the rate is above the group's maximum.
    """
    if type(rate) not in {int, float} or not math.isfinite(rate) or rate <= 0:
        # Only a number is shown; of anything else, only its type.
        shown = repr(rate) if type(rate) in {int, float} else f"a {type(rate).__name__}"
        msg = (
            f"the rate of {group.name} must be a positive number of requests a"
            f" second, not {shown}"
        )
        raise UsageError(msg)
    if group.max_rate is not None and rate > group.max_rate:
        msg = (
            f"the rate of {group.name} may be at most {group.max_rate:g} requests a"
            f" second, as its provider asks, not {rate:g}"
        )
        raise RateAboveMaximumError(msg)
    return group.model_copy(update={"rate": float(rate)})


_READ = date(2026, 11, 28)

PUBCHEM = GroupPolicy(
    name="pubchem",
    hosts=(Host(host="pubchem.ncbi.nlm.nih.gov", kind=HostKind.API),),
    rate=4.0,
    max_rate=5.0,
    connections=4,
    throttle_header=ThrottleHeader.X_THROTTLING_CONTROL,
    safe_params=frozenset(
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
    ),
    large_run_note=(
        "NCBI asks that a long series of requests run on weekends, or between"
        " 9 pm and 5 am US Eastern time on weekdays."
    ),
    off_hours=OffHours(
        weekends=True,
        starts=time(21),
        ends=time(5),
        time_zone="America/New_York",
    ),
    statements=(
        Statement(
            quote=(
                "We ask that any user, application, or organization not make more"
                " than 5 requests per second."
            ),
            url="https://pubchem.ncbi.nlm.nih.gov/docs/programmatic-access",
            read=_READ,
        ),
        Statement(
            quote=(
                "one should moderate the speed requests are sent to according to"
                " the worst-case usage feedback received"
            ),
            url="https://pubchem.ncbi.nlm.nih.gov/docs/dynamic-request-throttling",
            read=_READ,
        ),
        Statement(
            quote=(
                "Run retrieval scripts on weekends or between 9 pm and 5 am Eastern"
                " Time weekdays for any series of more than 100 requests."
            ),
            url="https://www.ncbi.nlm.nih.gov/home/about/policies/",
            read=_READ,
        ),
    ),
)
"""PubChem's PUG-REST and PUG-View, at 4 requests a second and never more
than 5, with its throttling header, and its large-run note with NCBI's
off-hours window as data (ADR 0060)."""

RCSB_API = GroupPolicy(
    name="rcsb-api",
    hosts=(
        Host(host="search.rcsb.org", kind=HostKind.API),
        Host(host="data.rcsb.org", kind=HostKind.API),
        Host(host="models.rcsb.org", kind=HostKind.FILE, resume=ResumeRule.NEVER),
    ),
    rate=10.0,
    max_rate=50.0,
    connections=4,
    statements=(
        Statement(
            quote=(
                "decreased our rate limits to 500 requests per 10 seconds in Search"
                " and Data APIs"
            ),
            url="https://groups.google.com/a/rcsb.org/g/api/c/gze0bmJ2QiA",
            read=_READ,
        ),
        Statement(
            quote="all RCSB PDB APIs have rate limits in place",
            url="https://www.rcsb.org/docs/programmatic-access/web-apis-overview",
            read=_READ,
        ),
    ),
)
"""The RCSB's Search, Data, and ModelServer APIs, one group at 10 requests a
second, a fifth of the 500 per 10 seconds that the RCSB states (ADR 0033,
ADR 0093). A user may set up to that limit, 50 a second, and no more.
`models.rcsb.org` serves BinaryCIF files with no `Range` or `ETag`, so it is
a file host that never resumes."""

RCSB_FILES = GroupPolicy(
    name="rcsb-files",
    hosts=(
        Host(
            host="files.rcsb.org",
            kind=HostKind.FILE,
            resume=ResumeRule.STRONG_ETAG,
        ),
    ),
    rate=5.0,
    connections=4,
    statements=(
        Statement(
            quote=(
                "RCSB PDB HTTPS download service for assemblies, structure"
                " factors, validation reports, and Chemical Component"
                " Dictionary files"
            ),
            url="https://www.rcsb.org/docs/programmatic-access/file-download-services",
            read=date(2026, 12, 9),
        ),
    ),
)
"""The RCSB PDB file download host (`files.rcsb.org`), serving biological
assemblies, structure factors, validation reports, and CCD definitions with
strong ETags (ADR 0107)."""

WWPDB_VERSIONED = GroupPolicy(
    name="wwpdb-versioned",
    hosts=(
        Host(
            host="files-versioned.wwpdb.org",
            kind=HostKind.FILE,
            resume=ResumeRule.STRONG_ETAG,
        ),
    ),
    rate=5.0,
    connections=4,
    statements=(
        Statement(
            quote="Versioned archive of wwPDB coordinate files in PDBx/mmCIF format",
            url="https://www.wwpdb.org/ftp/pdb-versioned-ftp-site",
            read=_READ,
        ),
    ),
)
"""The wwPDB versioned archive host, serving immutable versioned mmCIF files
with strong ETags and byte ranges (ADR 0093)."""

WWPDB_FILES = GroupPolicy(
    name="wwpdb-files",
    hosts=(
        Host(
            host="files.wwpdb.org",
            kind=HostKind.FILE,
            resume=ResumeRule.STRONG_ETAG,
        ),
    ),
    rate=5.0,
    connections=4,
    statements=(
        Statement(
            quote="wwPDB main and obsolete archive files over HTTPS",
            url="https://www.wwpdb.org/ftp/pdb-ftp-sites",
            read=_READ,
        ),
    ),
)
"""The wwPDB main file host, serving archive files with strong ETags and byte
ranges (ADR 0093)."""

HUGGINGFACE_HUB = GroupPolicy(
    name="huggingface-hub",
    hosts=(
        Host(
            host="huggingface.co",
            kind=HostKind.FILE,
            resume=ResumeRule.STRONG_ETAG,
        ),
        Host(
            host="cdn-lfs.hf.co",
            kind=HostKind.FILE,
            resume=ResumeRule.STRONG_ETAG,
        ),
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
    ),
    rate=5.0,
    connections=4,
    statements=(
        Statement(
            quote="Hugging Face Hub REST API and Git LFS file downloads over HTTPS",
            url="https://huggingface.co/docs/hub/api",
            read=date(2026, 12, 8),
        ),
    ),
)
"""Hugging Face Hub API, Git LFS, and regional CDN hosts, sharing one 5 requests
a second rate limit and strong-ETag download resumption (ADR 0097)."""

CHEMBL_API = GroupPolicy(
    name="chembl-api",
    hosts=(Host(host="www.ebi.ac.uk", kind=HostKind.API),),
    rate=5.0,
    connections=4,
    statements=(
        Statement(
            quote="ChEMBL web services release status and source metadata",
            url="https://chembl.gitbook.io/chembl-interface-documentation/web-services/chembl-data-web-services",
            read=_READ,
        ),
    ),
)
"""EMBL-EBI ChEMBL web services API for release status and source listings."""

CHEMBL_FILES = GroupPolicy(
    name="chembl-files",
    hosts=(
        Host(
            host="ftp.ebi.ac.uk",
            kind=HostKind.FILE,
            resume=ResumeRule.STRONG_ETAG,
            named_files_only=True,
        ),
    ),
    rate=2.0,
    connections=2,
    statements=(
        Statement(
            quote="SHA-256 checksum hashes for ftp files",
            url="https://ftp.ebi.ac.uk/pub/databases/chembl/ChEMBLdb/releases/chembl_37/README",
            read=_READ,
        ),
    ),
)
"""EMBL-EBI ChEMBL archive host serving named release files only (ADR 0061)."""

NCBI_FTP = GroupPolicy(
    name="ncbi-ftp",
    hosts=(
        Host(
            host="ftp.ncbi.nlm.nih.gov",
            kind=HostKind.FILE,
            resume=ResumeRule.NEVER,
            named_files_only=True,
        ),
    ),
    rate=3.0,
    max_rate=5.0,
    connections=2,
    statements=(
        Statement(
            quote=(
                "NCBI recommends limiting automated requests and using"
                " off-hours for large bulk downloads"
            ),
            url="https://www.ncbi.nlm.nih.gov/home/about/policies/",
            read=_READ,
        ),
    ),
)
"""NCBI bulk host serving named PubChem files only (ADR 0035, ADR 0057, ADR 0061)."""

DEFAULT = DefaultPolicy(rate=5.0, connections=4)
"""Every other host: 5 requests a second and 4 connections (ADR 0033)."""

POLICIES = PolicyTable(
    groups=(
        PUBCHEM,
        RCSB_API,
        RCSB_FILES,
        WWPDB_VERSIONED,
        WWPDB_FILES,
        HUGGINGFACE_HUB,
        CHEMBL_API,
        CHEMBL_FILES,
        NCBI_FTP,
    ),
    default=DEFAULT,
)
"""The shipped policy table."""
