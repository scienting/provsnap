# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the adapter protocol's value types, `provsnap._core.adapters`.

Each value type is tested for what it accepts and what it refuses, and
`check_declarations` for each rule of an adapter's declarations, a declaration
whose schema description a reader of the lock would refuse among them
(ADR 0031). The tests open no file.
"""

from collections.abc import Callable, Mapping
from typing import get_args

import pyarrow as pa
import pytest
from exact_errors import raises_exactly, untyped
from hypothesis import given
from hypothesis import strategies as st

from provsnap._core import derivation, selection
from provsnap._core.adapters import (
    INPUTS,
    LOCK_SPECIFIED_SOURCES,
    MISSING_REASONS,
    RESERVED_IDS,
    SELECTION_PARTS,
    TIERS,
    AdapterDeclarations,
    Ceilings,
    ColumnRole,
    ContentEncoding,
    Inputs,
    MissingReason,
    Plan,
    PlannedRequest,
    RecordSetDeclaration,
    ResponseClass,
    Retrieved,
    SelectionPart,
    SelectionRule,
    Tier,
    check_declarations,
    check_plugin_claims,
    is_host,
)
from provsnap._core.arrow_types import describe_schema
from provsnap._core.canonical import MAX_INTEGER
from provsnap._core.dates import DateBound, Excluded
from provsnap._core.errors import (
    InternalError,
    InvalidColumnNameError,
    InvalidFieldError,
    PluginIdConflictError,
    PluginInvalidError,
    ProvsnapError,
    RoleRuleError,
)
from provsnap._core.pubchem import PubchemAccounting
from provsnap._core.schema import ROLES
from provsnap._net.urls import UrlOrigin, is_hostname

HOST = "https://fixtures.provsnap.invalid"
OTHER_HOST = "https://localhost:8443"
DIGEST = "sha256:" + "0123456789abcdef" * 4
OTHER_DIGEST = "sha256:" + "f" * 64
MAX = f"{MAX_INTEGER}"
DESCRIPTION_RULE = (
    "a record set's schema description breaks a rule of the lock specification: "
)
BODY_RULE = (
    "a retrieved artifact has a body of bytes exactly when it is an API response"
)

RESERVED = [
    pa.field("_id", pa.string(), nullable=False),
    pa.field("_public_on", pa.date32()),
    pa.field("_public_precision", pa.string(), nullable=False),
]
"""The three described reserved columns, as a declared schema holds them."""

SCHEMA = pa.schema(
    [
        *RESERVED,
        pa.field("item", pa.string(), nullable=False),
        pa.field("mass", pa.float64()),
    ]
)
"""A record set's declared schema: the reserved columns and two of its own."""

ROLE_OF = {
    "_id": ColumnRole(role="key"),
    "_public_on": ColumnRole(
        role="date.public", basis="first_public", bound="exact", accession=True
    ),
    "mass": ColumnRole(role="property", unit="Da", method="computed"),
}
"""The declared roles: the reserved columns', and a property's."""

HASHED = frozenset({"_id", "_public_on", "_public_precision", "item", "mass"})
"""Every column of `SCHEMA` is hashed."""

ABSENT = object()
"""Marks a declaration that a test adapter leaves out."""


def declaration(**changes: object) -> RecordSetDeclaration:
    """Build a record set's declaration, with some fields changed.

    Args:
        **changes: The fields to change, by name.

    Returns:
        The declaration.
    """
    fields: dict[str, object] = {
        "schema": SCHEMA,
        "roles": ROLE_OF,
        "hashed": HASHED,
        "id_prefix": "demo.item",
        "tier": "exact",
        "inputs": "listed",
        "selected_by": "item",
    }
    fields.update(changes)
    return RecordSetDeclaration(**untyped(fields))


def rule(**changes: object) -> SelectionRule:
    """Build a selection rule, with some fields changed.

    Args:
        **changes: The fields to change, by name.

    Returns:
        The rule.
    """
    fields: dict[str, object] = {
        "parts": frozenset({"ids", "ids_file", "record_sets"}),
        "id_pattern": "^[a-z0-9]{4}$",
        "default_record_sets": frozenset({"items"}),
    }
    fields.update(changes)
    return SelectionRule(**untyped(fields))


def request(**changes: object) -> PlannedRequest:
    """Build a planned request, with some fields changed.

    Args:
        **changes: The fields to change, by name.

    Returns:
        The request.
    """
    fields: dict[str, object] = {
        "url": f"{HOST}/items.json.gz",
        "response_class": ResponseClass.FILE,
        "normalized": True,
    }
    fields.update(changes)
    return PlannedRequest(**untyped(fields))


def retrieved(**changes: object) -> Retrieved:
    """Build a retrieved API response, with some fields changed.

    Args:
        **changes: The fields to change, by name.

    Returns:
        The retrieved artifact.
    """
    fields: dict[str, object] = {
        "request": None,
        "shown_url": f"{HOST}/notes?key=REDACTED",
        "raw_sha256": DIGEST,
        "content_sha256": OTHER_DIGEST,
        "size": 3,
        "content_encoding": ContentEncoding.IDENTITY,
        "body": b"{}\n",
    }
    fields.update(changes)
    return Retrieved(**untyped(fields))


def adapter(**changes: object) -> type:
    """Build an adapter class whose class attributes declare it.

    Args:
        **changes: The declarations to change, by name; `ABSENT` leaves one out.

    Returns:
        The class.
    """
    attributes: dict[str, object] = {
        "id": "demo",
        "hosts": (HOST,),
        "normalize_version": 1,
        "record_sets": {"demo.items": declaration()},
        "selection": rule(),
        "ceilings": Ceilings(max_requests={HOST: 100}, max_bytes=64 << 20),
    }
    attributes.update(changes)
    kept = {name: value for name, value in attributes.items() if value is not ABSENT}
    return type("Demo", (), kept)


# The enumerations and the closed lists.


def test_the_enumerations() -> None:
    """The response classes and encodings, as the network edge compares them."""
    assert [kind.value for kind in ResponseClass] == ["api", "file"]
    assert [encoding.value for encoding in ContentEncoding] == ["identity", "gzip"]


def test_the_closed_lists_are_the_core_s_own() -> None:
    """The reasons, tiers, and inputs are those of the lock's models, not copies."""
    assert MissingReason is selection.MissingReason
    assert MISSING_REASONS is selection.MISSING_REASONS
    assert get_args(MissingReason) == MISSING_REASONS
    assert MISSING_REASONS == ("removed", "not_found", "after_pin", "outside_window")
    assert (Tier, TIERS) == (derivation.Tier, derivation.TIERS)
    assert (Inputs, INPUTS) == (derivation.Inputs, derivation.INPUTS)
    assert SELECTION_PARTS == ("ids", "ids_file", "record_sets", "window", "options")
    assert get_args(SelectionPart) == SELECTION_PARTS


