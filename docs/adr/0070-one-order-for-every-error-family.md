# ADR 0070: One Order for Every Error Family, from an Interrupt First to Drift Last

## Status

Accepted

## Date

2026-11-30

## Decision in Brief

When a group of errors holds several, provsnap raises the first of them in one fixed order: an interrupt (exit 130); integrity (4); license blocked (3); usage (2); upstream (6); store (7); internal (1); and drift (5), which is raised only when nothing failed.
A data error stands with the family that its origin gives it, and an exception that is not provsnap's stands with internal.
Ties break by provsnap's errors first, then by code, then by message, never by timing, and the whole group stays attached as the cause.
This order extends the order of five families that [ADR 0009](0009-anyio-for-concurrency.md) and [ADR 0013](0013-exit-codes-and-error-model.md) set, and keeps those five in their order.
We chose it because the network milestone's own code can put a usage error, an upstream error, a store error, an internal error, and an interrupt into one group.
Under the earlier order, four of provsnap's nine error families, an interrupt, and any foreign exception had no place.

## Context and Problem Statement

Provsnap runs its work in `anyio` task groups ([ADR 0009](0009-anyio-for-concurrency.md)).
When several tasks of a group fail, the group raises an exception group, which Python defines in two forms ([Python built-in exceptions](https://docs.python.org/3/library/exceptions.html)).
A `BaseExceptionGroup` "can wrap any exception", while an `ExceptionGroup` wraps only exceptions derived from `Exception`.
Groups nest, and a group that holds a `KeyboardInterrupt` is a `BaseExceptionGroup`.
[ADR 0013](0013-exit-codes-and-error-model.md) says that the public API never raises an exception group: the engine boundary turns a group into one typed error by a fixed precedence, integrity, license, upstream, store, internal, and keeps the group as its `__cause__`.
[ADR 0009](0009-anyio-for-concurrency.md) states the same rule.

That order places five families.
The error hierarchy in `src/provsnap/_core/errors.py` has nine: internal, usage, license blocked, integrity, drift, upstream, store, interrupted, and data.
Usage, drift, data, and interrupted have no place, and nothing says where a `KeyboardInterrupt`, a `SystemExit`, or an exception that is not provsnap's falls.
A data error is a rejection under the lock specification whose exit code follows the origin of the rejected input ([ADR 0013](0013-exit-codes-and-error-model.md)).
It exits 2 for the user's input, 6 for bytes fetched in this run, 4 for bytes that a lock pins, and 1 for what provsnap ships or builds.
The network milestone, M2a ([ADR 0052](0052-milestones-with-local-exit-criteria.md)), brings the first code that can mix these in one group.
There a rate set above a provider's maximum is a usage error, a failed request an upstream error, an unusable lock directory a store error, and a defect an internal error, and the user can interrupt at any time.

Three properties matter in a choice.
The code that a shell or a continuous-integration job sees must mean one thing.
The choice must not depend on which task happened to fail first, or two runs of one failure would report different codes.
And the error that is not chosen must not be lost, since [ADR 0009](0009-anyio-for-concurrency.md) names the risk that "a second, unrelated failure is visible only in `__cause__`", and asks how a user should see the errors that the order hides.

So the question this record answers is where every error family, an interrupt, and a foreign exception stand when a group holds several.

## Decision Drivers

- An alarm about the data, a hash that does not match or a license that blocks, is never hidden behind a passing failure.
- A user who stops a run sees that the run was stopped, as exit 130 tells a shell.
- The code reported points the user at the thing they can act on first.
- The same group gives the same error on every run, whatever order its tasks failed in.
- Every family has exactly one place, and the five places already approved keep their order.
- No member of a group is lost, and none leaks a secret when the group is printed.

## Prior Art and Market

Tools that run many pieces of work and exit with one code choose among failures by a fixed ranking, and keep "the result differed" apart from "something went wrong".

- **GNU `xargs`** exits 123 "if any invocation of the command exited with status other than 0 or 255" ([`xargs` manual page](https://man7.org/linux/man-pages/man1/xargs.1.html)).
  It exits 124 if the command exited with 255, 125 if it was killed by a signal, 126 if it cannot be run, 127 if it is not found, and 1 "if some other error occurred".
- **`diff`** reports a result apart from a failure: "Exit status is 0 if inputs are the same, 1 if different, 2 if trouble" ([`diff` manual page](https://man7.org/linux/man-pages/man1/diff.1.html)).
  Provsnap's drift is a result of the same kind, a comparison that finished and found a difference.
- **The test runner pytest** gives each kind of outcome its own code: 1 when "some of the tests failed", 2 when "Test execution was interrupted by the user", 3 for an internal error, and 4 for a usage error ([pytest exit codes](https://docs.pytest.org/en/stable/reference/exit-codes.html)).
- **Python's exception groups**, from PEP 654, keep every member, nested groups included, and leave the choice of what to report to the code that catches them ([Python built-in exceptions](https://docs.python.org/3/library/exceptions.html)).

| Tool | Units of work | How one code is chosen | A difference apart from a failure |
| --- | --- | --- | --- |
| GNU `xargs` | One command per batch of arguments | A fixed ranking of kinds of failure | Not applicable |
| `diff` | One comparison | Trouble before a difference | 1 for a difference, 2 for trouble |
| pytest | Many tests | A code for each kind of outcome | Not applicable |
| Provsnap | Tasks in a group | A fixed order of families, with fixed tie-breaks | Drift, 5, raised only when nothing failed |

The people who care are those who run provsnap in scripts and continuous integration, where the exit code decides what happens next, and those who must trust that an integrity failure is never reported as something milder.

## Considered Options

1. The order of the Decision in Brief, with its tie-breaks and its rules for data errors, foreign exceptions, nested groups, and exits that pass through (chosen).
2. The five approved places only, with the other families left without a place.
3. Defects first of all, before integrity, so that a bug is never masked by a typed failure.
4. Usage after upstream and store, so that the five approved places stay next to one another.
5. Drift before the failures that leave a run incomplete.
6. Integrity before an interrupt.
7. An interrupt first, and the rest in the approved order of five.

## Decision Outcome

We chose option 1.
An interrupt stands first because the user asked the run to stop, and a shell that sees 130 reads "stopped".
The other members of the group are then most often the stop's own effects, since a request canceled in flight surfaces as a failure.
Integrity and license blocked follow, because a hash that does not match and a decision about what may leave the machine must not be hidden behind a transient failure, or a retry would look like the fix.
Usage stands before upstream and store because the user's input stays wrong on a retry, while a failure upstream or on the machine may not come back.
Reporting the input sends the user to the one thing they can fix now.
Upstream then store keeps the approved order, since a full disk or a locked store often follows from work that an upstream failure already cut short.
Internal stands after the typed failures because a defect beside one is most often that failure's by-product, such as a cleanup that trips after a request fails.
The group stays attached, so the defect is never lost, and a group of nothing but defects exits 1.
Drift stands last because it is a verdict on a comparison that finished, and beside any failure the comparison did not finish.

An interrupt first can hide an integrity alarm behind a stop.
We accept that because an interrupted run promotes nothing and meets the mismatch again on the next run, and because the command-line tool prints the code of every member, so the alarm still reaches the user.

### Rules

- When a group holds several errors, the error raised is the first member in this order:
    1. An interrupt, a `KeyboardInterrupt` raised again as itself or a `RunInterruptedError`: exit 130.
    2. Integrity, and a data error whose input was bytes that a lock pins: exit 4.
    3. License blocked: exit 3.
    4. Usage, and a data error whose input was the user's: exit 2.
    5. Upstream, and a data error whose input was bytes fetched in this run: exit 6.
    6. Store: exit 7.
    7. Internal, a data error in what provsnap ships or builds, and any exception that is not provsnap's, which is wrapped in an `InternalError`: exit 1.
    8. Drift: exit 5, raised only when no member stands at places 1 to 7.
- A data error carries its origin before it can enter a group, and the code that knows the origin attaches it; a data error without an origin stands at place 7.
- Nested groups are ranked by their leaves, `BaseExceptionGroup` included.
- A cancellation is not a member for this purpose, and a group that holds only cancellations stays a cancellation.
- A `SystemExit` passes through as itself; it stands after an interrupt and before every other place.
- Among several members of one place, a provsnap error stands before an exception that is not provsnap's; then the one whose string code sorts first; then the one whose message sorts first.
  The ranking never depends on timing, though which members a group holds can, because the first failure cancels its siblings.
- The whole group stays the `__cause__` of the error raised.
  A member that is not provsnap's is kept redacted before the group is chained, so no chained text holds an unredacted URL ([ADR 0065](0065-redacting-http-library-log-records.md)).
- The command-line tool prints the code of every member of the group, so an interrupt never hides an integrity alarm from the user.
- This order extends the precedence of [ADR 0009](0009-anyio-for-concurrency.md) and [ADR 0013](0013-exit-codes-and-error-model.md), whose five places keep their order.

### Consequences

- Good: every family, an interrupt, a `SystemExit`, a cancellation, and a foreign exception each have a place, so no group is left to chance.
- Good: the same group gives the same error on every run, because ties break by kind, code, and message, never by which task failed first.
- Good: a data error exits with the code its origin gives it, as [ADR 0013](0013-exit-codes-and-error-model.md) requires, wherever in a group it arises.
- Good: the code of every member reaches the user through the command-line tool, which answers the open question of [ADR 0009](0009-anyio-for-concurrency.md) on hidden errors for that tool.
- Bad: an interrupt hides every other member's code from a script that reads only the exit status.
- Bad: every place that raises a data error must attach its origin before the error can join a group, one more thing to get right and to test.
- Neutral: which members a group holds can still differ between runs of one failure, because the first failure cancels its siblings; a test may expect the ranking of a given group, never the group itself.
- Risk: a member wrongly ranked, or a data error with the wrong origin, would report a milder code than the truth, such as an integrity failure reported as a usage error.
  The tests of the bridge take one member from each place and expect the first, and test each tie, so we would notice a wrong rank there.

### Confirmation

- Nothing checks this order yet: the bridge that converts a group arrives with the network milestone, M2a, and the command-line tool with M3a ([ADR 0052](0052-milestones-with-local-exit-criteria.md)).
- The bridge's tests are to take one member from each place and expect the first, test each tie-break, rank the leaves of nested groups, and check that a data error without an origin stands at place 7.
- The interrupt test of [ADR 0009](0009-anyio-for-concurrency.md) expects exit 130 from a run that the user stops.
- The command-line tool's tests, in M3a, are to check that it prints the code of every member.

## Pros and Cons of the Options

### One Order for Every Family

The eight places of the Rules, with their tie-breaks and their rules for data errors, foreign exceptions, nested groups, and exits that pass through.

- Good, because every kind of member has one place, and the five approved places keep their order.
- Good, because the alarms about the data stand before every failure except the user's own stop.
- Good, because ties break without the clock.
- Bad, because an interrupt can hide an integrity alarm from a script that reads only the exit status.

### The Five Approved Places Only

The order stays integrity, license, upstream, store, internal, and nothing else is placed.

- Good, because nothing changes.
- Bad, because a group that holds a usage error, drift, a data error, an interrupt, or a foreign exception would be converted by a rule nobody wrote down.

### Defects First

Internal errors stand before integrity, so that a bug is never masked by a typed failure.

- Good, because a defect in provsnap could never hide behind any other error.
- Bad, because it reverses the approved place of internal, and it would report a cleanup's by-product in place of the failure that caused it.

### Usage After Upstream and Store

The five approved places stay next to one another, and usage follows them.

- Good, because the approved order would read without a break.
- Bad, because a user whose input is wrong would be told to retry a transient failure first, and the input would still be wrong after the retry.

### Drift Before the Failures That Leave a Run Incomplete

Drift stands before upstream, store, and internal.

- Good, because a difference from the lock would be reported even when something else went wrong.
- Bad, because a comparison that did not finish would be reported as a verdict.

### Integrity Before an Interrupt

Integrity stands first, and an interrupt second.

- Good, because an integrity alarm would never hide behind a stop, even from a script that reads only the exit status.
- Bad, because a run that the user stopped would exit 4, not 130, whenever a mismatch was among the members, though an interrupted run promotes nothing and meets the mismatch again on the next run.

### An Interrupt First, and the Rest in the Approved Order

An interrupt stands first, the five approved places follow in their order, and nothing else is placed.

- Good, because it adds only the one place that every other choice also gives an interrupt.
- Bad, because a group that holds a usage error, drift, a data error, or a foreign exception would still be converted by a rule nobody wrote down, as with the five places alone.

## Open Questions and Further Research

- Where does a `BaseException` that is neither an interrupt nor a `SystemExit`, such as one that a third-party plugin raises, stand?
  The order places any exception that is not provsnap's at internal; whether that covers a `BaseException` that is not an `Exception` is open (research priority: low).
- Should the run journal also record every member of the group, for users of the library who do not go through the command-line tool?
  [ADR 0009](0009-anyio-for-concurrency.md) raised the question, and this record answers it for the command-line tool alone (research priority: low).
- Does placing the interrupt first ever hide an integrity alarm that matters, for example in a continuous-integration job that is canceled at a timeout?
  A review of how such jobs report a canceled step would tell us whether the printed codes reach the people who need them (research priority: low).

## Related Decisions

- [ADR 0001](0001-record-architecture-decisions.md): a decision changes only by a new record, so this record extends the precedence of ADR 0009 and ADR 0013 without editing them.
- [ADR 0009](0009-anyio-for-concurrency.md): the task groups, the bridge, and the first order of five families.
- [ADR 0013](0013-exit-codes-and-error-model.md): the exit codes, the families, and the origin rule for data errors.
- [ADR 0052](0052-milestones-with-local-exit-criteria.md): the network milestone, where the bridge lands, and M3a, where the command-line tool lands.
- [ADR 0065](0065-redacting-http-library-log-records.md): the redaction that the chained group keeps.

## References

1. [Built-in Exceptions](https://docs.python.org/3/library/exceptions.html), section "Exception groups".
   Python Software Foundation, Python 3.15.2 documentation.
   Accessed 2026-11-30.
2. [`xargs`(1)](https://man7.org/linux/man-pages/man1/xargs.1.html).
   The Linux man-pages project, GNU findutils.
   Accessed 2026-11-30.
3. [`diff`(1)](https://man7.org/linux/man-pages/man1/diff.1.html).
   The Linux man-pages project, GNU diffutils.
   Accessed 2026-11-30.
4. [Exit codes](https://docs.pytest.org/en/stable/reference/exit-codes.html).
   pytest documentation, stable.
   Accessed 2026-11-30.
