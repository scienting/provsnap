# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
r"""The fixture-license guard: every committed test fixture has an allowed license.

The repository will be public, so test data must be synthetic or come from a
source that allows redistribution without conditions. Recorded provider
responses are the usual risk, because a single record can quote sources under
noncommercial or all-rights-reserved terms. Code, docs, and the spec text are
Apache-2.0; data is CC0-1.0 or public domain, so a fixture is never Apache-2.0.

A fixture here is any file under `tests/` that is neither a Python source
(`.py`) nor a `README.md`, wherever it lives: a file in a `fixtures/`
directory, a golden lock, a recorded response, or anything else. Python
sources and README files carry their own SPDX headers, which `reuse lint` checks.
The data of the built-in fixture source, under
`src/provsnap/sources/fixture/data/`, ships with the package and is test
data all the same: every file there but a `README.md` is a fixture, and a
`README.md` there is a source, as one under `tests/` is.

Rules:

- `fixture-not-annotated`: an `[[annotations]]` entry in the root
  `REUSE.toml` matches the fixture's path and names a license.
- `fixture-license`: every annotation that matches the fixture names only
  `CC0-1.0` or `LicenseRef-public-domain`, and so does every license tag
  inside the fixture itself.
- `annotation-spans-sources`: no annotation matches both a fixture and a
  source, a Python source or README under `tests/` or the README of the
  fixture source's data. Otherwise, a broad pattern such as `tests/**`,
  meant for the project's own code, would also give a third-party fixture
  the project's license.
- `nested-reuse-toml`: no `REUSE.toml` exists below `tests/` or the
  fixture source's data, so the root file is the only one that annotates
  fixtures.
- `reuse-toml-malformed`: `REUSE.toml` parses, and each annotation's
  `path` and license are a string or a list of strings.

`REUSE.toml` is read with `tomllib`, and its path patterns are matched by
this module: `*` matches within one path segment; `**` matches across
segments, and `**/` also matches no directory at all, as the `reuse` tool
does; `\*` and `\\` match a literal asterisk and backslash. Every
matching annotation must pass, not only the one that `reuse` would apply, so
the verdict never depends on annotation order or precedence. `reuse lint`,
which also runs in the gate, checks that every file has some license.

Files in `__pycache__` directories are skipped: they are generated, and
`.gitignore` keeps them out of the repository.
"""

import re
import tomllib
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from _guards.syntax import Violation, sort_violations

ALLOWED_LICENSES = frozenset({"CC0-1.0", "LicenseRef-public-domain"})
"""The licenses a fixture may carry: data is never Apache-2.0."""

REUSE_TOML = PurePosixPath("REUSE.toml")
TESTS_DIR = "tests"
FIXTURE_DATA_DIR = "src/provsnap/sources/fixture/data"
"""The built-in fixture source's data, whose files but a README are fixtures."""
SOURCE_SUFFIX = ".py"
README = "README.md"

_LICENSE_KEY = "SPDX-License-Identifier"
_ALLOWED_TEXT = " or ".join(sorted(ALLOWED_LICENSES))
# REUSE-IgnoreStart
_TAG = re.compile(rb"SPDX-License-Identifier:")
# REUSE-IgnoreEnd
_COMMENT_ENDS = ("-->", "*/")


@dataclass(frozen=True, slots=True)
class _Annotation:
    """One `[[annotations]]` entry of `REUSE.toml`.

    Attributes:
        index: The entry's 1-based position in the file.
        patterns: Its path patterns, as written.
        regexes: The patterns, translated by `glob_to_regex`.
        licenses: The license expressions it names, possibly none.
    """

    index: int
    patterns: tuple[str, ...]
    regexes: tuple[re.Pattern[str], ...]
    licenses: tuple[str, ...]

    def matches(self, path: PurePosixPath) -> bool:
        """Whether any of the entry's patterns matches a path.

        Args:
            path: A POSIX path relative to the repository root.

        Returns:
            `True` if a pattern matches the whole path.
        """
        return any(regex.fullmatch(str(path)) for regex in self.regexes)


def find_fixture_license_violations(root: Path) -> list[Violation]:
    """Check the fixture-license rules over `tests/` and the fixture source's data.

    Args:
        root: The repository root, or the root of a synthetic tree.

    Returns:
        Every violation, sorted by file and line; empty if the tree complies,
        which it does when it has no fixtures.
    """
    violations = [
        Violation(
            _relative(root, path),
            None,
            "nested-reuse-toml",
            f"only the root {REUSE_TOML} may annotate test files, so that this"
            " check reads every annotation that applies to a fixture",
        )
        for directory in (TESTS_DIR, FIXTURE_DATA_DIR)
        for path in sorted((root / directory).rglob(str(REUSE_TOML)))
    ]
    fixtures, sources = _test_files(root)
    if fixtures:
        annotations, problems = _load_annotations(root)
        violations.extend(problems)
        violations.extend(_spanning_annotations(annotations, fixtures, sources))
        for fixture in fixtures:
            violations.extend(_check_fixture(root, fixture, annotations))
    return sort_violations(violations)


def fixture_files(root: Path) -> list[PurePosixPath]:
    """List the fixtures under `tests/` and the fixture source's data.

    Args:
        root: The repository root, or the root of a synthetic tree.

    Returns:
        The paths, relative to `root` and in order, of every file under
        `tests/` that is neither a `.py` file nor a `README.md`, and of every
        file under the fixture source's data that is no `README.md`, without
        anything in a `__pycache__` directory or a nested `REUSE.toml`.
    """
    return _test_files(root)[0]