def test_the_reserved_ids() -> None:
    """The built-in adapters' IDs, and the three whose normalization is fixed."""
    assert frozenset({"chembl", "pubchem", "rcsb"}) == LOCK_SPECIFIED_SOURCES
    assert (
        frozenset({"chembl", "fixture", "huggingface", "pubchem", "rcsb"})
        == RESERVED_IDS
    )


# Hosts.


@pytest.mark.parametrize(
    "text",
    [
        "https://a",
        HOST,
        OTHER_HOST,
        "https://a-b.c0:1",
        "https://0a.b-c.d9:99999",
        "https://127.0.0.1",
    ],
)
def test_a_host_has_the_form_of_an_origin(text: str) -> None:
    """The form only: a port's range and an address are the canonical check's."""
    assert is_host(text)


@pytest.mark.parametrize(
    "text",
    [
        "http://a",
        "HTTPS://a",
        "https://",
        "https://A.org",
        "https://a.",
        "https://.a",
        "https://a..b",
        "https://-a",
        "https://a-",
        "https://a.-b",
        "https://a_b",
        "https://a:0",
        "https://a:08443",
        "https://a:",
        "https://a:x",
        "https://a/",
        "https://a/x",
        "https://a?x",
        "https://a#x",
        "https://user@a",
        "https://a b",
        " https://a",
        "https://a\n",
        "https://ä",
        "https://[::1]",
        untyped(None),
        untyped(b"https://a"),
    ],
)
def test_a_host_of_another_form_is_refused(text: str) -> None:
    """Case, empty labels, edges of hyphens, paths, user-info, and space."""
    assert not is_host(text)


LABELS = st.from_regex(r"[a-z0-9](?:[a-z0-9-]{0,8}[a-z0-9])?", fullmatch=True)


@given(st.lists(LABELS, min_size=1, max_size=4), st.integers(1, 65535))
def test_every_canonical_origin_has_a_host_s_form(labels: list[str], port: int) -> None:
    """The canonical check that the engine runs never admits what this form refuses."""
    host = ".".join(labels)
    if is_hostname(host):
        assert is_host(str(UrlOrigin(host, port)))


# Column roles.


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ({"role": "key"}, {"role": "key"}),
        ({"role": "taxon"}, {"role": "taxon"}),
        ({"role": "structure.file"}, {"role": "structure.file"}),
        (
            {"role": "ref", "ref_to": "demo.items"},
            {"role": "ref", "ref_to": "demo.items"},
        ),
        (
            {"role": "property", "unit": "Da", "method": "computed"},
            {"role": "property", "unit": "Da", "method": "computed"},
        ),
        (
            {
                "role": "date.public",
                "basis": "b",
                "bound": "lower_bound",
                "accession": False,
            },
            {
                "role": "date.public",
                "basis": "b",
                "bound": "lower_bound",
                "accession": False,
            },
        ),
        (
            {"role": "date.deposited", "basis": "b", "bound": "exact"},
            {"role": "date.deposited", "basis": "b", "bound": "exact"},
        ),
        (
            {"role": "date.modified", "basis": "b", "bound": DateBound.EXACT},
            {"role": "date.modified", "basis": "b", "bound": "exact"},
        ),
        (
            {
                "role": "sequence.digest",
                "digest_of": "sequence",
                "molecule_type_column": "molecule_type",
            },
            {
                "role": "sequence.digest",
                "digest_of": "sequence",
                "molecule_type_column": "molecule_type",
            },
        ),
    ],
)
def test_a_role_gives_its_members(
    given: dict[str, object], expected: dict[str, object]
) -> None:
    """Each role, with exactly the members it requires, as a description holds them."""
    assert ColumnRole(**untyped(given)).description() == expected


def test_every_role_of_the_vocabulary_is_a_column_role() -> None:
    """A role without members is made as it is; `None` is no role."""
    for name, allowed in ROLES.items():
        if name is not None and not allowed.members:
            assert ColumnRole(role=name).description() == {"role": name}


def test_a_date_bound_is_kept_as_its_string() -> None:
    """A `DateBound` given as a bound becomes the plain string that JSON holds."""
    role = ColumnRole(role="date.deposited", basis="b", bound=DateBound.LOWER_BOUND)
    assert type(role.bound) is str
    assert role.bound == "lower_bound"
    assert role == ColumnRole(role="date.deposited", basis="b", bound="lower_bound")


@pytest.mark.parametrize("name", ["unknown", "Key", "", untyped(None), untyped(1)])
def test_a_role_is_one_of_the_vocabulary(name: str) -> None:
    """Anything else is refused, without echoing it."""
    with raises_exactly(
        PluginInvalidError,
        "a column's role is one of the roles of the lock specification",
    ):
        ColumnRole(role=name)


@pytest.mark.parametrize(
    ("changes", "member"),
    [
        ({"role": "key", "unit": "Da"}, "unit"),
        ({"role": "key", "method": "m"}, "method"),
        ({"role": "key", "basis": "b"}, "basis"),
        ({"role": "key", "bound": "exact"}, "bound"),
        ({"role": "key", "accession": False}, "accession"),
        ({"role": "key", "ref_to": "demo.items"}, "ref_to"),
        ({"role": "key", "digest_of": "sequence"}, "digest_of"),
        ({"role": "key", "molecule_type_column": "m"}, "molecule_type_column"),
        ({"role": "property", "unit": "Da", "method": "m", "basis": "b"}, "basis"),
        (
            {
                "role": "date.deposited",
                "basis": "b",
                "bound": "exact",
                "accession": True,
            },
            "accession",
        ),
    ],
)
def test_a_role_takes_no_other_member(changes: dict[str, object], member: str) -> None:
    """A member that the role does not take is refused, even a falsy one."""
    message = f"the role {changes['role']} takes no member {member}"
    with raises_exactly(PluginInvalidError, message):
        ColumnRole(**untyped(changes))


