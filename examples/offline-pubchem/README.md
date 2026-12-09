# Offline Public-Domain PubChem Starter Bundle

This directory contains a real, verified, strictly public-domain PubChem snapshot (`raw.lock` and `raw.bundle.zip`) that you can sync, derive, inspect, and export completely offline with zero network requests.

## What Is Inside

- **Compounds (`pubchem.compounds`):** 4 classic small-molecule drugs (Aspirin `2244`, Ibuprofen `3672`, Caffeine `2519`, Acetaminophen `1983`) with all 24 PubChem descriptors (`LicenseRef-us-government-public-domain`).
- **Annotations (`pubchem.annotations`, `pubchem.annotation_compound_links`):** 36 real public-domain annotations across 7 ADMET and structural headings (`LogP`, `Solubility`, `Dissociation Constants`, `Vapor Pressure`, `Melting Point`, `Drug Induced Liver Injury`, and `PDBe Structure Code`), selected by license `labels` (`CC0-1.0` and `LicenseRef-us-government-public-domain`) rather than hardcoding depositor names.
- **BioAssays (`pubchem.bioactivities`, `pubchem.bioactivity_compound_links`, `pubchem.bioactivity_target_links`):** 49 real dose-response potency rows from two NIH/NCATS (`NCGC`) confirmatory assays (`AID 1727` targeting EGFR `P00533` and `AID 1382` targeting `GBA` `P04062`), all US Federal Government public domain (`LicenseRef-us-government-public-domain`).
- **No mixed-depositor raw HTTP blobs:** `raw.bundle.zip` was packed without raw PUG-View HTTP blobs (`include_blobs=False`) so every single byte in the archive is verified public-domain data (`CC0-1.0` or `LicenseRef-us-government-public-domain`), while every normalized `value_text`, `result_values`, and upstream URL stays available to `provsnap inspect`.

## Try It Offline in 30 Seconds

Run from `examples/` so all generated lockfiles, HTML explorers, and Parquet exports stay ignored by `examples/.gitignore` and keep `git status` clean:

```bash
cd examples

# 1. Admit the verified public-domain snapshot into your local store offline
provsnap sync offline-pubchem/raw.lock \
  --from offline-pubchem/raw.bundle.zip

# 2. Verify cryptographic integrity and inspect licenses offline
provsnap verify offline-pubchem/raw.lock
provsnap licenses offline-pubchem/raw.lock

# 3. Derive analysis-ready compound annotations and binding-affinity tables
provsnap derive offline-pubchem/raw.lock \
  --transform pubchem_compound_annotations \
  --output pubchem-annotations.lock

provsnap derive offline-pubchem/raw.lock \
  --transform pubchem_bioaffinity_table \
  --output pubchem-bioaffinity.lock

# 4. Probe lineage, parsing audits, unparsed rows, and render interactive HTML explorers
provsnap inspect pubchem-annotations.lock \
  --all \
  --report-html annotations-explorer.html

provsnap inspect pubchem-annotations.lock \
  --rule unparsed \
  --all

provsnap inspect pubchem-bioaffinity.lock \
  --all \
  --report-html bioaffinity-explorer.html

# 5. Export ready-to-use Parquet tables with Croissant 1.1 metadata and citations
provsnap export pubchem-annotations.lock ./annotations-parquet \
  --format parquet --croissant --paper-kit

provsnap export pubchem-bioaffinity.lock ./bioaffinity-parquet \
  --format parquet --croissant --paper-kit
```
