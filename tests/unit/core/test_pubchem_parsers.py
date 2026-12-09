# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for `provsnap._core.pubchem_parsers` (ADR 0027, ADR 0035, ADR 0103)."""

import json

import pytest

from provsnap._core.licensing import CONFLICT
from provsnap._core.pubchem_parsers import (
    flag_chembl_duplicates,
    merge_annotations_by_compound,
    parse_annotation_value,
)


def _swm(text: str, *, markup: list[dict[str, object]] | None = None) -> str:
    entry: dict[str, object] = {"String": text}
    if markup is not None:
        entry["Markup"] = markup
    return json.dumps([{"StringWithMarkup": [entry]}])


def _num(values: list[float], *, unit: str | None = None) -> str:
    obj: dict[str, object] = {"Number": values}
    if unit is not None:
        obj["Unit"] = unit
    return json.dumps([obj])


@pytest.mark.parametrize(
    ("heading", "text", "value", "unit", "relation", "temp", "rule"),
    [
        (
            "Solubility",
            "3.3 mg/mL at 25 °C",
            3.3,
            "mg/mL",
            "=",
            25.0,
            "solubility.numeric_unit",
        ),
        (
            "Solubility (Complete)",
            "< 100 mg/L at 20 deg C",
            100.0,
            "mg/L",
            "<",
            20.0,
            "solubility.numeric_unit",
        ),
        (
            "Solubility",
            ">44.6 [ug/mL] (The mean of the results at pH 7.4)",
            44.6,
            "ug/mL",
            ">",
            None,
            "solubility.numeric_unit",
        ),
        (
            "Solubility",
            "Practically insoluble in water",
            0.0,
            "qualitative",
            "=",
            None,
            "solubility.qualitative_insoluble",
        ),
        (
            "LogP",
            "log Kow = 1.19",
            1.19,
            "log10_partition_ratio",
            "=",
            None,
            "logp.numeric",
        ),
        ("LogP", "-0.45", -0.45, "log10_partition_ratio", "=", None, "logp.numeric"),
        (
            "Dissociation Constants",
            "pKa = 3.49 at 25 C",
            3.49,
            "pKa",
            "=",
            25.0,
            "pka.numeric",
        ),
        (
            "Caco2 Permeability",
            "1.5 x 10^-5 cm/s",
            1.5e-5,
            "cm/s",
            "=",
            None,
            "caco2.scientific",
        ),
        (
            "Caco2 Permeability",
            ">= 20.5 nm/s",
            20.5,
            "nm/s",
            ">=",
            None,
            "caco2.numeric_unit",
        ),
        (
            "Toxicity Summary",
            "LD50 Oral rat = 200 mg/kg",
            200.0,
            "mg/kg",
            "=",
            None,
            "toxicity.ld50",
        ),
        (
            "Acute Effects",
            "LC50 inhalation > 15 mg/L",
            15.0,
            "mg/L",
            ">",
            None,
            "toxicity.lc50",
        ),
        ("Solubility", "", None, None, None, None, "unparsed"),
        ("Solubility", "miscible with ethanol", None, None, None, None, "unparsed"),
        ("LogP", "no value reported", None, None, None, None, "unparsed"),
        ("Dissociation Constants", "weak acid", None, None, None, None, "unparsed"),
        ("Caco2 Permeability", "high permeability", None, None, None, None, "unparsed"),
        ("Toxicity", "irritant to eyes", None, None, None, None, "unparsed"),
        ("Color/Form", "White crystalline powder", None, None, None, None, "unparsed"),
    ],
)
def test_parse_annotation_value_covers_drug_design_headings(  # noqa: PLR0913 - parametrized table
    *,
    heading: str,
    text: str,
    value: float | None,
    unit: str | None,
    relation: str | None,
    temp: float | None,
    rule: str,
) -> None:
    """Each supported drug-design heading parses deterministically."""
    parsed = parse_annotation_value(heading, text)
    if value is None:
        assert parsed.value is None
    else:
        assert parsed.value == pytest.approx(value)
    assert parsed.unit == unit
    assert parsed.relation == relation
    assert parsed.temperature_c == temp
    assert parsed.parser_rule == rule


