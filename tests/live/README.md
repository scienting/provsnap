# Live Tests

Small real recipes run against each provider: the RCSB PDB, PubChem, and ChEMBL.
They show that each adapter still works against the live service.
They never decide whether a change is correct, because upstream data and availability change on their own.

## When It Runs

Never in `pixi run check` or in the test tasks that it runs.

- The `_guards.plugin` pytest plugin, which every session in the repository loads, collects this directory only when `PROVSNAP_LIVE=1` is set, and deselects a live test named on the command line otherwise.
- The tasks that the gate runs, `test`, `cov`, and `doctest`, set `PROVSNAP_CHECK=1`, and the plugin stops any run that combines it with `PROVSNAP_LIVE=1`.

Run the suite deliberately, for example at a milestone boundary:

```sh
pixi run live
```

The `live` task sets `PROVSNAP_LIVE=1` and starts pytest on this directory through the same launcher as the other test tasks, which prints the run's hash seed.
Setting that seed again repeats the run's hash order, as [Repeating a Test Run](../../CONTRIBUTING.md#repeating-a-test-run) in `CONTRIBUTING.md` describes, but not the providers' data, which can change between runs.

These are the only tests that the network guard lets past loopback.
The guard is lifted for each live test, from its setup to its teardown, so only the test itself and its function-scoped fixtures may reach the network: module-, class-, package-, and session-scoped fixtures run guarded.
Child processes started by a live test get the environment from before the session, without the dead proxy and the guard's `sitecustomize.py`.

Build every HTTP client inside the live test, or in a function-scoped fixture.
A client built earlier, at import time or in a wider fixture, saw the session's dead proxy and keeps it.
Before and after each live test, the plugin drops the global opener that `urllib` caches, but it cannot reset other clients.

Keep the tests small and within each host's published rate limits.
A live failure is investigated, but it never blocks a merge.
