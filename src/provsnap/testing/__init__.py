# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The adapter contract suite, and the fake context it runs an adapter in.

An adapter connects provsnap to one upstream source through the protocol of
ADR 0031 and ADR 0084: class attributes that declare it, and four coroutine
methods, `resolve`, `plan`, `fetch`, and `normalize`, each of which works
through the `AdapterContext` it is given. This module lets the author of an
adapter check that it keeps the protocol's rules, with any test framework and
without a store; provsnap's own adapters pass the same suite. Like the
protocol, it is provisional until provsnap 0.2 (ADR 0031): its names and the
form of its violations may still change.

**Running the suite.** Describe what upstream holds in a `Scenario`: the
recipe's source, normalized; the release listing; the bytes that answer each
URL; and the requested IDs whose record those bytes leave out, each with
the reason that the accounting must give it. Then await `check_adapter` with
the adapter's class, and assert that it returns no violation.
`Scenario.source_from_recipe` builds the source from the text of a recipe
with the adapter's declarations, as a run normalizes it, and refuses a recipe
that a run would refuse. With pytest and anyio's plugin, and `Release` from
`provsnap.sources`:

```python
RECIPE = '''
name = "example"
version = "1"

[[source]]
id = "my_source"
release = "1"

[source.select]
ids = ["a1", "absent"]
'''


@pytest.mark.anyio
async def test_my_adapter_keeps_the_protocol() -> None:
    scenario = Scenario(
        source=Scenario.source_from_recipe(MyAdapter, RECIPE),
        releases=(Release(release="1", date="2026-01-05"),),
        answers={"https://data.example.org/1/items.json": items},
        omitted={"absent": "not_found"},
    )
    assert await check_adapter(MyAdapter, scenario) == []
```

Any other framework runs the coroutine itself, for example with
`anyio.run(functools.partial(check_adapter, MyAdapter, scenario))`. The suite
makes the adapter with no argument. The pin that `plan` receives is the one
that the source's `as_of` or `release` gives in the release listing, as "The
Pin" in the lock specification resolves it. The releases that `resolve`
returns must be the listing's, in any order, since a run resolves its pin
from them.

**What it checks.** Each violation is a string that starts with the name of
the rule it breaks and a colon, so that a test can compare the whole list.
Each shape that a method gives is tested by its exact type, as the engine
tests it. So the suite refuses an instance of a subclass of `Plan` or
`Resolution`, a named tuple for a pair, and a member of a `StrEnum` for a
record-set name. A pair's record batch is the one exception, which the
suite, like the engine, tests with `isinstance`. The suite fails an adapter:

- `declaration`: that lacks one of its six declarations, `id`, `hosts`,
  `normalize_version`, `record_sets`, `selection`, and `ceilings`, or whose
  declarations break a rule that `provsnap._core.adapters.check_declarations`
  checks. The suite stops there.
- `missing_method`: that lacks one of its four methods. The suite stops
  there.
- `resolve_result`: whose `resolve` returns something that cannot be
  awaited, or, awaited, gives something other than a `Resolution`, or one
  whose releases are not the scenario's release listing.
- `plan_result`: whose `plan` returns something that cannot be awaited,
  or, awaited, gives something other than a `Plan`. The run ends there.
- `fetch_result`: whose `fetch` returns something that cannot be awaited,
  or, awaited, gives something other than a tuple of one `Retrieved` for
  each planned request, in plan order, each with its request; an artifact
  read by URL has none. The run ends there.
- `undeclared_host`: that reaches, through its context, a URL that does not
  start with one of its declared hosts and `/`.
- `duplicate_url`: whose plan requests one URL twice, with URLs compared as
  given.
- `normalize_result`: whose `normalize` gives something other than an
  asynchronous iterator, or yields an item that is not a pair of a
  record-set name and a record batch. That artifact's records end there.
- `undeclared_record_set`: whose `normalize` yields a record-set name that
  it did not declare.