def test_json_unpacking_ignores_markup_and_handles_all_pugview_types() -> None:
    """PUG-View `Markup` offsets never leak into measurements; pointers unpack."""
    # Markup holds Start=0, Length=14; text has no numeric LogP -> stays `unparsed`!
    markup_trap = _swm(
        "No value reported",
        markup=[{"Start": 0, "Length": 14, "Type": "PubChem Internal Link"}],
    )
    assert parse_annotation_value("LogP", markup_trap).parser_rule == "unparsed"

    # Single dict JSON object, empty JSON list, non-dict JSON list, invalid JSON
    single_obj = json.dumps({"Number": [-4.5]})
    logs = parse_annotation_value("LogS", single_obj)
    assert logs.value == pytest.approx(-4.5)
    assert logs.unit == "log10_mol_per_L"
    assert logs.parser_rule == "logs.structured_number"
    assert logs.item_count == 1

    assert parse_annotation_value("LogP", "[]").item_count == 0
    assert parse_annotation_value("LogP", "[1, 2]").parser_rule == "logp.numeric"
    assert parse_annotation_value("LogP", "{not json").parser_rule == "unparsed"
    assert (
        parse_annotation_value("LogP", json.dumps([{"Other": 1}])).parser_rule
        == "logp.numeric"
    )
    assert (
        parse_annotation_value(
            "LogP", json.dumps([{"StringWithMarkup": [{"String": "   "}]}])
        ).parser_rule
        == "unparsed"
    )

    # `DateISO8601` and `Boolean`
    date_only = json.dumps([{"DateISO8601": ["2025-01-01"]}])
    assert parse_annotation_value("Color/Form", date_only).parser_rule == "unparsed"
    bbw_true = json.dumps([{"Boolean": [True]}])
    bbw = parse_annotation_value("Black Box Warning", bbw_true)
    assert (bbw.value, bbw.text_value, bbw.parser_rule) == (
        1.0,
        "Yes",
        "safety.black_box_warning",
    )
    bbw_false = json.dumps([{"Boolean": [False]}])
    assert parse_annotation_value("Black Box Warning", bbw_false).value == 0.0

    # Pointers with and without `ExternalTableNumRows` and query parameters
    ptr_rows = json.dumps([{"ExternalTableName": "epapest", "ExternalTableNumRows": 4}])
    p1 = parse_annotation_value("EPA Ecotoxicity", ptr_rows)
    assert (p1.value, p1.unit, p1.text_value, p1.endpoint, p1.parser_rule) == (
        4.0,
        "rows",
        "epapest",
        "external_table",
        "pointer.external_table",
    )
    ptr_query = json.dumps([{"ExternalTableName": "collection=toxvaldb&kind=^OEL$"}])
    p2 = parse_annotation_value("Occupational Exposure Limits (OEL)", ptr_query)
    assert (p2.value, p2.unit, p2.text_value, p2.parser_rule) == (
        None,
        None,
        "toxvaldb",
        "pointer.external_table",
    )


