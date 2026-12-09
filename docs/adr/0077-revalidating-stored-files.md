# ADR 0077: Stored File Downloads Are Revalidated with Their ETag Through `If-None-Match`, and API Responses Are Fetched Again

## Status

Accepted

## Date

2026-12-03

## Decision in Brief

For each file download that it promotes, the catalog keeps a revalidation row: the digest of the request's URL, the blob's `raw_sha256`, and the file's ETag.
A later run that fetches the same file sends `If-None-Match` with that ETag, and a 304 answer downloads nothing, so a repeated or killed `lock` skips the files it already holds; API responses are fetched again, never revalidated.
We chose this because a lock names its files by their content, so a run that is not given the digests had no way from a request to a stored blob and fetched every file again.
API responses from the RCSB PDB and PubChem carry no ETag ([ADR 0033](0033-network-politeness.md)), so API responses are fetched again.
Which downloads get a row, how the header is sent and a 304 taken, and that a 304 resets the host's breaker are proposed and not yet approved.
Two of them narrow the rule above, and we approve or change them all with the store milestone's batch of records.

## Context and Problem Statement

The store keeps each file once, by its `raw_sha256` ([ADR 0037](0037-store-and-catalog-consistency.md)), and a lock names a pinned artifact only by its `content_sha256` ("Pinned and Observed Artifacts" in the lock specification).
A run rebuilt from a lock is given those digests, finds each blob by its content, and sends no request for it.
A run that is not given them, such as a repeated `lock` of the same recipe or a first `lock` that was killed midway, knows only the requests of its plan.
The catalog kept no link from a request to the blob it produced.
Such a run fetched every file again, even the files it had just stored, and only the one file in flight at a kill could resume ([ADR 0075](0075-temporaries-partials-and-resume-after-a-kill.md)).

When we reviewed provsnap's first design, we corrected its plan on this point, to say that provsnap keeps no HTTP cache and that the store deduplicates files by their content hash.
The same correction says that file hosts are revalidated with ETags where they send them, while API responses are fetched again.
API responses from the RCSB PDB and PubChem carry no ETag ([ADR 0033](0033-network-politeness.md)), and the NCBI host of the PubChem bulk files sends none ([ADR 0035](0035-pubchem-fetch-paths.md)).
The network milestone was built without that correction: its transport port let a caller set no `If-None-Match`.