- `unrequested_record_set`: whose `normalize` yields a record set that it
  declares and the selection does not request.
- `reserved_column`: whose `normalize` yields a column that starts with `_`
  other than `_id`, `_public_on`, and `_public_precision`, since the engine
  adds the others.
- `schema_mismatch`: whose `normalize` yields a batch whose schema is not the
  declared one. Schemas are compared as the
  engine compares them: the fields' names, types, nullability, and order,
  and not the schema's or a field's metadata, which no record holds.
- `invalid_string`: whose `normalize` yields a string column that fails
  Arrow's full validation, as text that is not UTF-8 does.
- `invalid_column`: whose `normalize` yields a column of another type that
  fails Arrow's full validation, as a list whose offsets go backward does.
- `invalid_id`: whose `normalize` yields an `_id` that breaks the grammar of
  "The `_id`" in the lock specification, or the declared prefix.
- `duplicate_id`: whose `normalize` yields an `_id` that an earlier record of
  the record set holds.
- `record_value`: whose `normalize` yields a record whose values break a rule
  that the engine checks before it hashes the record ("The Record Object and
  the Record Hash" in the lock specification). Among them are a `float64`
  that is NaN or infinite, a null in a list or in a column that is not
  nullable, and an integer outside the number domain. A `_public_precision`
  must be a precision that agrees with `_public_on`, and each column must
  keep the rules of its role. The violation names the condition's code and
  the rows, never a value.
- `unaccounted_id`: whose plan and records leave a requested ID unaccounted
  for. The suite accounts the source's IDs through the core, as the engine
  does. An ID that a record answers through its record set's `selected_by`
  column is selected, an ID that the plan reported missing keeps the plan's
  reason, and any other is `not_found`. Each ID that the scenario says its
  answers omit must then be listed missing with the scenario's reason, and
  each other requested ID must be answered by a record. When another
  violation kept the suite from reading some records, it does not report a
  requested ID that only those records could answer. The accounting's own
  refusals, such as a record that answers an ID the selection does not
  request, are violations too.
- `foreign_retrieved`: whose `fetch` returns a `Retrieved` that its context
  did not produce, by identity, so that a body could escape the store. The
  suite does not normalize such an artifact.

**What it does not check.** The suite sees an adapter only through its
context, so an adapter that opens a socket or a file of its own passes it,
as ADR 0084 records: a plugin is code that the user runs, with no sandbox.
It does not check a plan against the declared ceilings, which the flags of
a run may raise. An error that the adapter raises, other than after its
context refused a URL, propagates out of `check_adapter` as itself, since it
breaks no rule of the protocol that the suite can name.

The suite compares URLs and hosts as they are written, since this module
does not import the network edge, which parses them. The engine is stricter:
it parses each URL and compares its canonical text, and its discovery
accepts a declared host only when the host is the canonical text of an
origin. So these can pass the suite and fail a run:

- A URL that holds white space or a control character.
- One URL planned twice under two spellings, such as with and without a
  fragment.
- A declared host that the core's grammar accepts and no origin's canonical
  text spells, such as one with its default port.

A URL that differs from a declared host only by the case of its host or by a
default port fails the suite and passes a run. Write each URL and host as
its canonical text: the scheme and host in lowercase, no default port, and
no fragment.

**The fake context.** `FakeContext` implements the `AdapterContext` port in
memory, and opens no file. It answers each URL with the scenario's bytes,
stores each body that `read_api` or `download` reads as a blob, and refuses
every URL outside the declared hosts with an `InternalError`, keeping the
refusal as a violation even when the adapter catches the error. An author
can also give one to a single method of an adapter in a test of their own.

This module imports the pure core and `provsnap._ports`, and nothing of the
network edge, the store, the engine, or the command-line interface.
"""

from provsnap.testing._context import FakeContext
from provsnap.testing._suite import Scenario, check_adapter

__all__ = ["FakeContext", "Scenario", "check_adapter"]
