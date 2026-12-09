# ADR 0051: Branches, Review Batches, and Merges

## Status

Accepted

## Date

2026-11-28

## Decision in Brief

All work happens on `dev` or on feature branches made from `dev`, and we never commit to, push to, or merge into `main` directly.
Each reviewed feature reaches `dev` as one local squash commit.
Each milestone is frozen as a `batch/mN` branch, whose pull request we review by hand and merge into `main` in order, with a merge commit.
Review fixes land on both the batch and `dev`, and `dev` absorbs the batch with the `ours` strategy.
That absorbing merge makes each batch an ancestor of the next, which lets every batch pull request apply to `main` without conflict.
Local git and tooling hooks guard `main` while the repository is private on GitHub Free, and GitHub protection replaces them when the repository goes public at 0.1.

## Context and Problem Statement

We develop provsnap in milestones ([ADR 0052](0052-milestones-with-local-exit-criteria.md)) and review each milestone line by line before it reaches `main`.
Several feature branches are in progress at once, and later milestones land on `dev` while an earlier one is still under review.
That overlap sets two goals: each review must cover a fixed set of commits, and each reviewed set must reach `main` without conflicts, even when the review itself asks for fixes.

The merge method matters for the second goal.
A merge commit keeps the commits of the merged branch: "all commits from the feature branch are added to the base branch in a merge commit".
A squash merge combines them "into a single commit", and a rebase merge "creates new commit SHAs" ([About merge methods on GitHub](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/configuring-pull-request-merges/about-merge-methods-on-github)).
Only a merge commit keeps the batch's own commits in the history of `main`.
That history lets the next batch, which descends from the previous one, apply without replaying changes that `main` already holds under different commit IDs.

