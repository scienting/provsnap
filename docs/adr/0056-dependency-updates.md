# ADR 0056: Dependency Updates, with a Split Write Token

## Status

Accepted

## Date

2026-11-28

## Decision in Brief

Dependency updates arrive through `.github/workflows/weekly.yml`, which runs `pixi update` and audits the result in a read-only job.
A separate job then pushes the new `pixi.lock` to a `chore/deps-YYYY-MM-DD` branch, and that job holds the only permission in any workflow that can write to the repository and runs no code from the repository or the update.
The workflow merges nothing and opens no pull request: we review the lock diff, run `pixi run check` locally, and squash-merge the branch into `dev`.
Untrusted code never runs in a job that holds a write token, in this workflow or any later one, because resolving and installing new package versions runs their code before anyone has reviewed it.
We run no dependency update on the development machine until we make a pending decision on isolating updates from that machine's credentials.

## Context and Problem Statement

`pixi.lock` pins the exact version of every package, and it changes only when it is solved again ([ADR 0039](0039-toolchain-pixi-hatchling-ruff.md)).
The `pixi update` command will "Update dependencies to newer compatible versions" and, for a workspace with a lockfile, write that lockfile; solving the PyPI dependencies may also install the environments it needs ([pixi update](https://pixi.prefix.dev/latest/reference/cli/pixi/update/)).
Updates to that lockfile must arrive as reviewed changes, never silently.

Solving the lock again, and then installing and auditing the result, runs code from newly resolved packages, and that code is untrusted until the update has been reviewed.
The pip documentation warns that installing "involves running arbitrary code from distributions" ([pip, secure installs](https://pip.pypa.io/en/stable/topics/secure-installs/)).
Renovate's pixi manager warns that "Running `pixi lock` can execute arbitrary code" from Conda package hooks, so its self-hosted operators must opt in before it will update `pixi.lock` ([Renovate pixi manager](https://docs.renovatebot.com/modules/manager/pixi/)).

The credential next to that code is the job's `GITHUB_TOKEN`, which in GitHub Actions is "a GitHub App installation access token" created for each job ([GitHub, the job token](https://docs.github.com/en/actions/concepts/security/github_token)).
Its permissions are set per workflow or per job, and "If you specify the access for any of these permissions, all of those that are not specified are set to `none`" ([Workflow syntax](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax)).
The same token has one more limit: a push made with it starts no other workflow, because "events triggered by the `GITHUB_TOKEN` will not create a new workflow run" ([Triggering a workflow](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/trigger-a-workflow)).

The question is how to bring in new dependency versions on a schedule, audited and reviewable, without letting the code of a package that no one has reviewed run next to a credential that can change the repository.

## Decision Drivers

- Every update is one reviewable diff of `pixi.lock`, audited before it is offered.
- Code from newly resolved packages never runs next to a token that can write to the repository.
- No bot merges anything or opens pull requests.
- Tools whose upgrades must be deliberate never move in a routine update.
- The rule holds for every workflow, including those added later, not only this one.
- The development machine's credentials are never exposed to package code that no one has reviewed.
- The process runs on GitHub Free, with hosted CI not yet the gate.

## Prior Art and Market

- **Dependabot:** GitHub's bot supports `pip`, `pipenv`, `pip-compile`, `poetry`, `uv`, and Conda.
  Its Conda support does "not include private registries, vendoring, or lock file updates", and pixi is not among its ecosystems ([Dependabot supported ecosystems](https://docs.github.com/en/code-security/dependabot/ecosystems-supported-by-dependabot/supported-ecosystems-and-repositories)).
  It offers schedules and a `cooldown` that delays updates "for a configurable number of days" ([Dependabot options](https://docs.github.com/en/code-security/dependabot/dependabot-version-updates/configuration-options-for-the-dependabot.yml-file)).
  Workflows triggered by its pull requests "receive a read-only `GITHUB_TOKEN` and do not have access to any secrets that are normally available" ([Dependabot on GitHub Actions](https://docs.github.com/en/code-security/dependabot/troubleshooting-dependabot/troubleshooting-dependabot-on-github-actions)).
- **Renovate:** Its pixi manager reads `pixi.toml` and `pyproject.toml` and can maintain `pixi.lock`, with the arbitrary-code warning above ([Renovate pixi manager](https://docs.renovatebot.com/modules/manager/pixi/)).
- **The recipe in pixi's documentation:** The pixi documentation updates lockfiles with a scheduled workflow, "similar to dependabot or renovate in other ecosystems".
  The workflow runs `pixi update --json`, renders the diff with `pixi-diff-to-markdown`, and opens a pull request with `peter-evans/create-pull-request`, in a job granted "contents: write" and "pull-requests: write".
  The same page notes that GitHub does not "trigger any workflows on automated PRs when using the default `GITHUB_TOKEN`" ([pixi, lockfile updates with GitHub Actions](https://pixi.prefix.dev/latest/integration/ci/updates_github_actions/)).
  In that recipe the update runs in the same job as the write permission.
- **Separating untrusted and privileged work:** GitHub Security Lab warns that "Combining `pull_request_target` workflow trigger with an explicit checkout of an untrusted PR is a dangerous practice".
  It recommends running untrusted code "in an unprivileged environment", passing its results as an artifact to a separate privileged workflow, and still treating that artifact as untrusted ([GitHub Security Lab](https://securitylab.github.com/resources/github-actions-preventing-pwn-requests/)).
  GitHub's own guidance is that the `GITHUB_TOKEN` should be "granted the minimum required permissions", with read-only contents as the default.
  The same guidance says to "Avoid using the `pull_request_target` and `workflow_run` workflow triggers with untrusted pull requests or code content" ([Secure use reference](https://docs.github.com/en/actions/reference/security/secure-use)).
  The ultralytics compromise of 2024 began in a `pull_request_target` workflow, and the evidence "very strongly" suggests that it reached the release through a poisoned cache ([Woodruff 2024](https://blog.yossarian.net/2024/12/06/zizmor-ultralytics-injection)).
- **The zizmor tool:** This static analyzer for GitHub Actions workflows has audits that include `excessive-permissions`, `cache-poisoning`, `dangerous-triggers`, `artipacked` ("Detects local filesystem `git` credential storage on GitHub Actions"), and `template-injection` ([zizmor audits](https://docs.zizmor.sh/audits/)).
- **Auditing:** The `pip-audit` tool scans "Python environments for packages with known vulnerabilities", and warns that advisory sources "are unlikely to include an advisory for a vulnerable shared library" ([pip-audit](https://github.com/pypa/pip-audit)).
- **Cooldowns:** The pixi setting `exclude-newer` can "reduce the risk of installing recently published (and potentially compromised) packages", with values such as `7d` ([pixi manifest](https://pixi.prefix.dev/latest/reference/pixi_manifest/); [`prefix.dev`, Securing the supply chain](https://prefix.dev/blog/securing-the-supply-chain)).

| Approach | Updates `pixi.lock` | Where new package code runs | Write permission in that job | Result |
| --- | --- | --- | --- | --- |
| Dependabot | no | not applicable | not applicable | not applicable |
| Renovate | yes, with opt-in | wherever Renovate runs `pixi lock` | The credential Renovate uses on the repository | pull request |
| pixi's GitHub Actions recipe | yes | the update job | `contents: write`, `pull-requests: write` | pull request |
| Provsnap | yes | the `update` job | none; `contents: read` | a pushed branch, from a separate job |

Our workflow applies the GitHub Security Lab pattern inside one workflow, as two jobs with an artifact between them.
Under that split, code from a malicious dependency release never runs next to a token that can write to the repository; it can still shape the `pixi.lock` that the `push` job pushes, which our review of the diff must catch.

## Considered Options

1. A weekly workflow split into a read-only `update` job and a `push` job that runs nothing from the update (chosen).
2. A weekly `pixi update` pull request, as first planned.
3. One job that updates, audits, and pushes.
4. A hosted update bot such as Renovate.

## Decision Outcome

Chosen option: the split workflow, because it is the only option in which the code of newly resolved packages runs with a token that can only read.
It still delivers an audited lock on its own branch for review, with no bot pull request and no new credential.

### Rules

- Dependency updates arrive through `.github/workflows/weekly.yml`, a weekly workflow.
  It starts only by hand for now ([ADR 0046](0046-local-gates-as-the-source-of-truth.md)), and its schedule, Mondays at 06:17 UTC, returns when we turn scheduled triggers back on.
- The `update` job checks out `dev`, runs `pixi update`, and then runs `pixi run --locked audit` on what the updated lock installs.
  The `push` job pushes the new `pixi.lock` only if the audit passes and the lock changed, as one commit on a new branch `chore/deps-YYYY-MM-DD` made from `dev`.
- The workflow merges nothing and opens no pull request.
  We review the branch, check it locally with `pixi run check`, and squash-merge it into `dev` ([ADR 0051](0051-branches-review-batches-and-merges.md)).
- Tools pinned with `==` in `pixi.toml` never move in an update, and a `ty` upgrade always gets its own branch ([ADR 0042](0042-ty-type-gate-and-anyio-argument-rule.md)).
- Untrusted code never runs in a job that holds a write token.
  This applies to every workflow, including those added later.
    - The `update` job resolves, installs, and audits with a read-only token, and uploads the new `pixi.lock` as an artifact.
    - The `push` job holds `contents: write`, the only permission in any workflow that can write to the repository.
      It has no pixi and no cache, and it runs nothing from the repository or from the artifact.
    - `push` checks out the commit that `update` started from and refuses it unless it is on `dev`.
      The `push` job copies in the downloaded `pixi.lock` only if that file is a regular file, and then commits and pushes it.
- We run no dependency update on the development machine until we make a pending decision on how updates are isolated from that machine's credentials.
  This covers `pixi update` and any new solve that downloads new package versions.
  The local update at milestone boundaries, which stood in for the scheduled run while the workflow starts only by hand, is suspended until then.
  Locked installs of the already reviewed `pixi.lock`, through `pixi install --locked` and `pixi run --locked`, continue.

### Consequences

- Good: every update is one diff of `pixi.lock` to review, on its own branch, audited before it was pushed.
- Good: code from a malicious package that runs in the `update` job meets a token that can only read.
- Good: the rule applies to every future workflow.
  Review of each new workflow, helped by zizmor's permission audits, is what would catch a breach, since no automated check knows the rule itself.
- Bad: the `push` job pushes whatever regular file it receives, so review of the lock diff remains the check on what an update brings in.
  GitHub Security Lab's advice to treat such an artifact as untrusted applies here ([GitHub Security Lab](https://securitylab.github.com/resources/github-actions-preventing-pwn-requests/)).
- Bad: the branch is checked locally, not by CI, because pushes made with the job's token start no workflow ([Triggering a workflow](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/trigger-a-workflow)).
- Bad: while the suspension lasts, upstream fixes, security fixes among them, do not reach `pixi.lock`.
- Bad: the audit covers Python distributions only, and nothing audits the native libraries from conda-forge ([pip-audit](https://github.com/pypa/pip-audit)).
- Neutral: a second run on the same day fails visibly, because its branch already exists and is never force-pushed.
- Risk: an update brings in a compromised package whose change in the lock looks routine.
  The audit catches only known vulnerabilities; we would notice a malicious package only by reviewing the diff or by a later advisory.

### Confirmation

- The workflow `.github/workflows/weekly.yml` sets `permissions: {}` at the top, `contents: read` on `update`, and `contents: write` on `push`.
  No other workflow in `.github/workflows/` grants a write permission to contents.
- In `update`, the checkout sets `persist-credentials: false`, pixi runs with `cache: false`, and the starting commit is recorded before any dependency code runs.
- The script in `push` turns off git hooks and checks that the starting commit is a 40-character SHA and an ancestor of `refs/remotes/origin/dev`.
  It refuses an artifact that is not a regular file or is a symbolic link, and passes the token to git only through `GIT_CONFIG_*` variables for the push itself.
- `pixi run check` runs `zizmor` over `.github/workflows/`, whose `excessive-permissions` and `artipacked` audits flag broad permissions and stored git credentials ([zizmor audits](https://docs.zizmor.sh/audits/)).
- Our review checks that a `ty` upgrade gets its own branch and that each update branch is checked locally before the merge, and nothing automated checks either.
- The suspension of local updates is a working rule; nothing in the repository enforces it.

## Pros and Cons of the Options

### A Split Workflow with a Read-Only Update Job (Chosen)

The `update` job resolves, installs, and audits with `contents: read`, and uploads `pixi.lock`.
The `push` job, with `contents: write`, commits that file to a new branch without running anything from it.

- Good, because package code and the write token never share a job.
- Good, because it needs no pull request permission, no bot account, and no stored credential.
- Bad, because the artifact passes from the `update` job to the job that holds the write token, so that job can only check its shape, not its content.
- Neutral, because the branch is checked locally rather than by CI, which matches our local gate for now.

### A Weekly `pixi update` Pull Request, as First Planned

A scheduled job runs `pixi update` and opens a pull request, as pixi's own recipe does ([pixi, lockfile updates with GitHub Actions](https://pixi.prefix.dev/latest/integration/ci/updates_github_actions/)).

- Good, because the diff and its discussion appear in a pull request, which is the usual review surface.
- Bad, because the update and the write permissions run in one job.
- Bad, because a pull request opened with the job's token starts no CI, and we open no pull requests into `dev` ([ADR 0051](0051-branches-review-batches-and-merges.md)).

### One Job That Updates, Audits, and Pushes

A single job with `contents: write` runs `pixi update`, the audit, and the push.

- Good, because it is the simplest workflow, with no artifact.
- Bad, because code from newly resolved packages would run next to a token that can write to the repository.

### A Hosted Update Bot Such as Renovate

Renovate opens pull requests that maintain `pixi.lock` ([Renovate pixi manager](https://docs.renovatebot.com/modules/manager/pixi/)).

- Good, because it batches, schedules, and describes updates with no workflow of our own to maintain.
- Bad, because Renovate itself says that the solve can run arbitrary code.
  That solve would run under a bot that holds a credential to our repository.
- Bad, because it works through pull requests, which our process does not use for `dev`.
- Neutral, because Dependabot, the bot built into GitHub, does not update `pixi.lock` at all ([Dependabot supported ecosystems](https://docs.github.com/en/code-security/dependabot/ecosystems-supported-by-dependabot/supported-ecosystems-and-repositories)).

## Open Questions and Further Research

- How dependency updates are isolated from the development machine's credentials, which is the pending decision that the suspension waits for.
  We would find out by comparing options such as a disposable container or virtual machine without the developer's credentials, a separate account, or running every solve in CI only, against the threat model (research priority: high).
- Whether to add a cooldown, so that an update never takes a package version younger than a few days.
  The pixi setting `exclude-newer` accepts a relative duration for this purpose ([pixi manifest](https://pixi.prefix.dev/latest/reference/pixi_manifest/)), and Dependabot offers the same idea ([Dependabot options](https://docs.github.com/en/code-security/dependabot/dependabot-version-updates/configuration-options-for-the-dependabot.yml-file)).
  A cooldown also delays security fixes, so the trade-off needs data.
  We would find out by measuring, over past advisories for our dependencies, how soon malicious releases were withdrawn and how soon fixes were needed (research priority: high).
- Whether the `push` job should check more than whether the artifact is a regular file, for example that `pixi.lock` parses and names only the channels and indexes that `pixi.toml` allows.
  Such a check would catch some tampering by a malicious package in the `update` job before review.
  We would find out by writing the check as a small script with no dependencies and testing it against altered lockfiles (research priority: medium).
- How to audit the native libraries from conda-forge, which `pip-audit` does not cover ([pip-audit](https://github.com/pypa/pip-audit)).
  We would survey the scanners that read Conda package metadata (research priority: medium).
- How updates should be tested once hosted CI becomes a source of truth again, since a push with the job's token starts no workflow.
  One alternative is a GitHub App token or a personal access token, each a new credential to protect.
  The other is dispatching CI with the job token, since "`workflow_dispatch` and `repository_dispatch` events always create workflow runs" ([Triggering a workflow](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/trigger-a-workflow)).
  That route would add a further write permission (`actions: write`) to the job that holds the token (research priority: medium).
- Whether to render each lock diff for review with a tool such as `pixi-diff-to-markdown`, as pixi's recipe does, without running it in the job that holds the write token (research priority: low).

## Related Decisions

- [ADR 0039](0039-toolchain-pixi-hatchling-ruff.md): pixi and `pixi.lock`, which pins every package.
- [ADR 0041](0041-pixi-environments-and-dependency-floors.md): the environments that the audit installs and checks.
- [ADR 0042](0042-ty-type-gate-and-anyio-argument-rule.md): `ty` is pinned, and its upgrade always gets its own branch.
- [ADR 0046](0046-local-gates-as-the-source-of-truth.md): the workflow starts only by hand, and `pixi run check` is the gate for the update branch.
- [ADR 0051](0051-branches-review-batches-and-merges.md): the update branch is squash-merged into `dev` like any feature branch.
- [ADR 0055](0055-releases-through-trusted-publishing.md): the release workflow applies the same split between building and the permission that can publish.

## References

1. [pixi update](https://pixi.prefix.dev/latest/reference/cli/pixi/update/).
   prefix.dev, pixi documentation, latest.
   Accessed 2026-11-28.
2. [Secure installs](https://pip.pypa.io/en/stable/topics/secure-installs/).
   pip developers, stable documentation.
   Accessed 2026-11-28.
3. [Automated dependency updates for pixi](https://docs.renovatebot.com/modules/manager/pixi/).
   Renovate documentation, current.
   Accessed 2026-11-28.
4. [GitHub Actions job token](https://docs.github.com/en/actions/concepts/security/github_token).
   GitHub Docs, current page.
   Accessed 2026-11-28.
5. [Workflow syntax for GitHub Actions](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax).
   GitHub Docs, current page.
   Accessed 2026-11-28.
6. [Triggering a workflow](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/trigger-a-workflow).
   GitHub Docs, current page.
   Accessed 2026-11-28.
7. [Dependabot supported ecosystems and repositories](https://docs.github.com/en/code-security/dependabot/ecosystems-supported-by-dependabot/supported-ecosystems-and-repositories).
   GitHub Docs, current page.
   Accessed 2026-11-28.
8. [Dependabot options reference](https://docs.github.com/en/code-security/dependabot/dependabot-version-updates/configuration-options-for-the-dependabot.yml-file).
   GitHub Docs, current page.
   Accessed 2026-11-28.
9. [Troubleshooting Dependabot on GitHub Actions](https://docs.github.com/en/code-security/dependabot/troubleshooting-dependabot/troubleshooting-dependabot-on-github-actions).
   GitHub Docs, current page.
   Accessed 2026-11-28.
10. [Updating lock files with GitHub Actions](https://pixi.prefix.dev/latest/integration/ci/updates_github_actions/).
    prefix.dev, pixi documentation, latest.
    Accessed 2026-11-28.
11. [Keeping your GitHub Actions and workflows secure part 1: preventing pwn requests](https://securitylab.github.com/resources/github-actions-preventing-pwn-requests/).
    Jaroslav Lobačevski, GitHub Security Lab, 2021-08-03.
    Accessed 2026-11-28.
12. [Secure use reference](https://docs.github.com/en/actions/reference/security/secure-use).
    GitHub Docs, current page.
    Accessed 2026-11-28.
13. [Ultralytics, template injection, and zizmor](https://blog.yossarian.net/2024/12/06/zizmor-ultralytics-injection).
    William Woodruff, 2024-12-06.
    Accessed 2026-11-28.
14. [zizmor audit rules](https://docs.zizmor.sh/audits/).
    zizmor project, current documentation.
    Accessed 2026-11-28.
15. [pip-audit](https://github.com/pypa/pip-audit).
    Python Packaging Authority, repository README.
    Accessed 2026-11-28.
16. [pixi manifest](https://pixi.prefix.dev/latest/reference/pixi_manifest/).
    prefix.dev, pixi documentation, latest.
    Accessed 2026-11-28.
17. [Securing the supply chain](https://prefix.dev/blog/securing-the-supply-chain).
    Wolf Vollprecht and Pavel Zwerschke, prefix.dev, 2026-04-21.
    Accessed 2026-11-28.
