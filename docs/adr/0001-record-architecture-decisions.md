# ADR 0001: Record Architecture Decisions, and When a Record Needs Approval

## Status

Accepted

## Date

2026-11-27

## Decision in Brief

We record each significant design decision of provsnap as an architecture decision record (ADR) in `docs/adr/`, written before the code it governs, in one complete format that builds on MADR 4.0 (Markdown Architectural Decision Records).
The records are numbered in dependency order after a single renumbering before the first release, and from then on each new record takes the next unused number.
A decision is never changed by editing its record: a change is a new record that supersedes the old one.
A record that writes down a decision we have already made needs no further approval, while a record that introduces or reverses a decision is accepted only once we approve it in review.
We do this because provsnap's claims rest on design choices that readers must be able to check, and a record that can be rewritten after the fact shows neither what was decided nor why the decision later changed.

## Context and Problem Statement

Provsnap claims that a lockfile records, by hash, exactly which files and records a dataset contains.
Users, reviewers, and investors need to check how that claim is built, not only that the tests pass.
The reasons behind that build need a written home: a design reason that lives only in a commit message, a discussion thread, or one person's memory is soon lost.
A later contributor cannot tell a deliberate constraint from an accident.

The record of a decision must also be stable.
A record that can be rewritten after the fact no longer shows what was decided when the code was written, or why the decision later changed.