@pytest.mark.parametrize(
    ("changes", "member", "rule_text"),
    [
        ({"role": "property", "method": "m"}, "unit", "a non-empty string"),
        ({"role": "property", "unit": "Da"}, "method", "a non-empty string"),
        ({"role": "property", "unit": "", "method": "m"}, "unit", "a non-empty string"),
        (
            {"role": "property", "unit": untyped(1), "method": "m"},
            "unit",
            "a non-empty string",
        ),
        (
            {"role": "date.public", "bound": "exact", "accession": True},
            "basis",
            "a non-empty string",
        ),
        (
            {"role": "date.public", "basis": "b", "bound": "upper", "accession": True},
            "bound",
            "exact or lower_bound",
        ),
        (
            {"role": "date.public", "basis": "b", "bound": "EXACT", "accession": True},
            "bound",
            "exact or lower_bound",
        ),
        (
            {
                "role": "date.public",
                "basis": "b",
                "bound": untyped(0),
                "accession": True,
            },
            "bound",
            "exact or lower_bound",
        ),
        (
            {"role": "date.public", "basis": "b", "bound": "exact"},
            "accession",
            "a bool",
        ),
        (
            {"role": "date.public", "basis": "b", "bound": "exact", "accession": 1},
            "accession",
            "a bool",
        ),
        (
            {"role": "date.public", "basis": "b", "bound": "exact", "accession": "y"},
            "accession",
            "a bool",
        ),
        ({"role": "ref"}, "ref_to", "a record-set name"),
        ({"role": "ref", "ref_to": "items"}, "ref_to", "a record-set name"),
        ({"role": "ref", "ref_to": "Demo.items"}, "ref_to", "a record-set name"),
        ({"role": "ref", "ref_to": "demo.items\n"}, "ref_to", "a record-set name"),
        (
            {"role": "sequence.digest", "molecule_type_column": "m"},
            "digest_of",
            "a non-empty string",
        ),
        (
            {"role": "sequence.digest", "digest_of": "s", "molecule_type_column": ""},
            "molecule_type_column",
            "a non-empty string",
        ),
    ],
)
def test_a_role_needs_its_members(
    changes: dict[str, object], member: str, rule_text: str
) -> None:
    """A member that is missing, or of the wrong kind, is named with its rule."""
    message = f"the role {changes['role']} needs {member}, {rule_text}"
    with raises_exactly(PluginInvalidError, message):
        ColumnRole(**untyped(changes))


# Record-set declarations.


def test_a_declaration_derives_its_description() -> None:
    """The description is the one derived from the schema, roles, and hashed set."""
    made = declaration()
    expected = describe_schema(
        SCHEMA, {name: role.description() for name, role in ROLE_OF.items()}, HASHED
    )
    assert made.description == expected
    assert made.description.sha256 == expected.sha256
    assert made == declaration()


def test_a_declaration_keeps_a_read_only_copy_of_its_roles() -> None:
    """A later change to the mapping it was given changes nothing."""
    roles = dict(ROLE_OF)
    made = declaration(roles=roles)
    roles["item"] = ColumnRole(role="key")
    assert "item" not in made.roles
    with pytest.raises(TypeError):
        untyped(made.roles)["item"] = ColumnRole(role="key")


@pytest.mark.parametrize(
    "prefix", ["pdb", "0", "demo.item", "a_b-c.d", "a" * 253, "9-._"]
)
def test_an_id_prefix_follows_the_id_grammar(prefix: str) -> None:
    """A prefix that leaves room for a colon and a local part in 255 bytes."""
    assert declaration(id_prefix=prefix).id_prefix == prefix


@pytest.mark.parametrize(
    "prefix",
    [
        "",
        "Demo.item",
        ".a",
        "-a",
        "_a",
        "a:b",
        "a b",
        "a/b",
        "ä",
        "a" * 254,
        untyped(None),
    ],
)
def test_an_id_prefix_of_another_form_is_refused(prefix: str) -> None:
    """Uppercase, a leading mark, a colon, a space, non-ASCII, or too long."""
    with raises_exactly(
        PluginInvalidError,
        "an _id prefix is a-z or 0-9, then a-z, 0-9, ., _, or -, at most 253"
        " characters",
    ):
        declaration(id_prefix=prefix)


@pytest.mark.parametrize("tier", TIERS)
@pytest.mark.parametrize("inputs", INPUTS)
def test_a_declaration_takes_each_tier_and_inputs(tier: Tier, inputs: Inputs) -> None:
    """The four tiers and the two kinds of inputs of the lock specification."""
    made = declaration(tier=tier, inputs=inputs)
    assert (made.tier, made.inputs) == (tier, inputs)


@pytest.mark.parametrize("tier", ["best", "Exact", "", untyped(None), untyped(1)])
def test_a_tier_is_one_of_four(tier: Tier) -> None:
    """Anything else is refused."""
    with raises_exactly(
        PluginInvalidError,
        "a record set's tier is one of exact, membership, dated, forward",
    ):
        declaration(tier=tier)


@pytest.mark.parametrize("inputs", ["both", "Listed", untyped(None)])
def test_inputs_are_listed_or_observed(inputs: Inputs) -> None:
    """Anything else is refused."""
    with raises_exactly(
        PluginInvalidError, "a record set's inputs are one of listed, observed"
    ):
        declaration(inputs=inputs)


@pytest.mark.parametrize("column", [None, "item", "_id", "mass"])
def test_selected_by_names_a_column_or_none(column: str | None) -> None:
    """Any column of the schema may hold the IDs that a record answers."""
    assert declaration(selected_by=column).selected_by == column


@pytest.mark.parametrize("column", ["missing", "", untyped(1), untyped(["item"])])
def test_selected_by_names_no_other_column(column: str) -> None:
    """A name that the schema lacks, or no name, is refused."""
    with raises_exactly(
        PluginInvalidError,
        "a record set's selected_by names a column of its schema, or is None",
    ):
        declaration(selected_by=column)


def test_a_declaration_needs_an_arrow_schema() -> None:
    """A list of fields is not a schema."""
    with raises_exactly(PluginInvalidError, "a record set's schema is an Arrow schema"):
        declaration(schema=untyped(RESERVED))


@pytest.mark.parametrize(
    "roles",
    [
        untyped([("_id", ROLE_OF["_id"])]),
        untyped({"_id": {"role": "key"}}),
        untyped({1: ROLE_OF["_id"]}),
    ],
)
def test_roles_map_column_names_to_column_roles(
    roles: Mapping[str, ColumnRole],
) -> None:
    """A role given as a plain mapping, or keyed by no name, is refused."""
    with raises_exactly(
        PluginInvalidError, "a record set's roles map column names to ColumnRole"
    ):
        declaration(roles=roles)


def test_roles_name_only_columns_of_the_schema() -> None:
    """A role for a column that the schema lacks is refused."""
    with raises_exactly(
        PluginInvalidError, "a record set's roles name a column that its schema lacks"
    ):
        declaration(roles={**ROLE_OF, "missing": ColumnRole(role="taxon")})


def test_a_role_on_every_column_is_checked_by_the_role_rules() -> None:
    """Roles that name every column pass the check of names, and the rules decide."""
    roles = {
        **ROLE_OF,
        "item": ColumnRole(role="taxon"),
        "_public_precision": ColumnRole(role="taxon"),
    }
    with raises_exactly(PluginInvalidError, DESCRIPTION_RULE + "schema.role_rule"):
        declaration(roles=roles)


@pytest.mark.parametrize(
    "hashed",
    [untyped(set(HASHED)), untyped(tuple(HASHED)), HASHED | {"missing"}],
)
def test_hashed_columns_are_a_frozenset_of_columns(hashed: frozenset[str]) -> None:
    """Another collection, or a column that the schema lacks, is refused."""
    with raises_exactly(
        PluginInvalidError,
        "a record set's hashed columns are a frozenset of its columns",
    ):
        declaration(hashed=hashed)


