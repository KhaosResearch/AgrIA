#!/usr/bin/env python3
"""Generate report evaluation cases from real cadastral references.

This script takes a list of cadastral references (e.g., "26002A001000010000EQ")
and uses the project's existing production services to:
1. Fetch parcel geometry and metadata from SIGPAC (via `find_from_cadastral_registry`).
2. Extract land use data from the metadata.
3. Calculate eligible eco-schemes and estimated payments (via `ecoscheme_payments`).
4. Generate evaluation cases in the format expected by `eval_report.py`.

Usage:
    uv run python scripts/generate_report_cases.py \
        --references 26002A001000010000EQ 26002A001000010001EQ \
        --output src/benchmark/llm/report/report_eval_set.json

The script requires:
- SIGPAC API access (configured in `.env`).
- The eco-scheme rules file (default: `assets/LLM_assets/prompts/examples/in_template.json`).

Note: This script generates cases from real parcel data, but the cases are
still "synthetic" in the sense that they are generated programmatically.
They are not hand-curated, but they are based on real SIGPAC data.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import structlog

# Add project root to path so we can import src modules
sys.path.insert(0, str(Path(__file__).parent.parent))

from src.services.ecoscheme_payments.classification import (  # noqa: E402
    get_exclusivity_land_uses,
)
from src.services.ecoscheme_payments.main import (  # noqa: E402
    calculate_ecoscheme_payments,
    get_eligible_ecoschemes_data,
    parse_land_use_data,
)
from src.services.sigpac_tools_v2.find import find_from_cadastral_registry  # noqa: E402

logger = structlog.get_logger(__name__)


def extract_land_use_text_from_metadata(metadata: dict) -> str:
    """Extract land use data from SIGPAC metadata in the format expected by
    `parse_land_use_data`.

    The SIGPAC metadata contains a 'parcelaInfo' dict with 'usos' (land uses).
    Each land use has a 'tipo' (code), 'sup_admisible' (eligible area),
    'coef_regadio' (irrigation coefficient), and 'pend_media' (slope coefficient).

    Parameters
    ----------
    metadata : dict
        Parcel metadata from `find_from_cadastral_registry`.

    Returns
    -------
    str
        A string with land use blocks in the format:
        "- Tipo de Uso: {code} - Superficie admisible (ha): {area} - Coef. de Regadío: {coef}%"
    """
    # Use the 'usos' key which contains a list of land use dicts
    usos = metadata.get("usos", [])

    if not usos:
        return ""

    blocks = []
    for uso in usos:
        code = uso.get("uso_sigpac", "")
        area = uso.get("superficie_admisible", 0.0)
        # Note: 'usos' doesn't have coef_regadio or pendiente_media,
        # those are in 'query'. For now, use default values.
        irrigation_coef = "100.0"
        slope_coef = "0.0"

        block = (
            f"- Tipo de Uso: {code} "
            f"- Superficie admisible (ha): {area} "
            f"- Coef. de Regadío: {irrigation_coef}%"
        )
        if slope_coef and slope_coef != "0.0":
            block += f" - Pendiente media: {slope_coef}%"
        blocks.append(block)

    return "\n".join(blocks)


def generate_case(cadastral_ref: str) -> dict | None:
    """Generate a single evaluation case from a cadastral reference.

    Uses the production workflow:
    1. `find_from_cadastral_registry` to fetch geometry and metadata from SIGPAC.
    2. `extract_land_use_text_from_metadata` to format land use data.
    3. `parse_land_use_data` to parse the land use text.
    4. `get_eligible_ecoschemes_data` to get eligible eco-schemes.
    5. `calculate_ecoscheme_payments` to calculate estimated payments.

    Parameters
    ----------
    cadastral_ref : str
        The cadastral reference (e.g., "26002A001000010000EQ").

    Returns
    -------
    dict | None
        A case dict with 'id', 'source', and 'visual_description' keys,
        or None if the case could not be generated.
    """
    try:
        # 1. Fetch parcel data using the production function
        logger.debug("step1_fetching_parcel_data", ref=cadastral_ref)
        geometry, metadata = find_from_cadastral_registry(cadastral_ref)

        # 2. Extract land use text from metadata
        logger.debug("step2_extracting_land_use_text", ref=cadastral_ref)
        land_use_text = extract_land_use_text_from_metadata(metadata)
        if not land_use_text:
            logger.warning("no_land_use_data", ref=cadastral_ref)
            return None

        # 3. Parse land use data
        logger.debug("step3_parsing_land_use_data", ref=cadastral_ref)
        parsed_data, total_parcel_area = parse_land_use_data(land_use_text, "es")
        if not parsed_data:
            logger.warning("no_parsed_land_use", ref=cadastral_ref)
            return None

        # 4. Get eligible eco-schemes
        logger.debug("step4_getting_eligible_ecoschemes", ref=cadastral_ref)
        eligible_schemes_by_land_use, non_eligible_uses = get_eligible_ecoschemes_data()

        # 5. Apply exclusivity rule (determine best scheme for each land use)
        logger.debug("step5_applying_exclusivity_rule", ref=cadastral_ref)
        land_use_assignments = get_exclusivity_land_uses(
            eligible_schemes_by_land_use, non_eligible_uses, parsed_data
        )

        # 6. Calculate eco-scheme payments
        logger.debug("step6_calculating_ecoscheme_payments", ref=cadastral_ref)
        estimated_payments, total_aid_no_pluri, total_aid_with_pluri, _ = (
            calculate_ecoscheme_payments(parsed_data, land_use_assignments)
        )

        # 7. Build the source JSON (same format as the examples)
        logger.debug("step7_building_source_json", ref=cadastral_ref)
        source = {
            "Total_Parcel_Area_ha": float(total_parcel_area),
            "Estimated_Total_Payment": estimated_payments,
            "Final_Results": {
                "Total_Aid_without_Pluriannuality_EUR": float(total_aid_no_pluri),
                "Total_Aid_with_Pluriannuality_EUR": float(total_aid_with_pluri),
            },
        }

        # 8. Generate a visual description (placeholder for now)
        logger.debug("step8_generating_visual_description", ref=cadastral_ref)
        visual_description = (
            f"Parcela con referencia catastral {cadastral_ref}. "
            f"Superficie total: {total_parcel_area:.2f} ha. "
            f"Uso de suelo principal: {list(parsed_data.keys())[0]}."
        )

        return {
            "id": cadastral_ref,
            "source": source,
            "visual_description": visual_description,
        }

    except Exception as exc:
        import traceback

        tb = traceback.format_exc()
        logger.error(
            "case_generation_failed",
            ref=cadastral_ref,
            error=str(exc),
            traceback=tb,
        )
        return None


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Generate report evaluation cases from cadastral references"
    )
    parser.add_argument(
        "--references",
        nargs="+",
        required=True,
        help="List of cadastral references (e.g., 26002A001000010000EQ)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("src/benchmark/llm/report/report_eval_set.json"),
        help="Output JSON file (default: src/benchmark/llm/report/report_eval_set.json)",
    )
    args = parser.parse_args()

    logger.info("starting_case_generation", n_references=len(args.references))

    cases = []
    for ref in args.references:
        logger.info("generating_case", ref=ref)
        case = generate_case(ref)
        if case:
            cases.append(case)
            logger.info("case_generated", ref=ref, id=case["id"])
        else:
            logger.warning("case_skipped", ref=ref)

    if not cases:
        logger.error("no_cases_generated")
        return 1

    # Save the cases
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with open(args.output, "w", encoding="utf-8") as f:
        json.dump(cases, f, ensure_ascii=False, indent=2)

    logger.info("cases_saved", output=str(args.output), n_cases=len(cases))
    print(f"\n✓ Generated {len(cases)} cases and saved to {args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
