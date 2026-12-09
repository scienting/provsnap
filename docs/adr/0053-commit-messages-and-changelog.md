# ADR 0053: Commit Messages and a Hand-Written Changelog

## Status

Accepted

## Date

2026-11-27

## Decision in Brief

Every commit message is one Conventional Commits 1.0.0 sentence, with no body, no footers, and no byline or `Co-Authored-By` trailer, and all project text uses US English.
Beside those messages, we write `CHANGELOG.md` by hand in the Keep a Changelog 1.1.0 format, at each squash merge into `dev`, and no branch edits it.
In that file, changes that alter the data provsnap produces go under their own **Data-affecting** heading in each release.
We chose these rules for three reasons.
Each commit on `dev` already stands for one whole feature, and parallel branches would otherwise conflict over the changelog at every merge.
A user must also be able to see at once whether an upgrade changes any snapshot ID.

## Context and Problem Statement

Each feature reaches `dev` as one squash commit ([ADR 0051](0051-branches-review-batches-and-merges.md)), so each commit message on `dev` names one whole change.
The granular history of the change, with whatever messages it needed, stays on its feature branch.
We develop several feature branches in parallel, and a file that every branch edits conflicts at every merge.

A second problem is that some changes alter the data that provsnap produces.
A transform version bump, or any change to a hash, a lock field, or a record's identity, changes the snapshot IDs that existing recipes produce ([ADR 0029](0029-determinism-scope.md)).
For a user who has published a lock, that change matters most, because the same recipe no longer gives the snapshot ID that the lock records.

The questions are what a commit message on `dev` must contain, who writes the changelog and when, and how the changelog marks a change that alters data.

## Decision Drivers

- `git log --oneline` on `dev` shows the whole of every message, one feature per line.
- A message can be checked against a fixed, public format.
- Parallel branches never conflict over a shared file.
- The changelog is written for people, with the reason and effect of each change.
- A user can tell from one heading whether a release changes any snapshot ID.
- One spelling convention holds across code, documentation, and project text.
- The rules leave room for the contribution terms we have not yet chosen.

## Prior Art and Market