def test_the_reserved_columns_may_be_the_only_ones_hashed() -> None:
    """A column of the adapter's own need not enter the record hash."""
    reserved = frozenset({"_id", "_public_on", "_public_precision"})
    assert declaration(hashed=reserved).hashed == reserved


@pytest.mark.parametrize("column", ["_id", "_public_on", "_public_precision"])
def test_the_reserved_columns_are_hashed(column: str) -> None:
    """Each of the three described reserved columns enters the record hash."""
    with raises_exactly(
        PluginInvalidError, "_id, _public_on, and _public_precision are hashed"
    ):
        declaration(hashed=HASHED - {column})


@pytest.mark.parametrize(
    ("changes", "cause", "detail"),
    [
        (
            {"roles": {"_id": ROLE_OF["_id"]}},
            RoleRuleError,
            (
                "the schema needs exactly one field _public_on, with type date32,"
                " nullable True, hashed True, and role date.public"
            ),
        ),
        (
            {
                "schema": SCHEMA.append(pa.field("_license", pa.string())),
                "hashed": HASHED | {"_license"},
            },
            InvalidColumnNameError,
            (
                "_license is reserved: a description holds no column that starts"
                " with _ except _id, _public_on, and _public_precision"
            ),
        ),
        (
            {"schema": SCHEMA.append(pa.field("at", pa.time32("s")))},
            InvalidFieldError,
            "the Arrow type time32[s] is outside the type vocabulary",
        ),
        (
            {"roles": {**ROLE_OF, "item": ColumnRole(role="taxon")}},
            RoleRuleError,
            "item: the role taxon allows no string",
        ),
    ],
)
def test_a_description_that_a_reader_refuses_is_never_declared(
    changes: dict[str, object], cause: type[ProvsnapError], detail: str
) -> None:
    """The reader's condition is named by its code, and kept as the cause."""
    with raises_exactly(PluginInvalidError, DESCRIPTION_RULE + cause.code):
        declaration(**changes)
    with pytest.raises(PluginInvalidError) as caught:
        declaration(**changes)
    assert type(caught.value.__cause__) is cause
    assert str(caught.value.__cause__) == detail


CANARY = "canary" + "x" * 100_000
"""Text of a plugin's that no message of provsnap may echo."""


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        (
            {"schema": SCHEMA.append(pa.field(CANARY, pa.string()))},
            "schema.invalid_name",
        ),
        (
            {
                "schema": SCHEMA.append(pa.field(CANARY[:64], pa.string())),
                "roles": {**ROLE_OF, CANARY[:64]: ColumnRole(role="taxon")},
            },
            "schema.role_rule",
        ),
        (
            {
                "schema": SCHEMA.append(pa.field("when", pa.string())),
                "roles": {
                    **ROLE_OF,
                    "when": ColumnRole(
                        role="date.deposited", basis=CANARY, bound="exact"
                    ),
                },
            },
            "schema.role_rule",
        ),
    ],
)
def test_a_refused_description_echoes_no_column_name_or_member_value(
    changes: dict[str, object], code: str
) -> None:
    """A column's name and a member's value are the plugin's text, not provsnap's."""
    with raises_exactly(PluginInvalidError, DESCRIPTION_RULE + code):
        declaration(**changes)
    with pytest.raises(PluginInvalidError) as caught:
        declaration(**changes)
    assert "canary" not in str(caught.value)
    assert "canary" not in repr(caught.value)


# Selection rules.


@pytest.mark.parametrize(
    ("changes", "token", "matched"),
    [
        ({}, "ab12", True),
        ({}, "AB12", False),
        ({}, "ab1", False),
        ({}, "ab123", False),
        ({}, "ab12\n", False),
        ({}, chr(0xFF41) + "b12", False),
        ({"id_pattern": "^(?:a|b)$"}, "b", True),
        ({"id_pattern": r"^\d+$"}, "12", True),
        ({"id_pattern": r"^\d+$"}, chr(0x0661) + chr(0x0662), False),
        ({"id_pattern": r"^\w+$"}, "a" + chr(0xE9), False),
        ({"parts": frozenset({"record_sets"}), "id_pattern": None}, "ab12", False),
    ],
)
def test_a_rule_matches_an_id_whole_and_with_its_case(
    changes: dict[str, object],
    token: str,
    matched: bool,  # noqa: FBT001 - a parameter of the test
) -> None:
    """No case is folded, and a rule that takes no IDs matches none."""
    assert rule(**changes).matches(token) is matched


@pytest.mark.parametrize(
    "parts",
    [
        frozenset(),
        frozenset({"record_sets"}),
        frozenset({"ids"}),
        frozenset({"ids_file"}),
        frozenset({"window"}),
        frozenset({"options"}),
        frozenset({"ids", "window", "options"}),
    ],
)
def test_a_rule_takes_any_of_its_parts(parts: frozenset[SelectionPart]) -> None:
    """A pattern exactly when the rule takes IDs."""
    pattern = "^[a-z]$" if parts & {"ids", "ids_file"} else None
    assert rule(parts=parts, id_pattern=pattern).parts == parts


@pytest.mark.parametrize(
    "parts",
    [
        untyped({"ids"}),
        untyped(("ids",)),
        untyped(frozenset({"queries"})),
        untyped(frozenset({"ids", 1})),
    ],
)
def test_a_rule_s_parts_are_a_frozenset_of_allowed_parts(
    parts: frozenset[SelectionPart],
) -> None:
    """Another collection, or another part, is refused."""
    with raises_exactly(
        PluginInvalidError,
        "a selection rule's parts are a frozenset of ids, ids_file, record_sets,"
        " window, options",
    ):
        rule(parts=parts)


@pytest.mark.parametrize(
    ("parts", "pattern"),
    [
        (frozenset({"ids"}), None),
        (frozenset({"ids_file"}), None),
        (frozenset({"record_sets"}), "^[a-z]$"),
        (frozenset(), "^[a-z]$"),
    ],
)
def test_a_rule_has_a_pattern_exactly_when_it_takes_ids(
    parts: frozenset[SelectionPart], pattern: str | None
) -> None:
    """A pattern with no IDs to match, or IDs with no pattern, is refused."""
    with raises_exactly(
        PluginInvalidError,
        "a selection rule has an ID pattern exactly when it takes ids or ids_file",
    ):
        rule(parts=parts, id_pattern=pattern)


@pytest.mark.parametrize(
    "pattern",
    [
        "[a-z]+$",
        "^[a-z]+",
        "^(?i)[a-z]+$",
        "^(?i:[a-z])+$",
        "^(?-i:[a-z])+$",
        "^(?a)[a-z]$",
        "^[a-zé]+$",
        "",
        untyped(1),
    ],
)
def test_a_pattern_is_anchored_ascii_with_no_inline_flag(pattern: str) -> None:
    """A pattern without anchors, with a flag, or not ASCII is refused."""
    with raises_exactly(
        PluginInvalidError,
        "an ID pattern is ASCII, starts with ^, ends with $, and has no inline flag",
    ):
        rule(id_pattern=pattern)


