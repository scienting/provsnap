# ADR 0042: `ty` Alone as the Type Gate, with the `anyio` Argument Rule

## Status

Accepted

## Date

2026-11-27

## Decision in Brief

`ty` is the only type-checking gate, pinned exactly, and all code is fully annotated and passes it with no unexplained suppressions.
Provsnap never forwards positional arguments through the `*args` APIs of `anyio`, because `ty` does not check them.
Provsnap passes a zero-argument callable instead, and a unit test fails on any call that forwards arguments.
We chose `ty` alone for speed and one toolchain: a single fast checker keeps the gate quick, avoids two checkers disagreeing, and comes from Astral, like the Ruff linter and formatter we already use.

## Context and Problem Statement

Provsnap's code is fully annotated, and a type checker is one of its gates.

The checker we use, `ty`, is in beta: its README says that it "is currently in beta," that it "uses `0.0.x` versioning," and that "breaking changes, including changes to diagnostics, may occur between any two versions" ([`ty` README](https://github.com/astral-sh/ty)).
It shipped 16 releases in the 23 days up to 2026-11-26 ([`ty` on PyPI](https://pypi.org/project/ty/)).

`ty` 0.0.112 rejected each mistake that our probe of 2026-11-27 made against strict, frozen `pydantic` models with `extra="forbid"`.
The mistakes were a wrong `Literal`, a `str` passed to a `date` field, an unknown keyword, assignment to a frozen field, and a missing required field.
This result matches the documented support in `ty`, which "respects strict mode configured for an entire model with `model_config`" and rejects "assignments to read-only fields declared with `frozen=True` on a model or field" ([`ty`: Pydantic](https://docs.astral.sh/ty/features/third-party/pydantic/)).
The `ty` checker also "reports an error" for extra arguments when a model sets `extra="forbid"`.
`pyright` 1.1.414 missed the frozen-field assignment, which we attribute to its not seeing `ConfigDict(frozen=True)`.
That miss is consistent with [PEP 681](https://peps.python.org/pep-0681/), the standard that lets type checkers model libraries such as pydantic.
The PEP expresses a frozen class as a keyword in the class statement, as in `class Car(Vehicle, frozen=True)`, and it says nothing of a `model_config` attribute.

`ty` has one gap that matters here: in our probe of 2026-11-27, `ty` 0.0.112 did not check arguments forwarded through the `*args` of `anyio`, which are typed with a `TypeVarTuple` ([PEP 646](https://peps.python.org/pep-0646/)).
`tg.start_soon(worker, "bad")`, where `worker` takes an `int`, passes `ty` silently, while `pyright` reports it.
Every `anyio` API typed with `*args: Unpack[PosArgsT]` is affected, and those APIs are where provsnap's async engine lives ([ADR 0009](0009-anyio-for-concurrency.md)).
The `anyio` reference shows `start_soon`, `to_thread.run_sync`, `from_thread.run`, `from_thread.run_sync`, and `anyio.run` with `*args` typed as `Unpack[TypeVarTuple]`, and `TaskGroup.start` with `*args` typed as `object` ([AnyIO API reference](https://anyio.readthedocs.io/en/stable/api.html)).
Under either typing, the forwarded arguments are not checked against the callable.

## Decision Drivers

- The gate catches the mistakes that matter most in provsnap's code: misuse of strict, frozen `pydantic` models and wrong arguments to the async engine.
- The gate is fast enough to run on every change.
- One verdict per change, with no two checkers to reconcile.
- The checker's upgrades are deliberate and reviewed.
- The checker comes from the same toolchain as the linter and formatter.
- Every known gap in the checker is covered by another check.

## Prior Art and Market

Python has several static type checkers, and they differ in speed and in how closely they follow the typing specification.

- `mypy` "is a static type checker for Python" and "is designed with gradual typing in mind"; it is extended through plugins ([mypy documentation](https://mypy.readthedocs.io/en/stable/)).
  The Pydantic mypy plugin reports an error "if you try mutating a model field" when `frozen` is set, and types the synthesized `__init__` when `init_typed` is set ([Pydantic: mypy](https://pydantic.dev/docs/validation/latest/integrations/dev-tools/mypy/)).
- Pyright is "a full-featured, standards-based static type checker for Python," "designed for high performance" ([Pyright README](https://github.com/microsoft/pyright)).
- `basedpyright` "is a fork of pyright with various type checking improvements, pylance features and more," and it "introduces many new diagnostic rules" ([basedpyright documentation](https://docs.basedpyright.com/latest/)).
- Pyrefly is "A fast type checker and language server for Python with powerful IDE features," from Meta, which reports "over 1.85 million lines of code per second" on its own hardware ([Pyrefly](https://pyrefly.org/)).
- `ty` is "An extremely fast Python type checker and language server, written in Rust," which its README says is "10x - 100x faster than mypy and Pyright" ([`ty` README](https://github.com/astral-sh/ty)).

Among these five checkers, we gate on `ty` and allow `pyright` as an advisory second opinion.

How closely these checkers follow the typing specification shows in the typing project's conformance suite, which "contains test cases for behaviors defined in the Python typing spec" ([conformance README](https://github.com/python/typing/tree/main/conformance)).
Its published results for variadic generics (`TypeVarTuple`) show the following ([conformance results](https://raw.githubusercontent.com/python/typing/main/conformance/results/results.html)):

| Checker (version in the results) | `generics_typevartuple_*` tests passed, of 8 | Other results in that group |
| --- | --- | --- |
| mypy 2.4.0 | 4 | Partial on `args`, `basic`, and `specialization`; Unsupported on `variance` |
| pyright 1.1.414 | 7 | Unsupported on `variance` |
| pyrefly 1.5.0 | 8 | none |
| `ty` 0.0.108 | 8 | none |
| zuban 0.10.2 | 8 | none |

The suite's README warns that its automated tool "does not yet work reliably on all test cases," and the suite "focuses on static type checking not general Python semantics" ([conformance README](https://github.com/python/typing/tree/main/conformance)).
A pass on the conformance rows does not show that a checker catches every forwarded-argument mistake in real code.
`ty` passes `generics_typevartuple_args`, and in our probe it still did not flag `tg.start_soon(worker, "bad")`.
The issue that `ty` tracks for `TypeVarTuple` support was closed as completed on 2026-07-16 ([`ty` issue #156](https://github.com/astral-sh/ty/issues/156)).
The `ty` feature overview lists "`*args` unpacking in calls," though the page we saved did not show whether it is done ([`ty` issue #1889](https://github.com/astral-sh/ty/issues/1889)).

## Considered Options

1. `ty` alone as the gate, with the `anyio` argument rule and an optional advisory `pyright` run (chosen).
2. `ty` and `pyright` strict, both gating.
3. `mypy` strict and `ty`, with `mypy` using the `pydantic` plugin.
4. Changing the gate once the `TypeVarTuple` gap in `ty` was found.

## Decision Outcome

We chose option 1.
`ty` caught every `pydantic` mistake in our probe, including the frozen-field assignment that `pyright` missed; it is fast, according to its README ([`ty` README](https://github.com/astral-sh/ty)); it is one verdict; and it comes from the same toolchain as Ruff.
Its one known gap that matters to provsnap, forwarded `*args`, is covered by a coding rule that a unit test enforces, within the limits listed under Consequences.
We revisited the choice once the `TypeVarTuple` gap was found and kept `ty` alone.

### Rules

- `ty` is the only type-checking gate.
  It is pinned exactly, with `==` in `pixi.toml`, and each `ty` upgrade is its own change.
- All code is fully annotated and passes `ty` with no unexplained suppressions.
  Every `ty` rule is an error, and so is an unused suppression, which the `unused-ignore-comment` rule reports.
  Only a `ty: ignore[<rule>]` comment that names its rule may suppress a diagnostic.
  `ty` respects `type: ignore` comments unless told otherwise ([`ty` configuration reference](https://docs.astral.sh/ty/reference/configuration/)), and "Like `# ty: ignore`, `# type: ignore` suppresses all rule violations on that line" ([`ty` suppression comments](https://docs.astral.sh/ty/suppression/)).
  Turning off `respect-type-ignore-comments` leaves `ty: ignore` comments as the only suppression, and nothing yet rejects one without a rule name.
  `ty.toml` sets `[rules] all = "error"`, `[analysis] respect-type-ignore-comments = false`, `[environment] python-version = "3.12"`, and `[src] include = ["src", "tests"]`, so `ty` checks the code against Python 3.12, the supported floor.
- Provsnap never forwards positional arguments through the `*args` APIs of `anyio`: `TaskGroup.start_soon`, `TaskGroup.start`, `to_thread.run_sync`, `from_thread.run`, `from_thread.run_sync`, and `anyio.run`.
  It passes the callable alone, as a lambda or a local `def` whose body makes the real call, which `ty` does check.
  For example, `tg.start_soon(lambda: worker(1))` is allowed, and `tg.start_soon(worker, 1)` is not.
  `functools.partial` is also allowed, because a probe showed that `ty` 0.0.112 checks a partial's arguments: it rejects `partial(worker, "x")` when `worker` takes an `int`, and it rejects too many arguments.
- A unit test, `tests/unit/test_conventions.py`, walks the syntax tree of `src/` and fails on any call to those APIs with more than one positional argument.
  The guard it runs, `tests/_guards/anyio_arguments.py`, also covers `to_process.run_sync`, `to_interpreter.run_sync`, and the `BlockingPortal` methods `call`, `call_async`, `start_task_soon`, and `start_task`, which forward `*args` the same way.
  The guard also rejects any starred positional argument.
- An optional `pyright` run may give a second opinion.
  It is advisory and blocks nothing.

### Consequences

- Good: a `ty` upgrade that changes diagnostics is a reviewed change on its own, never a surprise inside an unrelated one.
- Good: `ty` checks every argument the engine passes to a task or a worker thread, in exchange for the `anyio` rule.
- Good: the gate has one verdict, from one fast checker.
- Bad: the `anyio` rule costs one lambda or local function per call.
- Bad: the documented Pydantic limits of `ty` remain: `ty` "does not fully model the input types accepted by custom validators" ([`ty`: Pydantic](https://docs.astral.sh/ty/features/third-party/pydantic/)), so validator inputs rely on tests.
- Risk: the test passes trivially while `src/` holds no such calls, and it starts to bind as they appear.
- Risk: the guard matches methods by name, not by type, so a method stored under another name, such as `spawn = tg.start_soon`, is not seen; review must catch it.
- Risk: a beta checker may change or regress between versions.
  The exact pin and the per-upgrade probe show such a regression.
- A new record can relax the rule if `ty` checks these forwarded calls.

### Confirmation

- `pixi run typecheck` runs `ty check`, as part of `pixi run check` ([ADR 0046](0046-local-gates-as-the-source-of-truth.md)).
- `tests/unit/test_conventions.py` runs the `anyio-arguments` guard over the real tree, and `tests/unit/test_guard_anyio_arguments.py` shows that the guard rejects deliberate violations and allows a lambda, a partial, and keyword arguments.
- Each branch that upgrades `ty` reruns the `functools.partial` and forwarding probe recorded in `tests/_guards/anyio_arguments.py`.
- No task runs `pyright` yet; the advisory run, if added, would be a separate task outside `check`.

## Pros and Cons of the Options

### `ty` Alone, with the `anyio` Argument Rule (Chosen)

One fast checker as the gate; a coding rule and a unit test cover its forwarded-argument gap.

- Good, because `ty` caught every `pydantic` mistake in our probe, including the frozen assignment `pyright` missed.
- Good, because one checker gives one verdict, and it is fast ([`ty` README](https://github.com/astral-sh/ty)).
- Good, because `ty` comes from Astral, like Ruff, so one vendor's toolchain covers lint, format, and types.
- Bad, because `ty` is beta, and its diagnostics may change between any two versions.
- Bad, because a known gap must be covered by a rule rather than by the checker.

### Strict `ty` and `pyright`, Both Gating

Run both checkers and require both to pass.

- Good, because `pyright` strict catches the forwarded-argument errors that `ty` misses.
- Good, because each checker would cover a gap of the other: `pyright` missed the frozen-field assignment that `ty` caught.
- Bad, because the gate would need both verdicts reconciled.
- Bad, because two checkers double the upgrade and suppression work.

### `mypy` Strict and `ty`, with `mypy` Using the `pydantic` Plugin

Run `mypy` strict with the Pydantic plugin beside `ty`.

- Good, because the plugin reports frozen-model mutation ([Pydantic: mypy](https://pydantic.dev/docs/validation/latest/integrations/dev-tools/mypy/)).
- Bad, because mypy is Partial on three of the eight `TypeVarTuple` conformance rows ([conformance results](https://raw.githubusercontent.com/python/typing/main/conformance/results/results.html)), and two checkers would have the costs above.

### Changing the Gate Once the `TypeVarTuple` Gap Was Found

Add or switch to a checker that reports forwarded arguments.

- Good, because the checker would cover the gap without a coding rule.
- Bad, because the one alternative we probed, `pyright`, missed the frozen-field assignment; Pyrefly and zuban were not probed; and adding any checker beside `ty` adds a second verdict.
- Neutral, because the choice was revisited with that evidence.

## Open Questions and Further Research

- The `ty` issue for `TypeVarTuple` support was closed as completed on 2026-07-16 ([`ty` issue #156](https://github.com/astral-sh/ty/issues/156)), and `ty` 0.0.108 passes every `generics_typevartuple_*` conformance row ([conformance results](https://raw.githubusercontent.com/python/typing/main/conformance/results/results.html)).
  Our probe still found that `ty` 0.0.112 did not flag `tg.start_soon(worker, "bad")`.
  The gap appears with sync callable objects too: the recorded probe found no diagnostic for `await anyio.to_thread.run_sync(work, "wrong")`, so it is not specific to async callable objects.
  We do not know whether the gap lies in how `ty` matches `*args: Unpack[PosArgsT]` against a callable parameter, in how `anyio` declares `PosArgsT`, or elsewhere.
  The answer matters because the argument rule can be relaxed once `ty` checks these calls.
  A minimal reproduction outside `anyio`, reported upstream with each `ty` upgrade, would answer it (research priority: high).
- We have not measured the gate's run time with `ty` against `pyright` or `mypy` on provsnap's own tree, and that number bears on the speed driver.
  Timing all three on `src/` and `tests/` once the engine lands would settle it (research priority: low).
- Pyrefly and zuban both pass every `TypeVarTuple` conformance row ([conformance results](https://raw.githubusercontent.com/python/typing/main/conformance/results/results.html)).
  We have not probed either against strict, frozen `pydantic` models or against the forwarding APIs of `anyio`.
  A probe with the same snippets as our `ty` probe would show whether either would make a better advisory second opinion than `pyright` (research priority: medium).
- A stable `ty` release would change the upgrade risk.
  We would revisit the per-upgrade probe once `ty` leaves `0.0.x` versioning (research priority: low).

## Related Decisions

- [ADR 0039](0039-toolchain-pixi-hatchling-ruff.md): the toolchain and the exact pins.
- [ADR 0040](0040-one-configuration-file-per-tool.md): `ty.toml`.
- [ADR 0009](0009-anyio-for-concurrency.md): `anyio`, whose `*args` APIs the rule covers.
- [ADR 0010](0010-pydantic-strict-frozen-json-native-lock-fields.md): the strict, frozen `pydantic` models that `ty` checks.
- [ADR 0007](0007-supported-platforms-and-python-versions.md): the Python 3.12 floor that `ty` checks against.
- [ADR 0045](0045-test-guards.md): the test suite's guards, of which the `anyio` guard is one.
- [ADR 0046](0046-local-gates-as-the-source-of-truth.md): the gate that runs `ty`.

## References

1. [ty README](https://github.com/astral-sh/ty).
   Astral, repository.
   Accessed 2026-11-28.
2. [ty on PyPI](https://pypi.org/project/ty/).
   Astral, version 0.0.112 (2026-11-26).
   Accessed 2026-11-28.
3. [Pydantic | ty](https://docs.astral.sh/ty/features/third-party/pydantic/).
   Astral, latest documentation.
   Accessed 2026-11-28.
4. [PEP 681: Data Class Transforms](https://peps.python.org/pep-0681/).
   Erik De Bonte, Eric Traut, Final.
   Accessed 2026-11-28.
5. [PEP 646: Variadic Generics](https://peps.python.org/pep-0646/).
   Mark Mendoza, Matthew Rahtz, Pradeep Kumar Srinivasan, Vincent Siles, Final.
   Accessed 2026-11-28.
6. [AnyIO API reference](https://anyio.readthedocs.io/en/stable/api.html).
   Alex Grönholm, stable documentation.
   Accessed 2026-11-28.
7. [mypy documentation](https://mypy.readthedocs.io/en/stable/).
   mypy project, version 2.4.1.
   Accessed 2026-11-28.
8. [Mypy | Pydantic](https://pydantic.dev/docs/validation/latest/integrations/dev-tools/mypy/).
   Pydantic, latest documentation.
   Accessed 2026-11-28.
9. [Pyright README](https://github.com/microsoft/pyright).
   Microsoft, repository.
   Accessed 2026-11-28.
10. [basedpyright documentation](https://docs.basedpyright.com/latest/).
    basedpyright project.
    Accessed 2026-11-28.
11. [Pyrefly](https://pyrefly.org/).
    Meta, v1.5.
    Accessed 2026-11-28.
12. [Type System Conformance](https://github.com/python/typing/tree/main/conformance).
    Python typing project, repository.
    Accessed 2026-11-28.
13. [Type System Test Results](https://raw.githubusercontent.com/python/typing/main/conformance/results/results.html).
    Python typing project, results with mypy 2.4.0, pyrefly 1.5.0, pyright 1.1.414, ty 0.0.108, zuban 0.10.2.
    Accessed 2026-11-28.
14. [support TypeVarTuple (ty issue #156)](https://github.com/astral-sh/ty/issues/156).
    Astral, closed 2026-07-16.
    Accessed 2026-11-28.
15. [Type system feature overview (ty issue #1889)](https://github.com/astral-sh/ty/issues/1889).
    Astral, open.
    Accessed 2026-11-28.
16. [Configuration reference | ty](https://docs.astral.sh/ty/reference/configuration/).
    Astral, latest documentation.
    Accessed 2026-11-28.
17. [Suppression comments | ty](https://docs.astral.sh/ty/suppression/).
    Astral, latest documentation.
    Accessed 2026-11-28.