- **Conventional Commits 1.0.0:** The format is `<type>[optional scope]: <description>`, followed by an "[optional body]" and optional footers.
  A body and footers "MAY" be provided, and a breaking change "MUST" be marked either by a `!` "immediately before the `:`" or by a footer ([Conventional Commits 1.0.0](https://www.conventionalcommits.org/en/v1.0.0/)).
  Its FAQ notes that in "a squash based workflow on Git lead maintainers can clean up the commit messages as they’re merged".
  The specification names automatic changelog generation and "Automatically determining a semantic version bump" as reasons to use it.
- **Git and kernel conventions:** Git suggests a short title line "followed by a blank line and then a more thorough description" ([git-commit](https://git-scm.com/docs/git-commit)).
  The Linux kernel asks the author to "Describe your problem" and to "Convince the reviewer that there is a problem worth fixing" in the message itself ([Submitting patches](https://www.kernel.org/doc/html/latest/process/submitting-patches.html)).
  In those projects the commit body is where the reasoning lives.
- **Keep a Changelog 1.1.0:** Its premise is that "Changelogs are for humans, not machines".
  It groups changes as `Added`, `Changed`, `Deprecated`, `Removed`, `Fixed`, and `Security`.
  An `Unreleased` section collects what is coming, and "At release time, you can move the `Unreleased` section changes into a new release version section".
  The format also warns that "Using commit log diffs as changelogs is a bad idea: they're full of noise" ([Keep a Changelog 1.1.0](https://keepachangelog.com/en/1.1.0/)).
- **`semantic-release`:** It "automates the whole package release workflow including: determining the next version number, generating the release notes, and publishing the package", from commit messages in the Angular convention.
  A major release needs "the `BREAKING CHANGE:` token" in a footer by default ([semantic-release](https://github.com/semantic-release/semantic-release)).
- **git-cliff:** It "can generate changelog files from the Git history" by "utilizing conventional commits as well as regex-powered custom parsers", with a configurable template ([git-cliff](https://git-cliff.org/docs/)).
- **`towncrier`:** It builds the changelog from small news fragments, one per change, instead of "having one single file which developers all write to and produce merge conflicts" ([towncrier](https://towncrier.readthedocs.io/en/stable/)).
- **The Developer Certificate of Origin (DCO):** DCO 1.1 has a contributor certify the origin of each contribution.
  Its first clause reads: "The contribution was created in whole or in part by me and I have the right to submit it under the open source license indicated in the file" ([Developer Certificate of Origin](https://developercertificate.org/)).
  Projects record that certification as a `Signed-off-by:` trailer at the end of the message ([git-commit](https://git-scm.com/docs/git-commit); [Submitting patches](https://www.kernel.org/doc/html/latest/process/submitting-patches.html)), and GitHub's DCO app "requires all commit messages to contain the Signed-off-by line" ([DCO app](https://github.com/apps/dco)).

| Practice | Where the detail of a change lives | Changelog written by | Merge conflicts on the changelog | Breaking or data change marked by |
| --- | --- | --- | --- | --- |
| Kernel and Git style | commit body | Not set by the cited guides | Not applicable | message text |
| Conventional Commits with semantic-release | commit body and footers | the tool, from commits | none | `BREAKING CHANGE:` footer |
| Conventional Commits with git-cliff | commit header and body | the tool, from commits | none | as its commit parsers define |
| towncrier | news fragment per change | the tool, from fragments | none | fragment type |
| Keep a Changelog by hand on each branch | changelog entry | each branch | at every merge | a section heading |
| Provsnap | Feature branch history and changelog entry | us, at each squash merge into `dev` | none | a Data-affecting heading |

Our rule takes the header of Conventional Commits and drops its body and footers, so the `!` marker is the only way a message can flag a breaking change.
It also takes Keep a Changelog's format and its view that a changelog is written for people.
It avoids changelog conflicts as towncrier does, by keeping the file off the branches, and it needs no fragment files: we write the entry once, at the merge.

The table's last column matters most to researchers and companies who depend on a published lock.
Conventional Commits gives a breaking change its own marker, a `!` or a footer ([Conventional Commits 1.0.0](https://www.conventionalcommits.org/en/v1.0.0/)), and semantic-release turns such a change into a major release ([semantic-release](https://github.com/semantic-release/semantic-release)).
A matching heading for a change in the data a tool produces is, in our reading, not a standard feature of any tool above.

## Considered Options

1. One-sentence Conventional Commits messages and a hand-written changelog, written at each squash merge (chosen).
2. Commit messages with a body and footers.
3. A changelog generated from commit messages.
4. Each branch editing `CHANGELOG.md` itself.
5. News fragments assembled by towncrier.

## Decision Outcome

Chosen option: one-sentence messages and a hand-written changelog written at the merge, because it keeps the log of `dev` readable in full and keeps every branch free of changelog conflicts.
It also puts the detail of each change in a text written for its readers, where data-affecting changes sit under a heading of their own.

### Rules

- Every commit message is one sentence that follows Conventional Commits 1.0.0: `<type>[(scope)][!]: <description>`.
  An example is `fix(api): retry on HTTP 429 responses`.
- A commit message has no body, no footers, and no byline or `Co-Authored-By` trailer.
- A squash merge into `dev` carries one such sentence for the whole feature.
- Code, comments, docs, commit messages, and issue and pull request text use US English spelling.
- We write `CHANGELOG.md` by hand, in the Keep a Changelog 1.1.0 format.
  Every entry goes under the `Unreleased` heading until the 0.1 release.
- No branch edits `CHANGELOG.md`.
  We write the entry for a branch by hand when we squash-merge it into `dev`.
- Data-affecting changes go under their own clearly marked Data-affecting heading in each release.
  They include a transform version bump and any change that alters a hash, a lock field, or a record's identity.

### Consequences

- Good: `git log --oneline` on `dev` shows the whole message of every commit.
  The detail of a change is in its changelog entry and in the history of its feature branch.
- Good: parallel branches never conflict over `CHANGELOG.md`.
- Good: a user upgrading provsnap can see from one heading whether the new version changes any snapshot ID.
- Good: the messages remain machine-readable, so a tool such as git-cliff could still list the commits of a release by type if we ever want that.
- Bad: the reasoning for a change is not in the commit on `dev`; a reader must go to the changelog, the feature branch, or the record that governs it.
- Bad: a breaking change can be flagged only by `!`, because footers are not allowed.
  Tools that read breaking changes only from a `BREAKING CHANGE:` footer, as semantic-release does by default ([semantic-release](https://github.com/semantic-release/semantic-release)), would not see it without configuration.
- Bad: each entry depends on us writing it by hand at the merge, and no tool catches a forgotten entry.
- Risk: we have not chosen our contribution terms yet (`CONTRIBUTING.md`).
  A Developer Certificate of Origin is usually recorded as a `Signed-off-by:` footer on contributors' commits, as kernel practice uses and GitHub's DCO app requires ([Submitting patches](https://www.kernel.org/doc/html/latest/process/submitting-patches.html); [DCO app](https://github.com/apps/dco)), which the rule above does not allow.
  We would notice the conflict when we choose those terms, before accepting any outside pull request.

### Confirmation

- No tool checks commit messages yet: the repository has no `commit-msg` hook and no commit-message lint in `pixi run check`.
  We check each message by hand at the squash merge, and the review of each batch reads the log of `dev`.
- Harper checks US English in `pixi run grammar`, which runs in `pixi run check` and in the `pre-commit` hooks, with the American dialect set in `.vscode/settings.json` ([ADR 0050](0050-grammar-and-spelling-with-harper.md)).
  That file excludes `CHANGELOG.md` from the check.
  Harper reads tracked Markdown, Python comments and docstrings, and TOML comment lines only, so commit messages and issue and pull request text are checked by review only.
- `CHANGELOG.md` states its format and the Data-affecting rule in its opening lines.
  Our review of each feature branch's diff before the merge checks that no branch edits it, and nothing automated does.

## Pros and Cons of the Options

### One Sentence Per Commit and a Changelog Written at the Merge (Chosen)

Each message is one Conventional Commits sentence; we write the changelog entry by hand when we squash-merge the branch.

- Good, because the log of `dev` reads as a list of features, one line each.
- Good, because no branch touches the changelog, so the changelog causes no merge conflicts.
- Good, because the changelog entry is written once, by the person who reviewed the whole change.
- Bad, because the commit on `dev` carries no reasoning, and nothing checks that the entry was written.

### Commit Messages with a Body and Footers

Allow the usual title, body, and trailers, as Git and the kernel recommend ([git-commit](https://git-scm.com/docs/git-commit); [Submitting patches](https://www.kernel.org/doc/html/latest/process/submitting-patches.html)).

- Good, because the reasoning would travel with the commit, and a `Signed-off-by:` trailer would be possible.
- Bad, because a body on a squash commit would summarize what the feature branch already records commit by commit.
- Neutral, because the detail it would hold is kept on the feature branch and in the changelog instead.

### A Changelog Generated from Commit Messages

Generate `CHANGELOG.md` from the log with git-cliff or semantic-release ([git-cliff](https://git-cliff.org/docs/); [semantic-release](https://github.com/semantic-release/semantic-release)).

- Good, because no one has to remember to write an entry.
- Bad, because one-sentence messages are written for the log, not for a user deciding whether to upgrade, and Keep a Changelog warns that commit logs are "full of noise" ([Keep a Changelog 1.1.0](https://keepachangelog.com/en/1.1.0/)).
- Bad, because whether a change alters data is a judgment about its effect, which a commit type does not record.

### Each Branch Editing `CHANGELOG.md` Itself

Each feature branch adds its own entry under `Unreleased`.

- Good, because the entry is written with the change, by its author.
- Bad, because parallel branches would conflict over the file at every merge.

### News Fragments Assembled with the `towncrier` Tool

Each branch adds a small fragment file, and towncrier assembles them into the changelog ([towncrier](https://towncrier.readthedocs.io/en/stable/)).

- Good, because the entry is written with the change, and no shared file causes merge conflicts.
- Bad, because it adds a tool, a fragment directory, and a build step to produce the text that we already write at the merge.
- Neutral, because it would suit a project with many outside contributors, which provsnap does not have before 0.1.

## Open Questions and Further Research

- Which contribution terms we adopt: a Developer Certificate of Origin or a contributor license agreement; outside pull requests wait until we choose (`CONTRIBUTING.md`).
  A DCO ([Developer Certificate of Origin](https://developercertificate.org/)) is usually recorded as a `Signed-off-by:` trailer on contributors' commits, which GitHub's DCO app requires ([DCO app](https://github.com/apps/dco)), and that trailer conflicts with the no-footer rule, so the choice may require amending this record.
  We would find out from a legal opinion on what each option gives Scienting as the copyright holder of an Apache-2.0 tool, and from a survey of the terms of comparable scientific Python projects (research priority: high).
- Whether a commit-message check should run in the `pre-commit` hooks, so that a message that breaks the format fails before it lands.
  A `commit-msg` hook is among the hook types `pre-commit` supports ([pre-commit](https://pre-commit.com/)).
  We would find out by trying a small local hook against the log of `dev` (research priority: low).
- Whether the Data-affecting heading should be backed by a machine-readable field, so that tools and users can detect a snapshot-changing release without reading prose.
  We would find out by surveying how data publishers and dataset tools announce changes that alter published data (research priority: medium).
- Whether to keep the six standard Keep a Changelog types under each release alongside Data-affecting, or to place Data-affecting first, since it is the heading users most need (research priority: low).

## Related Decisions

- [ADR 0051](0051-branches-review-batches-and-merges.md): every feature reaches `dev` as one squash commit with one sentence.
- [ADR 0029](0029-determinism-scope.md): what the snapshot ID is a function of, and so which changes are data-affecting.
- [ADR 0050](0050-grammar-and-spelling-with-harper.md): Harper checks the US English rule in the gate.
- [ADR 0054](0054-no-tags-before-0-1.md): entries stay under `Unreleased` until the first release tag.

## References

1. [Conventional Commits 1.0.0](https://www.conventionalcommits.org/en/v1.0.0/).
   Conventional Commits contributors, specification 1.0.0.
   Accessed 2026-11-28.
2. [git-commit](https://git-scm.com/docs/git-commit).
   The Git Project, current manual page.
   Accessed 2026-11-28.
3. [Submitting patches: the essential guide to getting your code into the kernel](https://www.kernel.org/doc/html/latest/process/submitting-patches.html).
   The Linux kernel documentation, latest.
   Accessed 2026-11-28.
4. [Keep a Changelog 1.1.0](https://keepachangelog.com/en/1.1.0/).
   Olivier Lacan and contributors, 1.1.0.
   Accessed 2026-11-28.
5. [semantic-release](https://github.com/semantic-release/semantic-release).
   semantic-release project, repository README.
   Accessed 2026-11-28.
6. [git-cliff documentation](https://git-cliff.org/docs/).
   git-cliff project, current documentation.
   Accessed 2026-11-28.
7. [towncrier](https://towncrier.readthedocs.io/en/stable/).
   towncrier project, stable documentation.
   Accessed 2026-11-28.
8. [Developer Certificate of Origin](https://developercertificate.org/).
   The Linux Foundation and its contributors, version 1.1.
   Accessed 2026-11-28.
9. [The DCO GitHub App](https://github.com/apps/dco).
   dcoapp, GitHub App listing.
   Accessed 2026-11-28.
10. [pre-commit](https://pre-commit.com/).
    pre-commit project, current documentation.
    Accessed 2026-11-28.