@pytest.mark.parametrize("pattern", ["^[a-z$", "^(a$", "^a{2,1}$"])
def test_a_pattern_compiles(pattern: str) -> None:
    """A pattern that `re` refuses is refused, with no chained cause."""
    message = "an ID pattern does not compile as a regular expression"
    with raises_exactly(PluginInvalidError, message):
        rule(id_pattern=pattern)
    with pytest.raises(PluginInvalidError) as caught:
        rule(id_pattern=pattern)
    assert caught.value.__cause__ is None
    assert caught.value.__suppress_context__


@pytest.mark.parametrize(
    "defaults",
    [
        frozenset(),
        untyped({"items"}),
        frozenset({"Items"}),
        frozenset({"demo.items"}),
        frozenset({"a" * 65}),
        untyped(frozenset({1})),
    ],
)
def test_default_record_sets_are_short_names(defaults: frozenset[str]) -> None:
    """At least one, each a short name, in a `frozenset`."""
    with raises_exactly(
        PluginInvalidError,
        "a selection rule's default record sets are a frozenset of one short name"
        " or more",
    ):
        rule(default_record_sets=defaults)


# Ceilings.


@pytest.mark.parametrize("count", [0, 1, MAX_INTEGER])
def test_ceilings_are_counts_of_the_lock_s_integer_domain(count: int) -> None:
    """Zero refuses every request; the largest is the lock's largest integer."""
    made = Ceilings(max_requests={HOST: count, OTHER_HOST: count}, max_bytes=count)
    assert made.max_requests == {HOST: count, OTHER_HOST: count}
    assert made.max_bytes == count


def test_ceilings_keep_a_read_only_copy() -> None:
    """A later change to the mapping it was given changes nothing."""
    given_ceilings = {HOST: 1}
    made = Ceilings(max_requests=given_ceilings, max_bytes=1)
    given_ceilings[HOST] = 2
    assert made.max_requests == {HOST: 1}
    with pytest.raises(TypeError):
        untyped(made.max_requests)[HOST] = 3


@pytest.mark.parametrize(
    "requests",
    [
        {"https://A.org": 1},
        {HOST: -1},
        {HOST: MAX_INTEGER + 1},
        {HOST: untyped(value=True)},
        {HOST: untyped(1.0)},
        {HOST: untyped("1")},
        untyped([(HOST, 1)]),
    ],
)
def test_a_request_ceiling_maps_a_host_to_a_count(requests: dict[str, int]) -> None:
    """A host of another form, or a count out of the domain, is refused."""
    with raises_exactly(
        PluginInvalidError,
        f"a request ceiling maps a host to an integer from 0 to {MAX}",
    ):
        Ceilings(max_requests=requests, max_bytes=1)


@pytest.mark.parametrize(
    "value", [-1, MAX_INTEGER + 1, untyped(value=True), untyped(None), untyped(1.0)]
)
def test_a_byte_ceiling_is_a_count(value: int) -> None:
    """A count out of the domain, or no integer, is refused."""
    with raises_exactly(
        PluginInvalidError, f"a byte ceiling is an integer from 0 to {MAX}"
    ):
        Ceilings(max_requests={HOST: 1}, max_bytes=value)


# Planned requests.


def test_a_planned_request_has_its_defaults() -> None:
    """No declared size, nothing unpacked, and no pinned name."""
    made = request()
    assert (made.size, made.unpacked, made.artifact) == (None, 0, None)


def test_a_planned_request_shows_no_url() -> None:
    """The core cannot redact a URL, so its `repr` shows none."""
    made = request(url=f"{HOST}/x?key=s3cret", artifact="items.json.gz", size=7)
    assert repr(made) == (
        "PlannedRequest(file, normalized=True, size=7, unpacked=0,"
        " artifact='items.json.gz')"
    )
    assert "s3cret" not in repr(made)
    assert "s3cret" not in str(made)


def test_a_planned_request_supports_read_only_post_body_and_record_sets() -> None:
    """API requests may carry a POST body, and pinned files may name record sets."""
    post = request(
        response_class=ResponseClass.API,
        body=b'{"query":"secret-value"}',
        content_type="application/json",
    )
    assert post.body == b'{"query":"secret-value"}'
    assert post.content_type == "application/json"
    assert "body=24 bytes" in repr(post)
    assert "secret-value" not in repr(post)

    pinned = request(
        response_class=ResponseClass.FILE,
        artifact="pdb_00001abc.cif.gz",
        record_sets=("rcsb.files",),
    )
    assert pinned.record_sets == ("rcsb.files",)
    assert "record_sets=('rcsb.files',)" in repr(pinned)


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        (
            {"response_class": ResponseClass.API, "body": "not-bytes"},
            "a planned request's body is bytes or None",
        ),
        (
            {"response_class": ResponseClass.FILE, "body": b"{}"},
            "only an api planned request may carry a body",
        ),
        (
            {"response_class": ResponseClass.API, "content_type": "application/json"},
            "a planned request's content_type is given only with a body",
        ),
        (
            {
                "response_class": ResponseClass.API,
                "body": b"{}",
                "content_type": "",
            },
            "a planned request's content_type is a non-empty ASCII header value",
        ),
        (
            {
                "response_class": ResponseClass.API,
                "body": b"{}",
                "content_type": "text/plain\r\nX-Inject: 1",
            },
            "a planned request's content_type is a non-empty ASCII header value",
        ),
        (
            {
                "response_class": ResponseClass.FILE,
                "record_sets": ("rcsb.files",),
            },
            "a planned request's record_sets is given only for a pinned artifact",
        ),
        (
            {
                "response_class": ResponseClass.FILE,
                "artifact": "a.cif.gz",
                "record_sets": (),
            },
            (
                "a planned request's record_sets is a non-empty tuple of distinct"
                " record-set names"
            ),
        ),
        (
            {
                "response_class": ResponseClass.FILE,
                "artifact": "a.cif.gz",
                "record_sets": ("rcsb.files", "rcsb.files"),
            },
            (
                "a planned request's record_sets is a non-empty tuple of distinct"
                " record-set names"
            ),
        ),
        (
            {
                "response_class": ResponseClass.FILE,
                "artifact": "a.cif.gz",
                "record_sets": ("not valid",),
            },
            (
                "a planned request's record_sets is a non-empty tuple of distinct"
                " record-set names"
            ),
        ),
    ],
)
def test_a_planned_request_validates_body_content_type_and_record_sets(
    fields: dict[str, object], message: str
) -> None:
    """Invalid POST body, content_type, or record_sets values are refused."""
    with raises_exactly(PluginInvalidError, message):
        request(**fields)


