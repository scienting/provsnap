# ADR 0096: PubChem Record Schemas and Value Preservation

## Status

Accepted

## Date

2026-12-08

## Decision in Brief

We fix the Arrow schemas, column roles, hashed-column sets, and `_id` templates for all six M4a PubChem API record sets: `pubchem.compounds`, `pubchem.annotations`, `pubchem.annotation_compound_links`, `pubchem.bioactivities`, `pubchem.bioactivity_compound_links`, and `pubchem.bioactivity_target_links`.
Every record set follows the singular `_id` prefix rule of `lock-v1` and preserves upstream text verbatim where precision or parsing choices could otherwise alter record hashes.

## Context and Problem Statement

`lock-v1` fixes PubChem's record-set names, singular `_id` prefixes, and bioactivity tiers (`exact` for `pubchem.bioactivities`, `forward` for links).
[ADR 0035](0035-pubchem-fetch-paths.md) requires that annotation records be identical whether produced from per-heading pages or per-compound PUG-View records, and that compound records hash exact `Complexity` and verbatim mass strings.
[ADR 0057](0057-pubchem-bioactivities.md) requires that deposited BioAssay rows stay separate from PubChem's current substance-to-compound standardization and target links.

## Decision Outcome

All six record sets use `inputs = "observed"` and carry `_id`, `_public_on`, and `_public_precision`.

### Record-Set Schemas and Identities

1. **`pubchem.compounds`** (`id_prefix = "pubchem.compound"`, `tier = "forward"`, `selected_by = "cid"`):

    - `_id`: `pubchem.compound:<cid>`.
    - `_public_on`: `CreationDate` from PUG-REST `dates` (`basis = "creation_date"`, `bound = "lower_bound"`, `accession = True`, precision `"day"` or `"unknown"`).
    - Columns: `cid`, `molecular_formula`, `molecular_weight` (verbatim string), `smiles` (`molecule.smiles`), `connectivity_smiles` (`molecule.smiles`), `inchi` (`molecule.inchi`), `inchikey` (`molecule.inchikey`), `exact_mass` (verbatim string), `xlogp` (`float64`, `property`), `tpsa` (`float64`, `property`), `complexity` (`float64`, `property`, read from CSV), `charge`, `h_bond_donor_count`, `h_bond_acceptor_count`, `rotatable_bond_count`, and `heavy_atom_count`.

2. **`pubchem.annotations`** (`id_prefix = "pubchem.annotation"`, `tier = "forward"`):

    - `_id`: `pubchem.annotation:<anid>:<heading_type>:<percent_encoded_heading>` using RFC 3986 unreserved characters (`-._~`) so headings containing spaces stay within the ASCII `_id` grammar without collisions.
    - `_public_on`: null (`precision = "unknown"`).
    - Columns: `anid`, `heading`, `heading_type`, `source_name`, `source_dsn` (license key column), `source_id`, `name`, `url`, `value_text` (canonical JSON encoding of normalized `Data` items), `external_table_name`, `is_pointer`, and `repaired`.
    - `ReferenceNumber`, `IsToxnet`, and heading path are omitted so per-heading and per-compound responses produce identical record hashes.

3. **`pubchem.annotation_compound_links`** (`id_prefix = "pubchem.annotation_compound_link"`, `tier = "forward"`):

    - `_id`: `pubchem.annotation_compound_link:<anid>:<heading_type>:<percent_encoded_heading>:<cid>`.
    - Columns: `annotation_id` (`ref` to `pubchem.annotations`), `anid`, `heading`, `heading_type`, `cid`, and `source_dsn` (license key column).

4. **`pubchem.bioactivities`** (`id_prefix = "pubchem.bioactivity"`, `tier = "exact"`):

    - `_id`: `pubchem.bioactivity:<aid>:<version>.<revision>:<result_tag>`.
    - `_public_on`: `LastDataChange` date from assay summary (`basis = "last_data_change"`, `bound = "lower_bound"`, `accession = False`, precision `"day"` or `"unknown"`).
    - Columns: `aid`, `version`, `revision`, `result_tag`, `sid`, `source_name`, `source_dsn` (license key column), `assay_method`, `activity_outcome`, `activity_score`, `comment`, and `result_values` (canonical JSON object mapping each depositor result column name to its verbatim CSV string, preserving exact source text).

5. **`pubchem.bioactivity_compound_links`** (`id_prefix = "pubchem.bioactivity_compound_link"`, `tier = "forward"`):

    - `_id`: `pubchem.bioactivity_compound_link:<aid>:<version>.<revision>:<result_tag>:<cid>`.
    - Columns: `bioactivity_id` (`ref` to `pubchem.bioactivities`), `aid`, `version`, `revision`, `result_tag`, `sid`, `cid`, and `source_dsn` (license key column).

6. **`pubchem.bioactivity_target_links`** (`id_prefix = "pubchem.bioactivity_target_link"`, `tier = "forward"`):

    - `_id`: `pubchem.bioactivity_target_link:<aid>:<version>.<revision>:<percent_encoded_accession>`.
    - Columns: `aid`, `version`, `revision`, `target_accession`, `target_name`, and `source_dsn` (license key column).

## Related Decisions

- [ADR 0020](0020-record-hash-coverage.md): `_id` grammar and hashed column rules.
- [ADR 0035](0035-pubchem-fetch-paths.md): PubChem annotation and compound identity rules.
- [ADR 0057](0057-pubchem-bioactivities.md): PubChem bioactivity record separation.
- [ADR 0095](0095-pubchem-api-adapter.md): the PubChem API adapter.
