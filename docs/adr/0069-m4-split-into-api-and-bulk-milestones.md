# ADR 0069: Milestone M4 Becomes M4a, the PubChem API Path, and M4b, the Optional Bulk Path

## Status

Accepted

## Date

2026-11-30

## Decision in Brief

We split milestone M4, the PubChem adapter, into two milestones, each its own review batch: M4a, the PubChem API path, and M4b, the optional bulk path for PubChem compounds.
Provsnap 0.1 is therefore built in thirteen milestones, not the twelve that [ADR 0052](0052-milestones-with-local-exit-criteria.md) lists, and this record amends that list.
The bounds on the bulk path's SDF parser land in M4b, with the parser.
We split M4 for the reason we split M2 and M3: the optional bulk path added, by our estimate, about 20 to 30 hours of work to M4, and each review batch should stay small enough to read line by line.

## Context and Problem Statement

[ADR 0052](0052-milestones-with-local-exit-criteria.md) builds provsnap 0.1 in twelve milestones, M0, M1, M2a, M2b, M3a, M3b, and M4 to M9, and makes each one a review batch that we read line by line ([ADR 0051](0051-branches-review-batches-and-merges.md)).
It split the first plan's M2 and M3 because each was too large for one such review.
M4 held the PubChem adapter, and the record named the risk that M4 might turn out too large as well.
Its open questions asked whether to split M4, for example into the annotation path with `sync`, the bioactivity paths, and the optional bulk compounds path.

M4 has grown since the first plan.
[ADR 0035](0035-pubchem-fetch-paths.md) added an optional bulk path for PubChem `compounds`, beside the API path.
That path reads the `Compound/CURRENT-Full/SDF` chunks that a selection touches, joined with `Compound/Extras/CID-Date.gz` for creation dates.
It checks every file against the `.md5` file that NCBI publishes beside it and hashes it with SHA-256, records the dump's `TIMESTAMP`, fails if a chunk's `Last-Modified` changes during the run, and resumes with `If-Range` and the `Last-Modified` date, because the host sends no ETag.
It applies the disk preflight of [ADR 0037](0037-store-and-catalog-consistency.md), at 25 to 110 gibibytes for a realistic selection.
A cross-path contract test must show that bulk and API locks of the same compounds give identical `compounds` roots.
Every live bulk run is a heavy download that we approve one run at a time, so the gating tests use synthetic SDF chunks served by the local fault-injection server.
By our estimate, the bulk path adds about 20 to 30 hours of work to M4.
[ADR 0057](0057-pubchem-bioactivities.md), [ADR 0058](0058-pubchem-selection-in-the-lock.md), and [ADR 0059](0059-one-source-filter-for-every-source.md) added PubChem's bioactivities, a selection in two parts, and a source filter to the same adapter.

The bulk path also brings hostile input of its own.
A streaming parser reads the SDF form of the dump, 359 chunks totaling about 109 GiB ([ADR 0035](0035-pubchem-fetch-paths.md)), and a chunk with an endless line, an oversized record, or a missing record terminator could exhaust its memory.
We have decided that the bulk SDF parser caps line length and record size, and fails each malformed record with a typed error, tested with synthetic chunks served by the fault server.

So the question this record answers is whether M4 stays one milestone, and if not, where it is cut.

## Decision Drivers

- Each milestone is small enough for one line-by-line review.
- No milestone depends on work that arrives in a later one.
- The API path, the only way to PubChem's annotations, reaches review without waiting for an optional path.
- Each milestone keeps an exit criterion that can be checked locally and objectively ([ADR 0052](0052-milestones-with-local-exit-criteria.md)).
- A control lands in the milestone that brings the code it bounds.

## Prior Art and Market

Guidance on reviewing code points the same way: smaller units of review find more.