def test_a_plan_accepts_excluded_or_none_only() -> None:
    """A plan's `excluded` field holds an `Excluded` instance or `None`."""
    excl = Excluded(imprecise=1, undated=2)
    plan = Plan(requests=(), missing={}, excluded=excl)
    assert plan.excluded == excl
    with raises_exactly(
        PluginInvalidError, "a plan's excluded counts are an Excluded or None"
    ):
        Plan(requests=(), missing={}, excluded=untyped({"imprecise": 0, "undated": 0}))


def test_a_plan_accepts_pubchem_accounting_or_none_only() -> None:
    """A plan's `parts` field holds a `PubchemAccounting` instance or `None`."""
    parts = PubchemAccounting(select=None, headings=None, assays=None)
    plan = Plan(requests=(), missing={}, parts=parts)
    assert plan.parts == parts
    with raises_exactly(
        PluginInvalidError,
        "a plan's pubchem accounting is a PubchemAccounting or None",
    ):
        Plan(requests=(), missing={}, parts=untyped({}))


@pytest.mark.parametrize(
    "url", ["http://h/x", "", "https:/h", untyped(None), untyped(b"https://h")]
)
def test_a_planned_request_s_url_is_https(url: str) -> None:
    """The engine checks the rest by the URL rules."""
    with raises_exactly(
        PluginInvalidError,
        "a planned request's URL is a string that starts with https://",
    ):
        request(url=url)


def test_a_planned_request_s_class_is_a_response_class() -> None:
    """The class's text is not the class."""
    with raises_exactly(
        PluginInvalidError, "a planned request's response class is a ResponseClass"
    ):
        request(response_class=untyped("file"))


@pytest.mark.parametrize("flag", [untyped(1), untyped(None), untyped("yes")])
def test_a_planned_request_s_flag_is_a_bool(flag: bool) -> None:  # noqa: FBT001 - a parameter of the test
    """`normalized` is `True` or `False`."""
    with raises_exactly(
        PluginInvalidError, "a planned request's normalized flag is a bool"
    ):
        request(normalized=flag)


@pytest.mark.parametrize("size", [None, 0, 1, MAX_INTEGER])
def test_a_planned_request_may_declare_its_size(size: int | None) -> None:
    """An unknown size, or one within the lock's integer domain."""
    assert request(size=size).size == size


@pytest.mark.parametrize(
    "size", [-1, MAX_INTEGER + 1, untyped(value=True), untyped(1.5), untyped("1")]
)
def test_a_declared_size_is_a_count(size: int) -> None:
    """A size out of the domain, or no integer, is refused."""
    with raises_exactly(
        PluginInvalidError,
        f"a planned request's size is None or an integer from 0 to {MAX}",
    ):
        request(size=size)


@pytest.mark.parametrize("unpacked", [0, 5, MAX_INTEGER])
def test_a_planned_request_may_declare_its_unpacked_size(unpacked: int) -> None:
    """What the preflight adds for a file that is unpacked."""
    assert request(unpacked=unpacked).unpacked == unpacked


@pytest.mark.parametrize(
    "unpacked", [-1, MAX_INTEGER + 1, untyped(None), untyped(value=False)]
)
def test_an_unpacked_size_is_a_count(unpacked: int) -> None:
    """No unknown unpacked size: zero means nothing is unpacked."""
    with raises_exactly(
        PluginInvalidError,
        f"a planned request's unpacked size is an integer from 0 to {MAX}",
    ):
        request(unpacked=unpacked)


@pytest.mark.parametrize("name", ["items.json.gz", ".hidden", "...", "x" * 255])
def test_a_pinned_artifact_has_a_filename(name: str) -> None:
    """Every filename of the lock specification."""
    assert request(artifact=name).artifact == name


@pytest.mark.parametrize(
    "name",
    [".", "..", "", "a/b", "a b", "a\\b", "é", "a\tb", "x" * 256, untyped(1)],
)
def test_a_pinned_artifact_s_name_is_a_filename(name: str) -> None:
    """A directory's name, a separator, space, non-ASCII, or too long, is refused."""
    with raises_exactly(
        PluginInvalidError,
        "a pinned artifact's name is a filename of the lock specification",
    ):
        request(artifact=name)


# Plans.


@pytest.mark.parametrize("reason", MISSING_REASONS)
def test_a_plan_holds_its_requests_and_its_missing_ids(reason: MissingReason) -> None:
    """Every reason of the lock specification, and a read-only copy of the IDs."""
    missing = {"1abc": reason}
    made = Plan(requests=(request(), request(url=f"{HOST}/b")), missing=missing)
    missing["2abc"] = "removed"
    assert made.missing == {"1abc": reason}
    assert len(made.requests) == 2
    with pytest.raises(TypeError):
        untyped(made.missing)["3abc"] = "removed"
    assert Plan(requests=(), missing={}).requests == ()


@pytest.mark.parametrize(
    "names",
    [
        ("items.json.gz", "items.json.gz"),
        ("Items.JSON.gz", "items.json.gz"),
        ("a.gz", "b.gz", "A.GZ"),
        ("Canary" + "x" * 200, "canary" + "X" * 200),
    ],
)
def test_a_plan_pins_no_artifact_twice(names: tuple[str, ...]) -> None:
    """Equal names, or names that differ only in ASCII letter case, without echo."""
    requests = tuple(
        request(url=f"{HOST}/{index}", artifact=name)
        for index, name in enumerate(names)
    )
    with raises_exactly(
        PluginInvalidError,
        "a plan pins two artifacts whose names are equal or differ only in ASCII"
        " letter case",
    ):
        Plan(requests=requests, missing={})


def test_a_plan_s_requests_without_an_artifact_are_never_compared() -> None:
    """Observed responses name no artifact, and distinct names stay distinct."""
    requests = (
        request(),
        request(url=f"{HOST}/b"),
        request(url=f"{HOST}/c", artifact="a.gz"),
        request(url=f"{HOST}/d", artifact="b.gz"),
        request(url=f"{HOST}/e", artifact="a.gz.1"),
        request(url=f"{HOST}/f", response_class=ResponseClass.API),
    )
    assert Plan(requests=requests, missing={}).requests == requests


@pytest.mark.parametrize(
    "requests",
    [untyped([request()]), untyped((request(), "x")), untyped(None)],
)
def test_a_plan_s_requests_are_a_tuple(requests: tuple[PlannedRequest, ...]) -> None:
    """A list, or a tuple that holds anything else, is refused."""
    with raises_exactly(
        PluginInvalidError, "a plan's requests are a tuple of PlannedRequest"
    ):
        Plan(requests=requests, missing={})