def test_source_aware_and_physicochemical_parsers() -> None:
    """Physicochemical headings handle structured numbers, ranges, and source rules."""
    # DrugBank Caco2 Permeability vs generic structured number
    caco_db = parse_annotation_value(
        "Caco2 Permeability", _num([-6.05]), source_dsn="DrugBank"
    )
    assert (caco_db.value, caco_db.unit, caco_db.parser_rule) == (
        pytest.approx(-6.05),
        "log_papp",
        "caco2.drugbank_log_papp",
    )
    caco_gen = parse_annotation_value(
        "Caco2 Permeability", _num([1.2], unit="cm/s"), source_dsn="Other"
    )
    assert (caco_gen.value, caco_gen.unit, caco_gen.parser_rule) == (
        pytest.approx(1.2),
        "cm/s",
        "caco2.structured_number",
    )

    # Structured Solubility, LogP, LogS text, Hydrophobicity, pKa structured + range
    sol_num = parse_annotation_value("Solubility", _num([12.5], unit="mg/l"))
    assert (sol_num.value, sol_num.unit) == (12.5, "mg/L")
    assert parse_annotation_value("Solubility", _num([5.0])).unit == "unknown"
    assert parse_annotation_value("LogP", _num([2.3])).parser_rule == (
        "logp.structured_number"
    )
    assert parse_annotation_value("LogS", "-3.2").value == pytest.approx(-3.2)
    assert parse_annotation_value("LogS", "n/a").parser_rule == "unparsed"
    assert parse_annotation_value("Hydrophobicity", _num([-0.413])).value == (
        pytest.approx(-0.413)
    )
    assert parse_annotation_value("Hydrophobicity", "none").parser_rule == "unparsed"
    assert (
        parse_annotation_value("Dissociation Constants", _num([4.76])).parser_rule
        == "pka.structured_number"
    )
    pka_rng = parse_annotation_value("Dissociation Constants", "pKa = 4.2-4.8 @ 25 °C")
    assert (
        pka_rng.value,
        pka_rng.value_high,
        pka_rng.relation,
        pka_rng.temperature_c,
    ) == (
        4.2,
        4.8,
        "range",
        25.0,
    )

    # Temperature headings: `degC` preferred over `degF`, `degF`, K, range, structured
    fp = parse_annotation_value("Flash Point", "12 °F (-11 °C) Closed Cup")
    assert (fp.value, fp.unit, fp.temperature_c) == (-11.0, "degC", -11.0)
    ai_f = parse_annotation_value("Autoignition Temperature", "446 °F (USCG, 1999)")
    assert (ai_f.value, ai_f.unit, ai_f.temperature_c) == (446.0, "degF", None)
    ai_k = parse_annotation_value("Autoignition Temperature", "728.12 deg K")
    assert (ai_k.value, ai_k.unit) == (728.12, "K")
    dec = parse_annotation_value("Decomposition", "Begins to decompose at 50-60 °C")
    assert (dec.value, dec.value_high, dec.relation) == (50.0, 60.0, "range")
    mp_num = parse_annotation_value("Melting Point", _num([135.0]))
    assert mp_num.parser_rule == "temperature.melting_point.structured_number"
    assert parse_annotation_value("Boiling Point", "Sublimes").parser_rule == "unparsed"

    # Density, Vapor Pressure (inline + header), Refractive Index, Vapor Density
    assert parse_annotation_value("Density", _num([1.2])).unit == "g/cm3"
    assert parse_annotation_value("Density", "1.4 g/cu cm").unit == "g/cm3"
    assert parse_annotation_value("Density", "1.5918 @ 25 °C/4 °C").unit == (
        "specific_gravity"
    )
    assert parse_annotation_value("Density", "dense solid").parser_rule == "unparsed"

    vp1 = parse_annotation_value("Vapor Pressure", "2.0X10-4 mm Hg @20 °C")
    assert (vp1.value, vp1.unit, vp1.temperature_c) == (
        pytest.approx(2.0e-4),
        "mmHg",
        20.0,
    )
    vp2 = parse_annotation_value("Vapor Pressure", "Vapor pressure, kPa at 20 °C: 2.42")
    assert (vp2.value, vp2.unit, vp2.parser_rule) == (
        2.42,
        "kPa",
        "vapor_pressure.header_unit",
    )
    assert parse_annotation_value("Vapor Pressure", "negligible").parser_rule == (
        "unparsed"
    )

    ri = parse_annotation_value(
        "Refractive Index", "Index of refraction: 1.474 @ 15 °C"
    )
    assert (ri.value, ri.temperature_c) == (1.474, 15.0)
    assert parse_annotation_value("Refractive Index", "none").parser_rule == "unparsed"

    assert parse_annotation_value("Vapor Density", "9.8 g/cu cm").unit == "g/cm3"
    assert parse_annotation_value("Vapor Density", "7.8 (Air= 1)").unit == (
        "air_relative"
    )
    assert parse_annotation_value("Vapor Density", "heavy").parser_rule == "unparsed"


