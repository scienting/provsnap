# ADR 0046: Local Gates as the Source of Truth

## Status

Accepted

## Date

2026-11-27

## Decision in Brief

`pixi run check` is the single gate: one local command that runs every check in a fixed order, stops at the first failure, and is the same command a hosted CI job would run.
The GitHub Actions workflows are written and, for now, each runs only when started by hand, so hosted CI is not a source of truth.
Inside `pixi run check`, no test depends on the network, a random Hypothesis seed, or the date: tests cannot reach the network, Hypothesis is derandomized, and calendar-dependent checks run in a separate `freshness` task.
Each pytest session that a test task starts prints the hash seed it ran with, so that the session can be repeated.
The build, the install smoke test, and the vulnerability audit still need the network.
We chose this because a check is useful only if its verdict means the same thing every time it runs, and because every hosted minute in a private repository draws on the plan's limited included compute.

## Context and Problem Statement

A check is useful only if its verdict means the same thing every time it runs.
Three things make a test suite's verdict drift:

- **The network:** A test that reaches a live provider fails when the provider changes or is down, and it sends real traffic under our name.
  The maintainers of gget, a client for live biomedical databases, recorded in a [2026 pull request](https://github.com/scverse/gget/pull/279) that "8 live-data tests pinned values from 26.06 and now fail", and that the cause was "all data drift, no schema drift".
- **Randomness:** A property test with a random seed can fail once and never again.
- **The calendar:** A check such as "warn when a license rule was last verified more than 180 days ago" fails today on a commit that passed yesterday.

All three are documented causes of flaky tests.
[Luo et al. (2014)](https://mir.cs.illinois.edu/marinov/publications/LuoETAL14FlakyTestsAnalysis.pdf) studied 201 likely fixes across 51 projects and list network access, the system time, and randomness among the root causes of flakiness.
They recommend that developers "control the seed of the random generator such that each individual run can be reproduced".
Google reported the same problem: [about 84% of the pass-to-fail transitions it observed involved a flaky test](https://testing.googleblog.com/2016/05/flaky-tests-at-google-and-how-we.html), and that "It is quite common to ignore legitimate failures in flaky tests due to the high number of false-positives."

The gate that gives that verdict must also be a single command that a developer runs locally and that CI would run unchanged.

Running that command on hosted CI has a cost, because we develop provsnap in a private repository for now.
Standard hosted runners on GitHub are [free in public repositories](https://docs.github.com/en/billing/concepts/product-billing/github-actions).
Their cost in a private repository draws on the plan's included compute, which is now "expressed as a monetary amount, not a fixed number of minutes": $12 a month on GitHub Free and $18 on GitHub Pro.
GitHub [rounds each job up to the nearest whole minute](https://docs.github.com/en/billing/reference/actions-runner-pricing) and charges $0.006 a minute for a standard 2-core Linux runner and $0.062 for macOS.
Our gate runs the test suite in five environments, builds the docs, audits the default environment and every test environment, and builds and installs the package, so every hosted run of it has a cost.
At $0.006 a minute, the $12 allowance of GitHub Free buys about 2,000 minutes of a standard Linux runner; we have not timed a hosted run of the gate, so we do not know how many runs that covers.

## Decision Drivers

- A failure must be reproducible by running the same command again.
- The verdict of the tests must not depend on the network, a random seed, or the date.
- There must be one command, and CI must run it unchanged.
- A developer must be able to run the whole gate on one machine, without reaching the providers.
- The private repository should spend Actions compute only on runs someone chose to start.
- The hosted workflows must stay ready to turn on, and safe when they are.

## Prior Art and Market

The tools we compared each cover part of the checks.
[`pre-commit`](https://pre-commit.com/) is a package manager for pre-commit hooks in many languages, and it runs checks before each commit; [`pre-commit.ci`](https://pre-commit.ci/) runs the same hooks as a hosted service, "currently only GitHub", free for open-source repositories and paid for private ones.
[`tox`](https://tox.wiki/en/latest/) and [`nox`](https://nox.thea.codes/en/stable/) create an environment per Python version or dependency set and run the tests in each; `nox` differs in that it "uses a standard Python file for configuration".
[GNU make](https://www.gnu.org/software/make/manual/html_node/Phony-Targets.html) is often used the same way, with phony targets that are "just a name for a recipe".
In each case the project then writes a CI workflow that calls these tools, and in that setup a merge waits on the workflow's result, not on the local command's.

Our local command rests on [pixi](https://pixi.sh/latest/workspace/advanced_tasks/), which lets a task depend on others, each in a named environment, so "complete pipelines" run "with a single command", and a failing step stops the rest.
That is how `check` runs the tests in five environments from one command without a separate runner like `tox` or `nox`.

[act](https://github.com/nektos/act) brings hosted CI to the developer's machine by running GitHub Actions workflows locally in Docker.
Its documentation says that "Default runners are intentionally incomplete" and that "it's not possible to make act completely compatible"; it ignores `permissions` and `timeout-minutes`, among others.
We go the other way: the workflow calls the local command, so there is nothing to emulate.

| Approach | Where the verdict comes from | Cost for a private repository | Reproducible locally |
| --- | --- | --- | --- |
| Hosted CI calling `tox` or `nox` | The CI run | Actions compute per run | Partly; the CI environment differs |
| `pre-commit` plus `pre-commit.ci` | The hosted service | A paid plan | The hooks, yes; the service's setup, no |
| act | A local emulation of the workflow | None | Approximately, with stated gaps |
| `pixi run check` (ours) | The local command | Only on runs someone starts | Yes; CI would run the same command |

Hypothesis documents a split between a deterministic gate and random exploration: its [`derandomize` documentation](https://hypothesis.readthedocs.io/en/latest/reference/api.html) suggests "quick deterministic tests on every commit, and a longer non-deterministic nightly testing run".

The workflows themselves follow zizmor's audits and GitHub's advice to pin actions by commit SHA.
[`zizmor`](https://docs.zizmor.sh/) is "a static analysis tool for your CI/CD"; its `unpinned-uses` audit requires actions pinned by SHA, and its `excessive-permissions` audit recommends `permissions: {}` at the workflow level.
GitHub's [secure-use reference](https://docs.github.com/en/actions/reference/security/secure-use) still advises pinning "actions to a full-length commit SHA", and it now ranks a [workflow dependency lockfile](https://docs.github.com/en/actions/concepts/security/workflow-dependency-lockfiles), `.github/workflows/actions.lock`, as "The best measure".

The gate is the evidence behind our quality claims for people who evaluate provsnap.
Anyone with a clone can run `pixi run check` and get the verdict we got, apart from the vulnerability audit, which reads advisories as they are published, and without access to our CI account.

## Considered Options

1. `pixi run check` as the single local gate, with hosted workflows started by hand (chosen).
2. Hosted CI results as the gate.
3. Live tests in the gate.
4. Random Hypothesis seeds in the gate.
5. Calendar checks in the gate.
6. Relying on review instead of these guards.

## Decision Outcome

We chose the local gate.
It is reproducible, and it gives the same verdict without reaching the providers and, apart from the vulnerability audit, on any day.
It is one command that CI would run unchanged, and while the workflows start only by hand, the private repository spends Actions compute only on runs someone starts.

### Rules

- `pixi run check` is the single gate.
  It runs every check in a fixed order and stops at the first failure, printing one line for each gate that passes.
  In order, the checks are formatting, lint, `ty`, REUSE, the grammar check ([ADR 0050](0050-grammar-and-spelling-with-harper.md)), the tests on Python 3.12 to 3.15 and at the dependency floors, the golden-ID comparison across those environments ([ADR 0041](0041-pixi-environments-and-dependency-floors.md)), the coverage floors, and the doctests.
  The workflow audit, the docs build, the vulnerability audit, the package build, and the install smoke test follow them.
  A change is merged into `dev` only after the gate passes.
- Tests cannot reach the network.
  The network guard, a pytest plugin that `pytest.toml` loads into every session, refuses every non-loopback connection outside `tests/live/`, and the live tests never run in the gate.
- Hypothesis is derandomized in the gate.
  The `check` profile draws the same examples on every run, has no deadline, and uses no example database, and the test suite asserts that this profile is active when the gate runs it.
- Each pytest session that a test task starts hashes strings with a new random seed, which the run prints.
  A random seed in each run goes on checking that no code depends on hash order ([ADR 0029](0029-determinism-scope.md)).
  The test tasks start pytest through a launcher that exports the seed as `PYTHONHASHSEED` before Python starts and prints it, and setting the seed again repeats the session's hash order.
  We decided that a gate run whose seed was not set before Python started stops before any test runs.
  Interpreters started with `-I` keep that isolation and a random hash seed that nothing records: the golden-ID builds of the `golden-ids` step, and the child interpreters that some tests start.
- Calendar-dependent checks, such as the age of license rules, run in a separate `freshness` task, outside the gate.
- The GitHub Actions workflows for CI, release, and scheduled jobs are written and, for now, each runs only when started by hand (`workflow_dispatch`).
  Hosted CI is not a source of truth until their push and schedule triggers are turned back on.
  Until then, we run the scheduled work locally at milestone boundaries: dependency updates with a vulnerability audit, live smoke tests, license-rule freshness, and the Bioregistry cross-check.
  The local dependency update is the exception: it is suspended for now, pending a decision on its threat model, and only locked installs of the reviewed `pixi.lock` run ([ADR 0056](0056-dependency-updates.md)).

### Consequences

- Good: one command gives the verdict, and a failure in a test session can be reproduced by running it again with the hash seed that the session printed.
- Good: the private repository spends Actions compute only on runs someone starts, and no unread results accumulate, because the workflows start only by hand.
- Good: the workflows stay ready to turn on.
  They pin actions by commit SHA, request the minimum token permissions, and pass zizmor's audit.
  Only the dependency-update workflow may write to the repository.
  The release workflow publishes through PyPI trusted publishing and is not triggered before the first release ([ADR 0055](0055-releases-through-trusted-publishing.md)).
- Bad: some gates still need network access: the build and the install smoke test download packages from PyPI, and the vulnerability audit queries a vulnerability database ([pip-audit](https://github.com/pypa/pip-audit) reads the Python Packaging Advisory Database through the PyPI JSON API).
  No test does.
- Bad: the gate does not test the providers' live behavior.
  The live tests do that, separately, and block nothing, so an upstream change shows up there instead of as an unexplained gate failure.
- Bad: the gate runs on Linux and does not check macOS, which provsnap supports ([ADR 0007](0007-supported-platforms-and-python-versions.md)).
- Risk: the vulnerability audit can fail an unchanged commit when a new advisory is published; that failure is intended, and a rerun reproduces it.
- Risk: a failure that depends on hash order in the golden-ID builds, or in a child interpreter that a test starts with `-I`, cannot be repeated by setting the seed, because those interpreters ignore it ([ADR 0045](0045-test-guards.md)).
- Risk: nothing runs the full gate automatically.
  `CONTRIBUTING.md` requires a passing run before a change is merged into `dev`, so the rule depends on the person merging.
  We would notice a skipped run only when a later run fails on a change already merged.

### Confirmation

- `pixi.toml` defines `check` as an ordered `depends-on` list; each step prints `passed: <step>`, and the last prints `check: every gate passed`.
- `tests/_guards/plugin.py` installs the network guard in every pytest session.
  The gate module, `tests/_guards/gate.py`, fails a gate run in which the `check` profile is not active, the live suite is enabled, the hash seed is unrecorded, or a test is skipped for a reason not on its allow-list ([ADR 0045](0045-test-guards.md)).
- The `test` and `cov` tasks set `PROVSNAP_HYPOTHESIS_PROFILE=check`.
  They and `doctest` set `PROVSNAP_CHECK=1` and start pytest through `tests/_guards/hash_seed.py`, which `tests/unit/test_guard_hash_seed.py` checks.
- `.github/workflows/ci.yml`, `release.yml`, and `weekly.yml` each trigger only on `workflow_dispatch`, and the `zizmor` step of `check` audits them.
- No `freshness` task exists in `pixi.toml` yet.

## Pros and Cons of the Options

### The Local Command as the Single Gate

One local command, with the hosted workflows written and started only by hand.

- Good, because the verdict is reproducible, and CI would run the same command.
- Good, because it costs no Actions compute until someone starts a run.
- Bad, because no machine enforces it; the merge rule is procedural.
- Bad, because only Linux is gated.

### Hosted CI Results as the Gate

Turn on push and pull-request triggers and require the CI result to merge.

- Good, because every push would be checked without anyone remembering to run the gate.
- Good, because a matrix could add macOS.
- Bad, because every run spends the private repository's included compute, at $0.062 a minute for each macOS job.
- Bad, because results would accumulate faster than anyone reads them while one person develops the project.
- We set it aside for now; the workflows exist so that it can be turned on.

### Live Tests in the Gate

Run the tests that reach PubChem, ChEMBL, and RCSB in every gate run.

- Good, because an upstream change would be seen at once.
- Bad, because the gate would depend on the providers being reachable, and upstream data drift makes live tests a recurring maintenance cost, as one gget pull request shows, in which eight live-data tests failed after one upstream data release.
- Bad, because every gate run would send traffic to public services under our name.
- The design keeps them out on purpose, so a live failure blocks nothing.

### Random Hypothesis Seeds in the Gate

Let Hypothesis choose a new seed on each run.

- Good, because each run would explore new examples.
- Bad, because a failing gate would be hard to reproduce.
- Neutral, because random exploration stays available in the `dev` Hypothesis profile.

### Calendar Checks in the Gate

Fail the gate when a license rule's verification date is too old.

- Good, because stale rules would be caught on the next gate run.
- Bad, because the verdict on a commit would then depend on the day it was checked.

### Relying on Review Instead of These Guards

State the rules and trust reviewers to apply them.

- Good, because it costs nothing to set up.
- Bad, because the first violation would then be found by a reviewer, not by a tool.

## Open Questions and Further Research

- A workflow triggered by `workflow_dispatch` runs [only "if the workflow file exists on the default branch"](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows), and the "Run workflow" button appears only then.
  Our workflows are not yet on `main`, so we may not be able to start them by hand until the first reviewed batch reaches it.
  This matters for running the release workflow at 0.1 and should be checked before then (research priority: medium).
- GitHub now recommends a [workflow dependency lockfile](https://docs.github.com/en/actions/concepts/security/workflow-dependency-lockfiles) over SHA pins, and zizmor's `unpinned-uses` audit "has no effect on workflows that are covered by a workflow lockfile".
  We should evaluate `gh actions-lock` before the workflows are turned on, including whether zizmor 1.33.1 and pixi's setup action work with it (research priority: medium).
- What will a full hosted gate run cost per month on our plan once the triggers are turned back on?
  Timing one manual run of `ci.yml` and multiplying by the expected pushes would answer it, and would tell us whether macOS can join the matrix (research priority: medium).
- The gate runs only on Linux, while provsnap supports macOS.
  A periodic manual macOS run, local or hosted, would show whether the golden IDs and the guards agree there (research priority: high).
- [In a public repository, scheduled workflows are disabled after 60 days without activity](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows).
  A quiet period could then stop dependency updates silently, once the repository is public and the weekly job is scheduled; we need a way to notice (research priority: low).
- The merge rule depends on the person merging.
  A local `pre-merge-commit` hook that runs the whole gate would enforce it, at the cost of a long merge; we have not timed the gate to decide (research priority: low).

## Related Decisions

- [ADR 0045](0045-test-guards.md): the guards that keep the gate's verdict independent of the network, a random seed, and the date.
- [ADR 0041](0041-pixi-environments-and-dependency-floors.md): the environments the gate tests in, and the golden-ID comparison.
- [ADR 0044](0044-coverage-floors-and-mutation-testing.md): the coverage floors the gate enforces.
- [ADR 0048](0048-docs-toolchain.md) and [ADR 0050](0050-grammar-and-spelling-with-harper.md): the docs build and the grammar check in the gate.
- [ADR 0052](0052-milestones-with-local-exit-criteria.md): milestones whose exit criteria are this gate's verdict.
- [ADR 0055](0055-releases-through-trusted-publishing.md) and [ADR 0056](0056-dependency-updates.md): the release and dependency-update workflows that are written and started only by hand.

## References

1. [test(opentargets): refresh fixtures for Open Targets release 26.09](https://github.com/scverse/gget/pull/279).
   scverse/gget, pull request 279, October 6, 2026.
   Accessed 2026-11-28.
2. [An Empirical Analysis of Flaky Tests](https://mir.cs.illinois.edu/marinov/publications/LuoETAL14FlakyTestsAnalysis.pdf).
   Qingzhou Luo, Farah Hariri, Lamyaa Eloussi, and Darko Marinov, FSE 2014.
   Accessed 2026-11-28.
3. [Flaky Tests at Google and How We Mitigate Them](https://testing.googleblog.com/2016/05/flaky-tests-at-google-and-how-we.html).
   John Micco, Google Testing Blog, May 27, 2016.
   Accessed 2026-11-28.
4. [GitHub Actions billing](https://docs.github.com/en/billing/concepts/product-billing/github-actions).
   GitHub Docs, current as of 2026-11-28.
   Accessed 2026-11-28.
5. [Actions runner pricing](https://docs.github.com/en/billing/reference/actions-runner-pricing).
   GitHub Docs, rates since January 1, 2026.
   Accessed 2026-11-28.
6. [pre-commit](https://pre-commit.com/).
   pre-commit project, version 4.7.0.
   Accessed 2026-11-28.
7. [pre-commit.ci](https://pre-commit.ci/).
   pre-commit.ci, undated.
   Accessed 2026-11-28.
8. [tox](https://tox.wiki/en/latest/).
   tox developers, version 4.67.17.
   Accessed 2026-11-28.
9. [Welcome to Nox](https://nox.thea.codes/en/stable/).
   Nox developers, version 2026.10.20.
   Accessed 2026-11-28.
10. [Phony Targets, GNU make manual](https://www.gnu.org/software/make/manual/html_node/Phony-Targets.html).
    Free Software Foundation, undated.
    Accessed 2026-11-28.
11. [Tasks, Pixi documentation](https://pixi.sh/latest/workspace/advanced_tasks/).
    prefix.dev, pixi documentation, pixi 0.85.0.
    Accessed 2026-11-28.
12. [act](https://github.com/nektos/act).
    nektos, version 0.2.99.
    Accessed 2026-11-28.
13. [API Reference, Hypothesis documentation](https://hypothesis.readthedocs.io/en/latest/reference/api.html).
    Hypothesis developers, version 6.170.23.
    Accessed 2026-11-28.
14. [zizmor](https://docs.zizmor.sh/).
    zizmor developers, version 1.33.1.
    Accessed 2026-11-28.
15. [Secure use reference](https://docs.github.com/en/actions/reference/security/secure-use).
    GitHub Docs, current as of 2026-11-28.
    Accessed 2026-11-28.
16. [Workflow dependency lockfiles](https://docs.github.com/en/actions/concepts/security/workflow-dependency-lockfiles).
    GitHub Docs, current as of 2026-11-28.
    Accessed 2026-11-28.
17. [pip-audit](https://github.com/pypa/pip-audit).
    Python Packaging Authority, version 2.10.1.
    Accessed 2026-11-28.
18. [Events that trigger workflows](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows).
    GitHub Docs, current as of 2026-11-28.
    Accessed 2026-11-28.