HTTP defines the exchange.
A 304 "indicates that a conditional GET or HEAD request has been received" and would have had a full answer "if it were not for the fact that the condition evaluated to false" ([RFC 9110](https://www.rfc-editor.org/rfc/rfc9110.txt), Section 15.4.5).
The server that sends it "MUST generate" the ETag that a 200 would have carried.
A server compares `If-None-Match` weakly: "A recipient MUST use the weak comparison function when comparing entity tags for If-None-Match" (Section 13.1.2).
The reason it gives is that "weak entity tags can be used for cache validation even if there have been changes to the representation data".
A strong validator "changes value whenever a change occurs to the representation data", while a weak one "might not change for every change to the representation data" (Section 8.8.1).
A lock pins bytes exactly, so only a strong validator can vouch that the stored bytes are the ones the host would now serve.

Redirects complicate the key.
A file first served through a redirect has the ETag of the URL that answered, not of the URL that was asked.
The network client keeps only `Accept`, `Range`, and `If-Range` on a hop, so a conditional header on the first URL would ask that URL about another resource's ETag.
That is the confusion that the rule on final URLs ([ADR 0075](0075-temporaries-partials-and-resume-after-a-kill.md)) refuses for resumes.

So the question this record answers is how a run that is not given its digests learns that a file it already stored has not changed, without downloading it.

## Decision Drivers

- A repeated or killed `lock` downloads no file that the store already holds unchanged.
- A stored blob is used only when the host vouches that its bytes are the ones it would serve now.
- No URL is written to the store ([ADR 0075](0075-temporaries-partials-and-resume-after-a-kill.md)).
- The catalog stays an index that can be rebuilt from the files, and losing its revalidation rows costs downloads, never correctness.
- A revalidation counts against the provider's limits as any request does.
- The change to the network milestone's port and download stays small.

## Prior Art and Market

- **`curl`:** `--etag-save` saves "an HTTP ETag to the specified file", and `--etag-compare` makes "a conditional HTTP request for the specific ETag read from the given file"; both were added in 7.68.0 ([curl man page](https://curl.se/docs/manpage.html)).
- **DVC:** for a file imported over HTTP, the `etag` field of its `.dvc` file "contains the ETag recorded from the HTTP request" ([`dvc import-url`](https://doc.dvc.org/command-reference/import-url)).
  "If the imported file changes online, its ETag will be different", and "This metadata allows DVC to determine whether it's necessary to download it again".
- **`pip`:** when a cached response has expired, pip "will attempt to make a conditional request to refresh the cache" ([pip caching](https://pip.pypa.io/en/stable/topics/caching/)).

| Tool | What it keeps | What it sends | Keyed by |
| --- | --- | --- | --- |
| `curl` | An ETag in a file that the user chooses | `If-None-Match` with that ETag | The file the user chooses |
| DVC | The ETag in a `.dvc` file | Not stated on the command's page | The imported URL, in the `.dvc` file |
| `pip` | Cached HTTP responses | A conditional request once a response expires | Not stated on the caching page |
| Provsnap | The ETag and the blob's digest, in the catalog | `If-None-Match` with a strong ETag | The SHA-256 of the request's URL |

Provsnap keeps no URL, unlike DVC, and keeps no response, unlike an HTTP cache: a 304 points it at a blob that it already verifies by hash on every read ([ADR 0072](0072-blobs-hashed-on-every-read-and-healed.md)).
The people who care are users who run `lock` again on the same recipe, or whose first `lock` was stopped, and the file hosts, which answer a 304 with no body instead of serving the whole file again.

## Considered Options

1. Revalidate a file download with its strong ETag through `If-None-Match`, keyed by the digest of the request's URL, with no row for a redirected download or a weak or missing ETag (chosen).
2. No revalidation: only a run that is given its digests skips downloads.
3. Revalidate redirected downloads as well, keeping the final URL's digest and `If-None-Match` on each hop.
4. Accept a 304 to a weak ETag as well.
5. Revalidate by date, with `If-Modified-Since` and `Last-Modified`.
6. Revalidate API responses too.

## Decision Outcome

We chose option 1.
Keeping the request's key, the blob's digest, and the ETag lets a run that is not given its digests ask the host about each file it already holds.
A 304 that states the ETag sent then costs the host no body and the run no download.
Keying by the digest of the request's URL writes no URL, and reuses the key under which a partial file is kept ([ADR 0075](0075-temporaries-partials-and-resume-after-a-kill.md)).
Leaving the rows out of a rebuild keeps the catalog rebuildable from the files: a lost row costs one download, never a wrong blob.
Sending only a strong ETag, only to the URL that served the file, keeps a 304 from vouching for bytes that the host did not promise.

### Rules

#### Rules We Have Decided

- For each file download that it promotes, the catalog keeps a revalidation row: the request's key, the SHA-256 of its URL as [ADR 0075](0075-temporaries-partials-and-resume-after-a-kill.md) sets it, the blob's `raw_sha256`, and the ETag, replacing any older row of that key.
- A later run sends `If-None-Match` to a file host, and a 304 downloads nothing, so a repeated or killed `lock` skips the files already promoted.
- File hosts are revalidated with ETags where they send them; API responses are fetched again, never revalidated.
- `If-None-Match` joins the headers that a caller may set on the `Transport` port ([ADR 0008](0008-pure-core-behind-six-ports.md)).
- A rebuild of the catalog leaves the revalidation rows out, as it leaves out the encodings that a blob was served with ([ADR 0080](0080-store-lock-gc-and-rebuild.md)).
- A 304 is a request sent, which counts toward its host's ceiling ([ADR 0062](0062-request-and-byte-ceilings.md)).

#### Rules Proposed for Approval

These rules are proposed and not yet approved.
We approve or change them at the review of the store milestone's batch, as [ADR 0001](0001-record-architecture-decisions.md) requires of a record that introduces a decision.
The store milestone is built to them meanwhile, and a rule that we change in review changes the code.
The first two narrow the first rule above, which names every file download that the store promotes.

- **A redirected download gets no row.**
  A download whose final URL is not its request's URL, which the promotion knows from the head's key, gets no revalidation row, so a redirected file is fetched again whole on each run that is not given its digest.
- **A weak or missing ETag gets no row.**
  A download whose ETag is weak, or that has none, gets no revalidation row, so such a file is fetched again whole on each run that is not given its digest.
- **When the header is sent.**
  A run sends `If-None-Match` only when the request's key has a row, the row's blob is present as a regular file of its row's size, and the download resumes no partial file, since a range request carries `If-Range` instead.
- **When it leaves.**
  `If-None-Match` leaves the download's request once any answer other than a 304 has begun the file, so a resume within the same call carries `If-Range` alone.
- **What is taken.**
  A 304 is taken only when it states the ETag that was sent: the download writes nothing, sends nothing more, and returns the port's `NotModified` answer, and the run uses the stored blob, which it reads through the hashing read ([ADR 0072](0072-blobs-hashed-on-every-read-and-healed.md)).
  A 304 that does not state the ETag sent is answered by sending the request again without the header, as one of the call's attempts.
  So is a 304 whose final URL's key is not the request's own, since an answer is used for a stored file only when it comes from where that file came from ([ADR 0075](0075-temporaries-partials-and-resume-after-a-kill.md)).
  Any other status is a download as before.
- **A hop drops the header.**
  The network client keeps only `Accept`, `Range`, and `If-Range` on a redirect hop, so `If-None-Match` never follows a hop, and a 304 answers only the request's own URL.
- **A 304 and the breaker.**
  A 304 is a successful response, which resets the host's breaker ([ADR 0064](0064-politeness-numbers.md)).
  ADR 0064 leaves open what counts as a successful response, and this rule follows the network milestone's reading that its open questions record: a status below 400 whose body, where it has one, arrives whole.

### Consequences

- Good: a repeated or killed `lock` that is not given its digests downloads no file that the store holds unchanged, and the file hosts send a 304 instead of the file.
- Good: no URL is written to the store, and a lost or rebuilt catalog costs downloads, never a wrong blob.
- Good: a 304 leads only to a blob that the store reads through its hashing read, and a blob that fails that read loses its rows ([ADR 0072](0072-blobs-hashed-on-every-read-and-healed.md)), so revalidation never keeps a damaged blob in use.
- Bad: under the proposed rules, a redirected file and a file with a weak or missing ETag are fetched again whole on each such run; the NCBI bulk files, which carry no ETag, are among them.
- Bad: every revalidated file still costs one request, which counts toward the ceiling and waits for the host's rate.
- Neutral: a run that is given its digests, as a rebuild from a lock is, sends no request for a blob it holds, revalidation or not.
- Risk: a host whose strong ETag does not change when a file changes would vouch for old bytes.
  HTTP forbids that of a strong validator, and the content digest that a lock pins would show a later rebuild that the bytes differ.

### Confirmation

The store milestone's tests check these rules, those proposed for approval among them, with the network milestone's download tests that the change to the download extended.

- `tests/fault/test_store_download.py` checks that a second run that is given no digests sends one request per file with `If-None-Match`, as the fault server's arrival log shows, is answered 304, receives no body byte, and uses each stored blob.
  A file whose ETag changed is answered 200 and promoted again.
- `tests/fault/test_store_download.py` and `tests/fault/test_download_faults.py` check that a 304 that states another ETag is sent again without the header, as one of the call's attempts.
  `tests/fault/test_download_faults.py` checks that a 304 from the target of a redirect is not taken, and that a 304 that states the ETag sent writes nothing.
  `tests/fault/test_download_checks.py` and `tests/fault/test_download_client.py` check that such a 304 is the port's `NotModified` answer.
- `tests/fault/test_store_download.py` checks that a redirected file and a file with a weak ETag are fetched again whole.
  `tests/unit/store/test_blobs_storing.py` and `tests/contract/test_blob_store.py` check that a promotion keeps a revalidation row only for a strong ETag from its request's own URL, and `tests/unit/store/test_catalog_rows.py` that a newer row replaces the older one of its request.
- `tests/unit/net/test_client_hops.py` checks that the client drops `If-None-Match` on a hop, and `tests/fault/test_download_client.py` that a redirected revalidation fetches the file whole.
- `tests/fault/test_store_download.py` and `tests/fault/test_download_faults.py` check that a download that sent `If-None-Match` and was answered 200 resumes a body cut short with `Range` and `If-Range` and without `If-None-Match`.
- `tests/contract/test_blob_store.py` checks that no ETag is offered for a blob that is missing or resized, nor for a request with a partial to resume, and `tests/fault/test_download_faults.py` that a download that resumes a partial never revalidates.
  The contract suite also checks that a 304 takes the blob of its own request, and `tests/fault/test_store_download.py` that a blob that a 304 points to and whose byte changed fails its hashing read.
- `tests/unit/net/test_ports.py` checks that `If-None-Match` is among the headers that a caller may set on the `Transport` port.
- `tests/unit/store/test_maintenance_rebuild.py` checks that a rebuilt catalog holds no revalidation row.
- `tests/fault/test_store_exit_scenario.py` runs the milestone's end-to-end scenario of 1,000 files.
  Its third run, which is given no digests, is answered 304 for every file but the one that the scenario redirects, which it fetches again whole and keeps as one blob.
  `tests/fault/test_store_processes.py` checks that each file that a killed run promoted is revalidated by every later run and not fetched again.
- No test sends a 304 and checks that it resets its host's breaker or counts toward its host's ceiling.
  `tests/unit/net/test_body.py` checks that a 304 carries no body, and `tests/unit/net/test_client_retries.py` that a response with no content resets the breaker at its head.
- No test checks yet that API responses are fetched again and never revalidated, since the code that requests them arrives with the engine milestone.

The milestone's review package shows these tests failing with each control disabled: no `If-None-Match` sent, a 304 taken whatever its ETag, a row written for a redirected download, and `If-None-Match` kept on a resume after a 200.

## Pros and Cons of the Options

### Revalidate with a Strong ETag, Keyed by the Request's URL Digest

The rules above.

- Good, because a run that is not given its digests skips every file it holds unchanged.
- Good, because a 304 vouches only for bytes that a strong ETag names, from the URL that served them.
- Bad, because redirected files and files without a strong ETag are fetched again.
- Neutral, because the network milestone's port gains one header and its download one answer.

### No Revalidation

Keep the network milestone as built: only a run given its digests skips downloads.

- Good, because nothing changes in the port or the download.
- Bad, because a repeated or killed `lock` fetches every file again, which costs the providers and the user the whole download each time.
- Bad, because it drops the correction we made to the plan, which says that file hosts are revalidated.

### Revalidate Redirected Downloads Too

Keep the final URL's digest in the row as well, keep `If-None-Match` on each hop, and take a 304 only from that final URL.

- Good, because redirected files would be revalidated too.
- Bad, because the row needs a column beyond the three we named, and the network client's rule on a hop's headers must change, with a test of its own.

### Accept a 304 to a Weak ETag

Keep a row for a weak ETag, and take a 304 to it as "not modified".

- Good, because files from hosts that send only weak ETags would be revalidated too.
- Bad, because a weak validator "might not change for every change to the representation data", so the stored bytes could differ from what the host now serves, while a lock pins bytes exactly.

### Revalidate by Date

Send `If-Modified-Since` with the stored `Last-Modified` value, for hosts with or without an ETag.

- Good, because hosts that send no ETag, such as NCBI's, could be revalidated.
- Bad, because a date is coarser than an ETag, the network milestone resumes only with a strong ETag ([ADR 0033](0033-network-politeness.md)), and the rule we made names the ETag.

### Revalidate API Responses Too

Keep a row for every response, API responses included.

- Good, because one rule would cover every download.
- Bad, because API responses from the RCSB PDB and PubChem carry no ETag ([ADR 0033](0033-network-politeness.md)), so there would be nothing to send.

## Open Questions and Further Research

- Should redirected downloads be revalidated too, with the final URL's digest kept in the row and `If-None-Match` kept on each hop?
  It would save a download of every redirected file at the cost of a column and a change to the client's rule on hops; we decide it with the store milestone's batch (research priority: medium).
- Which of the file hosts of our providers send strong ETags, and how often do their files change under an unchanged ETag?
  A survey of the hosts that provsnap fetches from, made within our limits on live requests, would show how many files revalidation covers (research priority: low).
- Could NCBI's files be revalidated by date, given the conditions under which HTTP treats a `Last-Modified` date as a strong validator?
  [ADR 0035](0035-pubchem-fetch-paths.md) asks the same of resuming with a date (research priority: low).

## Related Decisions

- [ADR 0001](0001-record-architecture-decisions.md): a record that introduces a decision is accepted only once we approve it, which is why part of this record is proposed.
- [ADR 0008](0008-pure-core-behind-six-ports.md): the `Transport` port, whose caller headers gain `If-None-Match`.
- [ADR 0033](0033-network-politeness.md): resuming only with a strong ETag, and API responses that carry none.
- [ADR 0035](0035-pubchem-fetch-paths.md): the NCBI bulk files, which carry no ETag.
- [ADR 0037](0037-store-and-catalog-consistency.md): the store and its catalog, an index never trusted over the files.
- [ADR 0062](0062-request-and-byte-ceilings.md): every request sent counts toward the ceiling, a 304 included.
- [ADR 0064](0064-politeness-numbers.md): the breaker, which a successful response resets.
- [ADR 0072](0072-blobs-hashed-on-every-read-and-healed.md): the hashing read of the blob that a 304 leads to, and the rows that a failed read drops.
- [ADR 0075](0075-temporaries-partials-and-resume-after-a-kill.md): the request's key, and the rule on final URLs.
- [ADR 0080](0080-store-lock-gc-and-rebuild.md): the rebuild, which leaves the revalidation rows out.

## References

1. [RFC 9110: HTTP Semantics](https://www.rfc-editor.org/rfc/rfc9110.txt), Sections 8.8.1, 13.1.2, and 15.4.5.
   Roy Fielding, Mark Nottingham, and Julian Reschke, editors, IETF, June 2022.
   Accessed 2026-12-03.
2. [curl man page](https://curl.se/docs/manpage.html), options `--etag-compare` and `--etag-save`.
   The curl project, curl 8.24.0.
   Accessed 2026-12-03.
3. [dvc import-url](https://doc.dvc.org/command-reference/import-url).
   DVC documentation, Iterative.
   Accessed 2026-12-03.
4. [Caching](https://pip.pypa.io/en/stable/topics/caching/).
   The pip developers, pip documentation v26.3.
   Accessed 2026-12-03.
