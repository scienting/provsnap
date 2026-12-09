# Property Tests

Property-based tests, written with Hypothesis, for the invariants of the pure core: canonical JSON, record hashing, record-set roots that do not depend on row order, license folding, date windows, and the sequence digest.

The sensitivity tests belong here too.
Changing any hashed field must change the record-set root, and changing a field outside the hashed content must leave the snapshot ID alone.
So do the differential tests that compare provsnap with the independent verifier in `tests/oracle/`, because that directory may not import provsnap.

## When It Runs

- In `pixi run check` and `pixi run test`, in every test environment: Python 3.12 to 3.15, and Python 3.12 with the lowest supported dependency versions.
- The gate uses the `check` Hypothesis profile, which derandomizes, so a failure repeats exactly on a run with the same hash seed.
  `tests/conftest.py` stops a gate run that selects any other profile, and fails any test whose own `@settings` stop derandomizing or add an example database.
- Each run also hashes strings with a new random seed, which the test task prints as `hash seed: PYTHONHASHSEED=<seed>` before pytest starts.
  A strategy that iterates over a set of strings would draw different examples under each seed, so sort the set first.
  To repeat a run, set the printed seed, as [Repeating a Test Run](../../CONTRIBUTING.md#repeating-a-test-run) in `CONTRIBUTING.md` describes.
- For an exploratory run with random seeds, outside the gate, set `PROVSNAP_HYPOTHESIS_PROFILE=dev`.
- `pixi run mutation` uses the `mutation` profile, which is derandomized with fewer examples, and prints its hash seed in the same way.

The network guard applies, so these tests reach nothing beyond loopback.
