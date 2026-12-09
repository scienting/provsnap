# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for M4b PubChem bulk FTP parsers, bounds, and cross-path root equality."""

import datetime as dt
import gzip
import hashlib
import json

import pytest

from provsnap._core.errors import UpstreamError
from provsnap._core.merkle import data_root
from provsnap._core.records import record_sha256
from provsnap.sources.pubchem.adapter import (
    COMPOUNDS,
    PubchemAdapter,
    _compounds_batch,
    assay_summary_url,
)
from provsnap.sources.pubchem.bulk import (
    BIOACTIVITIES_TSV_URL,
    parse_bioactivities_tsv,
    parse_bioassays_tsv,
    parse_cid_dates,
    parse_cid_inchikey,
    parse_cid_smiles,
    parse_cid_synonyms,
    parse_sdf_compounds,
    sdf_chunk_url,
    verify_ncbi_md5,
)
from provsnap.sources.pubchem.responses import parse_compounds_csv
from provsnap.testing import Scenario, check_adapter

SAMPLE_SDF = """\
2244
  -OEChem-01012600002D

  0  0  0     0  0  0  0  0  0999 V2000
M  END
> <PUBCHEM_COMPOUND_CID>
2244

> <PUBCHEM_MOLECULAR_FORMULA>
C9H8O4

> <PUBCHEM_MOLECULAR_WEIGHT>
180.16

> <PUBCHEM_SMILES>
CC(=O)OC1=CC=CC=C1C(=O)O

> <PUBCHEM_CONNECTIVITY_SMILES>
CC(=O)OC1=CC=CC=C1C(=O)O

> <PUBCHEM_IUPAC_INCHI>
InChI=1S/C9H8O4/c1-6(10)13-8-5-3-2-4-7(8)9(11)12/h2-5H,1H3,(H,11,12)

> <PUBCHEM_IUPAC_INCHIKEY>
BSYNRYMUTXBXSQ-UHFFFAOYSA-N

> <PUBCHEM_EXACT_MASS>
180.04225873

> <PUBCHEM_XLOGP3>
1.2

> <PUBCHEM_CACTVS_TPSA>
63.6

> <PUBCHEM_CACTVS_COMPLEXITY>
212.5

> <PUBCHEM_TOTAL_CHARGE>
0

> <PUBCHEM_CACTVS_HBOND_DONOR>
1

> <PUBCHEM_CACTVS_HBOND_ACCEPTOR>
4

> <PUBCHEM_CACTVS_ROTATABLE_BOND>
3

> <PUBCHEM_HEAVY_ATOM_COUNT>
13

> <PUBCHEM_IUPAC_NAME>
2-acetyloxybenzoic acid

> <PUBCHEM_MONOISOTOPIC_WEIGHT>
180.04225873

> <PUBCHEM_ISOTOPIC_ATOM_COUNT>
0

> <PUBCHEM_ATOM_DEF_STEREO_COUNT>
0

> <PUBCHEM_ATOM_UDEF_STEREO_COUNT>
0

> <PUBCHEM_BOND_DEF_STEREO_COUNT>
0

> <PUBCHEM_BOND_UDEF_STEREO_COUNT>
0

> <PUBCHEM_COMPONENT_COUNT>
1

> <PUBCHEM_CACTVS_SUBSKEYS>
AAADccBwOAAAAAAAAAAAAAAAAAAAAAAAAAAwAAAAAAAAAAABAAAAGgAACAAADASAmAAyDoAABgCIAiDSCAACCAAkIAAIiAEGCMgMJzaENRqCe2Cl4BEIuYeIyCCOAAAAAAAIAAAAAAAAABAAAAAAAAAAAA==

$$$$
"""

SAMPLE_API_CSV = (
    b"CID,MolecularFormula,MolecularWeight,SMILES,ConnectivitySMILES,InChI,"
    b"InChIKey,ExactMass,XLogP,TPSA,Complexity,Charge,HBondDonorCount,"
    b"HBondAcceptorCount,RotatableBondCount,HeavyAtomCount,IUPACName,"
    b"MonoisotopicMass,IsotopeAtomCount,DefinedAtomStereoCount,"
    b"UndefinedAtomStereoCount,DefinedBondStereoCount,"
    b"UndefinedBondStereoCount,CovalentUnitCount,Fingerprint2D\n"
    b'2244,"C9H8O4","180.16","CC(=O)OC1=CC=CC=C1C(=O)O",'
    b'"CC(=O)OC1=CC=CC=C1C(=O)O",'
    b'"InChI=1S/C9H8O4/c1-6(10)13-8-5-3-2-4-7(8)9(11)12/h2-5H,1H3,(H,11,12)",'
    b'"BSYNRYMUTXBXSQ-UHFFFAOYSA-N","180.04225873",1.2,63.6,212.5,0,1,4,3,13,'
    b'"2-acetyloxybenzoic acid","180.04225873",0,0,0,0,0,1,'
    b'"AAADccBwOAAAAAAAAAAAAAAAAAAAAAAAAAAwAAAAAAAAAAABAAAAGgAACAAADASAmAAyDoAABgCIAiDSCAACCAAkIAAIiAEGCMgMJzaENRqCe2Cl4BEIuYeIyCCOAAAAAAAIAAAAAAAAABAAAAAAAAAAAA=="\n'
)

