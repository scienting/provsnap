# ADR 0050: Grammar and Spelling Checked with Harper

## Status

Accepted

## Date

2026-11-29

## Decision in Brief

`pixi run grammar` runs Harper over every Markdown, Python, and TOML file that git tracks, and every lint fails it; it is part of `pixi run check` and of the `pre-commit` hooks.
The editor and the gate run the same `harper-ls`, Harper's language server, through the same proxy, which builds Harper's settings from `.vscode/settings.json` alone, so the two report the same lints in the same places.
That `harper-ls` is the release that `tests/_guards/harper.toml` pins, downloaded from Harper's own releases on GitHub and checked against its SHA-256 digest, since the conda-forge package stopped at 2.0.0 while Harper went on to 3.3.0.
The proxy hands Harper the comments and docstrings of a Python file, and the comment lines of a TOML file, as Markdown, so Harper checks their prose and skips their code.
It also leaves out each decision record's References, which reproduce published titles and names.
We chose Harper because it checks grammar and spelling offline, as one binary, under Apache-2.0, and gives every contributor, in the editor, exactly the lints that fail the gate.

## Context and Problem Statement

Scientists, companies, and reviewers read our documentation, our specification, and our code.
A typo or a broken sentence in a normative rule costs a reader's trust, and in a specification it can change a meaning.
Our docstrings are part of the published API reference ([ADR 0048](0048-docs-toolchain.md)), so they meet the same bar as the docs.

