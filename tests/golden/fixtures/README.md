# Golden Fixtures

The recorded inputs of the golden lock.
`../builder.py` builds the lock from them through provsnap's pure core, and `../oracle_ids.py` builds it again through the independent verifier in `tests/oracle/`.
Both must give the IDs in `../golden-ids.json`, in every test environment.
Every file here is synthetic.
Each identifier is invented and follows its source's grammar, and each value is invented: no title, date, measurement, structure, sequence, license fact, source name, or URL is taken from an upstream record or is a statement about one.
No identifier is in the range that its source has used.
The PDB IDs are extended IDs that begin `pdb_1`, which no entry has.
The PubChem compound, assay, and annotation IDs, the NCBI taxon IDs, and the ChEMBL activity IDs are numbers far above the largest that each source has assigned.
The PubChem headings are plain words, and the source and depositor names begin `Synthetic`.

## Files

| File | What it records |
| --- | --- |
| `recipe.toml` | The recipe, valid under lock-v1, with three sources. `rcsb` has an as-of pin, an ID list, a file kind, and a window. `pubchem` has four record sets and all three parts of a selection. Its two whole headings are restricted to a source, named by its display name, and to a label. Its named compounds are in an ID file and have a heading of their own. Its assays exclude a depositor, named by its DSN. `chembl` has a release pin, a window, and one query given by a query file, which excludes two `src_id` values. |
| `ids/pubchem.txt`, `queries/egfr_activities.sql` | The two side files that the recipe names. |
| `releases.json` | The releases that each source reports, which resolve its pin by "The Pin" in the lock specification (`docs/spec/lock-v1.md`). `pubchem` has none, so its pin is rolling. |
| `upstream.json` | What upstream answered. For `rcsb`, the answer for each requested ID: `returned`, `removed`, `not_found`, `after_pin`, or `omitted`. For `pubchem`, the answer for each named or linked compound, in the same words, PubChem's list of headings, each with its heading type, and its source table, each source with its DSN and display name. For each requested assay, its status, and for a returned one the DSN of its depositor, its version, and its revision. A null DSN is an assay served with no depositor. For `chembl`, the `src_id` values of the pinned release. |
| `schemas/<record set>.json` | The schema description of each record set of `rcsb` and `pubchem`. A ChEMBL query's description is its declared columns and three standard fields. No decision record fixes the columns of the `pubchem` record sets yet, so these are placeholders. |
| `records/<record set>.<n>.jsonl` | Batches of records, in any order and of any size, one JSON object per line. |
| `registry.toml` | A license registry in provsnap's registry format. Its facts are test inputs. |
| `artifacts/` | The pinned ChEMBL release file, a gzip of a tar stream, and two described coordinate files, one gzip file of a single member and one of two members. |
| `plan.json` | The planner's choices below, which both builders read, so that they make the same ones. |

## The Planner's Choices

The lock-v1 specification leaves these to the planner, which arrives in M2.
Both builders make them the same way.

- **Selection units.**
  For a source with an ID list, the units are its requested IDs, and `plan.json` names the record set that holds one record per unit: `rcsb.entries` and `pubchem.compounds`.
  A returned unit's public date is the `_public_on` and `_public_precision` of its record there.
  For `chembl`, each row of a query is a unit, and its date follows from its own columns, as "Options of the Built-in Sources" in the lock specification lays out.
  A unit that does not pass the window is not selected.
- **Records.**
  Each line of a batch is `{"unit", "keys", "record"}`.
  `unit` is the canonical ID of the unit that the record belongs to; a ChEMBL row has none.
  Every record of a unit that is not selected is dropped, in every record set: the batches hold such records, to show it.
  `keys` are the record's license keys, as "`licensing`" in the lock specification defines them.