def test_more_physicochemical_headings() -> None:
    """Henry, surface tension, viscosity, rotation, pH, IE, heat, and acid value."""
    hl = parse_annotation_value(
        "Henry's Law Constant", "Henry's Law constant = 7.09X10-10 atm-cu m/mole 25 °C"
    )
    assert (hl.value, hl.unit) == (pytest.approx(7.09e-10), "atm*m3/mol")

    st = parse_annotation_value("Surface Tension", "37.0 dynes/cm")
    assert (st.value, st.unit) == (37.0, "dyne/cm")

    v1 = parse_annotation_value(
        "Viscosity", "/p>Not less than 5 mPa.s (1,5 % solution at 75 °C)"
    )
    assert (v1.value, v1.unit, v1.relation, v1.temperature_c) == (
        5.0,
        "mPa*s",
        ">=",
        75.0,
    )
    v2 = parse_annotation_value("Viscosity", "Not more than 10 cP")
    assert v2.relation == "<="
    v3 = parse_annotation_value("Viscosity", "1.056 mPa-s at 25 °C")
    assert (v3.value, v3.relation) == (1.056, "=")
    assert parse_annotation_value("Viscosity", "viscous").parser_rule == "unparsed"

    opt = parse_annotation_value(
        "Optical Rotation", "(c = 1, 0.05 M Na2CO3) [a]20 D = +17.0 - 19.5°"
    )
    assert (opt.value, opt.value_high, opt.relation) == (17.0, 19.5, "range")
    assert parse_annotation_value(
        "Optical Rotation", "optically inactive"
    ).parser_rule == ("unparsed")

    ph_eu = parse_annotation_value(
        "pH", "9,9-10,3 (0,1 % solution)", source_dsn="15617"
    )
    assert (ph_eu.value, ph_eu.value_high, ph_eu.relation) == (9.9, 10.3, "range")
    ph_oob = parse_annotation_value("pH", "5.0-20.0")
    assert (ph_oob.value, ph_oob.value_high) == (5.0, None)
    assert parse_annotation_value("pH", "Neutral").parser_rule == "unparsed"

    assert parse_annotation_value("Ionization Potential", "10.22 eV").value == 10.22
    ie_json = json.dumps(
        [
            {"StringWithMarkup": [{"String": "Positive"}]},
            {"StringWithMarkup": [{"String": "1.36"}]},
        ]
    )
    ie = parse_annotation_value("Ionization Efficiency", ie_json)
    assert (ie.value, ie.text_value, ie.endpoint) == (1.36, "positive", "positive")
    assert parse_annotation_value("Ionization Efficiency", "unknown").parser_rule == (
        "unparsed"
    )

    hv = parse_annotation_value("Heat of Vaporization", "13,753.1 gcal/gmole")
    assert hv.value == pytest.approx(13753.1)
    assert parse_annotation_value(
        "Heat of Combustion", _num([-3267.6], unit="kJ/mol")
    ).value == (pytest.approx(-3267.6))

    av = parse_annotation_value("Acid Value", "Not more than 35 mg KOH/g")
    assert (av.value, av.relation) == (35.0, "<=")
    assert parse_annotation_value("Acid Value", "none").parser_rule == "unparsed"


