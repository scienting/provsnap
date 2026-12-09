# ADR 0055: Releases Through PyPI Trusted Publishing

## Status

Accepted

## Date

2026-11-27

## Decision in Brief

We build and publish releases with `.github/workflows/release.yml`, from a `v*` tag, through PyPI trusted publishing with PEP 740 attestations, so no API token is stored anywhere.
A read-only `build` job builds fresh from `pixi.lock`, the project's pixi lockfile, with no cached environment, and a separate `publish` job, in the `pypi` environment and holding only `id-token: write`, uploads the files.
Beyond the jobs, only two settings made before the first release stop an unintended publish: a protected `pypi` environment on GitHub and a trusted publisher on PyPI.
Two further rules apply: the workflow starts only by hand, never before 0.1, and we do not reserve the name `provsnap` on PyPI before then.

## Context and Problem Statement

We publish provsnap to PyPI from GitHub Actions.
Our first plan ruled out long-lived tokens for releases.
PyPI trusted publishing replaces a stored API token with the job's short-lived OpenID Connect (OIDC) identity.
The job exchanges "short-lived identity tokens", and the PyPI token it receives is "only valid for 15 minutes from time of creation" ([PyPI trusted publishers](https://docs.pypi.org/trusted-publishers/)).
The GitHub publisher itself is registered by "the repository owner's name, the repository's name, and the filename of the GitHub Actions workflow", and optionally "the name of a GitHub Actions environment" ([PyPI publisher fields](https://docs.pypi.org/trusted-publishers/adding-a-publisher/)).
Those fields mean that PyPI checks the workflow file name and the GitHub environment, not the git ref.

That leaves the ref to GitHub.
PyPI warns that "anybody who can unconditionally commit to your repository can also modify your publishing workflow to make it trigger on events you may not intend".
The same page says that this risk "can be mitigated by using a dedicated environment", one in which people approve each run by hand ([Trusted publishers security model](https://docs.pypi.org/trusted-publishers/security-model/)).
GitHub environments can restrict which "branches and tags can deploy to the environment" and can require a reviewer to "approve workflow jobs that reference the environment".
Required reviewers are "only available for public repositories" on GitHub Free, and deployment branch and tag rules are offered to private repositories only on paid plans ([Deployments and environments](https://docs.github.com/en/actions/reference/workflows-and-actions/deployments-and-environments)).

The repository is private on GitHub Free until the 0.1 release, and there are no tags before 0.1 ([ADR 0054](0054-no-tags-before-0-1.md)).

Recent incidents show where publishing pipelines fail.
Four ultralytics releases on PyPI were malicious in December 2024, and PyPI's analysis says that "No security flaw in PyPI was used".
The attack "targeted the GitHub Actions cache" used in the build, and the last two releases were uploaded with a PyPI API token that had not been revoked and "was still available to the GitHub Actions workflow" ([PyPI blog, ultralytics](https://blog.pypi.org/posts/2024-12-11-ultralytics-attack-analysis/)).
The entry point was a workflow on the "fundamentally dangerous workflow trigger (`pull_request_target`)" with "a classic GitHub Actions template injection", and the first two malicious releases were published through trusted publishing, with attestations, from the poisoned build ([Woodruff 2024](https://blog.yossarian.net/2024/12/06/zizmor-ultralytics-injection)).
A second incident followed: the `tj-actions/changed-files` action was compromised in March 2025 (CVE-2025-30066), "potentially enabled by a compromise of another GitHub Action" ([CISA alert](https://www.cisa.gov/news-events/alerts/2025/03/18/supply-chain-compromise-third-party-tj-actionschanged-files-cve-2025-30066-and-reviewdogaction)).
The attackers "retroactively modified multiple version tags to reference a malicious commit", which "extracted secrets from the Runner Worker process memory and printed them in GitHub Actions logs" ([`GHSA-mrrh-fwg8-r2c3`](https://github.com/advisories/GHSA-mrrh-fwg8-r2c3)).

## Decision Drivers

- No long-lived release credential exists that could leak.
- Only a reviewed tag can lead to a publish, and the control that enforces it cannot be edited by anyone with write access.
- The code that builds the release runs without the permission to publish.
- The release is built fresh, so nothing from another run can reach it.
- Each published file carries verifiable provenance that ties it to our workflow.
- Nothing is published before 0.1, and the workflow can be written and audited before then.
- The workflow passes a static audit of known GitHub Actions weaknesses.

## Prior Art and Market

- **GitHub's OIDC identity:** A job's OIDC token is "only valid for a single job", and carries claims such as `repository`, `ref`, `environment`, and `job_workflow_ref` ([GitHub OIDC](https://docs.github.com/en/actions/concepts/security/openid-connect)).
- **Trusted publishing on PyPI and elsewhere:** PyPI added trusted publishing in April 2023, and the OpenSSF lists RubyGems.org, npm, crates.io, NuGet, and several other registries as supporting it.
  The OpenSSF's stated goal is to "reduce the need for long-lived tokens or credentials to be shared with external systems".
  It also notes that a disclosed short-lived token stays usable until it expires ([OpenSSF, Trusted publishers for all package repositories](https://repos.openssf.org/trusted-publishers-for-all-package-repositories)).
- **Sigstore:** Sigstore's Fulcio issues "a short-lived certificate bound to the provided identity and public key", and every signing is recorded in "an immutable, append-only ledger known as Rekor" ([Sigstore overview](https://docs.sigstore.dev/about/overview/)).
- **PEP 740 attestations:** PEP 740, created in January 2024 and now Final, adds "digitally signed attestations" to uploads, where "Each bundle corresponds to a signing identity (such as a Trusted Publishing identity)" ([PEP 740](https://peps.python.org/pep-0740/)).
  On PyPI, attestations bind a file to "a strong cryptographic digest of its contents", and GitHub Actions, GitLab CI/CD, and Google Cloud identities can sign them ([PyPI attestations](https://docs.pypi.org/attestations/)).
- **The PyPA publish action:** The action, `pypa/gh-action-pypi-publish`, needs `id-token: write` and advises: "only set the `id-token: write` permission in the job that does publishing, not globally".
  It also recommends separating building from publishing so that "any scripts maliciously injected into the build or test environment won't be able to elevate privileges".
  Its attestations are "on by default for all projects using Trusted Publishing" ([`gh-action-pypi-publish`](https://github.com/pypa/gh-action-pypi-publish)).
- **The zizmor tool:** The zizmor documentation calls the tool "a static analysis tool for your CI/CD" ([zizmor](https://docs.zizmor.sh/)), with audits such as `cache-poisoning`, `dangerous-triggers`, `excessive-permissions`, `template-injection`, `unpinned-uses`, and `use-trusted-publishing` ([zizmor](https://docs.zizmor.sh/audits/)).
  PyPI's ultralytics analysis names it as a place to start ([PyPI blog, ultralytics](https://blog.pypi.org/posts/2024-12-11-ultralytics-attack-analysis/)).

| Release setup | Long-lived secret | Who can trigger a publish | Provenance | Exposed to a poisoned cache |
| --- | --- | --- | --- | --- |
| API token as a repository secret | yes | Anyone who can run a workflow that reads the secret | None; the token uploads of ultralytics carried no attestations ([Woodruff 2024](https://blog.yossarian.net/2024/12/06/zizmor-ultralytics-injection)) | if the build restores one |
| Trusted publishing alone | no | Anyone with write access who can edit and run the named workflow ([security model](https://docs.pypi.org/trusted-publishers/security-model/)) | Attestations, on by default in the PyPA action ([`gh-action-pypi-publish`](https://github.com/pypa/gh-action-pypi-publish)) | if the build restores one |
| Trusted publishing with a protected environment | no | A run that a required reviewer approves, from an allowed ref | attestations | if the build restores one |
| Provsnap | no | A run from a `v*` tag that we approve | PEP 740 attestations | No; the build restores no cache |

The attestations matter to provsnap's users for a reason beyond supply-chain security: provsnap's product is a verifiable record of how a dataset was built.
A tool that makes that claim should itself be verifiable from the published file back to the workflow and commit that built it.

## Considered Options

1. Trusted publishing with attestations, from a two-job workflow, guarded by a protected environment and a registered publisher (chosen).
2. A PyPI API token stored as a repository secret.
3. A tagged empty build installed from TestPyPI through trusted publishing in M0, as first planned.
4. Reserving `provsnap` on PyPI before 0.1.
5. Relying on the tag guard alone.

## Decision Outcome

Chosen option: trusted publishing with attestations from a two-job workflow, because it leaves no release secret to leak and keeps the build's code away from the publishing permission.
It also builds every release fresh and puts the decision to publish in two settings that a branch edit cannot change.

### Rules

- We build and publish releases with `.github/workflows/release.yml`, from a `v*` tag, through PyPI trusted publishing with PEP 740 attestations.
  No API token is stored anywhere.
- The workflow has two jobs:
    - `build` holds only `contents: read`, restores no cached environment, and runs `pixi run --locked build`, which builds a fresh source distribution (sdist) and then a wheel from that sdist.
    - `publish` runs in the `pypi` environment, holds only `id-token: write`, and uploads the built files with attestations.
- Both jobs run only when the ref starts with `refs/tags/v`.
  That guard is defense in depth only.
- The workflow starts only by hand for now ([ADR 0046](0046-local-gates-as-the-source-of-truth.md)), and we never run it before the 0.1 release.
- Before the first release, we make two settings:
    - On GitHub, the `pypi` environment allows deployments only from `v*` tags and requires our review of each one.
    - On PyPI, a trusted publisher is registered for `scienting/provsnap`, with workflow `release.yml` and environment `pypi`.
- We do not reserve the name `provsnap` on PyPI before 0.1.

### Consequences

- Good: no release secret exists that could leak.
  The last two ultralytics releases depended on such a leftover token ([PyPI blog, ultralytics](https://blog.pypi.org/posts/2024-12-11-ultralytics-attack-analysis/)).
- Good: release files are always built fresh.
  A cached environment could carry a stale editable install or another run's files into the build, so the build restores none.
  The attack behind the first two ultralytics releases targeted a build cache of the same kind ([PyPI blog, ultralytics](https://blog.pypi.org/posts/2024-12-11-ultralytics-attack-analysis/)).
- Good: each release carries attestations that tie each file to our repository, workflow, and environment.
- Bad: the two settings, not the tag guard, are what stop an unintended publish.
  Anyone with write access can edit the guard on a branch and start the workflow from there.
- Bad: the environment settings become possible when the repository goes public at 0.1, so the first release waits for that step.
- Bad: attestations prove where a file was built, not that the source was benign; the first two malicious ultralytics releases carried valid attestations ([Woodruff 2024](https://blog.yossarian.net/2024/12/06/zizmor-ultralytics-injection)).
- Risk: another party could register the name `provsnap` on PyPI first.
  We accept that risk while the repository is private.
  A pending trusted publisher, registered before its project exists, would not prevent it, because it "does not create a project or reserve a project's name until it is actually used to publish" ([Creating a project through OIDC](https://docs.pypi.org/trusted-publishers/creating-a-project-through-oidc/)).
- Risk: a compromised action in the workflow could act within the job that runs it.
  Every action in `release.yml` is pinned by its full commit hash (SHA), so a moved tag, as in the tj-actions compromise ([`GHSA-mrrh-fwg8-r2c3`](https://github.com/advisories/GHSA-mrrh-fwg8-r2c3)), would not change the code that runs.
- Neutral: writing the workflow and passing the `zizmor` audit are part of the exit criterion of M0 ([ADR 0052](0052-milestones-with-local-exit-criteria.md)).

### Confirmation

- The workflow `.github/workflows/release.yml` sets `permissions: {}` at the top, `contents: read` on `build`, and `id-token: write` on `publish`.
  The `build` job sets `cache: false` for pixi, and `publish` names the `pypi` environment and runs `pypa/gh-action-pypi-publish` with `attestations: true`.
  Both jobs carry the `startsWith(github.ref, 'refs/tags/v')` guard, and the only trigger is `workflow_dispatch`.
- `pixi run check` runs `zizmor .github/workflows/`, which audits the workflow for excessive permissions, cache poisoning, unpinned actions, and dangerous triggers among others ([zizmor](https://docs.zizmor.sh/audits/)).
- The two settings on GitHub and PyPI are not in the repository, so nothing in it can check them.
  We check them by hand before the first release, and the comment at the top of `release.yml` lists them.

## Pros and Cons of the Options

### Trusted Publishing with a Protected Environment (Chosen)

A two-job workflow publishes through trusted publishing with attestations, gated by a `pypi` environment that allows only `v*` tags and our review, and by a publisher registered on PyPI for that workflow and environment.

- Good, because there is no secret to steal, and the publishing token lives for at most 15 minutes ([PyPI trusted publishers](https://docs.pypi.org/trusted-publishers/)).
- Good, because the environment's review is the control PyPI itself recommends against edited workflows ([Trusted publishers security model](https://docs.pypi.org/trusted-publishers/security-model/)).
- Good, because the split keeps build code away from `id-token: write`, as the PyPA action advises ([`gh-action-pypi-publish`](https://github.com/pypa/gh-action-pypi-publish)).
- Bad, because the environment protection needs a public repository on our plan, so the first release waits for 0.1.

### A PyPI API Token Stored as a Repository Secret

Upload with a token kept in a GitHub secret.

- Good, because it works today in a private repository on any plan.
- Bad, because it is a long-lived credential, which our first plan rules out.
  A token left in a workflow published the last two malicious ultralytics releases ([PyPI blog, ultralytics](https://blog.pypi.org/posts/2024-12-11-ultralytics-attack-analysis/)), and secrets in a job were the target of the tj-actions compromise ([CISA alert](https://www.cisa.gov/news-events/alerts/2025/03/18/supply-chain-compromise-third-party-tj-actionschanged-files-cve-2025-30066-and-reviewdogaction)).

### A Tagged Empty Build Installed from TestPyPI in M0, as First Planned

Close M0 by publishing an empty tagged build to TestPyPI through trusted publishing and installing it.

- Good, because it would test the whole path, OIDC exchange included, before any real release.
- Bad, because it needs a tag, and there are none before 0.1 ([ADR 0054](0054-no-tags-before-0-1.md)).
- Bad, because it publishes before the environment protection can exist.
  We replaced it with a written, audited workflow that is never triggered before 0.1.

### Reserving `provsnap` on PyPI Before 0.1

Upload a placeholder release now so that no one else can take the name.

- Good, because it removes the squatting risk.
- Bad, because a placeholder upload needs either a token or a trusted publish, both of which we have ruled out before 0.1.
- Bad, because PyPI's terms treat a project that "has no functionality or is empty" as name squatting ([PEP 541](https://peps.python.org/pep-0541/)), so a placeholder would itself be the practice those terms forbid.

### Relying on the Tag Guard Alone

Trust the `startsWith(github.ref, 'refs/tags/v')` condition in the workflow to stop a publish from anything other than a tag.

- Good, because it needs no repository settings.
- Bad, because anyone with write access could edit it on a branch, and PyPI does not check the ref ([PyPI publisher fields](https://docs.pypi.org/trusted-publishers/adding-a-publisher/)).

## Open Questions and Further Research

- Who can create a `v*` tag once the repository is public, and whether a tag rule set should restrict it.
  The environment admits any `v*` tag, so the required review is the control that remains if anyone with write access can push one.
  We would study GitHub's tag rule sets and their availability on our plan when we prepare 0.1 (research priority: medium).
- How users should verify provsnap's attestations before installing it, and whether provsnap's own documentation should show them how.
  Attestations help only if someone checks them.
  We would survey the verification tools that exist for PEP 740 attestations and what installers do with them today (research priority: medium).
- Whether to publish to conda-forge or `prefix.dev` as well as PyPI, and with what provenance.
  Many research users install with Conda tools.
  The `prefix.dev` blog reports trusted publishing and Sigstore attestations of its own ([`prefix.dev`, Securing the supply chain](https://prefix.dev/blog/securing-the-supply-chain)).
  We would find out by asking early users how they install, and by reading conda-forge's submission process (research priority: medium).
- Whether the risk that someone registers `provsnap` first has grown, and what we would do if it happened.
  PEP 541 allows a name transfer through a support request when its criteria are met ([PEP 541](https://peps.python.org/pep-0541/)), and the outcome of such a request is not ours to decide.
  We would check the name's availability at each milestone boundary, which needs no upload (research priority: low).
- Whether a paid plan before 0.1, which would allow environment protection on a private repository ([Deployments and environments](https://docs.github.com/en/actions/reference/workflows-and-actions/deployments-and-environments)), is worth its cost for a rehearsal release.
  A rehearsal would run the workflow before 0.1, which the rules above forbid, so it would need a new record that changes that rule.
  We would weigh it only if a partner needs an installable build before 0.1 (research priority: low).

## Related Decisions

- [ADR 0046](0046-local-gates-as-the-source-of-truth.md): every workflow starts only by hand while the local gate is the source of truth.
- [ADR 0052](0052-milestones-with-local-exit-criteria.md): writing this workflow and passing `zizmor` is part of M0's exit criterion.
- [ADR 0054](0054-no-tags-before-0-1.md): there are no tags, and so no releases, before 0.1.
- [ADR 0051](0051-branches-review-batches-and-merges.md): like the protection of `main`, the environment protection waits for the repository to go public.
- [ADR 0056](0056-dependency-updates.md): applies the same rule, that untrusted code never runs next to a write permission, to dependency updates.

## References

1. [Publishing to PyPI with a trusted publisher](https://docs.pypi.org/trusted-publishers/).
   PyPI Docs, current documentation.
   Accessed 2026-11-28.
2. [PyPI: a trusted publisher for an existing project](https://docs.pypi.org/trusted-publishers/adding-a-publisher/).
   PyPI Docs, current documentation.
   Accessed 2026-11-28.
3. [Trusted publishers: security model and considerations](https://docs.pypi.org/trusted-publishers/security-model/).
   PyPI Docs, current documentation.
   Accessed 2026-11-28.
4. [Creating a PyPI project with a trusted publisher](https://docs.pypi.org/trusted-publishers/creating-a-project-through-oidc/).
   PyPI Docs, current documentation.
   Accessed 2026-11-28.
5. [Deployments and environments](https://docs.github.com/en/actions/reference/workflows-and-actions/deployments-and-environments).
   GitHub Docs, current page.
   Accessed 2026-11-28.
6. [Supply-chain attack analysis: Ultralytics](https://blog.pypi.org/posts/2024-12-11-ultralytics-attack-analysis/).
   The Python Package Index Blog, 2024-12-11.
   Accessed 2026-11-28.
7. [Ultralytics, template injection, and zizmor](https://blog.yossarian.net/2024/12/06/zizmor-ultralytics-injection).
   William Woodruff, 2024-12-06.
   Accessed 2026-11-28.
8. [Supply chain compromise of third-party tj-actions/changed-files (CVE-2025-30066) and reviewdog/action-setup@v1 (CVE-2025-30154)](https://www.cisa.gov/news-events/alerts/2025/03/18/supply-chain-compromise-third-party-tj-actionschanged-files-cve-2025-30066-and-reviewdogaction).
   CISA, 2025-03-18, updated 2025-03-26.
   Accessed 2026-11-28.
9. [GHSA-mrrh-fwg8-r2c3](https://github.com/advisories/GHSA-mrrh-fwg8-r2c3).
   GitHub Advisory Database, advisory for CVE-2025-30066.
   Accessed 2026-11-28.
10. [Trusted publishers for all package repositories](https://repos.openssf.org/trusted-publishers-for-all-package-repositories).
    OpenSSF Securing Software Repositories Working Group, current document.
    Accessed 2026-11-28.
11. [OpenID Connect](https://docs.github.com/en/actions/concepts/security/openid-connect).
    GitHub Docs, current page.
    Accessed 2026-11-28.
12. [PEP 740: Index support for digital attestations](https://peps.python.org/pep-0740/).
    William Woodruff, Facundo Tuesca, Dustin Ingram, 2024-01-08.
    Accessed 2026-11-28.
13. [PyPI attestations](https://docs.pypi.org/attestations/).
    PyPI Docs, current documentation.
    Accessed 2026-11-28.
14. [Sigstore overview](https://docs.sigstore.dev/about/overview/).
    Sigstore project, current documentation.
    Accessed 2026-11-28.
15. [pypa/gh-action-pypi-publish](https://github.com/pypa/gh-action-pypi-publish).
    Python Packaging Authority, repository README.
    Accessed 2026-11-28.
16. [zizmor audit rules](https://docs.zizmor.sh/audits/).
    zizmor project, current documentation.
    Accessed 2026-11-28.
17. [zizmor](https://docs.zizmor.sh/).
    zizmor project, current documentation.
    Accessed 2026-11-28.
18. [PEP 541: Package index name retention](https://peps.python.org/pep-0541/).
    Łukasz Langa, Final.
    Accessed 2026-11-28.
19. [Securing the supply chain](https://prefix.dev/blog/securing-the-supply-chain).
    Wolf Vollprecht and Pavel Zwerschke, prefix.dev, 2026-04-21.
    Accessed 2026-11-28.
