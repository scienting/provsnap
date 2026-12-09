# ADR 0010: Pydantic 2, Strict and Frozen, with JSON-Native Lock Fields

## Status

Accepted

## Date

2026-11-27

## Decision in Brief

We validate every model in provsnap with `pydantic` 2, declared as `pydantic>=2.14.4,<3`, in the pure core and at the boundaries, and every model is frozen, strict, and closed to extra fields.
Of those models, the lock models use only JSON-native field types.
A pre-parse step rejects duplicate keys and non-finite numbers, and the snapshot ID is then computed over the parsed JSON of the lock's `content`, never over a model dump.
The same models generate the lock's JSON Schema, which is checked for drift.
We chose this design so that `pydantic` validates and never decides a hashed byte, which keeps a `pydantic` upgrade from changing the ID of an existing lock.

## Context and Problem Statement

Provsnap validates recipes, locks, and every value that crosses its boundaries, and the lock's JSON Schema should come from the same models that validate it.
The lock also carries the snapshot ID, a hash of its `content` section, so nothing about how a library serializes a model may decide a hashed byte.
The canonical form for that hash is [RFC 8785](https://www.rfc-editor.org/rfc/rfc8785), which requires that "JSON objects MUST NOT exhibit duplicate property names" and that numbers be "expressible as IEEE 754" doubles.
Prototypes on 2026-11-27 with `pydantic` 2.14.4 showed three ways that `pydantic` could decide a hashed byte:

- `model_dump(mode="json")` emits fields that hold their default.
  A model with `d: date | None = None` dumps `d` as null even when it was never set.
  Every existing lock's ID would change if a later release added an optional field and IDs were computed from a dump.
  The [pydantic serialization documentation](https://pydantic.dev/docs/validation/latest/concepts/serialization/) agrees: excluding unset or `None` fields is opt-in, through `exclude_unset` and `exclude_none`.
- `model_validate_json('{"a": 1, "a": 2}')` returns `a=2` without complaint, so a lock with a duplicate key passes validation while another parser may read the first value.
  [RFC 8259](https://www.rfc-editor.org/rfc/rfc8259) says only that names "SHOULD be unique" and records that "Many implementations report the last name/value pair only.
  Other implementations report an error or fail to parse the object."
  Python's own [`json` module](https://docs.python.org/3/library/json.html) also keeps the last value by default.
- Strict mode accepts integers beyond 2^53 − 1, which the RFC 8785 canonical JSON library, [`rfc8785.py`](https://github.com/trailofbits/rfc8785.py), refuses at hash time.
  [I-JSON (RFC 7493)](https://www.rfc-editor.org/rfc/rfc7493) is the source of that bound: "An I-JSON sender cannot expect a receiver to treat an integer whose absolute value is greater than 9007199254740991" as exact.

Non-finite numbers are a fourth risk.
RFC 8259 forbids them: "Numeric values that cannot be represented in the grammar below (such as Infinity and NaN) are not permitted."
Python's `json` module "accepts and outputs `Infinity`, `-Infinity`, and `NaN`" by default, and the [`allow_inf_nan`](https://pydantic.dev/docs/validation/latest/api/pydantic/config/) setting of `pydantic` "Defaults to `True`", so both accept by default what the RFC forbids.

`pydantic` 3 is also close to release, which bears on the version cap.
Its maintainers [aim](https://pydantic.dev/articles/pydantic-validation-next-steps) "to have V3 close to its final state by the end of the year", while saying that "There will be no API overhaul on the scale of the V1 to V2 migration".
The latest release on [PyPI](https://pypi.org/project/pydantic/) is 2.14.4, of 2026-11-19, and no 3.0 prerelease is listed.

## Decision Drivers

- No library's serialization conventions may decide a byte that enters the snapshot ID.
- A lock that two parsers would read differently must be rejected.
- One set of models validates recipes and locks and generates the lock's JSON Schema.
- Validation is strict: no silent coercion of a value into another type.
- Validation cost does not scale with the number of records.
- A major release of a dependency is adopted on purpose, never by accident.
- The pure core and the boundaries use one modeling library, not two.

## Prior Art and Market

`pydantic` describes its [strict mode](https://pydantic.dev/docs/validation/latest/concepts/strict_mode/) this way: "Pydantic will be much less lenient when coercing data", although "looser rules may apply to JSON input" and "the date and time types allow strings even in strict mode".
Our lock models hold dates as pattern-checked strings for a different reason, so that the serialization conventions of `pydantic` never decide a hashed byte.
Our models use three settings from the `pydantic` [configuration](https://pydantic.dev/docs/validation/latest/api/pydantic/config/): `frozen` ("faux-immutable"), `strict`, and `extra='forbid'`, under which "a `ValidationError` will be raised" for extra data.

Other modeling libraries make different choices.
The [`attrs` project](https://www.attrs.org/en/stable/why.html) describes `pydantic` as "first and foremost a *data validation & type coercion library*" and says that it "emphatically does not try to be a validation library"; validation and structuring come from its companion, `cattrs`.
[`msgspec`](https://pypi.org/project/msgspec/) is "A fast serialization and validation library" with a `Struct` type, and it generates [JSON Schema](https://msgspec.dev/jsonschema.html) "compatible with JSON Schema 2020-12 and OpenAPI 3.1".
Its decoders ["won't perform any unsafe implicit conversion by default"](https://msgspec.dev/usage.html), and its structs can be `frozen=True` and reject unknown fields with [`forbid_unknown_fields=True`](https://msgspec.dev/structs.html).
The standard library's [dataclasses](https://docs.python.org/3/library/dataclasses.html) offer `frozen=True`, and "nothing in `@dataclass` examines the type specified in the variable annotation".
[`marshmallow`](https://marshmallow.readthedocs.io/en/stable/) is a library for converting complex data types, such as objects, to and from native Python data types, with schemas defined separately from the data classes.

| Library | Validates types | Strict, no coercion | Frozen | JSON Schema from the model | Already a provsnap dependency |
| --- | --- | --- | --- | --- | --- |
| `pydantic` 2 | Yes | Yes, looser for JSON dates | Yes | Yes, Draft 2020-12 | Yes, and through `typer` |
| `msgspec` | Yes | Yes, by default; `strict=False` opts out | Yes, `frozen=True` | Yes, 2020-12 | No |
| `attrs` with `cattrs` | Through `cattrs` | Not surveyed | Yes, [frozen classes](https://www.attrs.org/en/stable/) | Not surveyed | No |
| `dataclasses` | No | No | Yes | No | Standard library |
| `marshmallow` | Yes, in separate schemas | Not surveyed | Not applicable | Not surveyed | No |

`pydantic` itself generates a schema with `model_json_schema`, and the generated schemas "are compliant with" JSON Schema Draft 2020-12 and OpenAPI 3.1.0, according to its [JSON Schema documentation](https://pydantic.dev/docs/validation/latest/concepts/json_schema/).
Its [version policy](https://pydantic.dev/docs/validation/latest/get-started/version-policy/) lists "Changing the format of JSON Schema references" among changes that are not breaking and "may occur in minor releases".
The schema we ship can change even within `pydantic` 2, which is why the committed schema has a drift test.

The hash, unlike the schema, never sees a model.
RFC 8785 states the reason for a canonical form: "Cryptographic operations like hashing and signing need the data to be expressed in an invariant format".
It canonicalizes a JSON value, not a programming-language object.
The Python implementation we use, [`rfc8785.py` from Trail of Bits](https://github.com/trailofbits/rfc8785.py), raises `rfc8785.CanonicalizationError` "or a subclass on serialization failures".
A strict pre-parse runs before the hash, and Python's `json` module gives it the hooks it needs.
Its `object_pairs_hook` receives "an ordered list of pairs", which exposes duplicate keys, and `parse_constant` "can be used to raise an exception if invalid JSON numbers are encountered".

The guarantees above serve the people who check locks.
A lab or company that verifies a lock months later, with a newer `pydantic`, needs the same ID.
A publisher that consumes provsnap locks with another language's JSON parser needs every parser to read the same values, which the duplicate-key rule ensures.
The shipped JSON Schema is what tools that validate the lock without provsnap need.

## Considered Options

1. `pydantic` 2 everywhere, strict and frozen, capped below 3, with JSON-native lock fields and the ID over parsed JSON (chosen).
2. Hashing a model dump.
3. Standard-library dataclasses in the pure core, with `pydantic` only at the boundaries.
4. No upper bound on `pydantic`.

## Decision Outcome

We chose option 1.
It keeps one modeling library for validation and schema generation, and it takes every hashed byte away from that library: the hash reads the file's own JSON, through RFC 8785.
The pre-parse step closes the duplicate-key and non-finite gaps that both `pydantic` and the standard `json` module leave open by default.
The cap makes the move to `pydantic` 3 a deliberate decision.

### Rules

- Provsnap uses `pydantic` 2 throughout, declared as `pydantic>=2.14.4,<3`.
  Models are frozen and strict, with `extra="forbid"`, both in the pure core and at the boundaries.
- Records stay in Arrow tables, so `pydantic` never runs once per row.
- Lock models use only JSON-native field types: strings, integers, booleans, null, lists, and objects.
  Dates are strings checked against a pattern, and integer fields are bounded to the range 0 through 2^53 − 1.
- The snapshot ID is computed, and checked, over the parsed JSON value of the lock's `content`, never over a model dump.
- A pre-parse step rejects duplicate keys and non-finite numbers before `pydantic` sees a lock's text.
- The lock's JSON Schema is generated from the models, committed with a test that fails if it drifts, and shipped with each release.
- Tests fail on every warning, deprecation warnings included, unless an explicit filter allows it with its reason.
- A new record revisits the version cap when a `pydantic` 3 release candidate ships.

### Consequences

- Good: `pydantic` validates, and only RFC 8785 and the lock's own JSON decide a hashed byte, so a `pydantic` upgrade cannot change the ID of an existing lock.
  A planned test, not yet written, will add an optional field to a copy of a model and check that a fixture's ID is unchanged.
- Good: a lock with a duplicate key fails with a typed error, instead of passing with one parser's reading of it.
- Good: a change in the JSON Schema output of `pydantic`, which its version policy allows in minor releases, fails the drift test instead of shipping unnoticed.
- Bad: code that needs a date from a lock converts the string where it uses it.
- Bad: the cap keeps `pydantic` 3 out until it has been evaluated on purpose, and users who need `pydantic` 3 alongside provsnap must wait for that.
  `typer` now requires `pydantic` too ([ADR 0012](0012-typer-with-a-cli-contract-test.md)), so the constraint of `typer` on `pydantic` and our cap meet in one environment.
- Bad: the mutation tester does not mutate class bodies, so the `ConfigDict` settings get explicit tests ([ADR 0044](0044-coverage-floors-and-mutation-testing.md)), and `ty` checks the strict, frozen, and extra-field rules statically ([ADR 0042](0042-ty-type-gate-and-anyio-argument-rule.md)).
  The [`mutmut` documentation](https://mutmut.readthedocs.io/en/latest/) says "If you want to mutate code outside of functions, you can try using mutmut 2", and [PEP 681](https://peps.python.org/pep-0681/), which `pydantic` uses, lets a type checker enforce frozen classes.
- Risk: a `pydantic` 2 minor release could change validation behavior in a way that accepts a lock we meant to reject.
  The strict-reading tests of [ADR 0028](0028-lock-versioning-and-strict-reading.md) and the warnings-as-errors rule are how we would notice.

### Confirmation

- `pyproject.toml` declares `pydantic>=2.14.4,<3`.
- `pytest.toml` sets `filterwarnings = ["error"]`, so every warning fails a test unless a filter with its reason allows it.
- `tests/unit/core/test_lock.py` fails if `docs/spec/lock-v1.schema.json` differs from what the models generate, and `tests/unit/core/test_lock_schema.py` checks the schema against the known-answer vectors.
- The known-answer vectors pin the canonical bytes of fixture locks, and `tests/unit/core/test_json_text.py` expects `DuplicateKeyError` for a duplicate key.
- The test that adds an optional field to a copy of a model and shows a fixture's ID is unchanged does not exist yet.
- Explicit tests cover each model's `ConfigDict`, because mutation testing does not reach class bodies ([ADR 0044](0044-coverage-floors-and-mutation-testing.md)).
- Nothing yet watches for a `pydantic` 3 release candidate; the weekly dependency job of [ADR 0056](0056-dependency-updates.md) is where it would surface.

## Pros and Cons of the Options

### Pydantic 2 Everywhere, with the Identifier over Parsed JSON

One library for every model, strict and frozen, capped below 3, and a hash that never sees a model.

- Good, because validation, error messages, and the JSON Schema come from one set of models.
- Good, because the snapshot ID depends on RFC 8785 and the file's JSON alone.
- Good, because the core and the boundaries share types, so no conversion layer sits between them.
- Bad, because the core depends on a large third-party library.
- Bad, because lock dates are strings, not `date` objects.

### Hashing a Model Dump

Compute the snapshot ID over `model_dump(mode="json")` passed through RFC 8785.

- Good, because it is simpler: no second parse, no JSON-native restriction.
- Bad, because it ties every snapshot ID to the serialization conventions of `pydantic`, which a release can change.
  Our prototype showed a default-valued optional field appearing in the dump, so adding a field would change every ID.

### Standard-Library Dataclasses in the Pure Core, with Pydantic Only at the Boundaries

Frozen dataclasses inside `_core/`, with `pydantic` validating input and output only.

- Good, because the core would depend only on the standard library.
- Bad, because dataclasses do not check types, so the core would need its own validation or trust its callers.
- Bad, because every model would exist twice, once per side, with a conversion between them.

### No Upper Bound on Pydantic

Declare `pydantic>=2.14.4` with no cap.

- Good, because users could install `pydantic` 3 beside provsnap as soon as it ships.
- Bad, because `pydantic` 3 may ship while 0.1 is being built, since its maintainers [aim](https://pydantic.dev/articles/pydantic-validation-next-steps) to have it close to final by the end of 2026, and a change in its JSON Schema output would then change a shipped artifact unnoticed.

## Open Questions and Further Research

- What does `pydantic` 3 change that touches us?
  We would run the full suite, the schema drift test, and the golden IDs against a release candidate when one ships, and read its migration notes for strict mode, `frozen`, and JSON Schema generation.
  The result decides the new record that this one promises.
  (research priority: high)
- Is `msgspec` a better fit for the pure core?
  It is strict by default, has frozen structs, generates JSON Schema 2020-12, and describes itself as fast.
  We have not compared its error messages or schema output with those of `pydantic`.
  A spike that ports the lock models and compares schemas and error reports would answer it, and the decision to keep `pydantic` everywhere stands unless that spike shows a clear gain.
  (research priority: low)
- Should the shipped schema be normalized after generation, so that a change in reference format alone does not change the file?
  The version policy allows such changes in minor releases, so each `pydantic` upgrade may cost a schema review.
  We would count how often the drift test fires over the 2.x upgrades we take.
  (research priority: low)
- Does every JSON parser that a consumer of locks might use reject what our pre-parse rejects?
  A differential test that feeds our rejection vectors to parsers in JavaScript, Go, and Rust would show which consumers need their own strict mode.
  (research priority: medium)
- Does `ty` check the strict and extra-field settings of `pydantic`, or only frozen?
  We would write a probe with one violation of each and run it on the pinned `ty`.
  (research priority: medium)

## Related Decisions

- [ADR 0012](0012-typer-with-a-cli-contract-test.md): `typer`, which also requires `pydantic`.
- [ADR 0017](0017-lock-in-three-parts.md): the `content` section that the snapshot ID covers.
- [ADR 0018](0018-canonical-json-and-number-domain.md): canonical JSON and the 2^53 − 1 number domain.
- [ADR 0028](0028-lock-versioning-and-strict-reading.md): strict reading of a lock, of which the pre-parse step is part.
- [ADR 0041](0041-pixi-environments-and-dependency-floors.md): the lowest-dependency environment that tests the `pydantic` floor.
- [ADR 0042](0042-ty-type-gate-and-anyio-argument-rule.md): the type gate.
- [ADR 0044](0044-coverage-floors-and-mutation-testing.md): mutation testing and the explicit `ConfigDict` tests.

## References

1. [RFC 8785: JSON Canonicalization Scheme (JCS)](https://www.rfc-editor.org/rfc/rfc8785).
   A.
   Rundgren, B.
   Jordan, S.
   Erdtman; IETF, June 2020.
   Accessed 2026-11-28.
2. [Pydantic: Serialization](https://pydantic.dev/docs/validation/latest/concepts/serialization/).
   Pydantic, latest docs.
   Accessed 2026-11-28.
3. [RFC 8259: The JavaScript Object Notation (JSON) Data Interchange Format](https://www.rfc-editor.org/rfc/rfc8259).
   T.
   Bray, Ed.; IETF, December 2017.
   Accessed 2026-11-28.
4. [json: JSON encoder and decoder](https://docs.python.org/3/library/json.html).
   Python Software Foundation, Python 3 documentation.
   Accessed 2026-11-28.
5. [RFC 7493: The I-JSON Message Format](https://www.rfc-editor.org/rfc/rfc7493).
   T.
   Bray, Ed.; IETF, March 2015.
   Accessed 2026-11-28.
6. [Pydantic API: Configuration](https://pydantic.dev/docs/validation/latest/api/pydantic/config/).
   Pydantic, latest docs.
   Accessed 2026-11-28.
7. [Pydantic Validation: Next Steps](https://pydantic.dev/articles/pydantic-validation-next-steps).
   Victorien Plot, Pydantic, 2026-10-30.
   Accessed 2026-11-28.
8. [pydantic on PyPI](https://pypi.org/project/pydantic/).
   Python Package Index, version 2.14.4.
   Accessed 2026-11-28.
9. [Pydantic: Strict Mode](https://pydantic.dev/docs/validation/latest/concepts/strict_mode/).
   Pydantic, latest docs.
   Accessed 2026-11-28.
10. [attrs: Why not…](https://www.attrs.org/en/stable/why.html).
    attrs project, version 26.1.0.
    Accessed 2026-11-28.
11. [msgspec on PyPI](https://pypi.org/project/msgspec/).
    Jim Crist-Harif, version 0.23.0.
    Accessed 2026-11-28.
12. [msgspec: JSON Schema](https://msgspec.dev/jsonschema.html).
    msgspec project, current docs.
    Accessed 2026-11-28.
13. [msgspec: Usage](https://msgspec.dev/usage.html).
    msgspec project, current docs.
    Accessed 2026-11-28.
14. [msgspec: Structs](https://msgspec.dev/structs.html).
    msgspec project, current docs.
    Accessed 2026-11-28.
15. [dataclasses: Data Classes](https://docs.python.org/3/library/dataclasses.html).
    Python Software Foundation, Python 3 documentation.
    Accessed 2026-11-28.
16. [marshmallow documentation](https://marshmallow.readthedocs.io/en/stable/).
    marshmallow project, version 4.4.0.
    Accessed 2026-11-28.
17. [Pydantic: JSON Schema](https://pydantic.dev/docs/validation/latest/concepts/json_schema/).
    Pydantic, latest docs.
    Accessed 2026-11-28.
18. [Pydantic: Version Policy](https://pydantic.dev/docs/validation/latest/get-started/version-policy/).
    Pydantic, latest docs.
    Accessed 2026-11-28.
19. [rfc8785.py](https://github.com/trailofbits/rfc8785.py).
    Trail of Bits, repository README.
    Accessed 2026-11-28.
20. [mutmut documentation](https://mutmut.readthedocs.io/en/latest/).
    mutmut project, docs for mutmut 3.
    Accessed 2026-11-28.
21. [PEP 681: Data Class Transforms](https://peps.python.org/pep-0681/).
    Erik De Bonte, Eric Traut; Python 3.11.
    Accessed 2026-11-28.
22. [attrs documentation](https://www.attrs.org/en/stable/).
    attrs project, version 26.1.0.
    Accessed 2026-11-28.
