import os
import shutil

import structlog
from fastapi import UploadFile

from src.config.constants import TEMP_DIR

logger = structlog.get_logger(__file__)


def save_image_and_get_path(file: UploadFile, filename: str) -> str:
    """
    Stores file in server's local temp dir
    Arguments:
        file (UploadFile): Image file wrapper containing metadata and stream.
        filename (str): Temp image filename.
    Returns:
        filepath (str): Path of the stored image.
    """
    upload_dir = TEMP_DIR
    os.makedirs(upload_dir, exist_ok=True)

    filepath = os.path.join(upload_dir, filename)

    # Save file
    with open(filepath, "wb") as buffer:
        shutil.copyfileobj(file._file, buffer)

    return filepath


def _safe_float(value, default: float = 0.0) -> float:
    """Convert a value to float, returning *default* on failure.

    Handles ``None``, empty strings, placeholder strings like ``"-"`` and
    non-numeric strings gracefully so that malformed form data never raises
    a 500 error in the context-generation pipeline.
    """
    if value is None:
        return default
    try:
        result = float(value)
        # Clamp negative values to 0: surface, irrigation and slope are
        # physically non-negative.
        return max(result, 0.0)
    except (ValueError, TypeError):
        return default


def generate_image_context_data(image_date, land_uses, query) -> str:
    """
    Retrieves image context data for prompt generation.
    Generates both English and Spanish versions and saves them as text files.

    Rows whose ``uso_sigpac`` is empty, a placeholder (``"-"``) or missing are
    skipped so that empty form rows never reach the LLM prompt.

    Args:
        image_date (str): Date of the image.
        land_uses (list[dict]): Land use metadata.
        query (list[dict]): List all parcels' detailed info. present in the state.

    Returns:
        dict: {"es": str, "en": str} with Spanish and English context data.
    """
    try:
        # Filter out rows with empty or placeholder land-use codes so the LLM
        # never sees a "-" or blank row (which would confuse the parser and
        # cause the model to fall back to English).
        valid_land_uses = [
            lu
            for lu in land_uses
            if (lu.get("uso_sigpac") or "").strip() not in ("", "-")
        ]

        # Define templates for both languages
        templates = {
            "es": {
                "header": f"\nFECHA DE IMAGEN: {image_date}\nTIPOS DE USO DETECTADAS: {len(valid_land_uses)}\n",
                "parcel": "\n- Tipo de Uso: {type}\n- Superficie admisible (ha): {surface}\n- Coef. de Regadío: {irrigation}%\n",
                "slope": "- Pendiente media: {slope}%\n",
                "footer": "\nSUPERFICIE ADMISIBLE TOTAL (ha): {total}",
            },
            "en": {
                "header": f"\nIMAGE DATE: {image_date}\nLAND USES DETECTED: {len(valid_land_uses)}\n",
                "parcel": "\n- Land Use: {type}\n- Eligible surface (ha): {surface}\n- Irrigation Coeficient: {irrigation}%\n",
                "slope": "- Slope Coeficient: {slope}%\n",
                "footer": "\nTOTAL ELIGIBLE SURFACE (ha): {total}",
            },
        }

        results = {"es": templates["es"]["header"], "en": templates["en"]["header"]}
        total_surface = 0.0

        for use in valid_land_uses:
            land_use_type = use["uso_sigpac"]
            surface = _safe_float(
                use.get("superficie_admisible") or use.get("dn_surface", 0)
            )

            total_surface += surface
            irrigation_coef, slope_coef = get_coefficients(query, land_use_type)

            for lang in ["es", "en"]:
                results[lang] += templates[lang]["parcel"].format(
                    type=land_use_type,
                    surface=surface,
                    irrigation=round(irrigation_coef, 2),
                )
                if slope_coef > 0:
                    results[lang] += templates[lang]["slope"].format(
                        slope=round(slope_coef, 2)
                    )

        for lang in ["es", "en"]:
            results[lang] += templates[lang]["footer"].format(
                total=round(total_surface, 3)
            )
            desc_file = TEMP_DIR / f"parcel_desc-{lang}.txt"
            logger.debug(f"Generating file: {desc_file}")
            with open(desc_file, "w") as file:
                file.write(results[lang])

        return results
    except Exception as e:  # noqa: BLE001
        logger.error(f"Error while getting image context data: {e}")