SAMPLE_CID_DATES = b"2244\t2004-09-16\n3672\t2004-09-16\n"


def test_cross_path_api_and_bulk_sdf_give_identical_compound_root() -> None:
    """API CSV and Bulk `SDF.gz` + `CID-Date.gz` yield identical roots (ADR 0035)."""
    api_rows = parse_compounds_csv(SAMPLE_API_CSV)
    api_dates: dict[str, dt.date | None] = {"2244": dt.date(2004, 9, 16)}

    gz_sdf = gzip.compress(SAMPLE_SDF.encode("utf-8"))
    gz_dates = gzip.compress(SAMPLE_CID_DATES)
    bulk_rows = parse_sdf_compounds(
        [gz_sdf[:37], gz_sdf[37:]], wanted_cids=frozenset({"2244"})
    )
    bulk_dates_raw = parse_cid_dates(
        [gz_dates[:15], gz_dates[15:]], wanted_cids=frozenset({"2244"})
    )
    bulk_dates: dict[str, dt.date | None] = dict(bulk_dates_raw)

    assert bulk_rows == api_rows
    assert bulk_rows["2244"].iupac_name == "2-acetyloxybenzoic acid"
    assert bulk_rows["2244"].covalent_unit_count == 1
    assert bulk_rows["2244"].fingerprint_2d is not None
    assert bulk_dates == api_dates

    desc = PubchemAdapter.record_sets[COMPOUNDS].description
    api_batch = _compounds_batch([api_rows["2244"]], api_dates)
    bulk_batch = _compounds_batch([bulk_rows["2244"]], bulk_dates)
    assert api_batch.equals(bulk_batch)

    api_leaves = [(r["_id"], record_sha256(desc, r)) for r in api_batch.to_pylist()]
    bulk_leaves = [(r["_id"], record_sha256(desc, r)) for r in bulk_batch.to_pylist()]
    assert data_root(api_leaves) == data_root(bulk_leaves)


def test_hostile_sdf_inputs_fail_bounded_with_upstream_error() -> None:
    """Endless line, oversized record, missing `$$$$`, and bad gzip fail (ADR 0069)."""
    # Endless line exceeding max_line_bytes.
    with pytest.raises(UpstreamError, match="maximum length"):
        parse_sdf_compounds([b"A" * 128], max_line_bytes=64)

    # Oversized record exceeding max_record_bytes.
    big_record = b"2244\n" + (b"line\n" * 40) + b"$$$$\n"
    with pytest.raises(UpstreamError, match="maximum size"):
        parse_sdf_compounds([big_record], max_record_bytes=64)

    # Missing $$$$ terminator.
    with pytest.raises(UpstreamError, match="terminator"):
        parse_sdf_compounds([b"2244\n> <PUBCHEM_COMPOUND_CID>\n2244\n"])

    # Corrupt gzip stream.
    with pytest.raises(UpstreamError, match="gzip"):
        parse_sdf_compounds([b"\x1f\x8b\x08\x00corrupt"])


def test_ncbi_md5_verification_and_chunk_url() -> None:
    """`verify_ncbi_md5` validates sidecar hashes and `sdf_chunk_url` formats ranges."""
    assert sdf_chunk_url(1, 500_000) == (
        "https://ftp.ncbi.nlm.nih.gov/pubchem/Compound/CURRENT-Full/SDF/"
        "Compound_000000001_000500000.sdf.gz"
    )
    payload = b"synthetic-sdf-chunk"
    digest = hashlib.md5(payload, usedforsecurity=False).hexdigest()
    verify_ncbi_md5(
        payload,
        f"{digest}  Compound_000000001_000500000.sdf.gz\n".encode("ascii"),
        filename="Compound_000000001_000500000.sdf.gz",
    )
    with pytest.raises(UpstreamError, match="MD5 mismatch"):
        verify_ncbi_md5(
            payload,
            f"{'0' * 32}  Compound_000000001_000500000.sdf.gz\n".encode("ascii"),
            filename="Compound_000000001_000500000.sdf.gz",
        )