@pytest.mark.parametrize(
    "missing",
    [
        {"1abc": untyped("gone")},
        {"1abc": untyped("excluded_source")},
        {untyped(1): "removed"},
        {"1abc": untyped(None)},
        untyped([("1abc", "removed")]),
    ],
)
def test_a_plan_s_missing_ids_have_a_reason(missing: dict[str, MissingReason]) -> None:
    """A reason outside the four, or an ID that is no string, is refused."""
    with raises_exactly(
        PluginInvalidError,
        "a plan's missing IDs map each ID to one of removed, not_found, after_pin,"
        " outside_window",
    ):
        Plan(requests=(), missing=missing)


# Retrieved artifacts.


def test_a_retrieved_api_response_holds_its_body() -> None:
    """A read outside the plan, or of an API request, has its decoded body."""
    assert retrieved().body == b"{}\n"
    api = request(response_class=ResponseClass.API)
    assert retrieved(request=api, body=b"").request is api


def test_a_retrieved_file_holds_no_body() -> None:
    """Its bytes stay in the store, and `read_blob` reads them."""
    file = request()
    made = retrieved(request=file, body=None, content_encoding=ContentEncoding.GZIP)
    assert (made.request, made.body) == (file, None)


def test_a_retrieved_artifact_shows_no_byte_of_its_body() -> None:
    """The URL as shown, the digests, the size, the encoding, and a length."""
    assert repr(retrieved(body=b"s3cret")) == (
        f"Retrieved('{HOST}/notes?key=REDACTED', raw {DIGEST}, content"
        f" {OTHER_DIGEST}, 3 bytes, identity, body of 6 bytes)"
    )
    assert repr(retrieved(request=request(), body=None)).endswith(", no body)")
    assert "s3cret" not in str(retrieved(body=b"s3cret"))


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        (
            {"request": "x"},
            "a retrieved artifact's request is a PlannedRequest or None",
        ),
        ({"shown_url": None}, "a retrieved artifact's shown URL is a string"),
        (
            {"raw_sha256": "sha256:x"},
            "a retrieved artifact's digests are digest strings",
        ),
        (
            {"content_sha256": DIGEST.upper()},
            "a retrieved artifact's digests are digest strings",
        ),
        ({"size": -1}, f"a retrieved artifact's size is an integer from 0 to {MAX}"),
        (
            {"size": MAX_INTEGER + 1},
            f"a retrieved artifact's size is an integer from 0 to {MAX}",
        ),
        ({"size": True}, f"a retrieved artifact's size is an integer from 0 to {MAX}"),
        (
            {"content_encoding": "identity"},
            "a retrieved artifact's content encoding is a ContentEncoding",
        ),
        (
            {"body": None},
            BODY_RULE,
        ),
        (
            {"body": bytearray(b"{}")},
            BODY_RULE,
        ),
        (
            {"body": "{}"},
            BODY_RULE,
        ),
        (
            {"request": request(), "body": b""},
            BODY_RULE,
        ),
        (
            {"request": request(response_class=ResponseClass.API), "body": None},
            BODY_RULE,
        ),
    ],
)
def test_a_retrieved_artifact_is_made_only_as_a_context_makes_it(
    changes: dict[str, object], message: str
) -> None:
    """Only provsnap's contexts make one, so a wrong one is a defect."""
    with raises_exactly(InternalError, message):
        retrieved(**changes)


# An adapter's declarations.


def test_an_adapter_s_declarations_are_checked() -> None:
    """The checked declarations, with hosts and record sets sorted."""
    items = declaration()
    notes = declaration(tier="forward", inputs="observed", id_prefix="demo.note")
    ceilings = Ceilings(max_requests={HOST: 1, OTHER_HOST: 2}, max_bytes=3)
    checked = check_declarations(
        adapter(
            hosts=(OTHER_HOST, HOST),
            record_sets={"demo.notes": notes, "demo.items": items},
            ceilings=ceilings,
            normalize_version=MAX_INTEGER,
        )
    )
    assert checked == AdapterDeclarations(
        id="demo",
        hosts=(HOST, OTHER_HOST),
        normalize_version=MAX_INTEGER,
        record_sets={"demo.items": items, "demo.notes": notes},
        selection=rule(),
        ceilings=ceilings,
    )
    assert list(checked.record_sets) == ["demo.items", "demo.notes"]
    with pytest.raises(TypeError):
        untyped(checked.record_sets)["demo.other"] = items


@pytest.mark.parametrize("source_id", sorted(LOCK_SPECIFIED_SOURCES))
def test_a_source_that_the_lock_specification_fixes_has_no_rule(
    source_id: str,
) -> None:
    """The built-in providers' normalization is the lock specification's."""
    checked = check_declarations(
        adapter(
            id=source_id,
            selection=None,
            record_sets={f"{source_id}.items": declaration()},
        )
    )
    assert checked.selection is None


@pytest.mark.parametrize("value", [object(), "Demo", lambda: None])
def test_an_adapter_is_a_class(value: object) -> None:
    """Its declarations are class attributes."""
    with raises_exactly(
        PluginInvalidError, "an adapter is a class whose class attributes declare it"
    ):
        check_declarations(value)


@pytest.mark.parametrize(
    "name", ["id", "hosts", "normalize_version", "record_sets", "selection", "ceilings"]
)
def test_an_adapter_lacks_no_declaration(name: str) -> None:
    """Each of the six is required, `selection` too, even as `None`."""
    with raises_exactly(
        PluginInvalidError, f"the adapter class lacks its declaration {name}"
    ):
        check_declarations(adapter(**{name: ABSENT}))


def test_the_first_declaration_that_is_missing_is_named() -> None:
    """The declarations are checked in their order."""
    with raises_exactly(
        PluginInvalidError, "the adapter class lacks its declaration hosts"
    ):
        check_declarations(adapter(hosts=ABSENT, ceilings=ABSENT))


@pytest.mark.parametrize(
    "source_id", ["Demo", "1demo", "a" * 33, "", "demo-x", "demo\n", untyped(1)]
)
def test_an_adapter_s_id_is_a_source_id(source_id: str) -> None:
    """Anything else is refused, without echoing it."""
    with raises_exactly(
        PluginInvalidError,
        "an adapter's id is a source ID: a-z, then up to 31 of a-z, 0-9, _",
    ):
        check_declarations(adapter(id=source_id))


def test_an_adapter_may_declare_no_hosts_for_local_sources() -> None:
    """A local or database adapter may declare `hosts = ()` and empty ceilings."""
    checked = check_declarations(
        adapter(
            hosts=(),
            ceilings=Ceilings(max_requests={}, max_bytes=0),
        )
    )
    assert checked.hosts == ()
    assert checked.ceilings.max_requests == {}


@pytest.mark.parametrize(
    "hosts",
    [
        [HOST],
        HOST,
        (HOST, HOST),
        ("https://Fixtures.provsnap.invalid",),
        (HOST, "http://other"),
        (HOST, 1),
        frozenset({HOST}),
    ],
)
def test_an_adapter_s_hosts_are_a_tuple_of_distinct_hosts(hosts: object) -> None:
    """A tuple of distinct hosts of a host's form (possibly empty)."""
    with raises_exactly(
        PluginInvalidError,
        "the adapter demo declares its hosts as a tuple of distinct"
        " https://<host> or https://<host>:<port>",
    ):
        check_declarations(adapter(hosts=hosts))


