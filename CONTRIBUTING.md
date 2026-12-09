# Contributing to Provsnap

## Outside Contributions

Provsnap does not accept pull requests from outside contributors yet.
We have not chosen our contribution terms, either a contributor license agreement or a Developer Certificate of Origin, and outside pull requests are not accepted until we do.

When we accept them, a pull request made with the help of AI tools must say so, naming the tools and what they did.
The person who submits it is responsible for it: they must have reviewed and tested it, understand it, and be able to maintain it.
Only that person, never a tool, may certify where the contribution came from.
We may close a pull request that hides its AI use, or that leaves to our reviewers the checking its author should have done.
[How We Build Provsnap](README.md#how-we-build-provsnap) describes how we use AI ourselves.

## Development Setup

You need to have git and [pixi](https://pixi.sh) 0.85.0 or later, on Linux or macOS.
macOS is supported but untested, and Windows is not supported.

```sh
git clone git@github.com:scienting/provsnap.git
cd provsnap
pixi install
```

`pixi install` creates the default environment: Python 3.14, the runtime dependencies, the test tools, and the linters, with provsnap installed in editable mode.
`pixi.lock` pins the exact version of every package.
A task creates any other environment it needs the first time it runs, including the environments that `audit` reads, and `pixi install --all` creates them all at once.

The editable install records the package version at the time it was installed.
To refresh it after new commits, run `pixi reinstall provsnap`, adding `-e <environment>` for an environment other than the default.

## Checks

`pixi run check` runs the gates in a fixed order and stops at the first failure.
It prints a `passed:` line for each gate that passes, and its last line confirms that every gate passed.
A change is ready for review only when `pixi run check` passes.
`check` needs network access: some gates download packages from PyPI, and the audit reads a vulnerability database.

`pixi task list` shows every task with a short description.
The ones you will use most often:

| Task | What it does |
| --- | --- |
| `fmt-check` | Checks formatting with the Ruff formatter. `pixi run ruff format` fixes it. |
| `lint` | Lints with Ruff, with every stable rule enabled except those listed in `ruff.toml`, whose reasons ADR 0039 gives. `pixi run ruff check --fix` fixes what it can. |
| `typecheck` | Type-checks `src/` and `tests/` with `ty`. |
| `reuse` | Checks that every file declares its copyright and license. |
| `grammar` | Checks the grammar and spelling of every tracked Markdown, Python, and TOML file with Harper, which reads its settings from `.vscode/settings.json`. |
| `prose-fmt` | Puts one sentence on each line of every tracked Markdown file, which a test requires. Python comments and docstrings still wrap at the line limit. |
| `test` | Runs the tests in one environment, such as `pixi run -e py312 test`. |
| `test-all` | Runs the tests on Python 3.12, 3.13, 3.14, and 3.15, and on Python 3.12 with every runtime dependency at its lowest supported version. |
| `cov` | Runs the tests on Python 3.12 and enforces the branch-coverage floors: 90% for the package, and 95% for `src/provsnap/_core/` once it exists. |
| `doctest` | Runs the examples in docstrings on Python 3.12. |
| `docs` | Builds the HTML docs into `build/docs` with Zensical, failing on any warning, and checks that each page has the structure that GitHub gives it. |
| `audit` | Checks the Python packages installed in the default environment, in every test environment, and in the `croissant` environment, which holds the `croissant` extra, for known vulnerabilities. It installs those environments first, and it fails on any package it cannot audit. It does not cover native libraries. |
| `build` | Builds a fresh sdist, and then a wheel from that sdist, into `dist/`. |
| `smoke-install` | Installs the built wheel and sdist into clean Python 3.12 and 3.15 virtual environments and imports provsnap from each. |

### Repeating a Test Run

Python hashes strings with a random seed in each process unless `PYTHONHASHSEED` is set, so anything that follows hash order, such as iterating over a set of strings, can change from one run to the next.
The test tasks keep that randomness, so that the suite goes on checking that no code depends on hash order, but they record it.
Every task that runs the tests, `test`, `cov`, `doctest`, `mutation`, and `live`, starts pytest or `mutmut` through `tests/_guards/hash_seed.py`, which draws a new seed for each run and exports it as `PYTHONHASHSEED` before Python starts.
The launcher prints the seed first, in a line such as `hash seed: PYTHONHASHSEED=2718281828 (set it to repeat this run's hash order)`, so every gate log has it.
Pytest prints the same line in its header, and again at the end of a session in which a test failed, even with `-q`.

To repeat a failing run with the same hash order, run the same task in the same environment with that seed:

```sh
PYTHONHASHSEED=2718281828 pixi run -e py313 test
```

Run the same tests as well, because Hypothesis takes some examples from constants in the modules that a run loads, so a smaller selection of tests can change what a property test draws.
The launcher keeps a seed that you set, and refuses one that is not an integer from 0 to 4294967295.
Unset it again once the failure repeats: while it stays exported, every later run, `pixi run check` included, reuses it instead of drawing a new one.

The tasks that `pixi run check` runs, `test`, `cov`, and `doctest`, also set `PROVSNAP_CHECK=1`, and with it pytest stops before any test if the seed was not set before Python started, so a gate run always records its seed.
A plain `pixi run pytest` does not record one, and its header says so.

Interpreters started with `-I` or `-E` are outside the record, because they ignore `PYTHONHASHSEED` and draw seeds of their own, which no log records.
The golden-ID builds of `pixi run golden-ids` run that way, as do the child interpreters that some tests start with `-I` to isolate them from the test session.
A failure in one of them that depends on hash order cannot be repeated by setting the seed.

### Git Hooks

`pixi run install-hooks` installs git hooks that run `fmt-check`, `lint`, and `reuse` before every commit and merge commit, and that refuse any commit on `main`.
It installs only the `pre-commit` and `pre-merge-commit` hook types, never `pre-push`, so that it cannot displace a `pre-push` hook of your own.

Run it once, from the primary checkout of your clone, after every branch you are still working on has `.pre-commit-config.yaml`.
Never run it from a temporary or linked worktree.
All worktrees of a clone share one hooks directory, and pre-commit records in it the absolute path of the Python interpreter that installed the hooks.
Hooks installed from a worktree therefore break once that worktree is removed.
And wherever they are installed, a commit fails on any branch that lacks the configuration.

## Branches and Commits

- `main` changes only through a reviewed pull request from `dev`.
  Never commit to, push to, or merge into `main` directly.
- Start each change on a branch made from `dev`.
  Once it is reviewed and `pixi run check` passes, it is squash-merged into `dev` as a single commit.
- Write each commit message as one sentence that follows [Conventional Commits 1.0.0](https://www.conventionalcommits.org/en/v1.0.0/), such as `fix(api): retry on HTTP 429 responses`, with no body and no footers.
- Do not edit `CHANGELOG.md` on a branch.
  Its entry is written when the branch is merged into `dev`.

## Writing

- Use US English spelling in code, comments, documentation, and commit messages.
- Write prose that passes `pixi run grammar`.
  Harper's VS Code extension runs Harper through `.vscode/harper-ls`, the same proxy that the gate runs, so it shows the gate's problems as you type, in the same places.
  The launcher needs `pixi` on your `PATH` or in `~/.pixi/bin`, and the `grammar` task in `.vscode/tasks.json` lists every problem in the tree.
  Both run the release of Harper that `tests/_guards/harper.toml` pins, from Harper's own releases on GitHub; the first run downloads it into your cache, which takes a few seconds.
  Each release stays in `~/.cache/provsnap/harper-ls`, or under `XDG_CACHE_HOME` if you set it, until you delete it; on macOS, the folder is `~/Library/Caches/provsnap/harper-ls`.
  To try another release, set `HARPER_LS` to its `harper-ls`, and the gate warns that it is not the pinned one; `pixi run harper-update` pins the latest release.
  Put a new name or technical term in `.harper-dictionary.txt`, and code in backticks.
- Write inline code with single backticks, in docstrings and comments as in Markdown, since the docs read docstrings as Markdown.
  A test fails on the double backticks of reStructuredText.
- We cite the lock specification by the title of a section, as in `"Window, Record Sets, and Options" in the lock specification`, and never by its number, since a number names neither the file nor the subject and goes wrong when a draft renumbers.
  Where a deeper heading shares its title with another, we write its parent's title before it, as in `"The Lock Document: Artifacts"`.
  We state a rule of the specification in words, not by its number, and we cite a decision record by its number, as in `ADR 0024`.
  Each module's docstring names the sections and the decision records that the module implements, with the path `docs/spec/lock-v1.md` at its first citation.
  A function or a class cites a section only where a reviewer needs it to check a rule that its docstring does not state.
  External standards keep their own section numbers, as in RFC 8785 section 3.2.2.
  A test fails on a section number that cites the specification, on a cited title that is not a heading of `docs/spec/lock-v1.md`, and on a cited ADR that does not exist.
- Speak for the project in the first person plural: "we chose", "our design", "we decided".
  Never write "the project's owner", "the owner", or "the project chose".
  Name provsnap when the subject is the software itself, as in "provsnap writes a lockfile".
  A test checks the Markdown files for the phrases above.

## File Headers

Every Python file starts with these two lines, with the year the file was created:

<!-- REUSE-IgnoreStart -->

```text
# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
```

<!-- REUSE-IgnoreEnd -->

Other files carry no header.
`REUSE.toml` gives their copyright and license instead, so a new file that no entry there matches needs one.
`pixi run reuse` checks every file, and Ruff checks the header of every Python file.