def test_bioactivities_tsv_parser_and_bounds() -> None:
    """`parse_bioactivities_tsv` filters to requested AIDs and rejects hostile lines."""
    tsv = (
        b"AID\tSID\tCID\tActivity Outcome\tActivity Name\tActivity Qualifier\t"
        b"Activity Value [uM]\tTarget Accession\tTarget GeneID\tTaxID\n"
        b"1000\t101\t2244\tActive\tIC50\t=\t0.5\tP00533\t1956\t9606\n"
        b"9999\t202\t3672\tInactive\tIC50\t>\t100.0\tP00533\t1956\t9606\n"
    )
    rows = parse_bioactivities_tsv(
        [gzip.compress(tsv)], wanted_aids=frozenset({"1000"})
    )
    assert len(rows) == 1
    assert rows[0].aid == "1000"
    assert rows[0].sid == "101"
    assert rows[0].cid == "2244"
    assert rows[0].activity_value_um == 0.5
    assert rows[0].target_accession == "P00533"

    # Also verify live NCBI `bioactivities.tsv.gz` column names (ADR 0102).
    ncbi_tsv = (
        b"AID\tSID\tSID Group\tCID\tActivity Outcome\tActivity Name\t"
        b"Activity Qualifier\tActivity Value\tActivity Unit\tProtein Accession\t"
        b"Gene ID\tTarget TaxID\tPMID\n"
        b"425\t24805909\t114399\t1800867\tActive\tIC50\t=\t78.7\tuM\t"
        b"NP_446335\t116663\t10116\t25383627\n"
        b"425\t24805910\t114400\t1800868\tActive\tKi\t=\t500\tnM\t"
        b"P00533\t1956\t9606\t\n"
    )
    ncbi_rows = parse_bioactivities_tsv(
        [gzip.compress(ncbi_tsv)], wanted_aids=frozenset({"425"})
    )
    assert len(ncbi_rows) == 2
    assert ncbi_rows[0].activity_value_um == 78.7
    assert ncbi_rows[0].activity_unit == "uM"
    assert ncbi_rows[0].sid_group == "114399"
    assert ncbi_rows[0].pmid == "25383627"
    assert ncbi_rows[0].target_accession == "NP_446335"
    assert ncbi_rows[0].target_gene_id == "116663"
    assert ncbi_rows[0].tax_id == "10116"
    assert ncbi_rows[1].activity_unit == "nM"
    assert ncbi_rows[1].activity_value_um == pytest.approx(0.5)

    with pytest.raises(UpstreamError, match="maximum length"):
        parse_bioactivities_tsv(
            [b"AID\tSID\tCID\tActivity Outcome\n" + b"1" * 200 + b"\n"],
            wanted_aids=frozenset({"1"}),
            max_line_bytes=64,
        )


@pytest.mark.anyio
async def test_pubchem_bioactivity_summaries_passes_adapter_contract_suite() -> None:
    """`pubchem.bioactivity_summaries` passes the `check_adapter` contract suite."""
    source_table = b"Source Name,DSN\nChEMBL,ChEMBL\n"
    assay_summary = json.dumps(
        {
            "AssaySummaries": {
                "AssaySummary": [
                    {
                        "AID": 1000,
                        "SourceName": "ChEMBL",
                        "Version": 2,
                        "Revision": 1,
                        "SIDCountAll": 1,
                        "LastDataChange": {"Year": 2024, "Month": 3, "Day": 15},
                    }
                ]
            }
        }
    ).encode("utf-8")
    tsv_gz = gzip.compress(
        b"AID\tSID\tCID\tActivity Outcome\tActivity Name\tActivity Qualifier\t"
        b"Activity Value [uM]\tTarget Accession\tTarget GeneID\tTaxID\n"
        b"1000\t101\t2244\tActive\tIC50\t=\t0.5\tP00533\t1956\t9606\n"
    )
    recipe = """\
name = "bulk-bio"
version = "1"

[[source]]
id = "pubchem"

[source.select]
record_sets = ["bioactivity_summaries"]

[source.select.assays]
ids = ["1000"]
"""
    source = Scenario.source_from_recipe(PubchemAdapter, recipe)
    scenario = Scenario(
        source=source,
        releases=None,
        answers={
            "https://pubchem.ncbi.nlm.nih.gov/rest/pug/sourcetable/all/CSV": (
                source_table
            ),
            assay_summary_url(("1000",)): assay_summary,
            BIOACTIVITIES_TSV_URL: tsv_gz,
        },
        omitted={},
    )
    assert await check_adapter(PubchemAdapter, scenario) == []