- **The parts of a `pubchem` selection.**
  The record sets of `pubchem` do not all follow a unit, so a line names what the parts select in place of `unit`, as the `pubchem` rules of "Options of the Built-in Sources" in the lock specification lay out.
  A line of `pubchem.annotations` has `annotation`: its annotation ID, heading, heading type, and the display name of its source.
  Its license keys name the source by its DSN, and hold null for a source that the source table lacks.
  A line of `pubchem.annotation_compound_links` has `link`: an annotation ID and the compound that it links.
  A line of `pubchem.bioactivities` has `assay`: its AID.
  A line of `pubchem.compounds` has `unit`, as before.
  The planner checks each heading entry against PubChem's list of headings, and accounts for the named compounds.
  It gives the parts every annotation that upstream holds, with the license that the registry's rules give it and the compounds that its links name.
  It also gives the values by which copies of one annotation are compared: the hashed values of its record other than `_id`, and its license keys.
  The parts select the annotations, the links, and the linked compounds.
  Each part then accounts for its own IDs: the named compounds in `select.missing`, the linked compounds in the whole-heading part's `missing`, and the assays in the bioactivity part.
  A record set keeps the lines of what was selected: the selected named and linked compounds, the selected annotations and links, and the rows of each assay that was read.
  To show that each is dropped, the batches hold an annotation that a source restriction leaves out, and one that a label leaves out.
  They also hold one that links no selected named compound, a link to a compound that is not named, and a row of an excluded depositor's assay.
  One annotation's source is missing from the source table, so it has no value, and the filter that includes drops it.
- **The source filter of a ChEMBL query.**
  Each row holds its `src_id` in a declared column, which may be null.
  A row that the filter drops is not a candidate of the window, so the window counts it neither as undated nor as imprecise.
  A row with a null `src_id` has no value, so it passes the filter that excludes.
- **Source values.**
  `record` gives each value in its source form under "Schema-Declared Typing" in the lock specification: a JSON number, or text.
  A string in an `int` or `float64` column is the source's number text, such as PubChem's `"1.20"`.
  A `date32` is a date string.
- **Computed values.**
  The planner computes four kinds of value that no batch holds, as "Options of the Built-in Sources", "Source-Text Columns and Computed Values", "The Lock Document: Artifacts", and "Sequence Record Sets" in the lock specification lay out:
    - The `_id`, `_public_on`, and `_public_precision` of a ChEMBL row, from its columns.
    - The RFC 8785 text of a nested payload, for each column that `plan.json` lists under `payloads`.
    - The `content_sha256` of a described file, in the `structure.file` column, from the artifact that the column `described_files` names.
    - The sequence digest and length of a sequence record set.
- **`missing` and `excluded`.**
  These follow from `upstream.json` and the window, by "`select`" and "The Window" in the lock specification.
  `closed` follows from the pin and from the `accession` flag on `_public_on` of the unit record set, by "`closed`" in the lock specification; a ChEMBL query's date is never an accession date.
- **Record-set entries.**
  `plan.json` gives each record set's `tier`, `inputs`, and transform ID.
  Every transform is at version 1, with `params` `{}`, `seed` null, and `tools` `[]`, and every entry has `recompute` `exact` and `excluded` null: no record set is derived.
  A record set with `inputs` `listed` names its pinned artifacts in `derived_from` by `content_sha256`; one with `inputs` `observed` names none.
  `content.artifacts` lists exactly the pinned artifacts that some `derived_from` names.
  These follow "Record Sets", "The Derivation Record", and "The Lock Document: Artifacts" in the lock specification.
- **Licenses.**
  Each record's `_license` comes from the registry's rules and the record's keys, and the verdict from the licenses of all record sets, by "`licensing`" and "The Verdict" in the lock specification.
  `licensing.registry` holds the registry's version and the digest of its file's bytes.
- **`context`.**
  `plan.json` gives it, as constants, so that the whole lockfile is the same in every environment.
  Neither ID covers it, as "`context`" and "Sensitivity" in the lock specification state.

## Changing a Fixture

Any change to a fixture, to the planner's choices, or to a rule that the builders apply can change the golden IDs.
That is the point: `pixi run golden-ids` and the tests in `../test_golden_ids.py` fail on it.
Update `../golden-ids.json` only for an intended change to hashes or to the lock format, record the change in the changelog as data-affecting, and say why in the commit.
The artifacts are binary files written once, with a modification time of 0; their decoded bytes are what the lock pins.
