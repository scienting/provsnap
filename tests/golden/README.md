# Golden Tests

Full `lock` runs over committed fixtures, compared byte for byte with committed lockfiles.
One golden lock for each released lock version stays here permanently, so every released version remains readable and verifiable.
The same runs supply the snapshot IDs that must match across every test environment.

A golden lock is written by the code under test, so it catches a change in behavior, not a hash that was wrong from the start.
The independent verifier in `tests/oracle/` covers that case.

Regenerate a golden file only for an intended change to hashes or to the lock format, and record that change in the changelog as data-affecting.

## Comparing the Golden Identifiers

This is the replay criterion of "Determinism" in the lock specification (`docs/spec/lock-v1.md`) and of ADR 0029: recorded inputs give byte-identical `content` on every supported Python and on the lowest-dependency environment.
No planner exists before M2, so `builder.py` plays its part over the recorded inputs in `fixtures/`, with provsnap's pure core alone, and `oracle_ids.py` builds the same lock again with the independent verifier alone.
`fixtures/README.md` records the choices that lock-v1 leaves to a planner.

- `test_golden_ids.py` checks, in each test environment, that provsnap reproduces `golden-ids.json`, and that the verifier builds the same `content` and `licensing`, byte for byte.
- `pixi run golden-ids`, which `pixi run check` runs, builds the lock in `py312`, `py313`, `py314`, `py315`, and `py312-min`, each writing its canonical `content`, `licensing`, and IDs to `build/golden/`, and fails unless all five are the same bytes and give the committed IDs.
  The builder refuses any network call and reads only the fixtures.

## When It Runs

In `pixi run check` and `pixi run test`, in every test environment: Python 3.12 to 3.15, and Python 3.12 with the lowest supported dependency versions.
The network guard applies.

## Fixtures

The fixture rules in `tests/contract/README.md` apply here too, golden locks included: every file that is neither a Python source nor a `README.md` needs a `REUSE.toml` annotation naming `CC0-1.0` or `LicenseRef-public-domain`, never `Apache-2.0`.
