# ADR 0002: The Lockfile Is the Product

## Status

Accepted

## Date

2026-11-27

## Decision in Brief

Provsnap is a command-line tool and a Python library that write a lockfile.
A TOML recipe describes a dataset, and `snapshot.lock` records the SHA-256 hash, source release, and license of every file and record the recipe selects, with a snapshot ID over the lock's defining content.
Every feature either writes into the lock or checks something against it, and there is no hosted service.
The lockfile is the key innovation, and the tool that writes and checks it is free and open source; we do not sell verification of data.
We chose this design because fetching data is already well served by client libraries, while no tool we know of leaves a record of a biomedical dataset that another person can check.

## Context and Problem Statement

Datasets for computational biology and drug discovery are often assembled from public sources such as the RCSB Protein Data Bank, PubChem, and ChEMBL.
These sources change: records are added, corrected, and removed, and some keep no archive of their past states ([ADR 0004](0004-scope-of-0-1.md)).
A dataset described as "downloaded from PubChem in March" cannot be rebuilt or checked by anyone else.
Client libraries make data easier to fetch, but the ones we reviewed leave no record of what they fetched that another person can check ([ADR 0004](0004-scope-of-0-1.md)).

Failures to reproduce results and train-test leakage are both documented.
"More than 70% of researchers have tried and failed to reproduce another scientist's experiments", according to a brief online questionnaire that 1,576 researchers chose to answer for Nature ([Baker 2016](https://www.nature.com/articles/533452a)).
Beyond surveys, Kapoor and Narayanan found leakage in 17 fields of machine-learning-based science, "collectively affecting 294 papers" ([Kapoor and Narayanan 2023](https://pmc.ncbi.nlm.nih.gov/articles/PMC10499856/)).
Train-test leakage between PDBbind and the CASF (Comparative Assessment of Scoring Functions) benchmarks of protein-ligand affinity prediction "has severely inflated the performance metrics" of deep-learning models.
Retraining top models on a filtered split "caused their benchmark performance to drop substantially" ([Graber et al. 2025](https://www.nature.com/articles/s42256-025-01124-5)).
The same paper reports that reproducing most of the models it examined was "virtually impossible", in part because of missing code and training instructions, and of reliance on training datasets that are not publicly available.
Standards ask for such a record: the FAIR principles (Findable, Accessible, Interoperable, Reusable) ask that "(meta)data are released with a clear and accessible data usage license" and "are associated with detailed provenance" ([Wilkinson et al. 2016](https://www.nature.com/articles/sdata201618)).
The principles do not say how a dataset built from changing sources should record either one.

Software packaging addressed the same problem for code with lockfiles.
`pyproject.toml` declares what a project wants, and `pixi.lock` pins exactly what was resolved, so that anyone can install the same versions.
Cargo says that the purpose of its lockfile "is to describe the state of the world at the time of a successful build" ([Cargo FAQ](https://doc.rust-lang.org/cargo/faq.html)).
Provsnap applies the same split, between what is wanted and what was resolved, to data.

The question is what provsnap should be: another way to fetch data, a place that holds data, or a record of data that anyone can check.

## Decision Drivers

- Anyone who holds a lock can rebuild the dataset or prove that upstream has drifted, without anything from us.
- The record covers what a reader needs to judge a dataset: what each file and record is, which release it came from, and under which license.
- The scope stays bounded to what the lock needs, so that one developer can build it well.
- The tool is free and open, so that a lock can be adopted and checked as a shared record.
- Provsnap leaves us nothing to host, operate, or secure.
- Provsnap complements existing clients and data tools rather than competing with them on coverage.

## Prior Art and Market

Software lockfiles separate what is wanted from what was resolved.
npm's `package-lock.json` "describes the exact tree that was generated" so that "teammates, deployments, and continuous integration are guaranteed to install exactly the same dependencies" ([npm docs](https://docs.npmjs.com/cli/v11/configuring-npm/package-lock-json)).
Cargo draws the same line: `Cargo.toml` describes dependencies "in a broad sense", while `Cargo.lock` "contains exact information" ([Cargo guide to the two files](https://doc.rust-lang.org/cargo/guide/cargo-toml-vs-cargo-lock.html)).
`uv` writes `uv.lock`, which "contains the exact resolved versions" across platforms ([Astral docs](https://docs.astral.sh/uv/concepts/projects/layout/)), and Poetry writes "all the packages and their exact versions" to `poetry.lock` ([Poetry docs](https://python-poetry.org/docs/basic-usage/)).
conda-lock generates fully reproducible lockfiles for `conda` environments by solving per platform ([conda-lock README](https://raw.githubusercontent.com/conda/conda-lock/main/README.md)), and pixi's lockfile lists "the exact dependencies that were resolved" for every environment and platform ([pixi docs](https://pixi.sh/latest/workspace/lock_file/)).
PEP 751, final since 2025-03-31, standardizes `pylock.toml` "to enable reproducible installation in a Python environment" ([PEP 751](https://peps.python.org/pep-0751/)).
Cargo's FAQ also warns that a lock "can give a false sense of security", because it binds only the build that uses it ([Cargo FAQ](https://doc.rust-lang.org/cargo/faq.html)).
A data lock has the same limit, since a copy of a dataset passed on without its lock carries no check.

Data-versioning tools pin files by hash.
Data Version Control (DVC) writes `.dvc` files and a `dvc.lock` that record a content hash, MD5 for most locations ([DVC, tracking files](https://dvc.org/doc/user-guide/project-structure/dvc-files); [DVC, pipeline lockfiles](https://dvc.org/doc/user-guide/project-structure/dvcyaml-files)).
git-annex, which DataLad builds on, names content by keys such as `SHA256E`, "a 256 bit SHA-2 hash of the file's content" ([git-annex backends](https://git-annex.branchable.com/backends/)).
DataLad's run record is "machine-readable provenance that associates an output with the command that produced it" ([DataLad Handbook](https://handbook.datalad.org/en/latest/basics/101-108-run.html)).
Quilt packages are "versioned, immutable" collections whose manifest "includes integrity information", with SHA-256 hashes ([Quilt, Mental Model](https://docs.quilt.bio/mentalmodel)).
The lakeFS project "provides version control over the data lake, using Git-like semantics" ([lakeFS docs](https://docs.lakefs.io/)).
Pachyderm offers "Immutable data lineage with data versioning" for any type of data on Kubernetes ([Pachyderm README](https://raw.githubusercontent.com/pachyderm/pachyderm/master/README.md)).
Hewlett Packard Enterprise acquired Pachyderm in January 2023 ([SD Times, HPE acquires Pachyderm](https://sdtimes.com/hewlett-packard-enterprise-acquires-pachyderm-to-expand-ai-at-scale-capabilities-with-reproducible-ai/)), and its latest release, `v2.12.2`, was published on 2025-01-15 ([Pachyderm on GitHub](https://api.github.com/repos/pachyderm/pachyderm)).
Git LFS (Large File Storage) writes "only a pointer file" whose `oid` is the SHA-256 hash of the file ([Git LFS specification](https://raw.githubusercontent.com/git-lfs/git-lfs/main/docs/spec.md)).

Dataset descriptions carry hashes and licenses at the level of a file or a package.
A Frictionless Data Package "SHOULD have" a `licenses` property, which "is not legally binding" ([Data Package](https://datapackage.org/standard/data-package/)), and each resource may carry a `hash` ([Data Resource](https://datapackage.org/standard/data-resource/)).
RO-Crate 1.2, published 2025-06-04, records `contentSize` and, for files on the web, `sdDatePublished` "to indicate when the absolute URL was accessed" ([RO-Crate 1.2](https://www.researchobject.org/ro-crate/specification/1.2/); [RO-Crate data entities](https://www.researchobject.org/ro-crate/specification/1.2/data-entities.html)).
BagIt, RFC 8493, requires "at least one payload manifest file" with a checksum for each payload file ([RFC 8493](https://www.rfc-editor.org/rfc/rfc8493.txt)).
Croissant 1.1, published 2026-01-29, lets each `FileObject` carry a `sha256` ([Croissant 1.1 specification](https://docs.mlcommons.org/croissant/docs/croissant-spec-1.1.html)).
Hugging Face Datasets loads a version by `revision`: a "tag name, or branch name, or commit hash" ([Hugging Face, Load](https://huggingface.co/docs/datasets/loading)).
W3C PROV, a family of 2013 specifications whose data model and ontology are Recommendations, defines provenance as "information about entities, activities, and people involved in producing a piece of data" ([PROV-Overview](https://www.w3.org/TR/prov-overview/); [the PROV Ontology](https://www.w3.org/TR/prov-o/)).

Data fetchers used in scientific work, AnnotationHub among them, pin less.
Bioconductor's AnnotationHub serves 71,194 records against a `snapshotDate()` ([AnnotationHub vignette](https://bioconductor.org/packages/release/bioc/vignettes/AnnotationHub/inst/doc/AnnotationHub.html)).
Pooch checks each download against a registry of SHA-256 hashes and still lets a user set a hash to `None` when a file "could change on the server periodically" ([Pooch, Hashes](https://www.fatiando.org/pooch/latest/hashes.html); [Pooch, Registry files](https://www.fatiando.org/pooch/latest/registry-files.html)).
Intake describes data "declaratively" and gathers data sets "into catalogs" ([Intake docs](https://intake.readthedocs.io/en/latest/)).

| Tool or standard | Unit it pins | Hash | Source release | License |
| --- | --- | --- | --- | --- |
| npm, Cargo, `uv`, Poetry, conda-lock, pixi, `pylock.toml` | Package | Yes | Version | Package metadata only |
| DVC | File or directory | MD5 | No | No |
| DataLad and git-annex | File | SHA-256 (`SHA256E`) | No | No |
| Quilt | File in a package | SHA-256 | Package version | No |
| lakeFS | Object in a repository | Commit | Commit | No |
| Git LFS | File | SHA-256 | No | No |
| Frictionless Data Package | Resource | Optional | Optional `sources` | Package or resource, "not legally binding" |
| RO-Crate 1.2 | File | No (left to BagIt packaging) | `sdDatePublished` | Root dataset |
| BagIt | File | Required manifest | No | No |
| Croissant 1.1 | File | `sha256` | No | Dataset |
| Hugging Face Datasets | Repository | Commit | `revision` | Dataset card |
| AnnotationHub | Resource | No | Snapshot date | No |
| Pooch | File | SHA-256, optional | No | No |
| Provsnap | File and record | SHA-256 | Per source | Per record |

Several cells rest on these details: npm records an `integrity` value, a standard integrity string with a hash computed by SHA-512 or SHA-1 ([npm docs](https://docs.npmjs.com/cli/v11/configuring-npm/package-lock-json)), and `pylock.toml` lists known hash values in a table that "MUST contain at least one entry" ([PEP 751](https://peps.python.org/pep-0751/)).
A Data Package may list "The raw sources for this data package" ([Data Package](https://datapackage.org/standard/data-package/)), and RO-Crate defines `contentSize` for files and points to BagIt checksums for packaged crates ([RO-Crate data entities](https://www.researchobject.org/ro-crate/specification/1.2/data-entities.html)).
Croissant records "The license of the dataset" ([Croissant 1.1 specification](https://docs.mlcommons.org/croissant/docs/croissant-spec-1.1.html)), a Hugging Face dataset card's metadata records the dataset's license ([Dataset Cards](https://huggingface.co/docs/hub/datasets-cards)), and a Quilt package's `top_hash` is its "Unique version identifier" ([Quilt, Mental Model](https://docs.quilt.bio/mentalmodel)).

None of these tools or standards, in the documentation we read, records a license per record, or ties a hash, a source release, and a license together for each record of a dataset built from public biomedical sources.
That intersection is where provsnap sits; it does not replace these standards, and in 0.1 it exports to one of them, Croissant ([ADR 0004](0004-scope-of-0-1.md)).

**Who checks datasets and results today:** independent checking of computational results exists, and the closest example we found is CODECHECK.
CODECHECK awards a "certificate of executable computation", has issued 132 certificates, and states that its checkers "record but don't investigate or fix" ([CODECHECK homepage](https://codecheck.org.uk/)).
Its founders report that a check "generally takes 2–5 hours" and that contributions "rely on (partly grant-based) public funding and volunteering" ([Nüst and Eglen 2021](https://f1000research.com/articles/10-253)).
Two Dutch organizations, a research-software support group at TU Delft working with 4TU.ResearchData, and the Amsterdam University Medical Center, have begun to offer CODECHECKs as an institutional service ([CODECHECK homepage](https://codecheck.org.uk/)).
In drug discovery, Polaris certifies benchmark datasets after a transparent review, in a collaboration that includes AstraZeneca, Pfizer, Merck, Novartis, and others ([Polaris, Datasets 101](https://polarishub.io/datasets-101); [Polaris](https://polarishub.io/)).
Each of these checks a result or a dataset after it is published.
A lock gives such a check a record made when the dataset was built, which anyone can test with provsnap or with an implementation of the specification of their own.

## Considered Options

1. A free lockfile tool and library (chosen).
2. Another client library for biomedical sources.
3. A hosted data service or mirror.
4. An extension of an existing data-versioning tool, such as DVC or DataLad.
5. A paid or open-core tool.

## Decision Outcome

We chose option 1.
It produces a record anyone can check without us, and it keeps the scope to what the lock needs.
As a free and open tool, it lets anyone check a lock, with provsnap or with a reader of their own.

### Rules

- Provsnap is a command-line tool and a Python library that write a lockfile.
  A TOML recipe describes a dataset, and the lock, `snapshot.lock`, records the SHA-256 hash, source release, and license of every file and record the recipe selects, together with a snapshot ID that hashes the lock's defining content.
- Every feature either writes something into `snapshot.lock` or checks something against it.
  A feature that does neither waits.
- There is no hosted service.
  Provsnap runs on the user's machine, and the lock is a file that the user keeps and shares, as [ADR 0003](0003-provsnap-hosts-nothing.md) sets out.
- The tool is free and open source ([ADR 0005](0005-apache-original-code-no-gpl-in-runtime.md)).
  We do not sell verification of data: anyone checks a lock with provsnap, or with an implementation of the specification of their own.

### Consequences

- Good: the planned commands follow from the rule:
    - `lock` writes a lock from a recipe.
    - `sync` rebuilds a dataset from a lock and reports any difference.
    - `verify` rehashes the local store against a lock without the network.
    - `diff` compares two locks.
    - `bundle` packs a lock with the bytes whose licenses allow them to travel.

    The full list of 0.1 commands is in [ADR 0004](0004-scope-of-0-1.md).

- Neutral: the lock format is provsnap's most important interface.
  Its normative specification lives in `docs/spec/` and is the authority for every hash ([ADR 0016](0016-normative-specification-and-blind-verifier.md)).
  A change to what a hash covers after release changes every snapshot ID, so the fields that enter the hashes are fixed before the first release.
- Good: the scope stays bounded.
  Source adapters expose only what a lock needs, and broader coverage of a provider's API is out of scope.
- Good: there is no server to run or secure, and checking a lock needs nothing from us.
- Bad: the tool earns nothing, so its upkeep rests on our own time.
- Risk: users may want broader API coverage than a lock needs, and see provsnap as a weaker client library.
  We would notice it in feature requests, and our answer is to point to existing clients, such as gget ([gget on PyPI](https://pypi.org/project/gget/)), and to keep the rule.

### Confirmation

- The lock format is defined by the normative specification, which remains subject to our approval, and is checked by its known-answer vectors and a verifier written blind from the specification ([ADR 0016](0016-normative-specification-and-blind-verifier.md)).
- `pixi run golden-ids` checks that the golden lock gives the same content and IDs on every supported Python version.
- Review of each feature checks the rule that every feature writes into the lock or checks against it; no automated check enforces it.
- The absence of a hosted service is confirmed as [ADR 0003](0003-provsnap-hosts-nothing.md) sets out.

## Pros and Cons of the Options

### A Free Lockfile Tool and Library

- Good, because the lock is a record that can be checked and that, in the documentation we read, existing tools do not produce for this data.
- Good, because a free, open tool lets anyone rerun a check, so a lock's claims rest on no one's word.
- Good, because the scope is bounded by one rule.
- Bad, because the tool earns nothing, so its upkeep rests on our own time.
- Bad, because users must be taught what a data lock is.

### Another Client Library for Biomedical Sources

- Good, because it is immediately useful and easy to explain.
- Bad, because the work would go into API coverage that existing client libraries, such as gget, already provide.
- Bad, because fetching alone leaves no record that another person can check.

### A Hosted Data Service or Mirror

- Good, because a rebuild would not depend on providers.
- Bad, because a hosted copy makes its operator a redistributor under every provider's terms, as [ADR 0003](0003-provsnap-hosts-nothing.md) sets out.

### An Extension of an Existing Data-Versioning Tool

Build provsnap as a plugin for DVC or DataLad.

- Good, because those tools already store and version files by hash, and have users.
- Bad, because they pin files, not records, and, in the documentation we read, record no source releases or per-record licenses, so the parts provsnap needs would all be new.
- Bad, because a lock that depends on another tool's storage model could not be checked by a reader who does not run that tool.

### A Paid or Open-Core Tool

- Good, because it would earn revenue from the tool itself.
- Bad, because a lock that only a closed or paid tool can check is harder to trust, and the lock needs adoption to become a record that others check against.
- Bad, because the record a lock makes is only useful if a recipient can check it without buying anything.

## Open Questions and Further Research

- Whether the people who build and reuse datasets, such as benchmark authors, computational groups in drug discovery, and reviewers, would adopt a lock, and what would stop them.
  Adoption decides whether a lock becomes a shared record or stays a private one.
  We would find out through interviews with them and a first case study, before the lock format is final.
  (research priority: high)
- Whether the fields that enter the hashes are right before the first release, since a change after release changes every snapshot ID.
  The lock specification is drafted and remains subject to our approval; the blind verifier and known-answer vectors are how we check it.
  (research priority: high)
- How a lock maps onto W3C PROV and RO-Crate, so that a lock can be read by provenance tools beyond the Croissant export.
  We would write the mapping for one example lock and test it with existing PROV and RO-Crate validators.
  (research priority: medium)
- Whether provsnap should export to DVC, DataLad, or Pooch formats, so that users of those tools can consume a lock's files.
  (research priority: low)

## Related Decisions

- [ADR 0003](0003-provsnap-hosts-nothing.md): provsnap hosts nothing.
- [ADR 0004](0004-scope-of-0-1.md): the scope of 0.1, including its commands and the Croissant export.
- [ADR 0016](0016-normative-specification-and-blind-verifier.md): the normative specification of the lock.
- [ADR 0017](0017-lock-in-three-parts.md): the lock's three parts, and what the snapshot ID covers.
- [ADR 0014](0014-toml-recipes.md): recipes are TOML.
- [ADR 0005](0005-apache-original-code-no-gpl-in-runtime.md): the license that keeps the tool free to adopt.

## References

1. [1,500 scientists lift the lid on reproducibility](https://www.nature.com/articles/533452a).
   Monya Baker, Nature 533, 452–454, 2016-05-25.
   Accessed 2026-11-28.
2. [Leakage and the reproducibility crisis in machine-learning-based science](https://pmc.ncbi.nlm.nih.gov/articles/PMC10499856/).
   Sayash Kapoor and Arvind Narayanan, Patterns 4(9), 2023-08-04.
   Accessed 2026-11-28.
3. [Resolving data bias improves generalization in binding affinity prediction](https://www.nature.com/articles/s42256-025-01124-5).
   David Graber et al., Nature Machine Intelligence 7, 2025-10-21.
   Accessed 2026-11-28.
4. [The FAIR Guiding Principles for scientific data management and stewardship](https://www.nature.com/articles/sdata201618).
   Mark D.
   Wilkinson et al., Scientific Data 3, 2016-03-15.
   Accessed 2026-11-28.
5. [FAQ: The Cargo Book](https://doc.rust-lang.org/cargo/faq.html).
   The Rust Project, undated.
   Accessed 2026-11-28.
6. [Cargo.toml vs Cargo.lock: The Cargo Book](https://doc.rust-lang.org/cargo/guide/cargo-toml-vs-cargo-lock.html).
   The Rust Project, undated.
   Accessed 2026-11-28.
7. [package-lock.json](https://docs.npmjs.com/cli/v11/configuring-npm/package-lock-json).
   npm Docs, npm CLI version 11.
   Accessed 2026-11-28.
8. [Structure and files](https://docs.astral.sh/uv/concepts/projects/layout/).
   uv documentation, Astral, 2026-07-21.
   Accessed 2026-11-28.
9. [Basic usage](https://python-poetry.org/docs/basic-usage/).
   Poetry documentation, version 2.5.
   Accessed 2026-11-28.
10. [conda-lock README](https://raw.githubusercontent.com/conda/conda-lock/main/README.md).
    conda-lock project, main branch.
    Accessed 2026-11-28.
11. [Lock File](https://pixi.sh/latest/workspace/lock_file/).
    Pixi documentation, prefix.dev, lock-file format version 7.
    Accessed 2026-11-28.
12. [PEP 751: A file format to record Python dependencies for installation reproducibility](https://peps.python.org/pep-0751/).
    Python Software Foundation, Final, resolved 2025-03-31.
    Accessed 2026-11-28.
13. [.dvc Files](https://dvc.org/doc/user-guide/project-structure/dvc-files).
    DVC documentation, Iterative, undated.
    Accessed 2026-11-28.
14. [dvc.yaml Files](https://dvc.org/doc/user-guide/project-structure/dvcyaml-files).
    DVC documentation, Iterative, undated.
    Accessed 2026-11-28.
15. [backends](https://git-annex.branchable.com/backends/).
    git-annex wiki, undated.
    Accessed 2026-11-28.
16. [Keeping track](https://handbook.datalad.org/en/latest/basics/101-108-run.html).
    The DataLad Handbook, latest.
    Accessed 2026-11-28.
17. [Mental Model](https://docs.quilt.bio/mentalmodel).
    Quilt documentation, undated.
    Accessed 2026-11-28.
18. [Welcome to lakeFS](https://docs.lakefs.io/).
    lakeFS documentation, undated.
    Accessed 2026-11-28.
19. [Pachyderm README](https://raw.githubusercontent.com/pachyderm/pachyderm/master/README.md).
    Pachyderm, master branch.
    Accessed 2026-11-28.
20. [Hewlett Packard Enterprise Acquires Pachyderm to Expand AI-at-Scale Capabilities with Reproducible AI](https://sdtimes.com/hewlett-packard-enterprise-acquires-pachyderm-to-expand-ai-at-scale-capabilities-with-reproducible-ai/).
    SD Times, republished HPE press release, 2023-01-12.
    Accessed 2026-11-28.
21. [pachyderm/pachyderm repository metadata](https://api.github.com/repos/pachyderm/pachyderm).
    GitHub REST API, latest release v2.12.2 of 2025-01-15.
    Accessed 2026-11-28.
22. [Git LFS Specification](https://raw.githubusercontent.com/git-lfs/git-lfs/main/docs/spec.md).
    Git LFS project, main branch.
    Accessed 2026-11-28.
23. [Data Package](https://datapackage.org/standard/data-package/).
    Data Package Standard, version 2.
    Accessed 2026-11-28.
24. [Data Resource](https://datapackage.org/standard/data-resource/).
    Data Package Standard, version 2.
    Accessed 2026-11-28.
25. [RO-Crate 1.2](https://www.researchobject.org/ro-crate/specification/1.2/).
    RO-Crate community, 2025-06-04.
    Accessed 2026-11-28.
26. [Data Entities](https://www.researchobject.org/ro-crate/specification/1.2/data-entities.html).
    RO-Crate 1.2, RO-Crate community.
    Accessed 2026-11-28.
27. [RFC 8493: The BagIt File Packaging Format (V1.0)](https://www.rfc-editor.org/rfc/rfc8493.txt).
    J.
    Kunze et al., RFC Editor, October 2018.
    Accessed 2026-11-28.
28. [Croissant Format Specification, Version 1.1](https://docs.mlcommons.org/croissant/docs/croissant-spec-1.1.html).
    MLCommons, 2026-01-29.
    Accessed 2026-11-28.
29. [Load](https://huggingface.co/docs/datasets/loading).
    Hugging Face Datasets documentation, main.
    Accessed 2026-11-28.
30. [PROV-Overview](https://www.w3.org/TR/prov-overview/).
    W3C Provenance Working Group, Working Group Note, 2013-04-30.
    Accessed 2026-11-28.
31. [PROV-O: The PROV Ontology](https://www.w3.org/TR/prov-o/).
    W3C, Recommendation, 2013-04-30.
    Accessed 2026-11-28.
32. [AnnotationHub: Access the AnnotationHub Web Service](https://bioconductor.org/packages/release/bioc/vignettes/AnnotationHub/inst/doc/AnnotationHub.html).
    Bioconductor, 2026-11-24.
    Accessed 2026-11-28.
33. [Hashes: Calculating and bypassing](https://www.fatiando.org/pooch/latest/hashes.html).
    Pooch v1.9.0, Fatiando a Terra.
    Accessed 2026-11-28.
34. [Registry files](https://www.fatiando.org/pooch/latest/registry-files.html).
    Pooch v1.9.0, Fatiando a Terra.
    Accessed 2026-11-28.
35. [Intake Take2](https://intake.readthedocs.io/en/latest/).
    Intake documentation, latest.
    Accessed 2026-11-28.
36. [CODECHECK homepage](https://codecheck.org.uk/).
    CODECHECK project, undated.
    Accessed 2026-11-28.
37. [CODECHECK: an Open Science initiative for the independent execution of computations underlying research articles during peer review to improve reproducibility](https://f1000research.com/articles/10-253).
    Daniel Nüst and Stephen J.
    Eglen, F1000Research 10:253, version 2.
    Accessed 2026-11-28.
38. [Datasets 101](https://polarishub.io/datasets-101).
    Polaris, undated.
    Accessed 2026-11-28.
39. [Polaris: The benchmarking platform for drug discovery](https://polarishub.io/).
    Polaris, undated.
    Accessed 2026-11-28.
40. [gget](https://pypi.org/project/gget/).
    PyPI, version 0.30.8, 2026-06-28.
    Accessed 2026-11-28.
41. [Dataset Cards](https://huggingface.co/docs/hub/datasets-cards).
    Hugging Face, undated.
    Accessed 2026-11-28.