@pytest.mark.parametrize("version", [0, -1, MAX_INTEGER + 1, True, 1.0, "1", None])
def test_an_adapter_s_version_is_a_positive_integer(version: object) -> None:
    """At least 1, within the lock's integer domain, and no `bool`."""
    with raises_exactly(
        PluginInvalidError,
        f"the adapter demo declares normalize_version as an integer from 1 to {MAX}",
    ):
        check_declarations(adapter(normalize_version=version))


@pytest.mark.parametrize("record_sets", [{}, [("demo.items", declaration())], None])
def test_an_adapter_declares_a_record_set(record_sets: object) -> None:
    """At least one, in a mapping."""
    with raises_exactly(
        PluginInvalidError,
        "the adapter demo declares one record set or more, as a mapping",
    ):
        check_declarations(adapter(record_sets=record_sets))


@pytest.mark.parametrize(
    "name",
    ["other.items", "demox.items", "demo", "demo.Items", "demo.items.x", "demo.", 1],
)
def test_a_record_set_is_named_by_its_adapter(name: object) -> None:
    """`<id>.<short name>`, with the adapter's own ID."""
    with raises_exactly(
        PluginInvalidError,
        "the adapter demo names each record set demo.<short name>, with a short"
        " name of a-z, then up to 63 of a-z, 0-9, _",
    ):
        check_declarations(adapter(record_sets={name: declaration()}))


def test_a_record_set_is_declared_with_a_declaration() -> None:
    """A plain mapping is not one."""
    with raises_exactly(
        PluginInvalidError,
        "the adapter demo declares the record set demo.items with a"
        " RecordSetDeclaration",
    ):
        check_declarations(adapter(record_sets={"demo.items": {"tier": "exact"}}))


def test_a_source_that_the_lock_specification_fixes_declares_no_rule() -> None:
    """Its normalization is the lock specification's, never a rule's."""
    with raises_exactly(
        PluginInvalidError,
        "the adapter rcsb declares no selection rule: the lock specification"
        " fixes its normalization",
    ):
        check_declarations(
            adapter(id="rcsb", record_sets={"rcsb.items": declaration()})
        )


@pytest.mark.parametrize("selection_rule", [None, "ids", {"parts": ["ids"]}])
def test_any_other_source_declares_a_rule(selection_rule: object) -> None:
    """A plugin's selection is normalized only by the rule it declares."""
    with raises_exactly(
        PluginInvalidError,
        "the adapter demo declares its selection as a SelectionRule",
    ):
        check_declarations(adapter(selection=selection_rule))


def test_a_rule_defaults_to_declared_record_sets() -> None:
    """A default that the adapter does not declare is refused."""
    with raises_exactly(
        PluginInvalidError,
        "the adapter demo's selection rule defaults to a record set that it does"
        " not declare",
    ):
        check_declarations(
            adapter(selection=rule(default_record_sets=frozenset({"items", "notes"})))
        )


@pytest.mark.parametrize(
    "ceilings",
    [
        Ceilings(max_requests={}, max_bytes=1),
        Ceilings(max_requests={OTHER_HOST: 1}, max_bytes=1),
        Ceilings(max_requests={HOST: 1, OTHER_HOST: 1}, max_bytes=1),
        {"max_requests": {HOST: 1}, "max_bytes": 1},
        None,
    ],
)
def test_an_adapter_s_ceilings_name_each_host_and_no_other(ceilings: object) -> None:
    """A request ceiling for each declared host, and for no other."""
    with raises_exactly(
        PluginInvalidError,
        "the adapter demo declares its ceilings as Ceilings, with a request"
        " ceiling for each declared host and no other",
    ):
        check_declarations(adapter(ceilings=ceilings))


# Plugins that claim a source ID.


def test_a_plugin_may_claim_an_id_of_its_own() -> None:
    """One plugin for one ID, and claims for IDs that the recipe does not name."""
    check_plugin_claims(
        ["demo", "fixture"],
        [("demo", "demo-dist"), ("rcsb", "a"), ("other", "b"), ("other", "c")],
    )
    check_plugin_claims([], [("rcsb", "a")])
    check_plugin_claims(["rcsb"], [])


@pytest.mark.parametrize("source_id", sorted(RESERVED_IDS))
def test_a_plugin_never_claims_a_built_in_id(source_id: str) -> None:
    """The built-in adapters' IDs are reserved, whether one has shipped or not."""
    with raises_exactly(
        PluginIdConflictError,
        f"the source ID {source_id} is reserved for a built-in adapter, and a"
        " plugin claims it, from a-dist",
    ):
        check_plugin_claims([source_id, source_id], [(source_id, "a-dist")])


@pytest.mark.parametrize(
    ("distributions", "named"),
    [
        (["b-dist", "a-dist"], "a-dist, b-dist"),
        (["b-dist", "a-dist", "b-dist"], "a-dist, b-dist, b-dist"),
    ],
)
def test_two_plugins_never_claim_one_id(distributions: list[str], named: str) -> None:
    """Every distribution that claims it is named, sorted."""
    with raises_exactly(
        PluginIdConflictError,
        f"two plugins or more claim the source ID demo, from {named}",
    ):
        check_plugin_claims(["demo"], [("demo", name) for name in distributions])


def test_the_first_conflict_in_byte_order_is_named() -> None:
    """Of two IDs with conflicts, the one that sorts first."""
    with raises_exactly(
        PluginIdConflictError,
        "the source ID fixture is reserved for a built-in adapter, and a plugin"
        " claims it, from x, y",
    ):
        check_plugin_claims(
            iter(["zeta", "fixture"]),
            iter([("zeta", "a"), ("zeta", "b"), ("fixture", "y"), ("fixture", "x")]),
        )


# Hashing.


@pytest.mark.parametrize(
    "make",
    [
        declaration,
        lambda: Ceilings(max_requests={HOST: 1}, max_bytes=1),
        lambda: Plan(requests=(), missing={}),
        lambda: check_declarations(adapter()),
    ],
)
def test_a_value_that_holds_a_mapping_is_not_hashable(
    make: Callable[[], object],
) -> None:
    """It says so, rather than raising from a hash over its mapping."""
    value = make()
    assert type(value).__hash__ is None
    with pytest.raises(TypeError):
        hash(value)
    assert value == make()


@pytest.mark.parametrize(
    "make",
    [
        lambda: ColumnRole(role="property", unit="Da", method="m"),
        rule,
        request,
        retrieved,
    ],
)
def test_a_value_without_a_mapping_is_hashable(make: Callable[[], object]) -> None:
    """Equal values hash alike."""
    assert hash(make()) == hash(make())