The practice of writing such records is well established.
Michael Nygard proposed the architecture decision record in 2011 as "a short text file in a format similar to an Alexandrian pattern", kept "in the project repository".
Its records are numbered "sequentially and monotonically" and, when a decision is reversed, kept and marked "superseded" ([Nygard 2011](https://www.cognitect.com/blog/2011/11/15/documenting-architecture-decisions)).
The adr.github.io community defines an ADR as a record that "captures a single AD and its rationale", where AD stands for architecture decision, and calls the collection of a project's records its decision log ([adr.github.io](https://adr.github.io/)).

Two further questions need an answer that the common ADR guides leave to each project.
The first is when a record needs approval.
Many of our first records write down decisions that we had already made before the repository held any code (we call such a record a transcription).
Asking for a second approval of a decision already taken adds delay and no information.
A record that introduces a new decision, or reverses an old one, is different: it changes what the code must do, so it needs review before it binds.
The second is what "never edit" means for a record that is still under review and has not yet been merged.

## Decision Drivers

- A reader outside the project can check every design rule against a written reason.
- The history of each decision stays visible: what was decided, when, and what replaced it.
- The reason lives next to the code, under the same review and version control.
- Recording an already-made decision needs no separate approval step.
- A new or reversing decision cannot bind the code before we have reviewed it.
- Every record follows one complete format, so that a reader can find the context, the options, the decision, and its evidence in the same place in each.
- Records build into the published documentation and fail the same gates as any other page.

## Prior Art and Market

Decision records are common practice in software architecture, and large open-source projects run heavier proposal processes for the same purpose.
These practices differ mainly in who approves a record and whether an accepted record may change.

- **Nygard's ADR (2011):** A record has five parts, Title, Context, Decision, Status, and Consequences, and fits in "one or two pages" ([Nygard 2011](https://www.cognitect.com/blog/2011/11/15/documenting-architecture-decisions)).
  A record may be "proposed" until stakeholders agree, and a later record marks it "deprecated" or "superseded" with a reference to its replacement.
- **MADR 4.0:** Markdown Architectural Decision Records, released as 4.0.0 on 2024-09-17 ([MADR changelog](https://raw.githubusercontent.com/adr/madr/develop/CHANGELOG.md)), structures a record as Context and Problem Statement, Decision Drivers, Considered Options, Decision Outcome (with Consequences and Confirmation beneath it), Pros and Cons of the Options, and More Information, with front matter for `status`, `date`, `decision-makers`, `consulted`, and `informed` ([MADR 4.0.0 template](https://raw.githubusercontent.com/adr/madr/4.0.0/template/adr-template.md); [About MADR](https://adr.github.io/madr/)).
- **Y-statements:** Olaf Zimmermann's Y-statement puts a decision in one sentence: "In the context of … facing … we decided for … and neglected … to achieve … accepting …", with an optional "because" clause ([ADR templates](https://adr.github.io/adr-templates/); [Zimmermann 2020](https://ozimmer.ch/practices/2020/04/27/ArchitectureDecisionMaking.html)).
  The form compresses a decision and leaves out the evidence that a reader would check.
- **`adr-tools`:** Pryce's command-line tools create "a new, numbered ADR file", numbered with four digits by the script's `printf "%04d"`, and `adr new -s 9` marks record 9 as superseded by the new one ([adr-tools README](https://github.com/npryce/adr-tools); [`adr-new` script](https://raw.githubusercontent.com/npryce/adr-tools/master/src/adr-new)).
- **Python Enhancement Proposal (PEP) process:** "The final authority for PEP approval is the Steering Council", which may delegate to a PEP-Delegate.
  A PEP is "no longer substantially modified" once it reaches the Accepted, Final, Rejected, or Superseded state, and replacement is recorded with `Superseded-By` and `Replaces` headers ([PEP 1](https://peps.python.org/pep-0001/)).
- **Rust requests for comments (RFCs):** The process requires that all members of the sub-team "must sign off" before the final comment period, which "lasts ten calendar days"; after acceptance, "Only very minor changes should be submitted as amendments.
  More substantial changes should be new RFCs" ([Rust RFCs README](https://raw.githubusercontent.com/rust-lang/rfcs/master/README.md)).
- **Kubernetes Enhancement Proposals (KEPs):** A KEP moves through `provisional`, `implementable`, `implemented`, `deferred`, `rejected`, `withdrawn`, and `replaced`, names its `approvers` and `reviewers`, and needs a production readiness review "completed and approved for the KEP to move to `implementable` status" ([KEP template `kep.yaml`](https://raw.githubusercontent.com/kubernetes/enhancements/master/keps/NNNN-kep-template/kep.yaml); [KEP template](https://raw.githubusercontent.com/kubernetes/enhancements/master/keps/NNNN-kep-template/README.md)).
- **Internet Engineering Task Force (IETF) RFCs:** "Once an RFC is published, it is never changed"; a later RFC can obsolete it or update parts of it, and verified errata are linked rather than merged ([IETF, About RFCs](https://www.ietf.org/process/rfcs/); [RFC Editor, Errata](https://www.rfc-editor.org/errata-definitions)).
  The header fields `Obsoletes:` and `Updates:` record the link ([RFC 7322](https://www.rfc-editor.org/rfc/rfc7322.html)).
- **Practitioner guides:** Amazon Web Services (AWS) Prescriptive Guidance says that "When the team accepts an ADR, it becomes immutable", with changes made by a new, superseding record after a team review ([AWS Prescriptive Guidance](https://docs.aws.amazon.com/prescriptive-guidance/latest/architectural-decision-records/adr-process.html)).
  Microsoft's Well-Architected Framework calls the ADR "an append-only log" and says "Don't go back and edit accepted records" ([Microsoft Learn](https://learn.microsoft.com/en-us/azure/well-architected/architect-role/architecture-decision-record)).
  Thoughtworks placed lightweight ADRs, stored "in source control", in its Adopt ring in May 2018 ([Thoughtworks Technology Radar](https://www.thoughtworks.com/radar/techniques/lightweight-architecture-decision-records)).

| Practice | Where records live | Who approves | May an accepted record change? |
| --- | --- | --- | --- |
| Nygard ADR | Project repository | Stakeholders agree, then "accepted" | No; superseded by a new record |
| MADR 4.0 | Project repository | Named `decision-makers` | Not specified by the template |
| Python Enhancement Proposals | Central PEP repository | Steering Council or PEP-Delegate | Not substantially; superseded |
| Rust RFCs | Central RFC repository | Sub-team sign-off, then ten-day comment period | Very minor amendments only |
| Kubernetes KEPs | Central enhancements repository | Named `approvers`, plus production readiness review | Replaced by a new KEP |
| IETF RFCs | RFC series | IETF process | Never; obsoleted or updated |
| Provsnap | Project repository, `docs/adr/` | None for a transcription; our review for a new or reversing decision | No, once merged into `main`; superseded |

Provsnap sits with the in-repository practices of Nygard and MADR and builds its format on MADR 4.0.
It borrows the immutability of the IETF series and the AWS and Microsoft guides.
Our approval rule is closest to the PEP and KEP processes in that a new decision needs explicit acceptance, and differs from all of them in exempting records that only write down a decision already made.
These records are also the part of the design that readers evaluating provsnap, such as research groups or companies that must defend a dataset's construction, can read without reading the code.

## Considered Options

1. Records in the repository, superseded rather than edited, with approval only for new or reversing decisions (chosen).
2. Editing a record, or a single design document, when a decision changes.
3. Records in the repository, with every record approved, transcriptions included.
4. No records: reasons in commit messages, pull requests, and code comments.

## Decision Outcome

We chose option 1.
It keeps every reason in the repository where a reader can check it, and it keeps the history of each decision as a sequence of records.
It also spends review time only where a record changes what the code must do.

### Rules

- Each significant design decision is recorded as an architecture decision record (ADR): a Markdown file in `docs/adr/`, numbered with four digits, and built into the documentation.
- The records of the first series are numbered in dependency order, after a single renumbering before the first release.
  From then on, a new record takes the next unused number.
- A record is written before the code it governs.
  The records of the first series are the exception: they transcribe decisions that we made before the records were written, so some of them were written after the code or configuration that implements them.
- Each record has these sections, in this order: Status; Date; Decision in Brief; Context and Problem Statement; Decision Drivers; Prior Art and Market; and Considered Options.
  Decision Outcome (with Rules, Consequences, and Confirmation beneath it); Pros and Cons of the Options; Open Questions and Further Research; Related Decisions; and References follow.
  `docs/adr/0000-template.md` gives the format.
- Each record is self-contained.
  It states its facts in terms that a reader outside the project can check, and it depends on no notes kept elsewhere.
- The Status is one of two values: Accepted, or Superseded by `NNNN`, where `NNNN` is the number of the record that replaces it.
- A decision is never changed by editing its record.
  A reversal or change is a new record that names the one it supersedes.
  The old record keeps its text, and only its Status line changes.
  This rule binds a record once it has been merged into `main`; a record whose review batch has not yet reached `main` may still be revised in place.
- A record that writes down a decision we have already made needs no further approval.
  A record that introduces a new decision, or reverses one, is accepted only once we approve it in review.
  Such records are proposed together, as a batch, at our next review, and work stops early only when an unapproved decision blocks it.

### Consequences

- Good: each rule in the code that a record governs has a written reason and the alternatives that were weighed, in the same repository as the code and under the same review.
- Good: the history of a decision is the sequence of its records, so a reader can see what was decided, when, and what replaced it.
- Good: a transcription of an earlier decision needs no separate approval step, so the first records could be written quickly.
- Bad: writing the record first costs time before any code exists, and a record can be wrong.
  A wrong record is corrected by a new one, which keeps the mistake and its fix visible.
- Bad: the number of records only grows, and a reader must follow the Superseded links to find the decision in force.
- Risk: the line between "writes down a decision already made" and "introduces a new decision" is a judgment.
  A record that adds a rule while claiming to transcribe one would skip review.
  The review of each batch is where we would catch such a record.
- Neutral: the records are part of the docs build, which fails on a broken link or anchor in a record as in any other page.

### Confirmation

- The docs build runs `zensical build --strict` ([ADR 0048](0048-docs-toolchain.md)), and `tests/unit/test_docs_site.py` fails on an ADR missing from its index or out of order.
- The grammar gate ([ADR 0050](0050-grammar-and-spelling-with-harper.md)) and the one-sentence-per-line guard ([ADR 0049](0049-one-sentence-per-line.md)) read every record.
- No automated check enforces that a merged record is never edited, or that a new decision was approved.
  Both are checked in review of each batch before it is merged ([ADR 0051](0051-branches-review-batches-and-merges.md)); a check that compares merged records' text against the main branch could be added later.

## Pros and Cons of the Options

### Records in the Repository, Superseded, with Approval Only for New Decisions

One file per decision, under version control, never rewritten once merged into `main`, with review reserved for new or reversing records.

- Good, because the reason for each rule sits beside the code and is reviewed with it, as Nygard and the Thoughtworks Radar recommend.
- Good, because superseding records keep the history, as in the IETF series and the AWS and Microsoft guides.
- Good, because it spends no review time reapproving decisions already taken.
- Bad, because a reader must follow the links between superseding records to find the rule in force.
- Bad, because the exemption for transcriptions depends on an honest judgment of what counts as new.

### Editing a Record, or a Single Design Document, When a Decision Changes

The current rule is always in one place, and old text is replaced.

- Good, because a reader finds the current rule without following links.
- Bad, because the history is visible only through version-control diffs.
- Bad, because it no longer shows what was decided when the code was written, which is the property our records exist to keep.
- Neutral, because our rule since the first design is that reversing a decision adds a record instead of editing one, so this option was never in force.

### Records in the Repository, with Every Record Approved

This option is option 1 with one change: each record, transcriptions included, waits for explicit approval, as a PEP or KEP does.

- Good, because nothing enters the decision log without a second read.
- Bad, because it adds an approval step for decisions that were already taken and recorded, and delays the first records for no new information.
- Neutral, because each batch is still reviewed before it is merged, so a transcription is read either way.

### No Records

Reasons live in commit messages, pull requests, and code comments.

- Good, because it costs nothing up front.
- Bad, because the reasons scatter and are soon lost, and a later contributor cannot tell a deliberate constraint from an accident.
- Bad, because readers evaluating provsnap would have no single place to check how its claims are built.

## Open Questions and Further Research

- `docs/adr/0000-template.md` still gives the earlier six-section format, so it must be rewritten to the format above before it can be the template that the rules name.
  Rewriting it is a task, not an open question, and review of the batch that rewrites it checks the result.
  (research priority: low)
- Whether a check can enforce immutability: for example, a test that fails when the text of a merged record changes outside its Status line.
  It matters because review alone is the only guard today.
  We would find out by prototyping the check against the git history of `docs/adr/`.
  (research priority: medium)
- Whether readers find the decision in force easily once chains of superseding records grow.
  The IETF links errata and updates from each RFC, and PEP 1 uses `Superseded-By` headers; an index that shows the status of every record may be enough.
  (research priority: low)
- Whether the IETF's rule that an RFC is "never changed" is itself under discussion; an Internet-Draft on limited mutability of RFCs exists, and we have not read it.
  It matters only as context for how strict immutability should be.
  (research priority: low)

## Related Decisions

- [ADR 0048](0048-docs-toolchain.md): the docs toolchain that builds the records and fails on broken links.
- [ADR 0049](0049-one-sentence-per-line.md): one sentence per line, which applies to every record.
- [ADR 0050](0050-grammar-and-spelling-with-harper.md): the grammar gate that reads every record.
- [ADR 0051](0051-branches-review-batches-and-merges.md): the review batches that approve new and reversing records.

## References

1. [Documenting Architecture Decisions](https://www.cognitect.com/blog/2011/11/15/documenting-architecture-decisions).
   Michael Nygard, Cognitect blog, 2011-11-15.
   Accessed 2026-11-28.
2. [Architectural Decision Records (ADRs)](https://adr.github.io/).
   adr.github.io, undated.
   Accessed 2026-11-28.
3. [About MADR](https://adr.github.io/madr/).
   MADR project, undated.
   Accessed 2026-11-28.
4. [MADR `adr-template.md`, tag 4.0.0](https://raw.githubusercontent.com/adr/madr/4.0.0/template/adr-template.md).
   MADR project, version 4.0.0.
   Accessed 2026-11-28.
5. [MADR changelog](https://raw.githubusercontent.com/adr/madr/develop/CHANGELOG.md).
   MADR project, entry 4.0.0 of 2024-09-17.
   Accessed 2026-11-28.
6. [ADR Templates](https://adr.github.io/adr-templates/).
   adr.github.io, undated.
   Accessed 2026-11-28.
7. [Architectural Decisions: The Making Of](https://ozimmer.ch/practices/2020/04/27/ArchitectureDecisionMaking.html).
   Olaf Zimmermann, 2020-04-27, updated 2026-09-12.
   Accessed 2026-11-28.
8. [adr-tools](https://github.com/npryce/adr-tools).
   Nat Pryce, GitHub, master branch.
   Accessed 2026-11-28.
9. [adr-tools `adr-new` script](https://raw.githubusercontent.com/npryce/adr-tools/master/src/adr-new).
   Nat Pryce, GitHub, master branch.
   Accessed 2026-11-28.
10. [PEP 1: PEP Purpose and Guidelines](https://peps.python.org/pep-0001/).
    Warsaw, Hylton, Goodger, and Coghlan, Python Software Foundation, last modified 2026-11-08.
    Accessed 2026-11-28.
11. [Rust RFCs README](https://raw.githubusercontent.com/rust-lang/rfcs/master/README.md).
    The Rust Project, undated.
    Accessed 2026-11-28.
12. [KEP template `kep.yaml`](https://raw.githubusercontent.com/kubernetes/enhancements/master/keps/NNNN-kep-template/kep.yaml).
    Kubernetes, master branch.
    Accessed 2026-11-28.
13. [KEP template README](https://raw.githubusercontent.com/kubernetes/enhancements/master/keps/NNNN-kep-template/README.md).
    Kubernetes, master branch.
    Accessed 2026-11-28.
14. [About RFCs](https://www.ietf.org/process/rfcs/).
    IETF, undated.
    Accessed 2026-11-28.
15. [Errata in RFCs](https://www.rfc-editor.org/errata-definitions).
    RFC Editor, last updated 2026-06-11.
    Accessed 2026-11-28.
16. [RFC 7322: RFC Style Guide](https://www.rfc-editor.org/rfc/rfc7322.html).
    H.
    Flanagan and S.
    Ginoza, RFC Editor, September 2014.
    Accessed 2026-11-28.
17. [Architectural decision record process](https://docs.aws.amazon.com/prescriptive-guidance/latest/architectural-decision-records/adr-process.html).
    AWS Prescriptive Guidance, first published 2022-03-16.
    Accessed 2026-11-28.
18. [Maintain an architecture decision record (ADR)](https://learn.microsoft.com/en-us/azure/well-architected/architect-role/architecture-decision-record).
    Microsoft Azure Well-Architected Framework, updated 2026-04-13.
    Accessed 2026-11-28.
19. [Lightweight Architecture Decision Records](https://www.thoughtworks.com/radar/techniques/lightweight-architecture-decision-records).
    Thoughtworks Technology Radar, May 2018.
    Accessed 2026-11-28.