def get_coefficients(query, land_use) -> float:
    """
    Returns the mean irrigation and slope coefficient across all parcels in state for the specified land use.

    Arguments:
        query(list[dict]): List all parcels' detailed info. present in the state.
        land_use (str): Land use type
    Returns:
        coefs (tuple(float)): Mean irrigation and slope coefficient for the land use.
    """
    woody_crops_list = [
        "CF",
        "CI",
        "CS",
        "CV",
        "FF",
        "FL",
        "FS",
        "FV",
        "FY",
        "OC",
        "OF",
        "OV",
        "VF",
        "VI",
        "VO",
    ]
    irrigation_coef = 0.0
    slope_coef = 0.0
    parcels_with_land_use = 0

    for parcel in query:
        if parcel.get("uso_sigpac") == land_use:
            value = parcel.get("coef_regadio")
            irrigation_coef += _safe_float(value)
            # Get slope for woody crops only
            if land_use.split("-")[0].replace(" ", "") in woody_crops_list:
                value = parcel.get("pendiente_media")
                slope_coef += _safe_float(value)
            parcels_with_land_use += 1

    mean_irrigation_coef = (
        irrigation_coef / parcels_with_land_use if parcels_with_land_use > 0 else 0.0
    )
    mean_slope_coef = (
        slope_coef / parcels_with_land_use if parcels_with_land_use > 0 else 0.0
    )

    return mean_irrigation_coef, mean_slope_coef


def get_recent_history(messages: list, max_turns: int = 6) -> list:
    """Extracts the last N messages to preserve conversational context."""
    return messages[-max_turns:] if len(messages) > max_turns else messages


def merge_form_land_uses(
    land_uses: list[dict], query: list[dict], form_land_uses: list[dict] | None
) -> tuple[list[dict], list[dict]]:
    """Merge the user's chat-form values into the SIGPAC land-use / query data.

    The chat ``parcel-form`` lets the farmer confirm or correct each land use's
    ``uso_sigpac``, ``superficie_admisible`` (ha), ``coef_regadio`` (%) and
    ``pendiente_media`` (%). Those user-declared values are the source of truth
    for the eco-regime assist, so they override the corresponding SIGPAC values.

    Args:
        land_uses (list[dict]): SIGPAC land uses (``usos``), keyed by ``uso_sigpac``.
        query (list[dict]): SIGPAC detailed parcel info, keyed by ``uso_sigpac``.
        form_land_uses (list[dict] | None): User values from the chat form.

    Returns:
        tuple[list[dict], list[dict]]: Updated ``(land_uses, query)``. New land
        uses present only in the form are appended to both lists.
    """
    if not form_land_uses:
        return land_uses, query

    land_uses = [dict(u) for u in (land_uses or [])]
    query = [dict(q) for q in (query or [])]

    for form_use in form_land_uses:
        uso = (form_use.get("uso_sigpac") or "").strip()
        # Skip empty rows and placeholder values ("-") so they never reach
        # the LLM prompt or the eco-scheme parser.
        if not uso or uso == "-":
            continue

        surface = form_use.get("superficie_admisible")
        irrigation = form_use.get("coef_regadio")
        slope = form_use.get("pendiente_media")

        # Land use: update the matching entry's surface, or append a new one.
        lu_match = next((u for u in land_uses if u.get("uso_sigpac") == uso), None)
        if lu_match is None:
            lu_match = {"uso_sigpac": uso}
            land_uses.append(lu_match)
        if surface is not None:
            lu_match["superficie_admisible"] = surface
            lu_match.setdefault("dn_surface", surface)

        # Query: update the matching entry's irrigation / slope, or append a new one.
        q_match = next((q for q in query if q.get("uso_sigpac") == uso), None)
        if q_match is None:
            q_match = {"uso_sigpac": uso}
            query.append(q_match)
        if irrigation is not None:
            q_match["coef_regadio"] = irrigation
        if slope is not None:
            q_match["pendiente_media"] = slope

    return land_uses, query
