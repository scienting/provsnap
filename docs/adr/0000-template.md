# ADR `NNNN`: Title in Title Case

This template gives the format of every record in `docs/adr/`.
Copy it to `NNNN-short-title.md`, where `NNNN` is the next unused four-digit number, delete this introduction, and replace the guidance in each section with the record's own text.
The format builds on [MADR 4.0](https://adr.github.io/madr/), and [ADR 0001](0001-record-architecture-decisions.md) sets the rules for numbering, status, and approval.

Keep every heading below, in this order and in Title Case, even where a small decision needs only a line under one.
Most records run 1,200 to 2,500 words, and a small decision may be shorter.
Write for a reader outside the project, who should be able to check every claim without asking us.
The general writing rules are in the Writing section of `CONTRIBUTING.md`, and a record adds these:

- The title states the decision, not its topic: "The Lockfile Is the Product", not "Lockfiles".
- Every fact about another tool, a standard, a market, or a number from outside the project links its source in the sentence that states it, and the source is listed under References.
  Prefer primary sources: official documentation, specifications, release notes, repositories, and peer-reviewed papers.
- Say what is known, how it is known, and what is not known.
  A measurement gives its method and its size, a survey its sample, and a claim about another tool the documentation it rests on.
- A decided rule is written as decided, and a matter still open is written as open, under Open Questions and Further Research.
- Where we recorded no reason for a choice, write "We chose X" and give the facts, without supplying a reason after the fact.
- If research suggests that a decision is wrong or outdated, say so under Open Questions and Further Research, with the evidence.
  The rule itself changes only through a new record.
- Link another record by its number and file name, as in [ADR 0001](0001-record-architecture-decisions.md), and write a repository path in backticks, as in `src/provsnap/_core/`, never as a link.
- Put one sentence on each line, use no em dashes, and leave out marketing words.

## Status

Accepted.
When a later record replaces this one, this line becomes "Superseded by `NNNN`", and nothing else in this record changes.

## Date

The day we accepted the decision, as `YYYY-MM-DD`.
Research added to the record later does not change it.

## Decision in Brief

Two to four sentences: what we decided, and the main reason.
A reader who stops here knows the decision and why we made it.
Name the chosen option in the words that Considered Options uses.

## Context and Problem Statement

The problem, the forces at play, and the facts that bear on the decision, each with its source.
Explain each term the first time it appears, unless an earlier record defines it and this one links to that record.
End with the question this record answers, in one sentence.

## Decision Drivers

- Four to eight criteria that the options are judged by, one to a line.
- Each criterion is one that a reader can apply to every option.

## Prior Art and Market

How comparable tools, standards, and projects solve the same problem, and where provsnap sits among them.
Name each one, say what it does about this problem, and link its documentation.
Where the decision touches the people who use provsnap, such as researchers, labs, companies, and data publishers, say who would care and what they use today.
A comparison table helps when it makes the differences plain, and every cell rests on a source that the text cites.

## Considered Options

1. The option we chose (chosen).
2. Each other option we weighed, including the obvious one that we rejected.

## Decision Outcome

The chosen option, and why it wins on the decision drivers, driver by driver where that helps.

### Rules

- The rules a reviewer can check against the code or the repository, one to a bullet.
- Each rule says what must be true, not how we came to it.

### Consequences

- Good: what becomes easier or safer.
- Bad: what it costs or makes harder.
- Neutral: what changes without becoming better or worse.
- Risk: what could still go wrong, how we would notice, and what we would do then.

### Confirmation

The tests, gates, guards, or reviews that check each rule, named by file or task, such as `tests/unit/test_docs_site.py` or `pixi run grammar`.
If nothing checks a rule yet, say so, and say when something will.

## Pros and Cons of the Options

### The Option We Chose

One or two sentences on what the option is.

- Good, because it meets a decision driver, which the bullet names.
- Bad, because of what it costs.
- Neutral, because of what it changes without helping or hurting.

Give each considered option a subsection like this one, titled as in Considered Options, with the chosen option first.

## Open Questions and Further Research

- What is unknown, why it matters to this decision, and how we would find out.
  End each question with its priority.
  Mark a question that deserves significant research, such as a benchmark, a legal opinion, a user study, or a survey of a field, "(research priority: high)", and the others "(research priority: medium)" or "(research priority: low)".

## Related Decisions

- [ADR 0001](0001-record-architecture-decisions.md): how the related record bears on this one, in one line.

## References

1. [The title of the source](https://adr.github.io/madr/).
   Its publisher or author, and its version or date.
   Accessed `YYYY-MM-DD`.