def test_analytical_and_explosive_limit_headings() -> None:
    """Evaporation rate, explosive limits, CCS, Kovats, and odor threshold."""
    assert parse_annotation_value(
        "Relative Evaporation Rate", "2.8 (Ether = 1)"
    ).unit == ("ether_relative")
    assert (
        parse_annotation_value(
            "Relative Evaporation Rate", "Evaporation rate (butyl acetate = 1): 0.97"
        ).unit
        == "butyl_acetate_relative"
    )
    assert parse_annotation_value("Relative Evaporation Rate", "1.5").unit == "relative"
    assert parse_annotation_value("Relative Evaporation Rate", "slow").parser_rule == (
        "unparsed"
    )

    assert parse_annotation_value("Lower Explosive Limit (LEL)", "7000 [ppm]").unit == (
        "ppm"
    )
    assert parse_annotation_value("Upper Explosive Limit (UEL)", "10.4 %").unit == "%"
    assert parse_annotation_value(
        "Lower Explosive Limit (LEL)", "none"
    ).parser_rule == ("unparsed")

    ccs1 = parse_annotation_value("Collision Cross Section", "117.85 Å² [M+H-NH3]+")
    assert (ccs1.value, ccs1.unit, ccs1.text_value) == (117.85, "A^2", "[M+H-NH3]+")
    ccs2 = parse_annotation_value("Collision Cross Section", _num([189.0], unit="A^2"))
    assert ccs2.parser_rule == "ccs.structured_number"
    assert parse_annotation_value("Collision Cross Section", "n/a").parser_rule == (
        "unparsed"
    )

    kov = parse_annotation_value(
        "Kovats Retention Index", _num([1229.5, 1187.0, 1235.0])
    )
    assert (kov.value, kov.value_high, kov.relation) == (1229.5, 1235.0, "multi")
    kov1 = parse_annotation_value("Kovats Retention Index", _num([1187.0]))
    assert (kov1.value, kov1.value_high, kov1.relation) == (1187.0, None, "=")
    assert parse_annotation_value("Kovats Retention Index", "none").parser_rule == (
        "unparsed"
    )

    od_r = parse_annotation_value(
        "Odor Threshold",
        "Odor Threshold Low: 34.0 [ppm] | Odor Threshold High: 119.0 [ppm]",
    )
    assert (od_r.value, od_r.value_high, od_r.unit) == (34.0, 119.0, "ppm")
    od_s = parse_annotation_value("Odor Threshold", "4.68 PPM")
    assert (od_s.value, od_s.unit) == (4.68, "ppm")
    assert (
        parse_annotation_value("Odor Threshold", "odorless").parser_rule == "unparsed"
    )


def test_admet_and_environmental_fate_headings() -> None:
    """Protein binding, half-life, ADE, BCF, Koc, and ecotoxicity values."""
    # ADMET
    pb = parse_annotation_value("Protein Binding", "50% to 90% binds plasma proteins")
    assert (pb.value, pb.value_high, pb.relation) == (50.0, 90.0, "range")
    pb_oob = parse_annotation_value("Protein Binding", "50-150%")
    assert (pb_oob.value, pb_oob.value_high) == (50.0, None)
    assert parse_annotation_value("Protein Binding", "low").parser_rule == "unparsed"

    hl1 = parse_annotation_value(
        "Biological Half-Life", "Half-life 2.3 + or - 0.6 minutes."
    )
    assert (hl1.value, hl1.unit) == (2.3, "min")
    hl2 = parse_annotation_value("Biological Half-Life", "1 to 3 hours")
    assert (hl2.value, hl2.value_high, hl2.unit) == (1.0, 3.0, "h")
    assert parse_annotation_value("Biological Half-Life", "5 sec").unit == "s"
    assert parse_annotation_value("Biological Half-Life", "2 days").unit == "d"
    assert parse_annotation_value("Biological Half-Life", "3 weeks").unit == "wk"
    assert parse_annotation_value("Biological Half-Life", "1 year").unit == "yr"
    assert (
        parse_annotation_value("Biological Half-Life", "rapid").parser_rule
        == "unparsed"
    )

    ade_vd = parse_annotation_value(
        "Absorption, Distribution and Excretion",
        "volume of distribution 3.3 + or - 1.2 L/kg",
    )
    assert (ade_vd.value, ade_vd.unit, ade_vd.endpoint) == (
        3.3,
        "L/kg",
        "volume_of_distribution",
    )
    ade_ba = parse_annotation_value(
        "Absorption, Distribution and Excretion", "oral bioavailability is 80%"
    )
    assert (ade_ba.value, ade_ba.unit, ade_ba.endpoint) == (
        80.0,
        "%",
        "bioavailability",
    )
    assert (
        parse_annotation_value(
            "Absorption, Distribution and Excretion", "rapidly excreted"
        ).parser_rule
        == "unparsed"
    )

    assert (
        parse_annotation_value(
            "Environmental Bioconcentration", "An estimated BCF of 4"
        ).value
        == 4.0
    )
    assert (
        parse_annotation_value(
            "Environmental Bioconcentration", "low potential"
        ).parser_rule
        == "unparsed"
    )
    assert (
        parse_annotation_value(
            "Soil Adsorption/Mobility", "The Koc of nitroglycerin is estimated as 180"
        ).value
        == 180.0
    )
    assert (
        parse_annotation_value("Soil Adsorption/Mobility", "mobile").parser_rule
        == "unparsed"
    )

    # Toxicity semicolon Ecotoxicity format
    eco = parse_annotation_value(
        "Ecotoxicity Values",
        "LC50; Species: Lepomis macrochirus (Bluegill); Conditions: static;"
        " Concentration: 5.6 mg/L for 96 hr",
    )
    assert (eco.value, eco.unit, eco.endpoint) == (5.6, "mg/L", "lc50")