One checker that could hold the text to that bar is Harper, an offline grammar and spelling checker written in Rust and licensed under Apache-2.0.
Its [homepage](https://writewithharper.com/) says "Every check happens locally.
No cloud round-trips, no telemetry, no LLM in the loop", and its [repository](https://github.com/Automattic/harper) describes it as an "Offline, privacy-first grammar checker".
Its [homepage](https://writewithharper.com/) says it supports English only, in five dialects, and its American dialect follows our US English rule.

Harper ships a command-line linter, `harper-cli`, and a language server, `harper-ls`, which editors such as VS Code use.
Its [releases](https://github.com/Automattic/harper/releases) came about once a week in late 2026, from [3.0.0](https://github.com/Automattic/harper/releases/tag/v3.0.0) on 2026-10-27 to 3.3.0 on 2026-11-18.
Each release publishes both programs as ready-built archives for Linux, macOS, and Windows, with static builds for Linux, and GitHub's [description of the release](https://api.github.com/repos/Automattic/harper/releases/tags/v3.3.0) gives each archive's SHA-256 digest.
The [conda-forge package](https://github.com/conda-forge/harper-feedstock) stopped at 2.0.0, [released on 2026-04-08](https://github.com/Automattic/harper/releases/tag/v2.0.0).
On 2026-11-29, its [pull requests](https://github.com/conda-forge/harper-feedstock/pulls) to update it to 2.1.0, 2.2.0, 2.2.1, and 2.3.1, opened by a bot in April and May, and to 2.10.0, opened in September, were still open.
Other packages lag too: a NixOS 26.05 workstation had 2.3.0 that day, while the NixOS [unstable channel](https://github.com/NixOS/nixpkgs/blob/nixos-unstable/pkgs/by-name/ha/harper/package.nix) had 3.3.0.
[PyPI](https://pypi.org/project/harper-cli/) has only a wrapper of `harper-cli` that someone outside Harper's project maintains, and `cargo install` builds Harper from source, with a Rust toolchain.
The [`harper-cli` README](https://github.com/Automattic/harper/blob/v2.0.0/harper-cli/README.md) calls it "a small, experimental frontend for Harper" for uses "like in continuous integration".

Harper checks a Markdown file whole, except its code, and the comments and docstrings of a Python file.
Harper reads the comments and docstrings of a Python file as plain text.
It spells out the code inside backticks, ends a sentence at each dot of a dotted name such as `rcsb.files`, and reads a Google-style entry such as `root: The repository root.` as a sentence that starts in lowercase.
In a TOML file it also checks the values, which include the commands of our tasks.

`harper-cli` has no configuration file.
The language server reads its settings from the editor, which for VS Code is `.vscode/settings.json`.
The [`harper-ls` documentation](https://writewithharper.com/docs/integrations/language-server) lists the keys `userDictPath`, `workspaceDictPath`, `fileDictPath`, `linters` ("All linters are of boolean type"), `dialect`, `maxFileLength`, `excludePatterns`, and `diagnosticSeverity`.
[VS Code](https://code.visualstudio.com/docs/configure/settings) stores workspace settings in a `.vscode` folder "at the root of the project", which "makes it easy to share settings with others in a version-controlled" project.

Harper's VS Code extension carries its own `harper-ls`, which on 2026-11-29 is 3.3.0 and which changes whenever the extension updates, so on its own the editor need not run the gate's Harper.
Its `harper.path` setting names another `harper-ls` to run instead, which the extension starts in the workspace folder.
On 2026-11-29 we probed two versions of `harper-ls`: the gate's 2.0.0 and the extension's 3.3.0.
Both read Python comments and docstrings as plain text, so pinning the version alone would leave the editor flagging the code in them: 55 lints in `tests/_guards/purity.py`, where the gate found 1.
`harper-ls` picks its parser by the language identifier that the client sends, receives a document's whole text on each change, and asks the client for its settings before it checks each document.
Both versions stopped answering when about 200 documents were opened at once.

Over our tree, Harper 3.3.0 raised 50 lints that 2.0.0 did not.
A new rule, `NumericRangeEnDash`, raised 27 of them: 22 on the names of standards, such as "JSON Schema 2020-12", and on dates, such as "2028-10", and 5 on real ranges, such as "0-9" in a character class.
`CriteriaPhenomena` and `PassedPast` raised 5 more, each on a correct sentence, such as "the 0.1 criterion" and "tests passed", and we fixed the other 18 by rewording.
Each of the 17 rules that we had turned off on 2.0.0 still flagged correct sentences on 3.3.0.

## Decision Drivers

- Spelling and grammar errors must fail the gate in every file that holds prose: Markdown, docstrings, and comments.
- The checker must run offline and send no text anywhere.
- The editor must show exactly the lints that fail the gate, in the same places, so a contributor sees each one before the gate does and none that the gate ignores.
- One configuration must serve both, in one reviewed file.
- The checker must not misread code as prose.
- Its license must allow use beside an Apache-2.0 project.
- Every contributor and CI must run the same release, checked before it runs, and a new release must reach them when we choose, without waiting on a packager.

## Prior Art and Market

Docs-as-code projects check prose the way they check code.
Write the Docs describes [docs as code](https://www.writethedocs.org/guide/docs-as-code/) as "writing documentation with the same tools as code", including "Automated Tests", and its [testing guide](https://www.writethedocs.org/guide/tools/testing/) recommends linters "for enforcing a style guide".

[Vale](https://vale.sh/) is one such linter, used by the organizations named below.
It is "Written in Go", MIT-licensed, configured in `.vale.ini`, and "runs offline".
Its [documentation](https://vale.sh/docs) says it "focuses (primarily) on the style of writing rather than its grammatical correctness" and "doesn't offer any of its own advice".
Its style and usage rules come from [packages](https://github.com/vale-cli/packages/blob/master/library.json) such as Google, Microsoft, Red Hat, write-good, and proselint, installed with `vale sync`.
Its built-in `Vale` style does check spelling, with "a custom, open-source dictionary for American English".
[GitLab](https://docs.gitlab.com/development/documentation/testing/vale/) runs custom Vale rules "in build pipelines, where error-level rules are enforced", [Grafana Labs](https://grafana.com/docs/writers-toolkit/review/lint-prose/) runs Vale in CI for some repositories, and [the docs team behind `datadog-vale`](https://github.com/DataDog/datadog-vale) maintains its own Vale style.

Where Vale focuses on style, [LanguageTool](https://github.com/languagetool-org/languagetool) is a grammar checker for English and more than 20 other languages, "freely available under the LGPL 2.1 or later".
Its [local HTTP server](https://dev.languagetool.org/http-server) is a Java program (`java -cp languagetool-server.jar ...`), and it gives "a basic LanguageTool server without AI-based rules", which "are only available in the cloud".
Its [n-gram data](https://dev.languagetool.org/finding-errors-using-n-gram-data), used for commonly confused words, is a separate download of about 8 GB.
Its [public API](https://dev.languagetool.org/public-http-api) asks users not to "send automated requests".
[Harper's README](https://github.com/Automattic/harper), a competitor's view, says LanguageTool needs "gigabytes of RAM to spare".

A spelling-only tool, [`codespell`](https://github.com/codespell-project/codespell), "does not check for word membership in a complete dictionary, but instead looks for a set of common misspellings", so it misses unknown misspellings and rarely flags technical terms.
Two other tools, [proselint](https://github.com/amperser/proselint) and [write-good](https://github.com/btford/write-good), check style and usage, such as clichés, passive voice, and weasel words, not grammar; write-good's last npm release, 1.0.8, was [published on 2021-02-16](https://registry.npmjs.org/write-good).

| Tool | Checks | Runs | License |
| --- | --- | --- | --- |
| Harper (ours) | Grammar and spelling, English only | Offline, one Rust binary | Apache-2.0 |
| Vale | Style and usage from packages; a built-in spelling check | Offline, one Go binary | MIT |
| LanguageTool | Grammar and spelling, many languages | Local Java server, or cloud for AI rules | LGPL-2.1-or-later |
| `codespell` | A list of common misspellings | Offline, Python | GPL-2.0-only |
| proselint, write-good | Style and usage | Offline | BSD-3-Clause (proselint), MIT (write-good) |

A reader of a specification wants its rules to read clearly, and a company evaluating provsnap may read the documentation as evidence of how carefully the software is built.
An offline checker means that no unpublished text leaves the machine of a contributor from a company with confidentiality rules.

## Considered Options

For how the editor and the gate run a checker:

1. Harper through one proxy, which the editor and the gate both run (chosen).
2. Harper through `harper-cli` in the gate, with a driver that rewrites Python and TOML files, and the editor running Harper as it is.
3. The editor running the gate's `harper-ls` as it is, with no proxy.
4. Vale, `codespell`, or LanguageTool.
5. Running Harper on Python files as the editor does.
6. Checking only Markdown.

For where Harper comes from:

7. Harper's own release archives, pinned by version and digest, with `HARPER_LS` to run another `harper-ls` (chosen).
8. Harper from conda-forge, pinned in pixi.
9. Any Harper language server on the `PATH`.
10. Harper built from source with Cargo.

## Decision Outcome

We chose Harper through one proxy, from Harper's own release archives, pinned by version and digest.
Harper checks grammar and spelling offline, as one binary under Apache-2.0; the editor and the gate run one pinned release of it with one configuration, from `.vscode/settings.json`, through one proxy; and the proxy keeps Harper from reading code as prose.
We take Harper from its own releases because the conda-forge package stopped at 2.0.0, and Harper's maintainers maintain only the latest release.

### Rules

- `pixi run grammar` runs Harper over every Markdown, Python, and TOML file that git tracks, and every lint fails it.
  It is part of `pixi run check` and of the `pre-commit` hooks.
- `tests/_guards/harper.toml` pins one release of Harper: its version, and for each platform in `pixi.toml`, the SHA-256 digests of its `harper-ls` archive and of the server inside it.
  The editor and the gate both run that `harper-ls`.
  On first use, `tests/_guards/harper_release.py` downloads the archive from Harper's releases on GitHub.
  It refuses the archive unless both digests match, and it keeps the server in the user's cache, where every clone finds it.
  That is `~/.cache/provsnap/harper-ls` on Linux, or the same folder under `XDG_CACHE_HOME` when that is set, and `~/Library/Caches/provsnap/harper-ls` on macOS.
  Each run checks the cached server's digest before it starts the server, and downloads the archive again when the server has changed.
  On Linux it takes the static build, which runs on any distribution, NixOS included.
- `pixi run harper-update` pins the latest release, or a version that it is given.
  It checks each archive against the digest that GitHub publishes for it, and records the digest of the server inside.
  Moving to a new release is a change of its own, which fixes the lints that the release raises.
- `HARPER_LS` names another `harper-ls` to run instead, to try a release before we pin it or to run on a platform with no pinned build.
  When its version is not the pinned one, the gate prints a warning, and the proxy writes one to the editor's output for Harper.
- A proxy, `tests/_guards/harper_proxy.py`, stands between a client and `harper-ls`.
  `.vscode/settings.json` sets `harper.path` to `.vscode/harper-ls`, which runs the proxy with `pixi run harper-server`.
  The gate starts the proxy itself, one for each processor up to eight, and hands each one file at a time.
- The proxy builds Harper's settings from `.vscode/settings.json` alone, never from a contributor's own settings, so the editor and the gate apply the same dialect, rules, dictionary, and exclusions.
  The gate refuses a `harper.path` other than `.vscode/harper-ls`, a user or file dictionary in the settings, and an exclusion pattern that does not start with `**/`, since Harper matches each pattern against a file's absolute path.
  It also refuses a Python file that does not parse, and a file whose text for Harper is longer than `maxFileLength`, which Harper would skip.
- The proxy hands Harper no prose for a document that the gate never checks: a file outside the repository or one that git ignores, a file that is not Markdown, Python, or TOML, an unsaved buffer, or a commit message.
  A file that git does not track yet, but does not ignore, is checked in the editor, since the gate checks it once it is tracked.
- Only the workspace dictionary, `.harper-dictionary.txt`, applies; a contributor's own dictionaries never do.
  It holds the proper names, acronyms, and technical terms that appear in prose, including a name's possessive when the text uses it.
  Code never goes in the dictionary; it goes in backticks.
  The proxy drops the code actions that would hide a lint from the editor alone: ignoring it, and adding a word to the user or file dictionary.
- The proxy hands Harper each Python file's comments and docstrings, attribute docstrings included, as the Markdown they are, on their original lines.
  Each Google-style entry becomes a list item that starts with its name in backticks, and doctests are left out.
  Harper then skips their code as it does in the docs.
  For a TOML file, the proxy hands Harper the comment lines only.
  It maps each lint back to the file's own line and column, and each position in a client's request forward.
- Every rule is on, except those that misread correct technical English, each with its reason in `.vscode/settings.json`:
    - `ExpandArgument`, because `Args` is the name of a Google-style docstring section;
    - `ExpandControl` and `ExpandMemoryShorthands`, because `Ctrl-C`, `MiB`, and `KiB` are standard names;
    - `CriteriaPhenomena`, `Everyone`, `ItsContraction`, `MassNouns`, `MissingPreposition`, `MissingTo`, `Nobody`, `OneOfTheSingular`, `Overall`, `PassedPast`, `PhrasalVerbAsCompoundNoun`, `SingleBe`, `ThatThan`, `TheirToTheyre`, and `ToTwoToo`, because each flagged correct sentences in our text, such as "every one of them", "its known-answer vectors", "a leading zero", "rounds to one", "the 0.1 criterion", and "tests passed";
    - `MoreAdjective`, whose own message says that what it flags is not an error;
    - `NumericRangeEnDash`, because the names of standards, such as "JSON Schema 2020-12", "FIPS 180-4", and "IEEE 754-2019", and dates, such as "2028-10", are not ranges, though real ranges, such as "0-9", now pass too.
- `CHANGELOG.md`, `LICENSE`, and `.harper-dictionary.txt` are excluded.
- In each decision record, `docs/adr/NNNN-*.md`, the proxy leaves out the References section.
  It hands Harper a copy of the record in which every line after the `## References` heading is blank, line for line, so lint positions elsewhere stay exact.
  References reproduce published titles in their own spelling, some of it British, and authors' names, which are not our prose and which we may not respell.
  Checking them would fill the dictionary with names used once, and a UK-spelled title could not be accepted without accepting UK spelling everywhere.
  When we chose this, Harper 2.0.0 offered no way to ignore part of a Markdown file.
- A VS Code task, `grammar` in `.vscode/tasks.json`, runs the gate and lists its lints in the Problems panel.

### Consequences

- Good: a spelling mistake, a sentence that starts in lowercase, a heading not in Title Case, or a sentence over 40 words fails the gate in every Markdown file, docstring, and comment.
- Good: the editor shows exactly the lints that fail the gate, in the same places, while a file is written, as warnings.
- Good: a new technical term must be added to the dictionary in the same change, which keeps the list of terms in one reviewed file.
- Good: a lint in a Python or TOML file is reported with its column.
- Good: a new release of Harper reaches the editor and the gate as soon as we pin it, with one command, rather than when a packager updates a recipe.
- Good: every contributor and CI run the same build of Harper, checked against its digest each time it starts.
- Bad: the editor starts its Harper through pixi, so a clone needs pixi and its default environment, and the launcher needs a POSIX shell, which Windows lacks ([ADR 0007](0007-supported-platforms-and-python-versions.md)).
- Bad: the first run on a machine downloads an archive of about 16 MB from GitHub, so it needs the network, and a new machine cannot run the gate while GitHub's releases are out of reach.
- Bad: the archives carry no signature, so the digest pins what GitHub served when we pinned the release, not who built it.
- Bad: each release that we pin adds about 70 MB to the user's cache, and nothing prunes it; deleting the cache's `provsnap/harper-ls` folder frees the space, and the next run downloads the pinned release again.
- Bad: the editor no longer checks commit messages or plain-text files, since the gate does not.
- Bad: the proxy relies on behavior of `harper-ls` that its documentation does not describe: the shape of its requests for settings, and the parser it picks by language identifier.
- Bad: `harper-ls` asks for its settings before each document, so the gate checks one document at a time in each proxy.
  On our workstation, the gate takes about 10 seconds with Harper 3.3.0; it took about 5 with 2.0.0, and `harper-cli` took about 4.5.
- Bad: a comment after a TOML value is not checked.
- Bad: Harper's rules are fixed, with a few on style, so it cannot encode a house style guide the way a Vale package can.
- Risk: the gate depends on Harper's rules as released, so a Harper upgrade is a change of its own, which may turn on new rules or change old ones; it now changes the editor and the gate together.
- Risk: Harper's maintainers "only actively develop and maintain the latest version of Harper" ([about Harper](https://writewithharper.com/docs/about)), so the release that we pin falls out of maintenance when the next one comes out, about weekly in late 2026.
- Risk: a program that can write the user's cache could swap the server in the moment between its check and its start.

### Confirmation

- `pixi run grammar` (`python -m _guards.grammar`) runs after `reuse` in `pixi run check`, and the `grammar` hook in `.pre-commit-config.yaml` runs it before each commit and merge commit.
- `tests/_guards/grammar.py` reads `.vscode/settings.json`, refuses settings that would let the editor check differently, writes the Markdown of Python files, TOML files, and decision records, and runs the proxy as a client.
- `tests/_guards/harper_proxy.py` translates the messages between a client and `harper-ls`, and `.vscode/harper-ls` starts it for the editor.
- `tests/_guards/harper_release.py` downloads and checks the pinned `harper-ls`, or finds the one in `HARPER_LS`.
  It also writes the pin for `pixi run harper-update`.
- `tests/unit/test_guard_grammar.py`, `tests/unit/test_guard_harper_proxy.py`, `tests/unit/test_guard_harper_release.py`, and `tests/unit/test_guard_lsp.py` hold the self-tests ([ADR 0045](0045-test-guards.md)).
  They run the real proxy in front of a fake `harper-ls`, `tests/_guards/fake_harper.py`, and check that each run of text that the Markdown copies maps back to the same text in the file, and that a record's References never reach Harper.
- `tests/_guards/harper.toml` pins Harper 3.3.0, and `pixi.toml` installs no Harper.
  The self-tests for the download serve their archives and releases from the test, so they never reach GitHub.

## Pros and Cons of the Options

### Harper Through One Proxy for the Editor and the Gate

- Good, because it checks grammar and spelling offline, as one binary, with no service and no account.
- Good, because one file configures both the editor and the gate, and one binary checks for both.
- Good, because the editor shows the lints that fail the gate, and no others.
- Good, because its Apache-2.0 license matches ours.
- Bad, because the proxy is ours to keep working as `harper-ls` changes.

### Harper Through `harper-cli`, with the Editor Running Harper as It Is

- Good, because the gate needs no client for the language server.
- Bad, because the editor flags the code in docstrings and the titles in References, and with the extension's own `harper-ls` it applies the rules of a newer Harper, none of which fail the gate.
- Bad, because `harper-cli` is, in its own words in the [`harper-cli` README](https://github.com/Automattic/harper/blob/v2.0.0/harper-cli/README.md), "experimental" and "quite feature barren", so our driver does the work of reading settings.

### The Editor Running the Gate's `harper-ls` as It Is

- Good, because the editor and the gate run one version of Harper, set by one line.
- Bad, because in a Python file the editor still flags the code in docstrings and comments, and it still checks the References of each record.

### Vale, `codespell`, or LanguageTool

- Good, because GitLab, Grafana Labs, and the team behind `datadog-vale` use Vale for their documentation, and its packages encode published style guides.
- Good, because `codespell` is simple and rarely flags technical terms.
- Good, because LanguageTool checks many languages.
- Bad, because `codespell` checks spelling only, against a list of common misspellings.
- Bad, because Vale's style and usage rules come from separate style packages, so it would need a style package written for it, or adopted, to check more than spelling.
- Bad, because LanguageTool's local checker runs as a Java server, without the AI-based rules that run only in its cloud.
- We chose Harper, which runs offline as one binary and gives every contributor, in the editor, the dialect, rules, and dictionary of the gate.

### Running Harper on Python Files as the Editor Does

- Good, because the gate would need no rewriting step.
- Bad, because Harper's readings of code in docstrings would have forced either a dictionary of identifiers or turning off its spellchecking for every file.

### Checking Only Markdown

- Good, because Harper already checks a Markdown file whole, except its code.
- Bad, because our docstrings are part of the published API reference, so they meet the same bar as the docs.

### Harper's Own Release Archives, Pinned by Version and Digest

- Good, because a new release can be pinned the day it comes out, with one command.
- Good, because every contributor and CI run the same build, checked against its digest, and the static Linux build runs on any distribution.
- Good, because `HARPER_LS` lets a contributor try a release before we pin it.
- Bad, because the download, its check, and the cache are ours to keep working.
- Bad, because the first run on a machine needs GitHub.

### Harper from Conda-Forge, Pinned in Pixi

- Good, because pixi would install, lock, and cache it like every other tool.
- Bad, because the package stopped at 2.0.0, with its update pull requests open since April 2026.
- Bad, because each update would wait on the recipe's maintainers, or on us taking over the recipe through conda-forge's review.

### Any Harper Language Server on the Path

- Good, because each contributor could install Harper as they like, from Nix, Homebrew, or `cargo`.
- Bad, because two machines may run different releases, so the gate could pass on one and fail on another, or start failing after an upgrade with no change of ours.
- Bad, because CI would need an install of its own.

### Harper Built from Source with Cargo

- Good, because it builds any release on any platform that Rust supports.
- Bad, because each machine needs a Rust toolchain and minutes to build, and the build that it makes cannot be checked against a published digest.

## Open Questions and Further Research

- Should a scheduled job tell us when Harper publishes a release newer than the pin?
  Our weekly workflow could compare `tests/_guards/harper.toml` with GitHub's latest release (research priority: low).
- The proxy relies on behavior of `harper-ls` that its documentation does not describe: it asks for its settings with an item that names no section, and it stops answering, in 2.0.0 and 3.3.0 alike, when about 200 documents are opened at once.
  A burst of 300 quick changes to one document stalls both too, whether or not the proxy is in front of it; the proxy then kills Harper when the client goes, and the editor must restart it.
  Each upgrade must confirm this behavior, and the stalls could be reported upstream (research priority: low).
- Harper's rules are fixed, with a few on style.
  Should a Vale style package, for example one that encodes our house rules on voice and wording, run beside it?
  A trial over the docs, counting useful and false lints, would answer it (research priority: low).
- We turned off 20 rules because they flagged correct sentences.
  Each could be reported upstream with an example; if fixed, the rule could be turned back on (research priority: low).

## Related Decisions

- [ADR 0043](0043-google-style-docstrings.md): the Google-style docstrings that the driver turns into list items.
- [ADR 0045](0045-test-guards.md): the guards, of which the Harper driver is one.
- [ADR 0046](0046-local-gates-as-the-source-of-truth.md): the gate that runs the grammar check.
- [ADR 0048](0048-docs-toolchain.md): the docs whose API reference is built from the docstrings.
- [ADR 0049](0049-one-sentence-per-line.md): the other rule applied to every tracked Markdown file.
- [ADR 0053](0053-commit-messages-and-changelog.md): the changelog, excluded from the check.

## References

1. [Free Grammar & Spell Checker, Private, No AI](https://writewithharper.com/).
   Automattic, Harper home page, undated.
   Accessed 2026-11-28.
2. [Harper repository](https://github.com/Automattic/harper).
   Automattic, latest release v3.3.0.
   Accessed 2026-11-28.
3. [Harper v2.0.0](https://github.com/Automattic/harper/releases/tag/v2.0.0).
   Automattic, 2026-04-08.
   Accessed 2026-11-28.
4. [harper-feedstock](https://github.com/conda-forge/harper-feedstock).
   conda-forge, harper 2.0.0.
   Accessed 2026-11-28.
5. [harper-cli README](https://github.com/Automattic/harper/blob/v2.0.0/harper-cli/README.md).
   Automattic, v2.0.0.
   Accessed 2026-11-28.
6. [Language Server](https://writewithharper.com/docs/integrations/language-server).
   Harper documentation, undated.
   Accessed 2026-11-28.
7. [User and workspace settings](https://code.visualstudio.com/docs/configure/settings).
   Microsoft, Visual Studio Code documentation.
   Accessed 2026-11-28.
8. [Docs as Code](https://www.writethedocs.org/guide/docs-as-code/).
   Write the Docs, undated.
   Accessed 2026-11-28.
9. [Testing your documentation](https://www.writethedocs.org/guide/tools/testing/).
   Write the Docs, undated.
   Accessed 2026-11-28.
10. [Vale](https://vale.sh/).
    Joseph Kato, Vale v3.29.0.
    Accessed 2026-11-28.
11. [Introduction, Vale documentation](https://vale.sh/docs).
    Joseph Kato, Vale 3.x.
    Accessed 2026-11-28.
12. [Vale package library](https://github.com/vale-cli/packages/blob/master/library.json).
    Vale project.
    Accessed 2026-11-28.
13. [Vale documentation tests](https://docs.gitlab.com/development/documentation/testing/vale/).
    GitLab, undated.
    Accessed 2026-11-28.
14. [Lint prose with the Vale linter](https://grafana.com/docs/writers-toolkit/review/lint-prose/).
    Grafana Labs, last reviewed May 28, 2024.
    Accessed 2026-11-28.
15. [datadog-vale](https://github.com/DataDog/datadog-vale).
    Datadog Documentation team.
    Accessed 2026-11-28.
16. [LanguageTool](https://github.com/languagetool-org/languagetool).
    LanguageTool, version 6.8.
    Accessed 2026-11-28.
17. [LanguageTool embedded HTTP server](https://dev.languagetool.org/http-server).
    LanguageTool, undated.
    Accessed 2026-11-28.
18. [Finding errors using n-gram data](https://dev.languagetool.org/finding-errors-using-n-gram-data).
    LanguageTool, undated.
    Accessed 2026-11-28.
19. [Public HTTP proofreading API](https://dev.languagetool.org/public-http-api).
    LanguageTool, undated.
    Accessed 2026-11-28.
20. [codespell](https://github.com/codespell-project/codespell).
    codespell project, v2.4.3.
    Accessed 2026-11-28.
21. [proselint](https://github.com/amperser/proselint).
    Jordan Suchow, Michael Pacer, and Lara A.
    Ross, v0.16.0.
    Accessed 2026-11-28.
22. [write good](https://github.com/btford/write-good).
    Brian Ford, version 1.0.8.
    Accessed 2026-11-28.
23. [What Is Harper?](https://writewithharper.com/docs/about).
    Harper documentation, undated.
    Accessed 2026-11-28.
24. [Harper v3.0.0](https://github.com/Automattic/harper/releases/tag/v3.0.0).
    Automattic, 2026-10-27.
    Accessed 2026-11-28.
25. [write-good on the npm registry](https://registry.npmjs.org/write-good).
    npm, version 1.0.8, 2021-02-16.
    Accessed 2026-11-28.
26. [Harper releases](https://github.com/Automattic/harper/releases).
    Automattic, latest v3.3.0, 2026-11-18.
    Accessed 2026-11-28.
27. [Harper v3.3.0, as the GitHub API describes it](https://api.github.com/repos/Automattic/harper/releases/tags/v3.3.0).
    GitHub, with the SHA-256 digest of each archive.
    Accessed 2026-11-29.
28. [harper-feedstock pull requests](https://github.com/conda-forge/harper-feedstock/pulls).
    conda-forge, open pull requests for 2.1.0, 2.2.0, 2.2.1, 2.3.1, and 2.10.0.
    Accessed 2026-11-29.
29. [harper package in nixpkgs, unstable channel](https://github.com/NixOS/nixpkgs/blob/nixos-unstable/pkgs/by-name/ha/harper/package.nix).
    NixOS, version 3.3.0.
    Accessed 2026-11-29.
30. [harper-cli on PyPI](https://pypi.org/project/harper-cli/).
    A wrapper of `harper-cli`, version 2.13.0, maintained outside Harper's project.
    Accessed 2026-11-29.
