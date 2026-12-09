# Fixture Data

The data of the fixture adapter, `provsnap.sources.fixture`, a built-in source that lets `lock` and `verify` run from end to end with no network.
The data were written for provsnap and hold no data from any provider.

## License

Scienting dedicates the data files in this directory, every file here except this `README.md`, to the public domain under the CC0 1.0 Universal Public Domain Dedication (`CC0-1.0`), whose text is `LICENSES/CC0-1.0.txt` at the root of the repository.
The repository's `REUSE.toml` records the same license for each of them.
This `README.md` is documentation, under the license of provsnap's code and documentation, `Apache-2.0`.
The license registry that provsnap ships cites this file in its rules for `fixture.items` and `fixture.notes`, which give every fixture record the license `CC0-1.0`.

## How the Data Are Served

The fixture's one origin is `https://fixtures.provsnap.invalid`, and each file here is served at that origin's path of the same name, such as `https://fixtures.provsnap.invalid/releases.json`.
No request to it reaches the network: the engine's in-process server answers it from this directory, through the run's one client.
So the journal, the ceilings, the store, and the retrieval manifest treat the fixture as they treat any source.
The adapter itself opens no file.

## The Files

| File | What it is | How the adapter reads it |
| --- | --- | --- |
| `releases.json` | The release listing: each release's identifier and date, and `state`, a marker of the fixture's state | `resolve` reads it, and the lock records `state` as the upstream state |
| `index-<release>.json` | One release's index: `ids`, the IDs of its items; `removed`, the IDs it no longer serves; and `items`, the `size` of its items file in bytes and the `unpacked` size of the file's content | `plan` reads the pinned release's index, and declares the items file's two sizes in its request |
| `items-<release>.jsonl.gz` | One release's items, a gzip file of JSON Lines, one item per line, with the members `id`, `name`, `first_public`, `mass`, `tags`, `revision`, and `comment` | A pinned artifact, downloaded as a file and normalized into `fixture.items` |
| `notes.json` | The current notes, one for each item of the newest release, each with the members `id`, `first_public`, and `text` | An observed response, read as an API response and normalized into `fixture.notes` |

Every JSON file is UTF-8, and every object holds exactly the members above, which the adapter checks against a strict schema.
An `id` is four characters of `a-z` and `0-9`.
A `first_public` is a year, `YYYY`; a month, `YYYY-MM`; a day, `YYYY-MM-DD`; or null, and gives the record's `_public_on` with that precision, or with the precision `unknown` when it is null.
A `mass` is in the unit `Da`, or null.

Some notes hold an escape (U+001B), a carriage return (U+000D), a bell (U+0007), a right-to-left override (U+202E), and a left-to-right isolate (U+2066).
The tables keep them unchanged, and only printing escapes them.

## The Releases

| Release | Date | Items | Removed |
| --- | --- | --- | --- |
| `2026.1` | 2026-03-02 | `a001`, `a002`, `a003`, `a004` | `a000` |
| `2026.2` | 2026-09-01 | `a001`, `a002`, `a004`, `a005` | `a000`, `a003` |

Item `a001` has a new revision in `2026.2`, so its record differs between the two releases.
The notes are for `a001`, `a002`, `a004`, and `a005`, and none is for a removed ID.
No ID such as `z999` is in any file, so a recipe that requests one finds it missing with the reason `not_found`.

An `as_of` date resolves to the newest release on or before it: from 2026-03-02 to 2026-08-31 to `2026.1`, and on 2026-09-01 to `2026.2`.
An `as_of` date before 2026-03-02, or after 2026-09-01, names no release, and a recipe with one is refused; a recipe can name a release with `release` instead.

## The Record Sets and Their Tiers

| Record set | Tier | Inputs | From | `_id` |
| --- | --- | --- | --- | --- |
| `fixture.items` | `exact` | `listed` | The pinned release's items file | `fixture.item:<id>` |
| `fixture.notes` | `forward` | `observed` | The notes | `fixture.note:<id>` |

The tier of each record set follows from the record set alone, whatever the selection, and the transform is `fixture.normalize`, version 1.
The items file of a release keeps its bytes under its own name, so a rebuild from the fixture reproduces `fixture.items` exactly.
The notes hold the current state only and are rewritten in place, so a lock detects their drift and cannot rebuild an earlier state of them.
A requested ID that the pinned release lists as removed is missing with the reason `removed`, and a requested ID that no record of either record set answers is missing with the reason `not_found`.

## A Recipe for the Fixture

A source `fixture` takes `as_of` or `release`, and a selection of `ids` or `ids_file`, and `record_sets`, which defaults to both.
With no IDs, a recipe selects every item of the release and every note.

```toml
name = "fixture-demo"
version = "1"

[[source]]
id = "fixture"
as_of = 2026-05-01

[source.select]
ids_file = "ids.txt"
record_sets = ["items", "notes"]
```

Here `ids.txt` lies beside the recipe and holds IDs separated by whitespace, such as `a001 a002 a000 z999`.
That recipe pins `2026.1`, selects `a001` and `a002`, and lists `a000` as `removed` and `z999` as `not_found`.