def test_bioassays_catalog_and_compound_extras_parsers() -> None:
    """`parse_bioassays_tsv` and Compound/Extras parsers stream and filter cleanly."""
    catalog_tsv = (
        b"AID\tBioAssay Name\tDeposit Date\tModify Date\tSource Name\tSource ID\t"
        b"Substance Type\tOutcome Type\tProject Category\tBioAssay Group\t"
        b"BioAssay Types\tProtein Accessions\tUniProts IDs\tGene IDs\tTarget TaxIDs\t"
        b"Taxonomy IDs\tCell IDs\tNumber of Tested SIDs\tNumber of Active SIDs\t"
        b"Number of Tested CIDs\tNumber of Active CIDs\n"
        b"1798641\tCA Inhibition\t20200105\t20240501\tBindingDB\tBDB_1\t"
        b"small-molecule\tConfirmatory\tLiterature\t\tBiochemical\tP00915;P00918\t"
        b"P00915;P00918\t759;760\t9606\t9606\t\t11\t10\t11\t10\n"
        b"1\tNCI-60\t20040815\t20260710\tDTP/NCI\tNCI_1\tsmall-molecule\t"
        b"Confirmatory\tOther\tNCI-60\t\t\t\t\t\t\t4007\t57568\t3596\t55532\t3370\n"
    )
    gz = gzip.compress(catalog_tsv)
    all_rows = parse_bioassays_tsv([gz])
    assert len(all_rows) == 2
    assert all_rows[0].aid == "1798641"
    assert all_rows[0].deposit_date == dt.date(2020, 1, 5)
    assert all_rows[0].uniprot_ids == ("P00915", "P00918")
    assert all_rows[0].tested_cid_count == 11
    assert all_rows[1].cell_ids == ("4007",)

    assert len(parse_bioassays_tsv([gz], wanted_aids=frozenset({"1"}))) == 1
    assert len(parse_bioassays_tsv([gz], wanted_sources=frozenset({"BindingDB"}))) == 1
    assert len(parse_bioassays_tsv([gz], wanted_uniprots=frozenset({"P00915"}))) == 1
    assert len(parse_bioassays_tsv([gz], wanted_gene_ids=frozenset({"759"}))) == 1
    assert len(parse_bioassays_tsv([gz], wanted_tax_ids=frozenset({"9606"}))) == 1

    with pytest.raises(UpstreamError, match="empty"):
        parse_bioassays_tsv([])
    with pytest.raises(UpstreamError, match="required columns"):
        parse_bioassays_tsv([b"AID\tOther\n1\tx\n"])

    smiles_map = parse_cid_smiles(
        [
            gzip.compress(
                b"2244\tCC(=O)Oc1ccccc1C(=O)O\n3672\tCC(C)Cc1ccc(C(C)C(=O)O)cc1\n"
            )
        ],
        wanted_cids=frozenset({"2244"}),
    )
    assert smiles_map == {"2244": "CC(=O)Oc1ccccc1C(=O)O"}

    inchi_map = parse_cid_inchikey(
        [b"2244\tInChI=1S/C9H8O4\tBSYNRYMUTXBXSQ-UHFFFAOYSA-N\n"],
        wanted_cids=frozenset({"2244"}),
    )
    assert inchi_map == {"2244": ("InChI=1S/C9H8O4", "BSYNRYMUTXBXSQ-UHFFFAOYSA-N")}

    syn_map = parse_cid_synonyms(
        [b"2244\tAspirin\n2244\tAcetylsalicylic acid\n2244\tASA\n"],
        wanted_cids=frozenset({"2244"}),
        max_per_cid=2,
    )
    assert syn_map == {"2244": ("Aspirin", "Acetylsalicylic acid")}

    with pytest.raises(UpstreamError, match="malformed"):
        parse_cid_smiles([b"badline\n"])
    with pytest.raises(UpstreamError, match="malformed"):
        parse_cid_inchikey([b"2244\tonly-two\n"])
    with pytest.raises(UpstreamError, match="malformed"):
        parse_cid_synonyms([b"notanint\tAspirin\n"])