- **Google's engineering practices** list three reasons for small changes: they are "Reviewed more quickly", "Reviewed more thoroughly", and "Less likely to introduce bugs".
  The guide adds that "the right size for a CL is one self-contained change", and that reviewers may reject a change "for the sole reason of it being too large" ([Google, Small CLs](https://google.github.io/eng-practices/review/developer/small-cls.html)).
- **A study by SmartBear of a Cisco Systems team** advises reviewing "no more than 200 to 400 lines of code (LOC) at a time" ([SmartBear, best practices for code review](https://smartbear.com/learn/code-review/best-practices-for-peer-code-review/)).
  It says that "a review of 200-400 LOC over 60 to 90 minutes should yield 70-90% defect discovery".
  It is a vendor's study of one team, so we take it as a direction, not as a number for provsnap.
- **The DORA capability on small batches** advises breaking work into "work units that can be completed independently", each in a short time ([DORA, Working in small batches](https://dora.dev/capabilities/working-in-small-batches/)).
  It adds that "Any batch of code that takes longer than a week to complete and check is too big".

| Source | Unit | Guidance |
| --- | --- | --- |
| Google's engineering practices | A change list | One self-contained change; reviewers may reject a change for its size alone |
| SmartBear, on one Cisco team | Lines reviewed in one sitting | 200 to 400 lines over 60 to 90 minutes |
| DORA | A batch of work | Completed and checked independently, in less than a week |
| Provsnap | A milestone, reviewed as one batch | Small enough to read line by line, with an exit criterion that a local command checks |

Our milestones are larger than any of these units, because each is a whole review batch; the same reasoning tells us to keep them as small as their dependencies allow.
The people who care are the researchers and companies who would rely on PubChem locks: a smaller batch is reviewed more closely, and the API path reaches them without waiting for an optional one.

## Considered Options

1. Split M4 into M4a, the PubChem API path, and M4b, the optional bulk path (chosen).
2. Keep M4 whole.
3. Split M4 more finely, as the open question of [ADR 0052](0052-milestones-with-local-exit-criteria.md) sketched: the annotation path with `sync`, the bioactivity paths, and the bulk compounds path.

## Decision Outcome

We chose option 1.
The cut follows the one seam in M4 that is already a boundary in the design: the bulk path is optional, chosen by a recipe's `fetch` option ([ADR 0035](0035-pubchem-fetch-paths.md)), and nothing on the API path depends on it.
M4a therefore depends on no later work, and M4b builds on M4a, whose API path its cross-path contract test compares against.
The API path, the only way to PubChem's annotations, reaches review without waiting for the bulk path.
The bulk path's parser of hostile input is then reviewed on its own, with the bounds that guard it.
A finer split, option 3, was not proposed when we decided; the open question of whether M4a needs one stays below.

### Rules

- Provsnap 0.1 is built in thirteen milestones, in this order: M0, M1, M2a, M2b, M3a, M3b, M4a, M4b, M5, M6, M7, M8, and M9.
  Each is one review batch.
- M4a holds the PubChem API path: `compounds` through PUG-REST, annotations through PUG-View's per-heading endpoint, the `forward` tier of those record sets ([ADR 0026](0026-as-of-tiers.md)), and `sync`.
- M4b holds the optional bulk path for `compounds` ([ADR 0035](0035-pubchem-fetch-paths.md)), with the cross-path contract test that requires bulk and API locks of the same compounds to give identical `compounds` roots.
- M4b lands the bounds of the bulk SDF parser: it caps line length and record size, and fails each malformed record with a typed error, tested with synthetic chunks that the fault server serves.
- M4a and M4b replace M4 in the list of [ADR 0052](0052-milestones-with-local-exit-criteria.md); every other rule of that record applies to them as to every milestone, and M5 to M9 keep their places.

### Consequences

- Good: each of the two PubChem batches is smaller than M4 would have been, so each can be read line by line.
- Good: the API path, the only way to PubChem's annotations, is reviewed and merged without waiting for the bulk path.
- Good: the bounds of the SDF parser arrive in the same batch as the parser, so the review of M4b sees the hostile-input code and its guard together.
- Bad: thirteen batches mean one more review, one more batch branch, and one more merge into `main` ([ADR 0051](0051-branches-review-batches-and-merges.md)).
- Bad: the claim that the bulk and API paths give one root is untested until M4b, because its contract test needs both paths.
- Neutral: the exit criterion that [ADR 0052](0052-milestones-with-local-exit-criteria.md) gives M4, a fault-server run of PubChem-shaped responses for 100,000 compound IDs under a fake clock, exercises the API path's rate limiting, and belongs to M4a.
  [ADR 0060](0060-pubchem-rate-and-throttling-status.md) rewords its sentence on PubChem's throttling status: the rate limiter holds its rate when the server reports Yellow and slows when it reports Red.
  The criterion of M4b is written with its work plan.
- Risk: M4a itself may still be too large, since it holds the annotation path, `compounds`, named compounds, the source filter, `sync`, and perhaps the bioactivity paths.
  We would notice when its work plan is drafted and its size compared with the earlier batches.

### Confirmation

- No automated check confirms the list of milestones or what each holds.
  Each milestone's review quotes its exit criterion and shows the command that checked it ([ADR 0052](0052-milestones-with-local-exit-criteria.md)), and the review of each work plan checks its scope against this record.
- The two batches are frozen as `batch/m4a` and `batch/m4b`, in that order ([ADR 0051](0051-branches-review-batches-and-merges.md)).
- The bounds of the SDF parser are checked by fault-server tests on synthetic chunks with an endless line, an oversized record, and a missing terminator.
  Each is expected to end in a typed error within a memory bound, and the tests arrive with M4b.

## Pros and Cons of the Options

### Split M4 into the API Path and the Bulk Path

M4a holds the API path and `sync`; M4b holds the optional bulk path, its cross-path test, and the bounds of its parser.

- Good, because each batch is smaller, and the cut follows a boundary that the design already has.
- Good, because the API path reaches review first, and nothing in it depends on the bulk path.
- Bad, because it adds a batch, and the cross-path test waits for the second one.

### Keep M4 Whole

The PubChem adapter, both paths, and every PubChem feature land in one batch.

- Good, because there is one review and one merge, and the cross-path test lands with both paths.
- Bad, because the batch would hold the API path, the bulk path, the SDF parser, and their tests.
  By our estimate that is 20 to 30 hours more than the first plan's M4, whose size [ADR 0052](0052-milestones-with-local-exit-criteria.md) already named as a risk for one line-by-line review.

### A Finer Split

Three or more milestones: the annotation path with `sync`, the bioactivity paths, and the bulk compounds path.

- Good, because each batch would be smaller still.
- Bad, because more batches mean more reviews and merges, and the bioactivity paths share the request ceiling and the source filter ([ADR 0059](0059-one-source-filter-for-every-source.md)) with the annotation path.
- Neutral, because the question was left open in [ADR 0052](0052-milestones-with-local-exit-criteria.md) and was not proposed when we decided; it may return once the work plan of M4a is drafted.

## Open Questions and Further Research

- Which of the two milestones holds the bioactivity paths of [ADR 0057](0057-pubchem-bioactivities.md)?
  The split was proposed before PubChem's bioactivities joined 0.1, and names neither: the per-assay path reads PUG-REST, an API, and the bioactivity file `Extras/bioactivities.tsv.gz` is a bulk download.
  The work plans of M4a and M4b should settle it (research priority: medium).
- Where does selection of assays by target, which a later draft of the lock specification brings, land among the PubChem milestones (research priority: low)?
- Does M4a need a further split once its work plan is drafted?
  A comparison of its expected size with the batches of M1 to M3b would tell us (research priority: medium).
- What is the exit criterion of M4b, given that every live bulk run needs our approval and the gate runs on synthetic chunks?
  It is written with the work plan of M4b, under the rules of [ADR 0052](0052-milestones-with-local-exit-criteria.md) (research priority: low).

## Related Decisions

- [ADR 0001](0001-record-architecture-decisions.md): a decision changes only by a new record, so this record amends the list of milestones in ADR 0052 without editing it.
- [ADR 0026](0026-as-of-tiers.md): the `forward` tier of PubChem's API record sets, which M4a builds.
- [ADR 0035](0035-pubchem-fetch-paths.md): the API and bulk paths for PubChem compounds, and the cross-path test.
- [ADR 0037](0037-store-and-catalog-consistency.md): the disk preflight that the bulk path applies.
- [ADR 0051](0051-branches-review-batches-and-merges.md): one batch branch for each milestone.
- [ADR 0052](0052-milestones-with-local-exit-criteria.md): the milestones and their exit criteria, whose list this record amends.
- [ADR 0057](0057-pubchem-bioactivities.md): the bioactivity paths, whose milestone is open.
- [ADR 0058](0058-pubchem-selection-in-the-lock.md): the PubChem selection that M4a reads.
- [ADR 0059](0059-one-source-filter-for-every-source.md): the source filter that M4a applies.
- [ADR 0060](0060-pubchem-rate-and-throttling-status.md), on PubChem's rate and throttling status: the wording of the PubChem criterion on Yellow and Red, which it moves into M4a.
- [ADR 0068](0068-strict-response-schemas-for-every-built-in-adapter.md): the strict schemas that the PubChem adapter applies in both milestones.

## References

1. [Small CLs](https://google.github.io/eng-practices/review/developer/small-cls.html).
   Google, Google Engineering Practices Documentation.
   Accessed 2026-11-30.
2. [Best Practices for Code Review](https://smartbear.com/learn/code-review/best-practices-for-peer-code-review/).
   SmartBear.
   Accessed 2026-11-30.
3. [Capabilities: Working in small batches](https://dora.dev/capabilities/working-in-small-batches/).
   DORA.
   Accessed 2026-11-30.