Three facts constrain the answer.
First, the repository stays private on GitHub Free until the 0.1 release.
GitHub Free for organizations offers "unlimited private repositories with a limited feature set", and protected branches for private repositories are listed among the features that GitHub Team adds ([GitHub's plans](https://docs.github.com/en/get-started/learning-about-github/githubs-plans)).
On that plan, nothing on the server can stop a push to `main` before 0.1.
Second, the repository has no git tags before 0.1 ([ADR 0054](0054-no-tags-before-0-1.md)), which rules out a tag as the way to freeze a batch.
Third, the gate is local ([ADR 0046](0046-local-gates-as-the-source-of-truth.md)): `pixi run check` decides whether a change may merge, and hosted continuous integration (CI) is not yet a source of truth.

## Decision Drivers

- Each review covers a fixed, known set of commits, unaffected by work that lands later.
- Each reviewed batch reaches `main` with no conflict, including the fixes the review asked for.
- `main` receives nothing that we have not reviewed by hand.
- The history of `dev` reads as one commit per feature, while the detail of each change stays available.
- The guard on `main` works on GitHub Free with a private repository, and is replaced by server-side protection when one becomes available.
- The process needs no paid plan and no hosted CI as the gate.
- Parallel feature branches do not block each other.

## Prior Art and Market

Branching models differ mainly in how many long-lived branches they keep and in how a change reaches the released line.

- **GitHub flow:** "A lightweight, branch-based workflow": make a branch, open a pull request, merge it when approved, and delete the branch ([GitHub flow](https://docs.github.com/en/get-started/using-github/github-flow)).
  It has one long-lived branch and assumes that every merged change is ready to ship.
- **git-flow:** Vincent Driessen's 2010 model keeps `master`, whose `HEAD` "always reflects a production-ready state", and an integration branch, `develop`.
  Feature branches merge by `--no-ff` to avoid "losing information about the historical existence of a feature branch", and release branches are cut from `develop` ([Driessen 2010](https://nvie.com/posts/a-successful-git-branching-model/)).
  In a 2020 note on the same page, Driessen recommends "a much simpler workflow", such as GitHub flow, for continuously delivered web applications, and keeps git-flow for explicitly versioned software.
- **Trunk-based development:** Developers "collaborate on code in a single branch called 'trunk'" and "resist any pressure to create other long-lived development branches".
  Short-lived branches serve "code-review and build checking (CI), but not artifact creation or publication" ([Trunk Based Development](https://trunkbaseddevelopment.com/)).
- **Git's own workflow:** The Git project keeps integration branches `maint`, `master`, `next`, and `seen`, each "usually a direct descendant of the one above it", and follows the rule "Merge upwards": "Always commit your fixes to the oldest supported branch that requires them.
  Then (periodically) merge the integration branches upwards into each other" ([`gitworkflows`](https://git-scm.com/docs/gitworkflows)).
- **The Linux kernel:** Subsystem maintainers collect reviewed work in their own trees and pass it up a "chain of trust".
  The mainline merges that work during a merge window of about two weeks, and the release comes when the kernel is "considered to be sufficiently stable" ([Linux kernel development process](https://www.kernel.org/doc/html/latest/process/2.Process.html)).
- **Review size:** Google's review guide says small changes are "Reviewed more quickly" and "Reviewed more thoroughly", and that "100 lines is usually a reasonable size", while "1000 lines is usually too large" ([Google, Small CLs](https://google.github.io/eng-practices/review/developer/small-cls.html)).

| Model | Long-lived branches | How a change reaches the released line | Review unit |
| --- | --- | --- | --- |
| GitHub flow | default branch only | pull request per change | one change |
| git-flow | `master`, `develop` | release branch from `develop`, merged into `master` | one change, then the release |
| Trunk-based development | trunk only | short branch merged into trunk | one change |
| Git's own workflow | `maint`, `master`, `next`, `seen` | Topics graduate upward; fixes merge upward | one topic |
| Our model | `main`, `dev`, one `batch/mN` per milestone | squash into `dev`; batch merged into `main` | one feature, then one milestone |

Our model sits closest to git-flow, with `dev` in the role of `develop`.
It borrows two ideas from Git's own workflow: fixes go to the older line first, and the older line is merged upward so that each line descends from the one before.
The frozen batch branch sets our model apart from all of them.
That branch exists because one milestone is one unit of our line-by-line review, and because later milestones keep landing on `dev` while that review runs.

The same history matters to readers outside the project: our users are researchers and companies who want to check how a dataset was built, and the tool that checks a lock is free ([ADR 0002](0002-the-lockfile-is-the-product.md)).
For them, the branching model is part of the evidence: a `main` that holds only reviewed batches, each merged with a merge commit that records the batch, can be audited batch by batch.

## Considered Options

1. Feature branches squash-merged into `dev`, frozen `batch/mN` branches merged into `main` with merge commits, and local hooks until 0.1 (chosen).
2. Pull requests into `main` from `dev`, as first planned.
3. Tags to freeze each batch.
4. Squash or rebase merges of a batch into `main`.
5. GitHub pull requests into `dev`.
6. GitHub branch protection before 0.1.
7. Trunk-based development on `main`.

## Decision Outcome

Chosen option: frozen batch branches merged into `main` with merge commits, because it is the only option that gives each review a fixed set of commits and lets every reviewed batch, fixes included, reach `main` without conflict.
It needs neither a paid plan nor tags.

### Rules

- We never commit to, push to, or merge into `main` directly.
  All work happens on `dev` or on branches made from `dev`.
- We make each feature branch from `dev`, review it, and merge it back locally with `git merge --squash`, as one commit ([ADR 0053](0053-commit-messages-and-changelog.md)).
  The feature branch keeps its granular history.
  We merge into `dev` only after `pixi run check` passes ([ADR 0046](0046-local-gates-as-the-source-of-truth.md)).
- We open no GitHub pull requests into `dev`.
  We push `dev` and the feature branches to `origin` after each merge.
- Each milestone is one review batch.
  We create a branch `batch/mN` at the `dev` commit where the milestone completes, and push it.
  The pull request into `main` comes from `batch/mN`, never from `dev`.
- We commit each fix that the review of `batch/mN` asks for on top of `batch/mN`, and land the identical change on `dev`.
- `dev` then absorbs those fixes.
  We merge `batch/mN` into `dev` with the `ours` strategy, after checking that `dev` already holds every change.
  The merge keeps the tree of `dev` and makes `batch/mN` an ancestor of `batch/mN+1`.
- We review each batch pull request by hand and merge it into `main` with a merge commit, never a squash or a rebase.
  We merge the batches in order.
- Local hooks guard `main` while the repository is private:
    - A git `pre-push` hook, shared by every worktree of the clone, refuses any push that updates `refs/heads/main`.
    - Hooks in the local development tooling block commands that push to `main`, and commands that commit, merge, rebase, or reset while `main` is checked out.
    - The `pre-commit` hooks that `pixi run install-hooks` installs refuse commits and merge commits on `main`.
      That task never installs the `pre-push` hook type, so it cannot displace the push guard.
- We set GitHub protection on `main` when the repository goes public at 0.1: changes arrive by pull request only, force-pushes and deletion are blocked, and CI must pass.
- The committed root `.gitignore` keeps local working files out of the repository, along with environments, caches, and build output.

The `ours` strategy fits the absorbing merge exactly.
Its result "is always that of the current branch head, effectively ignoring all changes from all other branches", and it "is meant to be used to supersede old development history of side branches" ([git-merge](https://git-scm.com/docs/git-merge)).
The merge changes no file on `dev` and still records `batch/mN` as a parent.
That parent puts every commit of the previous batch into the next one, which is cut from `dev`.

The local guards rest on standard git hook points.
A `pre-push` hook reads each ref to be pushed on its standard input, and a nonzero exit status means that "`git` `push` will abort without pushing anything".
A failing `pre-merge-commit` hook "causes the `git` `merge` command to abort before creating a commit" ([`githooks`](https://git-scm.com/docs/githooks)).
The `pre-commit` tool installs one script per hook type, chosen by `--hook-type` or by `default_install_hook_types` ([pre-commit](https://pre-commit.com/)), which is why our task names its two hook types and leaves `pre-push` alone.

Of the protections that replace those local guards at 0.1, two are GitHub's defaults for a protected branch, where "GitHub blocks force pushes" and "you cannot delete a protected branch" ([About protected branches](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-protected-branches/about-protected-branches)).
The other two, requiring pull requests and passing CI, are settings we turn on.

### Consequences

- Good: a batch is frozen when its milestone completes, so milestones that land on `dev` later never enter it.
- Good: `dev` has one commit per feature, and the detail of each change stays on its feature branch.
- Good: each batch pull request applies to `main` with no conflict, because each batch is an ancestor of the next and we merge with merge commits in order.
  A squash or a rebase would break that ancestry.
- Good: each merge commit on `main` names one reviewed milestone, so the history of `main` is a list of reviewed batches.
- Bad: a review fix is written twice, once on the batch and once on `dev`, and the absorbing merge needs a manual check that `dev` holds every change.
  The `ours` merge silently discards any change that check misses, because the strategy keeps the tree of `dev` whatever the batch contains.
- Bad: the history of `dev` and of `main` holds one merge commit per absorbed batch that changes no file, which a reader must learn to expect.
- Bad: the local hooks bind only the clone that installed them.
  Nothing on the server stops a push to `main` until GitHub protection is set at 0.1.
  We can also skip the `pre-merge-commit` hook on purpose with `--no-verify` ([`githooks`](https://git-scm.com/docs/githooks)).
- Bad: the `pre-commit` tool records an absolute interpreter path in the hooks directory, which all worktrees of a clone share, and it fails on a branch without its configuration.
  That shared, branch-dependent setup is why we run `pixi run install-hooks` once, from the primary checkout, after every active branch has `.pre-commit-config.yaml` (`CONTRIBUTING.md`).
- Risk: a batch pull request merged with the wrong method, by a click on the squash button, would break the ancestry for every later batch.
  We would notice when the next batch's pull request shows conflicts or replays commits that `main` already holds.
- Risk: a push to `main` from a clone without the hooks.
  We would notice in the history of `main`, which should contain only merge commits of batch pull requests.

### Confirmation

- `.pre-commit-config.yaml` defines the `no-commit-to-main` hook, installed for the `pre-commit` and `pre-merge-commit` hook types by `pixi run install-hooks`, as `pixi.toml` defines that task.
- The `pre-push` hook and the tooling hooks live in the clone, outside the repository, so no test in the repository checks them.
- Each batch review checks by hand that the pull request comes from `batch/mN`, that it applies without conflict, and that it is merged with a merge commit.
  We absorbed the first batch, M0, this way, and a rehearsal of the M0 and M1 batch pull requests onto `main` merged cleanly and produced the tree of `batch/m1`.
- At 0.1, GitHub protection on `main` takes over as the server-side check.
  Nothing automated confirms the merge method or the absence of direct pushes before then.

## Pros and Cons of the Options

### Frozen Batch Branches Merged with Merge Commits (Chosen)

Feature branches are squash-merged into `dev`.
Each milestone is frozen as `batch/mN`, reviewed, fixed in place, absorbed into `dev` with the `ours` strategy, and merged into `main` with a merge commit.

- Good, because each review covers exactly the commits of one milestone.
- Good, because ancestry between batches keeps every batch pull request free of conflicts.
- Good, because it needs neither tags nor a paid plan.
- Bad, because each review fix is applied twice, and the absorbing merge relies on a manual check.
- Neutral, because it adds one branch per milestone, which stays in the repository as a record of what was reviewed.

### Pull Requests into `main` from `dev`, as First Planned

The pull request into `main` comes straight from `dev` at the end of each milestone.

- Good, because it needs no extra branch.
- Bad, because milestones that land on `dev` during a review would enter the earlier batch, so the review would no longer cover a fixed set of commits.

### Tags to Freeze Each Batch

A tag marks the `dev` commit at which each milestone completed.

- Good, because a tag names one commit and does not move as `dev` advances.
- Bad, because there are no tags before 0.1 ([ADR 0054](0054-no-tags-before-0-1.md)), so branches serve instead.
- Bad, because a tag cannot gain the review-fix commits that a batch may need before it merges.

### Squash or Rebase Merges of a Batch into the `main` Branch

The batch pull request is merged with GitHub's squash or rebase method.

- Good, because `main` would show one commit, or a linear list of commits, per batch.
- Bad, because both create new commits ([About merge methods on GitHub](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/configuring-pull-request-merges/about-merge-methods-on-github)), so `main` would not contain the batch's own commits, the ancestry between batches would break, and the next batch's pull request would conflict.

### GitHub Pull Requests into the `dev` Branch

Each feature branch reaches `dev` through a GitHub pull request instead of a local squash merge.

- Good, because the review discussion would be recorded on GitHub, next to the change.
- Bad, because the pull request would add a step without adding a check that the local `pixi run check` does not already make, while hosted CI is not yet a source of truth.
- Neutral, because GitHub's squash merge, in which "the pull request's commits are squashed into a single commit" ([About merge methods on GitHub](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/configuring-pull-request-merges/about-merge-methods-on-github)), gives the same single-commit result on `dev` as `git merge --squash` followed by a commit ([git-merge](https://git-scm.com/docs/git-merge)).

### GitHub Branch Protection Before 0.1

Protect `main` on GitHub while the repository is private.

- Good, because the server would refuse a direct push from any clone, not only from clones with hooks.
- Bad, because GitHub Free does not offer it for a private repository ([GitHub's plans](https://docs.github.com/en/get-started/learning-about-github/githubs-plans)), so it needs a paid plan or a public repository, and the repository stays private until 0.1.

### Trunk-Based Development on the `main` Branch

All work merges into one trunk through short-lived branches ([Trunk Based Development](https://trunkbaseddevelopment.com/)).

- Good, because it removes `dev`, the batches, and the absorbing merges.
- Bad, because `main` would receive changes before our line-by-line review of the milestone, which our process requires before anything reaches `main`.

## Open Questions and Further Research

- Whether the manual check before each `ours` merge should become a script that fails when `batch/mN` holds a change whose effect is missing from `dev`.
  A silent loss is the failure this design cannot detect by itself, and a script could compare the result of a trial normal merge with the tree of `dev`.
  We would find out by writing the check and running it against the M0 absorption (research priority: medium).
- Whether the GitHub protection we set at 0.1 should be a classic branch protection rule or a rule set, and whether it can require the merge-commit method for `main`.
  The answer decides whether the merge-method rule becomes a server-side check rather than a manual one.
  We would find out from GitHub's documentation on rule sets and merge-method restrictions when the repository goes public (research priority: medium).
- Whether review batches of one milestone each stay small enough to read line by line as the code grows.
  Google's guidance points to about 100 lines per change ([Google, Small CLs](https://google.github.io/eng-practices/review/developer/small-cls.html)), and a milestone is many such changes.
  We would find out by recording the size of each batch and the time its review took (research priority: low).
- How the process changes once outside contributors can open pull requests after 0.1, since the model above assumes that every feature branch is ours.
  We would study how projects with an integration branch, such as git-flow users and Git itself ([`gitworkflows`](https://git-scm.com/docs/gitworkflows)), take outside pull requests (research priority: medium).

## Related Decisions

- [ADR 0046](0046-local-gates-as-the-source-of-truth.md): `pixi run check` is the gate that a feature must pass before it merges into `dev`.
- [ADR 0052](0052-milestones-with-local-exit-criteria.md): each milestone, and so each review batch, ends when its exit criterion passes.
- [ADR 0053](0053-commit-messages-and-changelog.md): the one-sentence message of each squash commit, and the changelog entry written at each merge into `dev`.
- [ADR 0054](0054-no-tags-before-0-1.md): there are no tags before 0.1, which is why batches are frozen as branches.
- [ADR 0055](0055-releases-through-trusted-publishing.md): the release environment's protection, like the protection of `main`, waits for the repository to go public.

## References

1. [GitHub's plans](https://docs.github.com/en/get-started/learning-about-github/githubs-plans).
   GitHub Docs, current page.
   Accessed 2026-11-28.
2. [About protected branches](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-protected-branches/about-protected-branches).
   GitHub Docs, current page.
   Accessed 2026-11-28.
3. [About merge methods on GitHub](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/configuring-pull-request-merges/about-merge-methods-on-github).
   GitHub Docs, current page.
   Accessed 2026-11-28.
4. [GitHub flow](https://docs.github.com/en/get-started/using-github/github-flow).
   GitHub Docs, current page.
   Accessed 2026-11-28.
5. [A successful Git branching model](https://nvie.com/posts/a-successful-git-branching-model/).
   Vincent Driessen, 2010-01-05, with a note of reflection of 2020-03-05.
   Accessed 2026-11-28.
6. [Trunk Based Development](https://trunkbaseddevelopment.com/).
   Paul Hammant and contributors, 2017 to 2020.
   Accessed 2026-11-28.
7. [gitworkflows](https://git-scm.com/docs/gitworkflows).
   The Git Project, current manual page.
   Accessed 2026-11-28.
8. [How the development process works](https://www.kernel.org/doc/html/latest/process/2.Process.html).
   The Linux kernel documentation, latest.
   Accessed 2026-11-28.
9. [Small CLs](https://google.github.io/eng-practices/review/developer/small-cls.html).
   Google Engineering Practices Documentation, current page.
   Accessed 2026-11-28.
10. [git-merge](https://git-scm.com/docs/git-merge).
    The Git Project, Git 2.54.0 manual page.
    Accessed 2026-11-28.
11. [githooks](https://git-scm.com/docs/githooks).
    The Git Project, Git 2.54.0 manual page.
    Accessed 2026-11-28.
12. [pre-commit](https://pre-commit.com/).
    pre-commit project, current documentation.
    Accessed 2026-11-28.
