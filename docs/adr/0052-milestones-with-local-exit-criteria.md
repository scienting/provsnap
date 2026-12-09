# ADR 0052: Milestones with Local Exit Criteria

## Status

Accepted

## Date

2026-11-27

## Decision in Brief

We build provsnap 0.1 in twelve milestones, M0, M1, M2a, M2b, M3a, M3b, and M4 to M9, and each one is a review batch.
No milestone has a deadline: a milestone is done when its exit criterion passes.
Every exit criterion can be checked locally and objectively.
A criterion that once needed a second machine, a provider's cooperation, a long live run, or someone's judgment is restated as a command we can run.
We also split the two largest milestones and moved the record-level diff core and license tagging earlier.
Three problems in the first plan's structure drove those changes: batches too large to review line by line, a dependency that ran backward, and locks that would have lacked valid license columns.

## Context and Problem Statement

We develop provsnap 0.1 in milestones and review each milestone line by line as one batch ([ADR 0051](0051-branches-review-batches-and-merges.md)).
Our first plan had ten milestones, M0 to M9, and several problems with them:

- M2 and M3 were too large for one line-by-line review.
  M3 alone delivered the adapter protocol, its contract suite, the adapter for the RCSB Protein Data Bank (PDB), Parquet tables, `lock`, `verify`, and the CLI skeleton.
- A dependency ran backward.
  The criterion of M4 needed `sync` to report drift, and the record-level diff arrived only in M8.
- Every record must carry a license, and license tagging arrived only in M5, so locks made in M3 and M4 would have lacked valid license columns.
- Several criteria needed a second machine, a week of waiting, a provider's cooperation, or a long live run.
  Two rested on judgment: records that "check out by hand", and a newcomer who "completes the quickstart without help".

The gate runs locally ([ADR 0046](0046-local-gates-as-the-source-of-truth.md)), so it cannot check a criterion that cannot run locally.
A criterion that depends on a provider is also not repeatable: the same run against PubChem or RCSB on another day meets different data and a different load.
A heavy live run needs our approval each time it touches a provider.

The question is how to cut the work into milestones that are each small enough to review, ordered so that nothing depends on later work, and closed by criteria that a reviewer can check by running a command.

## Decision Drivers

- Each milestone is small enough for one line-by-line review.
- No milestone depends on work that arrives in a later one.
- Every lock that any milestone produces is valid under the rules that apply to it, licenses included.
- Each exit criterion is checked by a command, not by judgment, and gives the same answer on every run.
- No criterion waits on a provider being up, on a calendar, or on a second computer.
- Quality and a defensible design come before speed.
- The review of each milestone can show the evidence that its criterion passed.

## Prior Art and Market

Projects handle "when is this done" in two broad ways: by date, or by criterion.