def test_oel_safety_and_sbdd_identifier_headings() -> None:
    """OEL, EPA benchmarks, carcinogen, NFPA, DILI, max phase, and IDs."""
    # OEL & EPA benchmarks
    pel = parse_annotation_value(
        "Permissible Exposure Limit (PEL)", "TWA 200 ppm (360 mg/m3)"
    )
    assert (pel.value, pel.unit, pel.endpoint, pel.parser_rule) == (
        200.0,
        "ppm",
        "twa",
        "oel.pel",
    )
    assert parse_annotation_value(
        "Permissible Exposure Limit (PEL)", "none"
    ).parser_rule == ("unparsed")
    pprtv = parse_annotation_value(
        "EPA Provisional Peer-Reviewed Toxicity Values", "2 x 10^-1 mg/kg-day"
    )
    assert (pprtv.value, pprtv.unit) == (pytest.approx(0.2), "mg/kg-day")
    assert parse_annotation_value("RAIS Toxicity Values", _num([0.44])).value == 0.44
    assert (
        parse_annotation_value("RAIS Toxicity Values", "PDF").parser_rule == "unparsed"
    )

    # Carcinogen, NFPA, Black Box, DILI
    assert (
        parse_annotation_value(
            "Carcinogen Classification", "No indication of carcinogenicity to humans."
        ).parser_rule
        == "carcinogen.not_listed"
    )
    assert (
        parse_annotation_value(
            "Evidence for Carcinogenicity",
            "A4: Not classifiable as a human carcinogen.",
        ).text_value
        == "A4"
    )
    assert (
        parse_annotation_value(
            "Evidence for Carcinogenicity",
            "CLASSIFICATION: C; possible human carcinogen.",
        ).text_value
        == "C"
    )
    assert (
        parse_annotation_value(
            "Carcinogen Classification", "2B, possibly carcinogenic to humans."
        ).text_value
        == "2B"
    )
    assert (
        parse_annotation_value("Carcinogen Classification", "Under review").parser_rule
        == "unparsed"
    )

    assert (
        parse_annotation_value(
            "NFPA Hazard Classification",
            "2 - Materials that can cause temporary injury.",
        ).value
        == 2.0
    )
    assert parse_annotation_value("NFPA Hazard Classification", "none").parser_rule == (
        "unparsed"
    )
    assert parse_annotation_value("Black Box Warning", "Yes").value == 1.0
    assert (
        parse_annotation_value("Black Box Warning", "unknown").parser_rule == "unparsed"
    )
    assert (
        parse_annotation_value(
            "Drug Induced Liver Injury", "vMost-DILI-Concern"
        ).text_value
        == "vMost-DILI-Concern"
    )
    assert parse_annotation_value(
        "Drug Induced Liver Injury", "narrative only"
    ).parser_rule == ("unparsed")

    # SBDD / Clinical / Identifiers / Categorical
    assert parse_annotation_value("Max Phase", _num([4])).text_value == "Phase 4"
    assert parse_annotation_value("Max Phase", "Phase 2").value == 2.0
    assert parse_annotation_value("Max Phase", "Unknown").parser_rule == "unparsed"
    assert parse_annotation_value("ATC Code", "N02BA01").text_value == "N02BA01"
    assert parse_annotation_value("ATC Code", "D02AB").text_value == "D02AB"
    assert parse_annotation_value("ATC Code", "invalid").parser_rule == "unparsed"
    assert parse_annotation_value("DrugBank ID", "DB00945").text_value == "DB00945"
    assert (
        parse_annotation_value("PharmGKB ID", "PA166250381").text_value == "PA166250381"
    )
    assert parse_annotation_value("PDBe Structure Code", "5FQS").text_value == "5FQS"
    assert parse_annotation_value("PDBe Ligand Code", "J0W").text_value == "J0W"
    assert parse_annotation_value("DrugCentral", _num([100])).text_value == "100"
    assert parse_annotation_value("DrugCentral", "1000").value == 1000.0
    assert parse_annotation_value("DrugCentral", "none").parser_rule == "unparsed"
    assert parse_annotation_value(
        "Route of Administration", "Oral; Parenteral"
    ).text_value == ("Oral; Parenteral")
    assert (
        parse_annotation_value("Cellular Locations", "x" * 300).parser_rule
        == "unparsed"
    )

    # Exact scientific-notation float precision (no double-rounding artifacts)
    vp_exact = parse_annotation_value("Vapor Pressure", "6.29X10-5 mm Hg at 25 °C")
    assert vp_exact.value == 6.29e-5
    assert repr(vp_exact.value) == "6.29e-05"
    assert vp_exact.unit == "mmHg"
    assert vp_exact.temperature_c == 25.0

    # Overflow scientific exponent -> `unparsed` safely
    assert parse_annotation_value("Vapor Pressure", "1.0X10^999 mmHg").parser_rule == (
        "unparsed"
    )