def glob_to_regex(pattern: str) -> re.Pattern[str]:
    r"""Translate a `REUSE.toml` path pattern to a regular expression.

    Args:
        pattern: The pattern, such as `tests/**/fixtures/*.json`.

    Returns:
        A compiled expression to use with `fullmatch` on a POSIX path.
    """
    parts: list[str] = []
    index = 0
    while index < len(pattern):
        if pattern.startswith(("\\*", "\\\\"), index):
            parts.append(re.escape(pattern[index + 1]))
            index += 2
        elif pattern.startswith("**/", index):
            parts.append(".*")
            index += 3
        elif pattern.startswith("**", index):
            parts.append(".*")
            index += 2
        elif pattern[index] == "*":
            parts.append("[^/]*")
            index += 1
        else:
            parts.append(re.escape(pattern[index]))
            index += 1
    return re.compile("".join(parts), re.DOTALL)


def _relative(root: Path, path: Path) -> PurePosixPath:
    return PurePosixPath(path.relative_to(root).as_posix())


def _test_files(root: Path) -> tuple[list[PurePosixPath], list[PurePosixPath]]:
    fixtures: list[PurePosixPath] = []
    sources: list[PurePosixPath] = []
    for directory, source_suffixes in (
        (TESTS_DIR, {SOURCE_SUFFIX}),
        (FIXTURE_DATA_DIR, set()),
    ):
        for path in sorted((root / directory).rglob("*")):
            relative = _relative(root, path)
            if not path.is_file() or "__pycache__" in relative.parts:
                continue
            if relative.suffix in source_suffixes or relative.name == README:
                sources.append(relative)
            elif relative.name != str(REUSE_TOML):
                fixtures.append(relative)
    return fixtures, sources


def _strings(value: object) -> tuple[str, ...] | None:
    if isinstance(value, str):
        return (value,)
    if isinstance(value, list):
        strings = [item for item in value if isinstance(item, str)]
        if len(strings) == len(value):
            return tuple(strings)
    return None


def _malformed(message: str) -> Violation:
    return Violation(REUSE_TOML, None, "reuse-toml-malformed", message)


def _load_annotations(root: Path) -> tuple[list[_Annotation], list[Violation]]:
    path = root / REUSE_TOML
    if not path.is_file():
        return [], []
    try:
        document = tomllib.loads(path.read_text(encoding="utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as error:
        return [], [_malformed(f"does not parse: {error}")]
    tables: object = document.get("annotations", [])
    if not isinstance(tables, list):
        return [], [_malformed("annotations must be an array of tables")]
    annotations: list[_Annotation] = []
    problems: list[Violation] = []
    for index, table in enumerate(tables, start=1):
        entry: object = table
        if not isinstance(entry, dict):
            problems.append(_malformed(f"annotation {index} is not a table"))
            continue
        patterns = _strings(entry.get("path"))
        licenses = _strings(entry.get(_LICENSE_KEY, []))
        if patterns is None or not patterns or licenses is None:
            problems.append(
                _malformed(
                    f"annotation {index} needs a path, and a license if it has"
                    " one, that is a string or a list of strings"
                )
            )
            continue
        regexes = tuple(glob_to_regex(pattern) for pattern in patterns)
        annotations.append(_Annotation(index, patterns, regexes, licenses))
    return annotations, problems


def _spanning_annotations(
    annotations: list[_Annotation],
    fixtures: list[PurePosixPath],
    sources: list[PurePosixPath],
) -> Iterator[Violation]:
    for annotation in annotations:
        fixture = next((path for path in fixtures if annotation.matches(path)), None)
        source = next((path for path in sources if annotation.matches(path)), None)
        if fixture is not None and source is not None:
            yield Violation(
                REUSE_TOML,
                None,
                "annotation-spans-sources",
                f"annotation {annotation.index} ({', '.join(annotation.patterns)})"
                f" matches the fixture {fixture} and the test source {source};"
                " annotate fixtures with patterns that match fixtures only",
            )


def _check_fixture(
    root: Path, fixture: PurePosixPath, annotations: list[_Annotation]
) -> Iterator[Violation]:
    matching = [
        annotation
        for annotation in annotations
        if annotation.licenses and annotation.matches(fixture)
    ]
    if not matching:
        yield Violation(
            fixture,
            None,
            "fixture-not-annotated",
            f"no annotation in {REUSE_TOML} matches this fixture and names its"
            f" license; add one that names {_ALLOWED_TEXT}",
        )
    for annotation in matching:
        refused = [
            license_
            for license_ in annotation.licenses
            if license_.strip() not in ALLOWED_LICENSES
        ]
        if refused:
            patterns = ", ".join(annotation.patterns)
            yield Violation(
                fixture,
                None,
                "fixture-license",
                f"annotation {annotation.index} in {REUSE_TOML} ({patterns})"
                f" licenses it as {', '.join(refused)}; a fixture must be"
                f" {_ALLOWED_TEXT}",
            )
    for line, expression in _license_tags(root / fixture):
        if expression not in ALLOWED_LICENSES:
            yield Violation(
                fixture,
                line,
                "fixture-license",
                f"the file declares the license {expression!r}; a fixture must"
                f" be {_ALLOWED_TEXT}",
            )


def _license_tags(path: Path) -> Iterator[tuple[int, str]]:
    for number, line in enumerate(path.read_bytes().split(b"\n"), start=1):
        match = _TAG.search(line)
        if match is None:
            continue
        expression = line[match.end() :].decode("ascii", "replace").strip()
        for end in _COMMENT_ENDS:
            expression = expression.removesuffix(end).strip()
        yield number, expression
