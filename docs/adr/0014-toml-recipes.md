# ADR 0014: Recipes Are TOML

## Status

Accepted

## Date

2026-11-27

## Decision in Brief

A provsnap recipe is a TOML (Tom's Obvious, Minimal Language) file, read with the standard library's `tomllib`.
Its dates use TOML's native date type, and every field is checked strictly against a declared type, so that no value is coerced and an unknown key is an error.
We chose TOML for three criteria: the standard library parses it, it has a native date type, and it never guesses a value's type from how the value looks.
Those criteria matter because a recipe decides which state of a database is read and which records are selected: a value that silently changed its type would silently change the data.

## Context and Problem Statement

A recipe is the file a person writes to describe a dataset: which sources, which release or date of each, and which records.
Provsnap reads these files and never writes them.
Their format must be easy to write by hand, must parse without an extra dependency, and must never silently change what a value means.

Release identifiers, such as ChEMBL's `37`, are labels, not numbers.
Dates, such as an `as_of` date, fix which state of a database is read, so a date read as anything else would select different data.

Both kinds of value are where common configuration formats fail.

- A YAML parser decides the type of an unquoted value by matching its text against patterns, which depend on the YAML version and schema that the parser implements.
  The YAML 1.1 boolean type matches `y`, `yes`, `no`, `NO`, `on`, and `off`, among others ([YAML 1.1 boolean type](https://yaml.org/type/bool.html)), and PyYAML describes itself as "a complete YAML 1.1 parser" ([PyYAML](https://pyyaml.org/wiki/PyYAML)).
  The StrictYAML documentation shows the result: a list of country codes that ends in `NO` loads as `['GB', 'IE', 'FR', 'DE', False]`, and a version written `9.3` loads as a float ([StrictYAML, "The Norway Problem"](https://hitchdev.com/strictyaml/why/implicit-typing-removed/)).
  YAML 1.2.2 narrows booleans to `true` and `false` in their three spellings and still resolves an unquoted `37` to an integer and `9.3` to a float.
  Its core schema has no timestamp row, so an unquoted date is a string there ([YAML 1.2.2, section 10.3.2](https://yaml.org/spec/1.2.2/)).
  The YAML 1.1 timestamp type, by contrast, matches `2026-11-25` ([YAML 1.1 timestamp type](https://yaml.org/type/timestamp.html)).
  One unquoted date can load as a date under one parser and as a string under another.
- The conda-build documentation warns about the release-identifier case directly: "YAML interprets version numbers such as 1.0 as floats, meaning that 0.10 will be the same as 0.1.
  To avoid this, put the version number in quotes so that it is interpreted as a string" ([conda-build, Defining metadata](https://docs.conda.io/projects/conda-build/en/stable/resources/define-metadata.html)).
- JSON has four primitive types (strings, numbers, booleans, and null) and two structured types ([RFC 8259](https://www.rfc-editor.org/rfc/rfc8259)), and none of them is a date.
  PEP 518, a Python Enhancement Proposal (PEP), rejected JSON for hand-edited files because its syntax is "more verbose than necessary while not allowing for comments" ([PEP 518](https://peps.python.org/pep-0518/)).
- A Python file has every type, and reading one means running it.
  PEP 518 describes the cost for `setup.py`: "You can't execute a `setup.py` file without knowing its dependencies" ([PEP 518](https://peps.python.org/pep-0518/)).

TOML avoids these problems by design.
The format "aims to be a minimal configuration file format that's easy to read due to obvious semantics" and "is designed to map unambiguously to a hash table" ([TOML v1.0.0](https://toml.io/en/v1.0.0)).
Syntax decides its types, not a match of the value against a list of words: a quoted value is a string, and an unquoted `37` is an integer.
TOML also has a native local date, which "will represent that entire day without any relation to an offset or timezone" ([TOML v1.0.0](https://toml.io/en/v1.0.0)), and `tomllib` reads a local date as a `datetime.date` ([Python 3.12, tomllib](https://docs.python.org/3.12/library/tomllib.html)).
That parser entered the standard library in Python 3.11 through PEP 680, and it reads TOML without writing it ([PEP 680](https://peps.python.org/pep-0680/); [Python 3.12, tomllib](https://docs.python.org/3.12/library/tomllib.html)).
Provsnap supports Python 3.12 to 3.15 ([ADR 0007](0007-supported-platforms-and-python-versions.md)), so `tomllib` is always present.

TOML does not settle everything.
It still lets a person write `release = 37` when `"37"` was meant, because an unquoted number is an integer.
Choosing a format answers only part of the question for provsnap; the rest is what provsnap does with a value of the wrong type.

## Decision Drivers

- No new dependency to parse a recipe.
- A value's type follows from its text by fixed syntax, never from a guess based on what the text looks like.
- A native date type, so that an `as_of` date is read as a date by every parser.
- Easy to write and review by hand, with comments.
- A wrong type or a misspelled field is reported, never silently accepted.
- Familiar to the people who will write recipes: Python and research-software users.
- Provsnap only reads recipes, so no writer is required.

## Prior Art and Market

Data and workflow tools use four families of formats for their recipe or configuration files.

| Tool | File | Format | What its documentation says that bears on this decision |
| --- | --- | --- | --- |
| Python packaging | `pyproject.toml` | TOML | PEP 518 chose TOML as "human-usable (unlike JSON)", "flexible enough (unlike `configparser`)", and "not overly complex (unlike YAML)"; PEP 621 puts project metadata in the same file ([PEP 518](https://peps.python.org/pep-0518/); [PEP 621](https://peps.python.org/pep-0621/)) |
| Cargo (Rust) | `Cargo.toml` | TOML | The manifest "is written in the TOML format" ([Cargo Book](https://doc.rust-lang.org/cargo/reference/manifest.html)) |
| pixi | `pixi.toml` | TOML | The workspace manifest is TOML, and pixi "supports TOML 1.1" ([pixi manifest](https://pixi.sh/latest/reference/pixi_manifest/)) |
| conda-build | `meta.yaml` | YAML with Jinja templating and line selectors | Selectors are evaluated "before the `meta.yaml` file is read"; unquoted versions are floats ([conda-build](https://docs.conda.io/projects/conda-build/en/stable/resources/define-metadata.html)) |
| rattler-build | `recipe.yaml` | YAML with Jinja interpolation | A JSON Schema of the recipe "is used for validation and editor integration" ([rattler-build recipe file](https://rattler.build/latest/reference/recipe_file/)) |
| Snakemake | `Snakefile` and a configuration file | A Python-based grammar; configuration in JSON or YAML | Non-terminals of the Snakefile grammar "map to their Python equivalents"; the configuration "is provided as a JSON or YAML file" and can be validated with JSON Schema ([Snakefiles](https://snakemake.readthedocs.io/en/stable/snakefiles/writing_snakefiles.html); [configuration](https://snakemake.readthedocs.io/en/stable/snakefiles/configuration.html)) |
| Nextflow | `nextflow.config` and a parameters file | A Groovy-based language; parameters in YAML or JSON | A configuration option's value "can be an arbitrary expression"; parameters go in "YAML or JSON files with `-params-file`" ([configuration](https://www.nextflow.io/docs/latest/config.html); [command line](https://www.nextflow.io/docs/latest/cli.html); [overview](https://www.nextflow.io/docs/latest/overview.html)) |
| DVC (Data Version Control) | `dvc.yaml`, `dvc.lock` | YAML | Pipelines are configured "in one or more `dvc.yaml` files" ([DVC documentation](https://dvc.org/doc/user-guide/project-structure/dvcyaml-files)) |
| Frictionless Data Package | `datapackage.json` | JSON | The descriptor holds "metadata and schemas for this data package" ([Data Package](https://datapackage.org/standard/data-package/)) |

The table shows three patterns.
First, the Python packaging and Rust ecosystems settled on TOML for hand-written declarative files, and the people who will write provsnap recipes already write `pyproject.toml`; some also write `pixi.toml`.
Second, the workflow tools (Snakemake, Nextflow) and the `conda` package builder (conda-build) chose formats that run code or templates.
Such formats suit a workflow or a build that must compute, and a recipe written in one is only known after it runs.
A provsnap recipe is an input to the snapshot ID, so we want its meaning fixed by its text.
Third, tools that keep YAML or JSON add a schema to catch mistakes: rattler-build ships a JSON Schema, and Snakemake validates configuration with JSON Schema.
Provsnap catches the same mistakes through its strict recipe model ([ADR 0010](0010-pydantic-strict-frozen-json-native-lock-fields.md)).

Researchers and companies who evaluate provsnap will compare a recipe with the files in the table.
A recipe that reads like `pyproject.toml` asks the least of them.

## Considered Options

1. TOML, read with `tomllib`, with native dates and strict validation (chosen).
2. YAML.
3. JSON.
4. A Python file, or a Python-based language.

We formally evaluated no other format when we made this decision: TOML met the three criteria, and any alternative would have had to meet the same three.
This record weighs the options above against those criteria and against the drivers.

## Decision Outcome

Chosen option: TOML, read with `tomllib`, with native dates and strict validation.
It is the only option that meets all three criteria at once without running the recipe as code: the standard library parses it, it has a native date type, and it never guesses a value's type.
YAML guesses types from text, and what it guesses depends on the parser; JSON has no date type and no comments; a Python file must be run to be read.

### Rules

- Recipes are TOML files, parsed with the standard library's `tomllib`.
  The version of TOML and the limits that a recipe must respect are set by [ADR 0015](0015-toml-1-0-with-fixed-limits.md).
- Dates use TOML's native date type, written unquoted, as in `as_of = 2026-11-25`, which `tomllib` reads as a `datetime.date`.
- No value is coerced.
  The recipe schema declares the type of each field, and validation is strict, as [ADR 0010](0010-pydantic-strict-frozen-json-native-lock-fields.md) sets out.
  `release = "37"` is a string, and an unquoted `release = 37`, which TOML reads as an integer, is rejected with a message that says why.
- Unknown keys are errors, so a misspelled field is reported instead of ignored.

Strict validation and the rejection of unknown keys are what pydantic calls strict mode and `extra="forbid"`.
By default pydantic "will attempt to coerce values to the desired type when possible", converting the string `'123'` to the integer `123`, and in strict mode it "will instead error if the data is not of the correct type" ([pydantic, Strict Mode](https://docs.pydantic.dev/latest/concepts/strict_mode/)).
Setting `extra` to `'forbid'` means that "providing extra data is not permitted" ([pydantic, Models](https://docs.pydantic.dev/latest/concepts/models/#extra-data)).

### Consequences

- Good: parsing adds no dependency.
  `tomllib` has been in the standard library since Python 3.11, below provsnap's 3.12 floor ([ADR 0007](0007-supported-platforms-and-python-versions.md)).
- Good: an `as_of` date cannot be misread as a string, or as the subtraction 2026 − 11 − 25.
- Good: a recipe looks like `pyproject.toml`, which Python users already know.
- Neutral: the standard library has no TOML writer.
  That does not matter, because provsnap never writes a recipe.
- Bad: strict reading makes recipes slightly more verbose, since identifiers must be quoted.
  The error for an unquoted one says why it was rejected.
- Risk: `tomllib` is not one fixed parser.
  Under Python 3.15 it reads TOML 1.1.0 ([Python 3.15, tomllib](https://docs.python.org/3.15/library/tomllib.html)), and some of its limits depend on the interpreter.
  [ADR 0015](0015-toml-1-0-with-fixed-limits.md) fixes the TOML version and the limits so that a recipe has one outcome on every supported interpreter.
- Risk: people who write `pixi.toml` may use TOML 1.1 forms that pixi accepts ([pixi manifest](https://pixi.sh/latest/reference/pixi_manifest/)) and that a recipe rejects.
  We would notice through issues that report a rejected multiline inline table; the error names the form that was rejected.

### Confirmation

- `src/provsnap/_core/recipe.py` reads a recipe through `read_toml` in `src/provsnap/_core/toml_text.py`, which hands the text to `tomllib`, and checks it against the recipe model.
- `tests/unit/core/test_recipe.py` checks that a recipe is TOML text, that it follows the recipe model, and that a recipe with an unquoted `release = 37` is rejected.
- The recipe model's strict configuration is covered by the model tests that [ADR 0010](0010-pydantic-strict-frozen-json-native-lock-fields.md) names.

## Pros and Cons of the Options

### TOML, Read with `tomllib`, with Native Dates and Strict Validation

A TOML file, parsed by the standard library, checked against a strict model.

- Good, because the standard library parses it, so no dependency is added ([PEP 680](https://peps.python.org/pep-0680/)).
- Good, because a value's type follows from its syntax, and a local date is a native type that `tomllib` reads as `datetime.date` ([TOML v1.0.0](https://toml.io/en/v1.0.0); [Python 3.12, tomllib](https://docs.python.org/3.12/library/tomllib.html)).
- Good, because it allows comments and is the format of `pyproject.toml`, `Cargo.toml`, and `pixi.toml`.
- Good, because strict validation turns the one mistake TOML allows, an unquoted identifier, into a clear error.
- Bad, because the standard library cannot write TOML, which would matter if provsnap ever generated recipes.
- Bad, because `tomllib` changes with the interpreter, which [ADR 0015](0015-toml-1-0-with-fixed-limits.md) has to contain.

### YAML

A YAML file read with a YAML library such as PyYAML.

- Good, because conda-build, rattler-build, Snakemake configuration, and DVC use it ([conda-build](https://docs.conda.io/projects/conda-build/en/stable/resources/define-metadata.html); [rattler-build recipe file](https://rattler.build/latest/reference/recipe_file/); [Snakemake configuration](https://snakemake.readthedocs.io/en/stable/snakefiles/configuration.html); [DVC documentation](https://dvc.org/doc/user-guide/project-structure/dvcyaml-files)), so researchers who use those tools already write it.
- Bad, because it needs a dependency: the standard library has no YAML parser ([PEP 518](https://peps.python.org/pep-0518/), table of formats).
- Bad, because unquoted values are typed by pattern matching, and the patterns differ between YAML 1.1 and YAML 1.2, so `NO`, `9.3`, `37`, and `2026-11-25` can each load as something other than the value the author meant ([YAML 1.1 boolean type](https://yaml.org/type/bool.html); [YAML 1.2.2](https://yaml.org/spec/1.2.2/); [StrictYAML](https://hitchdev.com/strictyaml/why/implicit-typing-removed/)).
- Bad, because the specification is large ("86 pages if printed on letter-sized paper"), and a full loader can be unsafe by default ([PEP 518](https://peps.python.org/pep-0518/)).
- Neutral, because a restricted parser such as StrictYAML removes implicit typing, at the price of another dependency and a dialect that other YAML tools do not share.

### JSON

A JSON file read with the standard library's `json` module.

- Good, because the standard library parses it, and the lock itself is JSON.
- Bad, because it has no date type, so `as_of` would be a string whose meaning only the schema gives ([RFC 8259](https://www.rfc-editor.org/rfc/rfc8259)).
- Bad, because it has no comments and is verbose to write by hand ([PEP 518](https://peps.python.org/pep-0518/)).

### A Python File, or a Python-Based Language

A recipe written as Python code, or in a language whose expressions are Python, as a Snakefile's are ([Snakemake](https://snakemake.readthedocs.io/en/stable/snakefiles/writing_snakefiles.html)).

- Good, because it has every type and needs no parser.
- Bad, because reading a recipe would mean running it, so its meaning could depend on the environment, the clock, or the network, and reading an untrusted recipe would run untrusted code.
- Bad, because a recipe is an input to the snapshot ID, and a program's output is harder to review and to normalize than a declarative file.

## Open Questions and Further Research

- Should provsnap publish a JSON Schema of the recipe model, as rattler-build does for `recipe.yaml` ([rattler-build](https://rattler.build/latest/reference/recipe_file/)), so that editors can validate a recipe as it is typed?
  It would catch unquoted identifiers before a run, at the price of a second statement of the model that must not drift from the code.
  We would find out by generating one from the model and testing it against the recipe test cases.
  (research priority: medium)
- How do researchers who write recipes react to the strict rules, especially to quoting release identifiers and to the rejection of unknown keys?
  A short user study with a few labs, asking them to write a recipe for a dataset they know, would show whether the error messages are enough.
  (research priority: medium)
- Will a later version of provsnap need to write recipes, for example to turn a lock back into a recipe?
  That version would need a TOML writer such as `tomli-w`, which the `tomllib` documentation names ([Python 3.12, tomllib](https://docs.python.org/3.12/library/tomllib.html)), and a record on that dependency.
  (research priority: low)
- How often do YAML typing errors of the kind described above occur in published bioinformatics configurations?
  A survey of public `conda` recipes and Snakemake configurations would quantify the risk we avoid, which matters mainly for how we explain the choice.
  (research priority: low)

## Related Decisions

- [ADR 0015](0015-toml-1-0-with-fixed-limits.md): fixes the TOML version of a recipe and the limits on its text.
- [ADR 0010](0010-pydantic-strict-frozen-json-native-lock-fields.md): the strict, frozen models that validate a recipe.
- [ADR 0007](0007-supported-platforms-and-python-versions.md): the Python 3.12 floor that guarantees `tomllib`.
- [ADR 0013](0013-exit-codes-and-error-model.md): the exit code for a rejected recipe.
- [ADR 0024](0024-selection-recorded-in-the-lock.md): how the recipe's selection is recorded in the lock.

## References

1. [TOML v1.0.0](https://toml.io/en/v1.0.0).
   Tom Preston-Werner, Pradyun Gedam, et al., version 1.0.0, 2021-01-11.
   Accessed 2026-11-28.
2. [PEP 680: tomllib: Support for Parsing TOML in the Standard Library](https://peps.python.org/pep-0680/).
   Taneli Hukkinen and Shantanu Jain, Final, Python 3.11.
   Accessed 2026-11-28.
3. [PEP 518: Specifying Minimum Build System Requirements for Python Projects](https://peps.python.org/pep-0518/).
   Brett Cannon, Nathaniel J.
   Smith, Donald Stufft, Final, 2016.
   Accessed 2026-11-28.
4. [PEP 621: Storing project metadata in pyproject.toml](https://peps.python.org/pep-0621/).
   Brett Cannon et al., Final, 2020.
   Accessed 2026-11-28.
5. [tomllib: Parse TOML files (Python 3.12)](https://docs.python.org/3.12/library/tomllib.html).
   Python Software Foundation.
   Accessed 2026-11-28.
6. [tomllib: Parse TOML files (Python 3.15)](https://docs.python.org/3.15/library/tomllib.html).
   Python Software Foundation.
   Accessed 2026-11-28.
7. [Boolean Language-Independent Type for YAML Version 1.1](https://yaml.org/type/bool.html).
   Oren Ben-Kiki, Clark Evans, Brian Ingerson, working draft 2005-01-18.
   Accessed 2026-11-28.
8. [Timestamp Language-Independent Type for YAML Version 1.1](https://yaml.org/type/timestamp.html).
   Oren Ben-Kiki, Clark Evans, Brian Ingerson, working draft 2005-01-18.
   Accessed 2026-11-28.
9. [YAML Ain't Markup Language version 1.2, revision 1.2.2](https://yaml.org/spec/1.2.2/).
   YAML Language Development Team, 2021-10-01.
   Accessed 2026-11-28.
10. [PyYAML](https://pyyaml.org/wiki/PyYAML).
    PyYAML project.
    Accessed 2026-11-28.
11. [The Norway Problem: why StrictYAML refuses to do implicit typing](https://hitchdev.com/strictyaml/why/implicit-typing-removed/).
    Colm O'Connor, StrictYAML documentation.
    Accessed 2026-11-28.
12. [RFC 8259: The JavaScript Object Notation (JSON) Data Interchange Format](https://www.rfc-editor.org/rfc/rfc8259).
    T.
    Bray, Ed., IETF, December 2017.
    Accessed 2026-11-28.
13. [The Manifest Format](https://doc.rust-lang.org/cargo/reference/manifest.html).
    The Rust Project, The Cargo Book.
    Accessed 2026-11-28.
14. [Pixi Manifest](https://pixi.sh/latest/reference/pixi_manifest/).
    prefix.dev.
    Accessed 2026-11-28.
15. [Defining metadata (meta.yaml)](https://docs.conda.io/projects/conda-build/en/stable/resources/define-metadata.html).
    conda-build documentation.
    Accessed 2026-11-28.
16. [Recipe file reference](https://rattler.build/latest/reference/recipe_file/).
    rattler-build documentation, prefix.dev.
    Accessed 2026-11-28.
17. [Snakefiles and Rules](https://snakemake.readthedocs.io/en/stable/snakefiles/writing_snakefiles.html).
    Snakemake 9.27.2 documentation.
    Accessed 2026-11-28.
18. [Configuration](https://snakemake.readthedocs.io/en/stable/snakefiles/configuration.html).
    Snakemake 9.27.2 documentation.
    Accessed 2026-11-28.
19. [Configuration](https://www.nextflow.io/docs/latest/config.html).
    Nextflow documentation.
    Accessed 2026-11-28.
20. [Command line](https://www.nextflow.io/docs/latest/cli.html).
    Nextflow documentation.
    Accessed 2026-11-28.
21. [Overview](https://www.nextflow.io/docs/latest/overview.html).
    Nextflow documentation.
    Accessed 2026-11-28.
22. [dvc.yaml](https://dvc.org/doc/user-guide/project-structure/dvcyaml-files).
    DVC documentation.
    Accessed 2026-11-28.
23. [Data Package](https://datapackage.org/standard/data-package/).
    Data Package Standard v2, Open Knowledge Foundation.
    Accessed 2026-11-28.
24. [Strict Mode](https://docs.pydantic.dev/latest/concepts/strict_mode/).
    Pydantic documentation.
    Accessed 2026-11-28.
25. [Models: Extra data](https://docs.pydantic.dev/latest/concepts/models/#extra-data).
    Pydantic documentation.
    Accessed 2026-11-28.
