# Lock-File Specification

The normative specification of the provsnap lockfile lives in this directory.
Version 1 is final and approved: the specification text is [lock-v1](lock-v1.md), and its known-answer vectors are in `lock-v1-vectors.json`.
The specification text and its JSON Schema are Apache-2.0, like the code and the other docs; the vectors are data, so they are CC0-1.0.

The specification is the authority for every hash that provsnap computes.
It defines, down to the byte, each value that enters a digest and how that digest is computed, including each record's hash, each record set's root, and the snapshot ID.
Where provsnap's code and this specification disagree, the code is wrong.

Each known-answer vector gives an input, its exact canonical bytes, and the expected digest, in a language-neutral file.
Rejected inputs give the expected error condition instead.
Version 1 is frozen: breaking changes require lock version 2, and the permanent golden v1 lockfile in `tests/golden/fixtures/golden-v1.lock` verifies reader compatibility across releases.
An independent verifier, written from the specification alone and never importing provsnap, recomputes every digest in the test suite, so that no hash is checked only against the code that computed it.

The JSON Schema of a lock, `lock-v1.schema.json`, is generated from provsnap's lock models.
It states the members, types, and patterns of every object in a lock.
It cannot state the order of arrays or the rules that tie one member to another, which provsnap's reader checks as well.
A test fails if the file and the models drift apart.

The specification is built with the rest of these docs, by the same warning-free gate, so it cannot drift out of the tree.