- **Calendar-driven releases:** CPython releases once a year, "in October every year" ([PEP 602](https://peps.python.org/pep-0602/)).
  Rust "releases every six weeks, like clockwork", so a feature that misses one release waits for the next train ([The Rust book, appendix G](https://doc.rust-lang.org/book/appendix-07-nightly-rust.html)).
  In our reading, these schedules suit projects with many contributors and users who plan around a date.
- **Definition of done:** The Scrum Guide calls the Definition of Done "a formal description of the state of the Increment when it meets the quality measures required for the product".
  The guide adds that work that does not meet it "cannot be released" ([Scrum Guide 2020](https://scrumguides.org/scrum-guide.html)).
- **Stage gates:** Robert Cooper's Stage-Gate model, first in print in 1988, puts a gate before each stage: "a go/kill and resource-allocation decision point".
  Each gate is judged on "Defined outputs from the previous Stage" and on readiness criteria ([Cooper, Stage-Gate overview](https://www.stage-gate.com/blog/the-stage-gate-model-an-overview/)).
  Its gatekeepers are senior leaders who "assess the project's business value", so its gates weigh business judgment alongside readiness ([Cooper, Stage-Gate overview](https://www.stage-gate.com/blog/the-stage-gate-model-an-overview/)).
- **Release criteria in open source:** Fedora writes down "the criteria that must be met for each of our public releases (nightly composes, Beta and Final) to ship".
  The stated aim is to "Reduce the need for meetings to be held and subjective decisions made at the last minute", and the page quotes Johanna Rothman's advice to make release criteria "objective and measurable" ([Fedora release criteria](https://fedoraproject.org/wiki/Fedora_Release_Criteria)).
  Debian moves packages into testing only on criteria such as the "lack of release-critical bugs".
  Its typical release follows a freeze of "7 +/- 1 months", about two years after the previous one ([`DebianReleases`](https://wiki.debian.org/DebianReleases)).
  Debian's release page says "no release date has been set" for its next release ([Debian releases](https://www.debian.org/releases/)).
  The Linux kernel releases once it is "considered to be sufficiently stable" ([Linux kernel development process](https://www.kernel.org/doc/html/latest/process/2.Process.html)).
- **GitHub milestones:** A GitHub milestone tracks "groups of issues or pull requests" and shows a due date and "The milestone's completion percentage" of closed issues ([About milestones](https://docs.github.com/en/issues/using-labels-and-milestones-to-track-work/about-milestones)), so it measures progress by count, not by a checked criterion.

| Approach | When work counts as done | Who or what decides | Example |
| --- | --- | --- | --- |
| Calendar-driven release | on the date | the schedule | CPython, Rust |
| Definition of done | When the quality bar is met | the team | Scrum |
| Stage gate | at the gate | gatekeepers, on deliverables and judgment | Stage-Gate |
| Release criteria in open source | when every criterion holds | release team, on listed criteria | Fedora, Debian |
| Provsnap milestones | when the exit criterion passes | a local command, quoted in the review | this record |

Provsnap's milestones are closest to written release criteria, with one stricter rule: every criterion must be a local command with an objective result.
That rule follows from our local gate, and it matters to the people who would evaluate provsnap: researchers and companies who need a dataset lock they can check.
A reader can rerun the command that proved a claim such as "the same recipe gives the same snapshot ID" when the milestone that made the claim shows that command.

## Considered Options

1. Twelve milestones with local, objective exit criteria and no deadline (chosen).
2. Ten milestones with reworded criteria.
3. Reordering the adapters.
4. A dated schedule.
5. M0 ending in a tagged empty build installed from TestPyPI.

## Decision Outcome

Chosen option: twelve milestones with local, objective exit criteria and no deadline, because it is the only option that makes every batch small enough to review and removes the backward dependency and the locks without valid license columns.
It also gives every criterion a command that the local gate can run.

### Rules

- There is no deadline.
  A milestone is done when its exit criterion passes, not when a date arrives.
- The milestones, in order, are M0 (scaffold), M1 (pure core), M2a (network), M2b (store, catalog, and run journal), M3a, M3b (the RCSB PDB adapter), and M4 to M9.
- M3a holds the engine, `lock`, `verify`, tables, the CLI skeleton, the adapter contract suite, a built-in fixture adapter for local files, and license tagging with the CC0 (public-domain dedication) rule for the PDB.
- M1 contains no network code, and it includes the record-level diff core, `_core/diffing.py`.
- Every exit criterion can be checked locally and objectively:
    - "A second machine" means a fresh `$PROVSNAP_HOME`, a different Python minor version, and no network.
    - A criterion "on Linux and macOS" follows [ADR 0007](0007-supported-platforms-and-python-versions.md), which defers the macOS part.
    - A live run is one-time evidence, and we approve each one.
      The gate runs the same scenario as the live run against the local fault-injection server.
    - A check "by hand" becomes a seeded sample checked by an independent script.
- M0 is done when all three of these hold:
    - `pixi run check` passes on all four Python environments.
    - The built wheel and sdist install, and `import provsnap` works, in clean Python 3.12 and 3.15 environments.
    - The tag-driven release workflow is written and passes the `zizmor` audit, and it is never triggered before 0.1 ([ADR 0055](0055-releases-through-trusted-publishing.md)).
- Each milestone's review quotes its exit criterion and shows the command that checked it.

M4 to M9 keep their places from the first plan.
They hold the PubChem adapter, licenses, bundles, the ChEMBL adapter, export and the `diff` command, and the 0.1 release.

The first plan's criterion for M4 asked that a lock of 100,000 PubChem compounds stay under five requests a second, which is a live run of several hours against a public service.
The criterion now runs against the fault-injection server, which serves PubChem-shaped responses for 100,000 compound IDs under a fake clock.
No one-second window may exceed the limit in the run journal or in the server's log, and provsnap's rate limiter must slow when the server reports load.
A live run of 1,000 compound IDs is kept as one-time evidence that the journal shows the same.

### Consequences

- Good: each of the twelve review batches is small enough to read line by line.
- Good: the fixture adapter lets the engine be reviewed before any provider code exists, and it gives third-party adapter authors a worked example ([ADR 0031](0031-adapter-protocol-and-plugin-loading.md)).
- Good: the determinism claim is proven on fixtures before any provider can affect the result ([ADR 0029](0029-determinism-scope.md)).
- Good: no milestone waits on a provider being up, on a calendar, or on a second computer.
  Live behavior is recorded as evidence, not used as the gate.
- Good: every lock from M3a on carries license columns, because tagging and the PDB's CC0 rule arrive with the first lock ([ADR 0030](0030-license-engine.md)).
- Bad: the first plan's hour estimates no longer set when a milestone ends, so we cannot promise a date for 0.1.
- Bad: a criterion run against the fault-injection server is only as good as that server's model of the provider, and the gate does not test a behavior that the server does not model.
- Bad: twelve batches mean twelve reviews, twelve batch branches, and twelve merges into `main`.
- Risk: M4 may turn out too large for one review, since whether to split it further is still open.
  We would notice when its batch is cut and its size compared with the earlier batches.
- Risk: the fault-injection server drifts from the real provider.
  We would notice in the one-time live runs, when the journal of a live run differs from the gate's run.

### Confirmation

- `pixi run check` is the command behind the first two parts of M0's criterion.
  Its `smoke-install` task, as `pixi.toml` defines it, builds the wheel and the sdist fresh and installs them into clean Python 3.12 and 3.15 environments.
- The `zizmor` task in `pixi run check` audits `.github/workflows/`, including `release.yml`, and the release workflow starts only by hand.
- Each milestone's review quotes the criterion and the command that checked it, with the command's output.
  No automated check confirms that a later criterion is local and objective; the review of each milestone's plan checks its wording against the rules above.

## Pros and Cons of the Options

### Twelve Milestones with Local, Objective Criteria (Chosen)

Split M2 and M3, move the diff core into M1 and license tagging into M3a, and reword every criterion so that a local command checks it.

- Good, because every batch is reviewable and every criterion is a command with a repeatable result.
- Good, because the order now matches the dependencies: the diff exists before `sync` needs it, and tagging exists before the first lock.
- Bad, because live behavior rests only on one-time evidence, not on the gate.
- Neutral, because the order of the work is the same as before: the pure core, then the network and the store, then the adapters.

### Ten Milestones with Reworded Criteria

Keep M0 to M9 and only reword their criteria to be local and objective.

- Good, because it changes the plan least.
- Bad, because M2 and M3 would have stayed too large for one review.
- Bad, because the backward dependency of M4 on the diff and the locks of M3 and M4 without valid license columns would have remained.

### Reordering the Adapters

Change the order in which the RCSB PDB, PubChem, and ChEMBL adapters arrive.

- Good, because a different first adapter might exercise more of the engine early.
- Bad, because it solves none of the problems above, and the adapter order caused none of them.

### A Dated Schedule

Give each milestone a target date, as calendar-driven projects do ([PEP 602](https://peps.python.org/pep-0602/)).

- Good, because users could plan around a date.
- Bad, because a date would push a milestone to close before its criterion passes, and we put quality and a defensible design first.
- Neutral, because in our reading, calendar releases suit projects with many contributors and a release train, such as Rust's six-week train ([The Rust book, appendix G](https://doc.rust-lang.org/book/appendix-07-nightly-rust.html)), which provsnap does not have before 0.1.

### M0 Ending in a Tagged Empty Build Installed from TestPyPI

The first plan closed M0 with a tagged, empty build published to TestPyPI through trusted publishing and installed from there.

- Good, because it would have exercised the whole release path once, early.
- Bad, because there are no tags before 0.1 ([ADR 0054](0054-no-tags-before-0-1.md)), and the release workflow never runs before then.
- Bad, because publishing to an index is an action that reaches outside the project and needs our approval each time.
  We replaced that criterion with the three-part M0 criterion under Rules.

## Open Questions and Further Research

- Whether M4 should be split further, for example into the PubChem annotation path, with `sync`, the bioactivity paths ([ADR 0057](0057-pubchem-bioactivities.md)), and the optional bulk compounds path.
  The answer decides whether M4 stays within one line-by-line review.
  We would find out by drafting M4's work plan and comparing its expected size with the M1 to M3b batches (research priority: medium).
- How faithfully the fault-injection server models each provider's limits and errors, and how often the model should be checked against a live run.
  The gate's results for M2a and M4 are only as good as that model.
  We would find out by comparing the journal of each approved live run with the server's run of the same scenario, and by surveying what each provider documents about its limits (research priority: high).
- Whether the "second machine" restatement (a fresh `$PROVSNAP_HOME`, another Python minor version, and no network) catches the differences that a real second machine would, such as another filesystem, locale, or CPU architecture.
  We would find out by running the golden-lock build on a second real machine once, as evidence, and comparing the snapshot IDs (research priority: high).
- Whether milestone reviews should record their criteria in a public form, as Fedora does for its release criteria ([Fedora release criteria](https://fedoraproject.org/wiki/Fedora_Release_Criteria)), and in a machine-readable one.
  Such a record would let outside readers see what each milestone proved (research priority: low).

## Related Decisions

- [ADR 0051](0051-branches-review-batches-and-merges.md): each milestone is one review batch, frozen as `batch/mN`.
- [ADR 0046](0046-local-gates-as-the-source-of-truth.md): the local gate that must be able to check every exit criterion.
- [ADR 0007](0007-supported-platforms-and-python-versions.md): defers the macOS part of any criterion "on Linux and macOS".
- [ADR 0054](0054-no-tags-before-0-1.md): there are no tags before 0.1, so M0 cannot end in a tagged build.
- [ADR 0055](0055-releases-through-trusted-publishing.md): the release workflow that M0 writes and audits without running it.
- [ADR 0031](0031-adapter-protocol-and-plugin-loading.md): the adapter protocol that the fixture adapter of M3a implements.
- [ADR 0030](0030-license-engine.md): the license engine whose tagging arrives in M3a.
- [ADR 0057](0057-pubchem-bioactivities.md): the PubChem bioactivity paths, which add to the work of M4.

## References

1. [The 2020 Scrum Guide](https://scrumguides.org/scrum-guide.html).
   Ken Schwaber and Jeff Sutherland, November 2020.
   Accessed 2026-11-28.
2. [The Stage-Gate model: an overview](https://www.stage-gate.com/blog/the-stage-gate-model-an-overview/).
   Robert G.
   Cooper, Stage-Gate International, current article.
   Accessed 2026-11-28.
3. [Fedora release criteria](https://fedoraproject.org/wiki/Fedora_Release_Criteria).
   Fedora Project, current wiki page.
   Accessed 2026-11-28.
4. [DebianReleases](https://wiki.debian.org/DebianReleases).
   Debian Wiki, current page.
   Accessed 2026-11-28.
5. [Debian releases](https://www.debian.org/releases/).
   Debian Project, current page.
   Accessed 2026-11-28.
6. [How the development process works](https://www.kernel.org/doc/html/latest/process/2.Process.html).
   The Linux kernel documentation, latest.
   Accessed 2026-11-28.
7. [PEP 602: Annual release cycle for Python](https://peps.python.org/pep-0602/).
   Łukasz Langa, 2019-06-04.
   Accessed 2026-11-28.
8. [The Rust Programming Language, appendix G: how Rust is made and "nightly Rust"](https://doc.rust-lang.org/book/appendix-07-nightly-rust.html).
   The Rust Project, current edition.
   Accessed 2026-11-28.
9. [About milestones](https://docs.github.com/en/issues/using-labels-and-milestones-to-track-work/about-milestones).
   GitHub Docs, current page.
   Accessed 2026-11-28.
