# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Guards that turn provsnap's structural claims into failing tests.

Each module checks one claim, and each has self-tests under `tests/unit/`
that build a deliberate violation and show that the guard rejects it.

- `layering`: which parts of `src/provsnap/` may import which modules,
  followed through provsnap's own modules, and that the independent
  witnesses in `tests/oracle/`, `tests/storecheck/`, and `tests/tablecheck/`
  never import provsnap.
- `purity`: no disk access in the pure core, and no banned API in the
  modules it reaches.
- `anyio_arguments`: no positional arguments forwarded through anyio's
  `*args` APIs, whose forwarded arguments `ty` does not check.
- `unicode_tables`: no calls in the pure core that read the interpreter's
  Unicode tables, which change between Python versions.
- `parquet`: every Parquet read in `src/` and `tests/` opens its file in the
  one read mode and reads its rows in batches without Arrow's threads, and
  in `src/` only the table store opens a Parquet file.
- `network`: no network access from the test suite or its child processes
  beyond loopback.
- `plugin`: the pytest plugin that applies the network guard, the
  live-suite rules, and the hash-seed rule to every session in the
  repository, doctests included, and prints each session's hash seed.
- `gate`: the local gate runs derandomized Hypothesis tests with a recorded
  hash seed, never runs the live suite, and skips nothing.
- `hash_seed`: the launcher that the pixi tasks start pytest and `mutmut`
  through, which exports a hash seed chosen before Python starts, so that
  every run's seed is known and a failure can be repeated with it.
- `fixture_licenses`: every committed test fixture carries an allowed license.
- `inline_code`: inline code in Python and Markdown files takes single
  backticks.
- `citations`: the source and the tests cite the lock specification by
  section title and the decision records by number, never by section number.
- `grammar`: Harper finds no grammar or spelling problem in the prose of the
  tracked files. `pixi run grammar` runs it, outside pytest.
- `rendering`: the docs site gives each page the structure that GitHub gives
  it. The `docs` task runs it after the build, outside pytest.
- `prose`: every tracked Markdown file has one sentence per line. Its fixer,
  `pixi run prose-fmt`, reflows the files in place.

The AST guards (the first five) read source files and never import them, so
they see every module, including one that would fail to import. `syntax`
holds their shared parsing and import resolution, and `synthetic` builds the
trees and pytest projects that the self-tests check.
"""
