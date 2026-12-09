# ADR 0103: JSON-Unpacking, Source-Aware PubChem Annotation Parsers

## Status

Accepted

## Date

2026-12-09

## Decision in Brief

We upgrade `src/provsnap/_core/pubchem_parsers.py` and the `provsnap.pubchem_parse_annotations` derivation transform (version `2`) to unpack canonical PUG-View `Value` JSON before parsing, accept optional `source_dsn` context, and cover a broad suite of physicochemical, ADMET, toxicology, occupational safety, and SBDD headings.
We extend `ParsedAnnotationValue` and `derived.pubchem_parsed_annotations` with four nullable fields (`parsed_value_high`, `parsed_text`, `endpoint`, and `item_count`) while keeping every version 1 column intact and leaving raw `pubchem.annotations` untouched.

## Context and Problem Statement

In [ADR 0096](0096-pubchem-record-schemas.md), `pubchem.annotations.value_text` stores the canonical JSON array of PUG-View `Value` objects from each annotation's `Data` entries (such as `[{"StringWithMarkup":[{"String":"...","Markup":[{"Start":0,"Length":7}]}]}]`, `[{"Number":[-4.5]}]`, `[{"Number":[189],"Unit":"Å²"}]`, or `[{"ExternalTableName":"pdb","ExternalTableNumRows":42}]`).
The initial `parse_annotation_value(heading, value_text)` implementation in `src/provsnap/_core/pubchem_parsers.py` applied ASCII regular expressions directly to raw `value_text` without decoding the JSON envelope, ignored `source_dsn`, and covered only five heading families (`Solubility`, `LogP`, `Dissociation Constants`, `Caco2 Permeability`, and four toxicity headings).
Auditing that parser against our 665,141-annotation local PubChem corpus on 2026-12-09 exposed four structural defects:

1. Regular expressions matched JSON metadata integers inside `Markup` arrays (`"Start":0`, `"Length":7`) as bogus numeric measurements for headings like `LogP` and `Dissociation Constants`.
2. Structured PUG-View `Number` values (used by `LogS`, `Hydrophobicity`, `Kovats Retention Index`, `Collision Cross Section`, and DrugBank's `Caco2 Permeability` log Papp values) and `ExternalTableName` pointer objects failed to parse cleanly.
3. Common depositor notations, including HSDB uppercase scientific notation (`2.0X10-4`), thousands separators (`13,753.1`), European decimal commas in EU Food Improvement Agents (`9,9-10,3`), `@ 25 °C` temperature markers, numeric ranges (`50-60 °C`, `50% to 90%`), and multi-item `(Complete)` records, were missed or truncated.
4. High-value physicochemical, ADMET, toxicology, safety, and SBDD headings (including `LogS`, `Melting Point`, `Boiling Point`, `Density`, `Vapor Pressure`, `Flash Point`, `Refractive Index`, `Henry's Law Constant`, `Surface Tension`, `Viscosity`, `pH`, `Collision Cross Section`, `Kovats Retention Index`, `Protein Binding`, `Biological Half-Life`, `Environmental Bioconcentration`, `Soil Adsorption/Mobility`, occupational exposure limits, `Carcinogen Classification`, `NFPA Hazard Classification`, `Drug Induced Liver Injury`, `Max Phase`, `ATC Code`, `DrugBank ID`, `PharmGKB ID`, `DrugCentral`, and pointer collections) returned `"unparsed"`.

How do we parse real PUG-View annotation JSON accurately across ADMET, SBDD, cheminformatics, and toxicology headings while preserving core purity, cross-Python determinism, and full provenance of raw text?

## Decision Drivers

- Pure core determinism: `src/provsnap/_core/pubchem_parsers.py` must pass the purity and Unicode-table guards (`re.ASCII`, explicit ASCII case folding, and no disk or network I/O, [ADR 0019](0019-unicode-without-normalization.md), [ADR 0045](0045-test-guards.md)).
- Zero metadata corruption: PUG-View JSON structure (`Markup`, keys, punctuation) must never be mistaken for scientific measurements.
- Precision first: ambiguous prose that lacks an unambiguous measurement, category, identifier, or pointer must return `"unparsed"` rather than emit a hallucinated number.
- Source and heading awareness: parser rules must accept `source_dsn` so depositor-specific units and formats (such as DrugBank log Papp or ChEMBL max phase) are labeled accurately without guessing.
- Derivation provenance: raw `pubchem.annotations` rows remain immutable, and `provsnap.pubchem_parse_annotations` increments its transform version to `2` in `lock-v1` derivation records ([ADR 0027](0027-derivation-records.md)).

## Prior Art and Market

[PubChem PUG-View](https://pubchem.ncbi.nlm.nih.gov/docs/pug-view) delivers heterogeneous depositor records inside a typed JSON `Value` union (`StringWithMarkup`, `Number` with optional `Unit`, `Boolean`, `DateISO8601`, `Binary`, and `ExternalTableName` with optional `ExternalTableNumRows`).
Academic curation pipelines such as [AqSolDB](https://www.nature.com/articles/s41597-019-0151-1) and [Therapeutics Data Commons](https://tdcommons.ai/) rely on ad-hoc scripts to clean solubility, lipophilicity, permeability, and toxicity strings.
Those scripts rarely preserve the original raw annotation text alongside the exact parser rule and version that produced each value.
By placing deterministic, versioned, rule-tagged parsers inside `provsnap derive`, every extracted number, range, category, identifier, or external-table pointer remains cryptographically linked to its immutable parent annotation record.

## Considered Options

1. Unpack PUG-View `Value` JSON into typed items, pass `source_dsn` to heading- and source-aware parsers, expand coverage across physicochemical, ADMET, toxicology, safety, SBDD, and pointer headings, and bump `provsnap.pubchem_parse_annotations` to version `2` with four additive nullable columns (chosen).
2. Keep regexes running directly on raw JSON strings and patch around `Markup` keys with negative lookbehinds.
3. Move annotation parsing into `PubchemAdapter.normalize()` so parsed columns live directly inside `pubchem.annotations`.

## Decision Outcome

We adopt Option 1.
Unpacking the PUG-View JSON envelope eliminates an entire class of structural false positives, enables direct extraction of typed `Number`, `Boolean`, `DateISO8601`, and `ExternalTableName` values, and keeps parsing cleanly separated as a versioned derivation (`provsnap.pubchem_parse_annotations`, version `2`) over immutable raw annotations.

### Rules

- `parse_annotation_value(heading, value_text, *, source_dsn=None)` remains in `src/provsnap/_core/pubchem_parsers.py` and obeys all purity and Unicode-table guards (`re.ASCII` on every regex, explicit ASCII translation tables, no locale- or Unicode-version-dependent string methods).
- When `value_text` begins with `[` or `{` and decodes as JSON matching PUG-View `Value` object shape(s), the unpacker extracts typed items:
    - `StringWithMarkup`: each entry's `"String"` field only, discarding `"Markup"` completely.
    - `Number`: finite numeric entries paired with the optional `"Unit"` string.
    - `Boolean`: boolean entries.
    - `DateISO8601`: ISO date strings.
    - `ExternalTableName`: collection string (splitting base collection name and optional `&...` query parameters) paired with optional integer `ExternalTableNumRows`.
- When `value_text` is plain text (not a PUG-View JSON envelope), the unpacker treats it as a single text item so direct unit-test and library callers continue to work without wrapping strings in JSON.
- `ParsedAnnotationValue` exposes `value: float | None`, `value_high: float | None = None`, `unit: str | None`, `relation: str | None`, `temperature_c: float | None`, `text_value: str | None = None`, `endpoint: str | None = None`, `item_count: int = 0`, and `parser_rule: str`.
- `_PARSED_SCHEMA` in `src/provsnap/_engine/deriving.py` preserves all version 1 columns and appends `parsed_value_high` (`float64`), `parsed_text` (`string`), `endpoint` (`string`), and `item_count` (`int64`), passing `source_dsn` from `pubchem.annotations` into `parse_annotation_value` and recording `"version": 2` on `provsnap.pubchem_parse_annotations`.
- Pointer records (`ExternalTableName`) parse cleanly regardless of heading with `parser_rule = "pointer.external_table"`, `endpoint = "external_table"`, `text_value` set to the normalized base collection name, `value` set to `float(ExternalTableNumRows)` when present, and `unit = "rows"` when a row count is present.
- Every heading parser handles `(Complete)` suffixes via `heading.removesuffix(" (Complete)")`, handles HSDB scientific notation (`2.0X10-4`), comma-grouped numbers (`13,753.1`), European decimal commas where appropriate (`source_dsn == "15617"` or unambiguous comma decimals), `@ 25 °C` temperatures, and numeric ranges (`value` = low, `value_high` = high, `relation = "range"`).
- Heading parsers cover physicochemical properties (`Solubility`, `LogP`, `LogS`, `Hydrophobicity`, `Dissociation Constants`, `Melting Point`, `Boiling Point`, `Density`, `Vapor Pressure`, `Flash Point`, `Refractive Index`, `Autoignition Temperature`, `Decomposition`, `Vapor Density`, `Henry's Law Constant`, `Surface Tension`, `Viscosity`, `Optical Rotation`, `pH`, `Ionization Potential`, `Ionization Efficiency`, `Heat of Combustion`, `Heat of Vaporization`, `Acid Value`, `Relative Evaporation Rate`, `Lower Explosive Limit (LEL)`, `Upper Explosive Limit (UEL)`, `Collision Cross Section`, `Kovats Retention Index`, `Odor Threshold`), ADMET and environmental fate (`Caco2 Permeability`, `Protein Binding`, `Biological Half-Life`, `Absorption, Distribution and Excretion`, `Environmental Bioconcentration`, `Soil Adsorption/Mobility`, `Volatilization from Water/Soil`, `Route of Administration`), toxicology and safety (`Toxicity`, `Toxicity Summary`, `Acute Effects`, `Non-Human Toxicity Values`, `Human Toxicity Values`, `Ecotoxicity Values`, `Toxicity Data`, `Threshold Limit Values (TLV)`, `Permissible Exposure Limit (PEL)`, `Recommended Exposure Limit (REL)`, `Immediately Dangerous to Life or Health (IDLH)`, `Occupational Exposure Limits (OEL)`, `EPA Provisional Peer-Reviewed Toxicity Values`, `EPA Human Health Benchmarks for Pharmaceuticals`, `RAIS Toxicity Values`, `Carcinogen Classification`, `NFPA Hazard Classification`, `Black Box Warning`, `Endocrine Disruptors`, `Drug Induced Liver Injury`, `Reactive Group`, `Reactivity Alerts`), and SBDD/pharmacology/identifiers (`Max Phase`, `ATC Code`, `DrugBank ID`, `PharmGKB ID`, `DrugCentral`, `PDBe Structure Code`, `PDBe Ligand Code`, `Drug Classes`, `Cellular Locations`).

### Consequences

- Good: Real PUG-View JSON annotations parse accurately without ever picking up `Markup` offsets as measurements.
- Good: Researchers can derive ready-to-analyze tabular features across ADMET, SBDD, cheminformatics, and toxicology directly from locked `pubchem.annotations` tables while retaining full provenance and raw text.
- Bad: Downstream code inspecting `derived.pubchem_parsed_annotations` must expect transform version `2` and four additional columns.
- Neutral: Raw `pubchem.annotations` record hashes are unaffected because parsing remains in `provsnap derive`.
- Risk: Free-text prose in toxicological summaries can contain incidental numbers unrelated to the heading's target quantity.
  We mitigate this by requiring explicit endpoint keywords or unit anchors on prose headings and auditing precision across our full 665,141-annotation local corpus.

### Confirmation

- `tests/unit/core/test_pubchem_parsers.py` exercises JSON unpacking (including `Markup` traps, `Number`+`Unit`, `Boolean`, `DateISO8601`, and `ExternalTableName`+`ExternalTableNumRows`), plain-text fallback, `source_dsn` dispatch, ranges, HSDB notation, European decimal commas, and every supported heading family.
- `tests/unit/engine/test_pubchem_derivations.py` verifies `provsnap.pubchem_parse_annotations` version `2`, the extended `_PARSED_SCHEMA`, and `source_dsn` propagation end to end.
- `tests/_guards/test_purity.py` and `tests/_guards/test_unicode_tables.py` enforce core purity and cross-Python regex determinism.
- `pixi run cov` enforces at least 95% branch coverage on `src/provsnap/_core/`.

## Pros and Cons of the Options

### Unpack PUG-View JSON, Pass `source_dsn`, Expand Headings, and Bump Derivation to Version 2

We decode the PUG-View JSON envelope in `_core/pubchem_parsers.py`, pass `source_dsn`, expand heading parsers, and record version `2` on the derivation transform.

- Good, because it eliminates JSON metadata false positives completely and handles typed `Number`, `Boolean`, and pointer values natively.
- Good, because raw `pubchem.annotations` records remain unchanged and parsers can evolve independently through derivation versioning.
- Bad, because adding four columns requires a version `2` derivation schema.

### Patch Regexes over Raw JSON Strings

We would keep running regexes directly over serialized JSON strings and try to exclude `Start` and `Length` tokens.

- Good, because it avoids JSON decoding.
- Bad, because regexes over JSON strings are fragile, still break on escaped quotes and structured `Number` arrays, and cannot cleanly extract multi-item values or pointer metadata.

### Parse Annotations Inside `PubchemAdapter.normalize()`

We would embed parsed columns directly inside `pubchem.annotations`.

- Good, because users would not need a `derive` step.
- Bad, because every parser improvement would invalidate every locked `pubchem.annotations` Merkle root and force re-downloading upstream PubChem data ([ADR 0027](0027-derivation-records.md), [ADR 0096](0096-pubchem-record-schemas.md)).

## Open Questions and Further Research

- Should a future derivation transform (`provsnap.pubchem_parse_annotations_multi`) explode multi-item PUG-View annotations (such as `Kovats Retention Index` arrays or multi-endpoint `Toxicity` prose) into one row per measurement in addition to the 1-to-1 primary parsed row?
  (research priority: medium)
- Should unit harmonization (converting all solubility units to mol/L or all temperatures to Celsius) live in a separate unit-conversion derivation transform so raw parsed units stay verbatim?
  (research priority: medium)

## Related Decisions

- [ADR 0019](0019-unicode-without-normalization.md): cross-Python determinism and ASCII regex rules.
- [ADR 0027](0027-derivation-records.md): versioned deterministic derivation transforms.
- [ADR 0035](0035-pubchem-fetch-paths.md): PubChem fetch paths and `(Complete)` heading variants.
- [ADR 0096](0096-pubchem-record-schemas.md): `pubchem.annotations` verbatim JSON `value_text`.
- [ADR 0102](0102-pubchem-descriptors-pointers-and-prefetch.md): expanded PubChem compound descriptors, pointer classification, and prefetch reuse.
- [ADR 0104](0104-pubchem-bioassay-metadata-and-analysis-parquet.md): modular BioAssay metadata, analysis-ready Parquet derivations, and current PubChem limitations and rough edges.

## References

1. [PUG-View Documentation](https://pubchem.ncbi.nlm.nih.gov/docs/pug-view).
   National Center for Biotechnology Information (NCBI).
   Accessed `2026-12-09`.
2. [AqSolDB, a Curated Reference Set of Aqueous Solubility and 2D Descriptors for a Diverse Set of Compounds](https://www.nature.com/articles/s41597-019-0151-1).
   Murat Cihan Sorkun, Abhishek Khetan, and Süleyman Er, Scientific Data 6, 143 (2019).
   Accessed `2026-12-09`.
3. [Therapeutics Data Commons](https://tdcommons.ai/).
   Kexin Huang et al. Accessed `2026-12-09`.
