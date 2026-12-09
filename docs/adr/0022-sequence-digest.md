# ADR 0022: The Sequence Digest and Its Alphabet

## Status

Accepted

## Date

2026-11-27

## Decision in Brief

The Protein Data Bank (PDB) adapter digests the canonical one-letter sequence, `entity_poly.pdbx_seq_one_letter_code_can`, and `sequence_sha256` is the SHA-256 of that string after removing ASCII whitespace and mapping ASCII lowercase letters to uppercase, byte by byte, with any byte outside `A` to `Z` rejected.
Two records hold the same sequence only when they agree on the pair (`molecule_type`, `sequence_sha256`), never on the digest alone.
We chose the canonical field because it is the only one comparable across sources, and a byte rule because the first rule read the interpreter's Unicode tables.
Failing on unexpected characters keeps a silent stripping rule out of the digest.

## Context and Problem Statement

Sequences are records from 0.1, so that exact sequence overlap between two locks is a join on a digest, with no alignment tool.
The design plan defined the digest as the SHA-256 of the residue letters in uppercase with all whitespace removed, a rule that in Python reads the interpreter's Unicode tables ([ADR 0019](0019-unicode-without-normalization.md)).
It did not say which PDB field is digested.

The PDBx/mmCIF dictionary defines two fields.
In `_entity_poly.pdbx_seq_one_letter_code`, nonstandard amino acids and nucleotides are written as their Chemical Component Dictionary (CCD) codes in parentheses, and deoxynucleotides use two-letter codes in parentheses ([PDBx/mmCIF dictionary](https://mmcif.wwpdb.org/dictionaries/mmcif_pdbx_v50.dic/Items/_entity_poly.pdbx_seq_one_letter_code.html)).
In `_entity_poly.pdbx_seq_one_letter_code_can`, nonstandard residues "are represented by the codes of their parents if parent is specified", or by `X` if not, and deoxynucleotides "are represented by their canonical one-letter codes of A, C, G, or T" ([PDBx/mmCIF dictionary](https://mmcif.wwpdb.org/dictionaries/mmcif_pdbx_v50.dic/Items/_entity_poly.pdbx_seq_one_letter_code_can.html)).
Live probes of ten RCSB (Research Collaboratory for Structural Bioinformatics) polymer entities on 2026-11-27 established:

- `entity_poly.pdbx_seq_one_letter_code` writes nonstandard residues in parentheses: `(MSE)` in `10OK`, `(UNK)` in `10MU`, and for DNA every residue, as in `(DC)(DG)(DC)(DG)…` in `1BNA`.
- `entity_poly.pdbx_seq_one_letter_code_can` gives the parent letter instead: `M`, `X`, and `CGCGAATTCGCG`.
- Both fields arrive without whitespace or line breaks.
- The source organism is a list, and it is null for `1BNA`.

Letters alone collide across molecule types: the DNA strand `ACGT` and a four-residue peptide written `ACGT` in one-letter code have the same string.
The dictionary itself lists the shared letters, such as "A for Alanine or Adenosine-5'-monophosphate" ([PDBx/mmCIF dictionary](https://mmcif.wwpdb.org/dictionaries/mmcif_pdbx_v50.dic/Items/_entity_poly.pdbx_seq_one_letter_code.html)).
IUPAC-IUB stands for the International Union of Pure and Applied Chemistry and the International Union of Biochemistry.
Their recommendations on one-letter amino-acid codes warn that where the nucleotide code is also used, "particular care should be taken to avoid confusion" ([IUPAC-IUB JCBN recommendations](https://iupac.qmul.ac.uk/AminoAcid/A2021.html)).

Exact overlap between a PDB entity and a ChEMBL target is rare.
The EGFR (epidermal growth factor receptor) component in ChEMBL is the 1,210-residue precursor, and the ChEMBL schema says its sequence is "not necessarily the exact sequence used in the assay" ([ChEMBL 37 schema documentation](https://ftp.ebi.ac.uk/pub/databases/chembl/ChEMBLdb/latest/schema_documentation.txt)).

## Decision Drivers

- One residue string must have one digest on every interpreter and from every source.
- The digest must not depend on the interpreter's Unicode tables.
- A sequence from the PDB must be comparable with the same sequence from ChEMBL, and later UniProt.
- A digest must never cover a string that provsnap altered silently.
- A DNA strand and a peptide with the same letters must not be reported as the same sequence.
- The lock should use one hash function throughout.
- The digest should stay compatible with established sequence identifiers, so one can be added later.

## Prior Art and Market

Sequence databases have used checksums as identifiers for decades, and they differ on three points: the hash, how the string is normalized first, and whether the molecule type is part of the identity.

| Scheme | Hash | Normalization before hashing | Molecule type | Characters outside the alphabet |
| --- | --- | --- | --- | --- |
| GA4GH (Global Alliance for Genomics and Health) refget `v2` | `sha512t24u` ("SQ." plus `base64url` of the first 24 bytes of SHA-512) and MD5 ([GA4GH refget `v2.0.0`](https://samtools.github.io/hts-specs/refget.html)) | Remove non-base symbols, then uppercase; alphabet `A` to `Z` | Not in the hash | "must be removed" |
| UniProtKB | CRC64, a cyclic redundancy check "described in the ISO 3309 standard" ([UniProtKB user manual](https://web.expasy.org/docs/userman.html)) | IUPAC one-letter amino-acid codes | Protein only | Not stated |
| ChEMBL | `SEQUENCE_MD5SUM`, "MD5 checksum of the sequence" ([ChEMBL 37 schema](https://ftp.ebi.ac.uk/pub/databases/chembl/ChEMBLdb/latest/schema_documentation.txt)) | Not stated | `COMPONENT_TYPE` column, outside the checksum | Not stated |
| seqhash `v1` (poly), now deprecated | BLAKE3 ([poly seqhash](https://pkg.go.dev/github.com/bebop/poly@v0.31.2/seqhash)) | Per-type alphabets | A prefix for DNA, RNA, or protein, outside the hashed bytes; version 2 encodes it in a one-byte flag inside the identifier ([seqhash `v2`](https://pkg.go.dev/github.com/koeng101/dnadesign/lib/seqhash)) | Rejected |
| SEGUID (Sequence Globally Unique Identifier) `v2` | A checksum with a prefix such as `lsseguid` ([SEGUID `v2`, PLOS ONE 2026](https://journals.plos.org/plosone/article?id=10.1371/journal.pone.0346164)) | None; case-sensitive alphabet | Prefix encodes topology and strandedness | Rejected |
| provsnap | SHA-256 | Remove six ASCII whitespace bytes; ASCII lowercase to uppercase | Paired with the digest in the join key | Rejected with a typed error |

Points that bear on our choices:

- The identifier that GA4GH adopted is refget.
  The `sha512t24u` digest was defined in the SeqRepo paper as the binary SHA-512 digest, "truncated to 24 bytes (192 bits), and represented using `base64url` encoding".
  The same paper says that "The GA4GH Variation Representation Specification [10] and the GA4GH refget protocol [11] have adopted the `sha512t24u` convention" ([Hart and Prlić, PLOS ONE 2020](https://journals.plos.org/plosone/article?id=10.1371/journal.pone.0239883)).
  It is a prefix of plain SHA-512, computed with the SHA-512 initialization vector, not the FIPS (Federal Information Processing Standards) SHA-512/t variant ([GA4GH VRS](https://vrs.ga4gh.org/en/stable/conventions/computed_identifiers.html)).
  No digest can be converted into another hash function's digest, so adding a refget identifier means hashing the same bytes a second time.
  GA4GH refget fixes its normalization as we fix ours: it states that changes to its normalization algorithm "would require a new checksum identifier to be used" ([GA4GH refget `v2.0.0`](https://samtools.github.io/hts-specs/refget.html)).
- CRC64 collides on real data.
  UniProt says that "in theory, two different sequences could have the same CRC64 value" and calls the likelihood "extremely low" ([UniProtKB user manual](https://web.expasy.org/docs/userman.html)).
  A 2007 presentation showed two immunoglobulin lambda chains sharing the CRC64 `44CAAD88706CC153` ([Bassi, Nature Precedings 2007](https://www.nature.com/articles/npre.2007.278.1.pdf)), and the SEGUID `v2` authors write that "collisions have been observed for biological data" ([the SEGUID version 2 paper](https://journals.plos.org/plosone/article?id=10.1371/journal.pone.0346164)).
  A checksum that has collided on real sequences is not a safe join key, so we use SHA-256, the hash of every other digest in the lock.
- Our normalization and refget's agree on every string we accept.
  GA4GH refget removes non-base symbols, uppercases the rest, and hashes `A` to `Z` ([GA4GH refget `v2.0.0`](https://samtools.github.io/hts-specs/refget.html)).
  For a string that passes our rule, the bytes we hash are the bytes refget hashes.
  The two rules differ on the strings we reject: refget would remove a digit, a `*`, or a parenthesis and hash what is left, and we fail the record.
- Strict alphabets are a known choice.
  SEGUID `v2` requires that "the input sequence must not include symbols outside of the declared case-sensitive alphabet", to "avoid the risk of introducing non-deterministic behavior" ([the SEGUID version 2 paper](https://journals.plos.org/plosone/article?id=10.1371/journal.pone.0346164)).
  We reject the same way and still accept lowercase, because the mapping from `a` to `A` on ASCII bytes is deterministic.
- `A` to `Z` is wider than the standard codes.
  The one-letter amino-acid code assigns `B`, `Z`, and `X` and originally avoided `U`, `O`, and `J` ([IUPAC-IUB JCBN recommendations](https://iupac.qmul.ac.uk/AminoAcid/A2021.html)).
  UniProt uses `U` for selenocysteine and `O` for pyrrolysine ([UniProtKB user manual](https://web.expasy.org/docs/userman.html)).
  The nucleotide code includes `N` and other ambiguity letters ([NC-IUB 1984](https://iubmb.qmul.ac.uk/misc/naseq.html)).
  Our alphabet accepts every letter, so it is a byte rule for the digest, not a claim that a string is a valid sequence.
- The molecule type belongs beside the digest.
  The sequence collections specification of refget says that "Essentially any ordered list of refget-sequences-valid characters qualifies", proteins included ([sequence collections v1.0.0](https://ga4gh.github.io/refget/seqcols/)), so a refget digest alone does not say what kind of molecule it names.
  Version 1 of seqhash puts the type in a prefix and leaves it out of the hash, so that for RNA and DNA with the same letters the hash "will be the same" ([poly seqhash](https://pkg.go.dev/github.com/bebop/poly@v0.31.2/seqhash)).
  Version 1 is now deprecated, and in version 2 "The metadata is now encoded in a 1 byte flag" inside the 16-byte identifier ([seqhash `v2`](https://pkg.go.dev/github.com/koeng101/dnadesign/lib/seqhash)); its documentation does not say whether that byte enters the hash.
  The prefix of SEGUID `v2` records topology and strandedness (`lsseguid`, `csseguid`, `ldseguid`, `cdseguid`), not the molecule type.
  Its authors still make the general case for labeling a checksum with the kind of sequence: the prefix "conveys the type of sequence the checksum represents", which they found "helps users to detect mistakes sooner" ([the SEGUID version 2 paper](https://journals.plos.org/plosone/article?id=10.1371/journal.pone.0346164)).
  We keep the digest a plain hash of the residues, so that it stays comparable with refget's normalization, and put the type in the join key.

The users we have in mind for the digest are model developers who check that a test set's proteins do not appear in a training set, and benchmark organizers who audit splits.
Exact identity is the cheapest check and the one that a lock can carry; it works beside alignment and never replaces it.

## Considered Options

1. Digest `pdbx_seq_one_letter_code_can` under the byte rule, join on (`molecule_type`, `sequence_sha256`) (chosen).
2. Digesting `pdbx_seq_one_letter_code`.
3. Upper-casing and removing whitespace with Python's string methods, as first planned.
4. The GA4GH `refget` digest, `sha512t24u`, in place of SHA-256.
5. The digest alone as the join key.

## Decision Outcome

We chose option 1.
The canonical field is the only one that can match another source, and the byte rule gives one digest on every interpreter.
Rejecting unexpected characters keeps every digest a hash of the provider's own letters.
The pair with `molecule_type` prevents a DNA strand from matching a peptide.

### Rules

- The PDB adapter digests `entity_poly.pdbx_seq_one_letter_code_can`, the canonical one-letter sequence.
  The non-canonical field is kept as an ordinary hashed column.
- `sequence_sha256` is computed from the residue string's bytes:
    1. Remove the six ASCII whitespace bytes: space, tab, line feed, carriage return, form feed, and vertical tab.
    2. Map `a` to `z` onto `A` to `Z`, byte by byte.
    3. Require every remaining byte to be one of `A` to `Z`.
       Any other character, a non-ASCII one included, is a typed error for that record, and it is never stripped.
    4. Hash the remaining ASCII bytes with SHA-256.
- Two records hold the same sequence when they agree on the pair (`molecule_type`, `sequence_sha256`), never on the digest alone.
- `molecule_type` is one of `protein`, `dna`, `rna`, `na_hybrid`, and `other`.
- Every sequence record set has the same core columns: `_id`, `sequence`, `sequence_sha256`, `length`, `molecule_type`, and `taxon_ids`.
  `taxon_ids` is a sorted list of NCBI Taxonomy IDs, not a single ID, and source-specific columns sit beside the core ones.
- A residue column whose molecule type varies by record, as in the polymer entities of the PDB, has the role `sequence.polymer`.
  The digest column names the column it digests and the molecule-type column, in `digest_of` and `molecule_type_column` ([ADR 0021](0021-schema-hash.md)).
- Where a source publishes its own sequence checksum, it is kept as an ordinary column.

### Consequences

- Good: one residue string gets one digest on every interpreter, whether it comes from the PDB, ChEMBL, or later UniProt.
- Good: DNA and modified proteins can match another source, because the canonical field writes parent letters.
- Good: a parenthesized residue such as `(MSE)` is rejected, not reduced to letters, so no silent stripping rule enters the digest.
- Good: the normalization is compatible with the GA4GH `refget` digest, which can be added later as an unhashed column.
- Good: a source's own checksum, such as ChEMBL's `SEQUENCE_MD5SUM`, stays available for cross-checks without entering our rule.
- Bad: what a run does with a record whose sequence is rejected is not yet decided.
- Bad: exact identity understates how related a construct and its reference sequence are.
- Bad: equal canonical strings do not mean equal chemistry.
  The canonical field writes a modified residue as its parent letter, or as `X` when no parent is given, and lists several letters for "modifications with several parent amino acids" such as chromophores ([PDBx/mmCIF dictionary](https://mmcif.wwpdb.org/dictionaries/mmcif_pdbx_v50.dic/Items/_entity_poly.pdbx_seq_one_letter_code_can.html)).
- Risk: exact overlap between real PDB and ChEMBL records is rare, so the 0.1 criterion for sequence overlap is met by a fixture.
  One residue string, normalized by the PDB adapter and by the ChEMBL adapter from fixtures, must yield one digest.
- Risk: the dictionary allows the canonical field to hold characters outside `A` to `Z`, since its type allows text across several lines, with a permissive pattern ([PDBx/mmCIF dictionary](https://mmcif.wwpdb.org/dictionaries/mmcif_pdbx_v50.dic/Items/_entity_poly.pdbx_seq_one_letter_code_can.html)), so some real entries may be rejected.
  We would notice through the rejection errors of the first full PDB lock.

### Confirmation

- Known-answer vectors cover a rejected `(MSE)`, an accepted lowercase string, and a rejected non-ASCII letter.
  In `docs/spec/lock-v1-vectors.json` they are `seq-parenthesized-residue-rejected`, `seq-lowercase-accepted`, and `seq-non-ascii-letter-rejected`, beside `seq-fullwidth-letter-rejected`, `seq-join-key-acgt-dna`, and `seq-join-key-acgt-protein`.
- `tests/unit/core/test_sequences.py` checks every ASCII letter, each of the six whitespace bytes, every other byte, the empty sequence, and the join key, against `src/provsnap/_core/sequences.py`.
- A recorded fixture of the ten probed entities checks the choice of field, and the adapter contract suite checks the alphabet.
  Both arrive with the PDB adapter.
- The fixture test that one residue string yields one digest through the PDB and ChEMBL adapters arrives with the ChEMBL adapter.

## Pros and Cons of the Options

### The Canonical Field Under the Byte Rule

Digest `pdbx_seq_one_letter_code_can` after removing ASCII whitespace and mapping ASCII case, and reject anything else.

- Good, because it is comparable across sources, since the canonical field writes modified residues as their parent letters, within the standard one-letter codes that UniProt also uses ([UniProtKB user manual](https://web.expasy.org/docs/userman.html)).
- Good, because no step reads a Unicode table.
- Good, because the bytes it hashes are the bytes refget's normalization hashes for every accepted string.
- Bad, because records with characters outside `A` to `Z` fail, and what a run does then is open.

### Digesting `pdbx_seq_one_letter_code`

Digest the field that writes nonstandard residues as parenthesized CCD codes.

- Good, because it keeps the chemical identity of each modified residue.
- Bad, because DNA and modified proteins would never match another source: every DNA residue is a parenthesized code, as in `(DC)(DG)` for `1BNA`.
- Neutral, because we keep it as an ordinary hashed column, so the information is not lost.

### Python's String Methods, as First Planned

Use `str.upper()` and `str.split()` to normalize.

- Good, because it is one line of code.
- Bad, because their results depend on the interpreter's Unicode version ([ADR 0019](0019-unicode-without-normalization.md)).
- Bad, because `str.split()` removes Unicode whitespace beyond the six ASCII bytes, so a string with a no-break space would hash as if the space were absent.

### The GA4GH `refget` Digest in Place of SHA-256

Use `sha512t24u` as the sequence digest.

- Good, because it is the identifier that GA4GH VRS and refget adopted ([Hart and Prlić, 2020](https://journals.plos.org/plosone/article?id=10.1371/journal.pone.0239883)).
- Bad, because it would be the only digest in the lock that is not SHA-256.
- Bad, because its `SQ.` form and `base64url` encoding differ from every other digest string in the lock.
- Neutral, because our normalization is compatible with it, so it can be added later as an unhashed column.

### The Digest Alone as the Join Key

Treat two records with one digest as one sequence.

- Good, because the join is simpler.
- Bad, because a DNA strand and a peptide with the same letters would then match, which the shared letters of the one-letter codes make possible ([PDBx/mmCIF dictionary](https://mmcif.wwpdb.org/dictionaries/mmcif_pdbx_v50.dic/Items/_entity_poly.pdbx_seq_one_letter_code.html)).

## Open Questions and Further Research

- What does a run do with a record whose sequence is rejected?
  Failing the run is the strictest answer; recording the record with no digest, or listing it in the lock, keeps the run going and needs a rule for what `verify` and `diff` then say.
  We would decide in the PDB adapter's decision record, after counting how many current PDB entities fail the rule (research priority: high).
- How many PDB polymer entities have a canonical sequence outside `A` to `Z`, and which characters cause it?
  An offline scan of one weekly PDBx/mmCIF snapshot would answer this and tell us whether the rule rejects real data often (research priority: high).
- How are the PDB's eight polymer types mapped onto our five molecule types?
  `_entity_poly.type` includes `cyclic-pseudo-peptide`, `peptide nucleic acid`, `polypeptide(D)`, and the DNA and RNA hybrid ([PDBx/mmCIF dictionary](https://mmcif.wwpdb.org/dictionaries/mmcif_pdbx_v50.dic/Items/_entity_poly.type.html)), and ChEMBL uses `PROTEIN`, `DNA`, and `RNA` in one table and `Protein` and `Nucleic Acid` in another ([ChEMBL 37 schema](https://ftp.ebi.ac.uk/pub/databases/chembl/ChEMBLdb/latest/schema_documentation.txt)).
  Each adapter's decision record must give its mapping, and the mappings must agree, or a protein in one source will not join a protein in another (research priority: medium).
- Should circularity enter the join key?
  The dictionary writes a cyclic polymer "in linear sequence from the chosen start to end" ([PDBx/mmCIF dictionary](https://mmcif.wwpdb.org/dictionaries/mmcif_pdbx_v50.dic/Items/_entity_poly.pdbx_seq_one_letter_code.html)), so one cyclic peptide written from two starting residues has two digests; seqhash and SEGUID `v2` both record topology.
  Cyclic entities are rare in our sources as far as we know, which a count during the scan above would confirm (research priority: low).
- Should provsnap add the refget `sha512t24u` digest as an unhashed column in 0.2, when UniProt arrives?
  It would let a lock join against GA4GH services directly; the cost is a second hash per sequence.
  We would ask the users who need cross-database joins (research priority: low).

## Related Decisions

- [ADR 0016](0016-normative-specification-and-blind-verifier.md): the known-answer vectors that pin the digest.
- [ADR 0019](0019-unicode-without-normalization.md): why the rule works on ASCII bytes and never on Unicode tables.
- [ADR 0020](0020-record-hash-coverage.md): the record hash that covers the sequence columns.
- [ADR 0021](0021-schema-hash.md): the `sequence.polymer` role and the `digest_of` and `molecule_type_column` pointers.
- [ADR 0004](0004-scope-of-0-1.md): the scope of 0.1, which includes sequences as records.

## References

1. [PDBx/mmCIF Dictionary: `_entity_poly.pdbx_seq_one_letter_code`](https://mmcif.wwpdb.org/dictionaries/mmcif_pdbx_v50.dic/Items/_entity_poly.pdbx_seq_one_letter_code.html).
   wwPDB, dictionary version 5.419.
   Accessed 2026-11-28.
2. [PDBx/mmCIF Dictionary: `_entity_poly.pdbx_seq_one_letter_code_can`](https://mmcif.wwpdb.org/dictionaries/mmcif_pdbx_v50.dic/Items/_entity_poly.pdbx_seq_one_letter_code_can.html).
   wwPDB, dictionary version 5.419.
   Accessed 2026-11-28.
3. [PDBx/mmCIF Dictionary: `_entity_poly.type`](https://mmcif.wwpdb.org/dictionaries/mmcif_pdbx_v50.dic/Items/_entity_poly.type.html).
   wwPDB, dictionary version 5.419.
   Accessed 2026-11-28.
4. [Nomenclature and Symbolism for Amino Acids and Peptides, 3AA-20 and 3AA-21](https://iupac.qmul.ac.uk/AminoAcid/A2021.html).
   IUPAC-IUB Joint Commission on Biochemical Nomenclature, 1983.
   Accessed 2026-11-28.
5. [Nomenclature for Incompletely Specified Bases in Nucleic Acid Sequences](https://iubmb.qmul.ac.uk/misc/naseq.html).
   NC-IUB, Recommendations 1984.
   Accessed 2026-11-28.
6. [chembl_37 Schema Documentation](https://ftp.ebi.ac.uk/pub/databases/chembl/ChEMBLdb/latest/schema_documentation.txt).
   EMBL-EBI, ChEMBL 37.
   Accessed 2026-11-28.
7. [GA4GH Refget API Specification v2.0.0](https://samtools.github.io/hts-specs/refget.html).
   GA4GH.
   Accessed 2026-11-28.
8. [GA4GH Refget Sequence Collections v1.0.0](https://ga4gh.github.io/refget/seqcols/).
   GA4GH.
   Accessed 2026-11-28.
9. [Computed Identifiers](https://vrs.ga4gh.org/en/stable/conventions/computed_identifiers.html).
   GA4GH Variation Representation Specification.
   Accessed 2026-11-28.
10. [SeqRepo: A system for managing local collections of biological sequences](https://journals.plos.org/plosone/article?id=10.1371/journal.pone.0239883).
    R.
    K.
    Hart and A.
    Prlić, PLOS ONE 15: e0239883, 2020.
    Accessed 2026-11-28.
11. [UniProt Knowledgebase User Manual](https://web.expasy.org/docs/userman.html).
    UniProt Consortium, release 2026_04.
    Accessed 2026-11-28.
12. [SEGUID and GCG Checksum: New checksum algorithms for Biopython](https://www.nature.com/articles/npre.2007.278.1.pdf).
    S.
    Bassi, Nature Precedings, 2007, not peer reviewed.
    Accessed 2026-11-28.
13. [SEGUID v2: Extending SEGUID checksums for circular, linear, single- and double-stranded biological sequences](https://journals.plos.org/plosone/article?id=10.1371/journal.pone.0346164).
    PLOS ONE 21(8), 2026.
    Accessed 2026-11-28.
14. [seqhash package, Seqhash v1](https://pkg.go.dev/github.com/bebop/poly@v0.31.2/seqhash).
    bebop/poly, version 0.31.2.
    Accessed 2026-11-28.
15. [seqhash package, Seqhash version 2](https://pkg.go.dev/github.com/koeng101/dnadesign/lib/seqhash).
    koeng101/dnadesign, published 2026-10-01.
    Accessed 2026-11-28.