def test_merge_annotations_prefers_complete_hsdb_and_marks_license_conflicts() -> None:
    """`(Complete)` HSDB items replace plain ones; license collisions conflict."""
    annotations = [
        {
            "_id": "pubchem.annotation:10:Compound:Solubility",
            "anid": 10,
            "heading": "Solubility",
            "heading_type": "Compound",
            "source_dsn": "11933",
            "value_text": "truncated hsdb",
            "_license": "LicenseRef-us-government-public-domain",
            "_license_rule": ["pubchem.annotations.hsdb"],
        },
        {
            "_id": "pubchem.annotation:10:Compound:Solubility%20%28Complete%29",
            "anid": 10,
            "heading": "Solubility (Complete)",
            "heading_type": "Compound",
            "source_dsn": "11933",
            "value_text": "full hsdb solubility data",
            "_license": "LicenseRef-us-government-public-domain",
            "_license_rule": ["pubchem.annotations.hsdb"],
        },
        {
            "_id": "pubchem.annotation:20:Compound:Solubility",
            "anid": 20,
            "heading": "Solubility",
            "heading_type": "Compound",
            "source_dsn": "DrugBank",
            "value_text": "3.3 mg/mL",
            "_license": "CC-BY-NC-4.0",
            "_license_rule": ["pubchem.annotations.drugbank"],
        },
    ]
    links = [
        {
            "annotation_id": "pubchem.annotation:10:Compound:Solubility",
            "cid": "2244",
        },
        {
            "annotation_id": (
                "pubchem.annotation:10:Compound:Solubility%20%28Complete%29"
            ),
            "cid": "2244",
        },
        {
            "annotation_id": "pubchem.annotation:20:Compound:Solubility",
            "cid": "2244",
        },
        # Single-license compound (no conflict)
        {
            "annotation_id": (
                "pubchem.annotation:10:Compound:Solubility%20%28Complete%29"
            ),
            "cid": "3672",
        },
        # Orphan link (ignored)
        {
            "annotation_id": "pubchem.annotation:999:Compound:Solubility",
            "cid": "9999",
        },
    ]
    merged = merge_annotations_by_compound(annotations, links)
    by_cid = {row["cid"]: row for row in merged}
    assert set(by_cid) == {"2244", "3672"}

    # CID 2244 preferred Complete over plain HSDB, and HSDB + DrugBank -> CONFLICT.
    row_2244 = by_cid["2244"]
    assert row_2244["complete_preferred"] is True
    assert row_2244["annotation_count"] == 2
    assert json.loads(str(row_2244["value_texts_json"])) == [
        "full hsdb solubility data",
        "3.3 mg/mL",
    ]
    assert row_2244["_license"] == CONFLICT
    assert row_2244["_license_rule"] == [
        "derived.pubchem_merge_compounds.license_conflict"
    ]

    # CID 3672 had only HSDB -> preserves exact license & rule.
    row_3672 = by_cid["3672"]
    assert row_3672["complete_preferred"] is False
    assert row_3672["_license"] == "LicenseRef-us-government-public-domain"
    assert row_3672["_license_rule"] == ["pubchem.annotations.hsdb"]


def test_flag_chembl_duplicates_flags_depositor_and_overlap_aids() -> None:
    """ChEMBL rows and overlapping AIDs are flagged while preserving licenses."""
    rows = [
        {
            "_id": "pubchem.bioactivity:1000:2.1:1",
            "_public_on": None,
            "_public_precision": "unknown",
            "aid": "1000",
            "sid": "101",
            "source_name": "ChEMBL",
            "source_dsn": "ChEMBL",
            "activity_outcome": "Active",
            "_license": "CC-BY-SA-3.0",
            "_license_rule": ["pubchem.bioactivities.chembl"],
        },
        {
            "_id": "pubchem.bioactivity:2000:1.1:1",
            "_public_on": None,
            "_public_precision": "unknown",
            "aid": "2000",
            "sid": "202",
            "source_name": "NCGC",
            "source_dsn": "NCGC",
            "activity_outcome": "Active",
            "_license": "LicenseRef-us-government-public-domain",
            "_license_rule": ["pubchem.bioactivities.ncgc"],
        },
        {
            "_id": "pubchem.bioactivity:3000:1.1:1",
            "_public_on": None,
            "_public_precision": "unknown",
            "aid": "3000",
            "sid": "303",
            "source_name": "NCGC",
            "source_dsn": "NCGC",
            "activity_outcome": "Inactive",
            "_license": "LicenseRef-us-government-public-domain",
            "_license_rule": ["pubchem.bioactivities.ncgc"],
        },
    ]
    flagged = flag_chembl_duplicates(rows, chembl_aids=frozenset({"2000"}))
    by_aid = {r["aid"]: r for r in flagged}
    assert by_aid["1000"]["is_chembl_duplicate"] is True
    assert by_aid["1000"]["duplicate_reason"] == "chembl_depositor"
    assert by_aid["1000"]["_license"] == "CC-BY-SA-3.0"
    assert by_aid["2000"]["is_chembl_duplicate"] is True
    assert by_aid["2000"]["duplicate_reason"] == "chembl_overlap_aid"
    assert by_aid["3000"]["is_chembl_duplicate"] is False
    assert by_aid["3000"]["duplicate_reason"] is None
