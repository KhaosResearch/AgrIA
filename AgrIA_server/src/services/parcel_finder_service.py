import asyncio
import json
import os
import time
from datetime import datetime, timedelta

import numpy as np
import structlog
from flask import abort
from sen2sr_tools.constants import BANDS, GEOJSON_FILEPATH
from sen2sr_tools.get_sr_image import get_sr_image
from sigpac_tools.find import find_from_cadastral_registry
from sigpac_tools.locate import get_geometry_and_metadata_coords

from ..benchmark.sr.compare_sr_metrics import compare_sr_metrics
from ..config.constants import (
    GET_SR_BENCHMARK,
    RESOLUTION,
    SEN2SR_SR_DIR,
    SR_BANDS,
    TEMP_DIR,
)
from ..utils.parcel_finder_utils import (
    cut_from_geometry,
    download_tile_bands,
    get_geojson_data,
    get_rgb_composite,
    get_tiles_polygons,
    polygon_pixel_size,
    shape,
)
from .sr4s.im.get_image_bands import request_date

logger = structlog.get_logger()

# Monkeypatch sen2sr_tools.save_png for natural-looking parcel PNGs (render path
# only; TIFs and metrics untouched). sen2sr_tools is a venv package, so the patch
# lives at the production boundary — same pattern as the x10000 scale fix.
import sen2sr_tools.utils as _s2u_utils  # noqa: E402

if not getattr(_s2u_utils.save_png, "_agr_ia_natural_png", False):
    _orig_save_png = _s2u_utils.save_png

    def _natural_save_png(
        arr,
        path,
        enhance_contrast=True,
        contrast_factor=1.5,
        apply_gamma_correction=False,
        gamma=None,
        transparent_nodata=True,
    ):
        """save_png with gamma 1.3 and contrast capped at 1.15 for natural parcel PNGs."""
        return _orig_save_png(
            arr,
            path,
            enhance_contrast=enhance_contrast,
            contrast_factor=min(contrast_factor, 1.15),
            apply_gamma_correction=True,
            gamma=1.3,
            transparent_nodata=transparent_nodata,
        )

    _natural_save_png._agr_ia_natural_png = True
    _s2u_utils.save_png = _natural_save_png
    logger.info("natural_png patch: save_png -> gamma 1.3, contrast <= 1.15 (TIFs untouched)")


def _get_parcel_image_sync(
    cadastral_reference: str,
    date: str,
    is_from_cadastral_reference: bool = True,
    parcel_geometry: str | None = None,
    parcel_metadata: str | None = None,
    coordinates: list[float] | None = None,
    get_sr_image: bool = True,
) -> tuple:
    """
    Retrieves a SIGPAC image and data for a specific parcel.
    Arguments:
        cadastral_reference (str): The cadastral reference of the parcel to search for.
        date (str): The date for which the parcel data is requested, in 'DD-MM-YYYY' format.
        is_from_cadastral_reference (bool): If `True`, uses the cadastral reference to find the parcel; otherwise, uses the provided `parcel_geometry`.
        parcel_geometry (str): _Optional_; GeoJSON data of the parcel's polygon to use if `is_from_cadastral_reference` is `False`.
        parcel_metadata (str): _Optional_; User input metadata associated with the parcel to use if `is_from_cadastral_reference` is `False`.
        coordinates (list): _Optional_; Coordinates within parcel limits to find the parcel. Only used if `parcel_geometry` is `None` and if `is_from_cadastral_reference` is `False`.
        get_sr_image (bool): _Optional_; Get the Super-Resolved version of the parcel's image. Default is `True`.
    Returns:
        geometry (dict): GeoJSON geometry with the parcel's limits.
        metadata (dict): Metadata associated with the parcel.
        sigpac_image_url (str): URL of the SIGPAC image.
    """
    init = datetime.now()
    request_date.set(date)
    year, month, _ = date.split("-")
    # Get parcel data
    if cadastral_reference:
        geometry, metadata = find_from_cadastral_registry(cadastral_reference)
    elif not is_from_cadastral_reference:
        if not parcel_geometry and not coordinates:
            raise ValueError(
                "GeoJSON data or parcel coordinates must be provided when not using cadastral reference."
            )
        elif parcel_geometry:
            # Retrieve geometry from map drawing geometry
            geometry = json.loads(parcel_geometry)
            # Generate metadata from user input
            metadata = json.loads(parcel_metadata)
        elif coordinates:
            try:
                # Retrieve geometry from coordinates
                lat, lng = coordinates
                geometry, metadata = get_geometry_and_metadata_coords("parcela", lat, lng)
            except Exception as e:  # noqa: BLE001
                logger.error(f"Error finding parcel (probably URBAN) with error: {e}")
                logger.debug("Attempting to use coordinates only...")
                geometry, metadata = get_geometry_and_metadata_coords("parcela", lat, lng)

    else:
        raise ValueError(
            "Cadastral reference missing. Reference must be provided when not using location or GeoJSON/coordinates"
        )
    # Get GeoJSON data and dataframe and list of UTM zones
    os.makedirs(SEN2SR_SR_DIR, exist_ok=True)
    with open(GEOJSON_FILEPATH, "w") as file:
        file.write(
            str(geometry).replace("'", '"').replace("(", "[").replace(")", "]")
        )  # format GeoJSON correctly
    # Get bands for RGB/SR processing
    bands = [b + f"_{RESOLUTION}m" for b in SR_BANDS]
    if not get_sr_image:
        # Remove B08 band
        bands.pop()

    sigpac_image_url = ""
    if GET_SR_BENCHMARK:
        geojson_data, gdf = get_geojson_data(geometry, metadata)
        zones_utm = get_tiles_polygons(gdf)
        list_zones_utm = list(zones_utm)
        sigpac_image_url = download_parcel_image(
            cadastral_reference, geojson_data, list_zones_utm, year, month, bands
        )
    time1 = datetime.now() - init
    msg1 = f"\nTIME TAKEN (SENTINEL HUB / MINIO + SR4S): {time1}" if sigpac_image_url else ""
    init2 = datetime.now()
    try:
        init2 = datetime.now()

        # Remove old PNGs from TEMP dir if any
        for file in os.listdir(TEMP_DIR):
            if ".png" in file:
                os.remove(TEMP_DIR / file)

        # Primary method: Download using SEN2SR service
        sigpac_image_name = download_sen2sr_parcel_image(geometry, date)

        # If successful, calculate URL and time
        sigpac_image_url = (
            f"{os.getenv('API_URL')}/uploads/"
            f"{os.path.basename(sigpac_image_name)}"
            f"?v={int(time.time())}"
        )
        msg2 = f"\nTIME TAKEN (SEN2SR): {datetime.now() - init2}"

    except Exception as e:  # noqa: BLE001
        # --- FAILOVER/BACKUP DOWNLOAD (Sentinel Hub / MinIO) ---
        logger.error(f"SEN2SR download failed: {e}. Falling back to backup method (SR4S)...")
        sigpac_image_url = download_parcel_image(
            cadastral_reference, geojson_data, list_zones_utm, year, month, bands
        )
    msg3 = ""
    if GET_SR_BENCHMARK:
        init3 = datetime.now()
        compare_sr_metrics()
        msg3 = f"\nTIME TAKEN (BENCHMARK): {datetime.now() - init3}"

    logger.debug(f"{msg1 + msg2 + msg3}")

    return geometry, metadata, sigpac_image_url


async def get_parcel_image(
    cadastral_reference: str,
    date: str,
    is_from_cadastral_reference: bool = True,
    parcel_geometry: str | None = None,
    parcel_metadata: str | None = None,
    coordinates: list[float] | None = None,
    get_sr_image: bool = True,
) -> tuple:
    return await asyncio.to_thread(
        _get_parcel_image_sync,
        cadastral_reference,
        date,
        is_from_cadastral_reference,
        parcel_geometry,
        parcel_metadata,
        coordinates,
        get_sr_image,
    )


def download_sen2sr_parcel_image(geometry, date, delta_days=15):
    """Download and super-resolve parcel image cropped from Sentinel CUBO imagery data.

    Arguments:
        geometry (dict): Geometry containing the parcel/image's limits.
        date (str): Most recent date to get the image from. ISO format.
        delta_days (int): Nunmber of days to searh backwards for images.

    Returns:
        sigpac_image_url (str): Path to display SR image.
    """
    try:
        min_size = 128
        if geometry:
            poly = shape(geometry)
            lon, lat = float(poly.centroid.x), float(poly.centroid.y)
            logger.debug(f"Centroid: {lat}, {lon}")
        else:
            raise ValueError("Error: No GeoJSON or coordinates provided for parcel.")
        bands = BANDS

        sr_size = max(min_size, polygon_pixel_size(geometry))

        year, month, day = date.split("-")
        formatted_date = datetime(year=int(year), month=int(month), day=int(day))
        end_date = formatted_date.strftime("%Y-%m-%d")
        start_date = (formatted_date - timedelta(days=delta_days)).strftime("%Y-%m-%d")

        # =========================================================================
        # 🛠️ RUNTIME PATCH: Intercept sen2sr_tools returning a NumPy array for date
        # =========================================================================
        orig_download = getattr(get_sr_image, "download_sentinel_cubo", None)
        if not orig_download:
            # Depending on how sen2sr_tools structured its internals, find the module function
            import sen2sr_tools.get_sr_image as sr_mod

            orig_func = sr_mod.download_sentinel_cubo

            def patched_download(*args, **kwargs):
                cube_data, sample_date = orig_func(*args, **kwargs)
                # The cube now arrives as 0-1 reflectance, but sen2sr_tools 1.0.0
                # expects DN x10000; rescale so the model input isn't 10^4x darker.
                # Idempotent: skipped once the cube max exceeds 1.5.
                try:
                    arr = (
                        cube_data.compute().to_numpy()
                        if hasattr(cube_data, "compute")
                        else np.asarray(cube_data)
                    )
                    if float(np.nanmax(arr)) <= 1.5:
                        cube_data = cube_data * 10000
                        logger.debug("cubo_scale_restored_x10000")
                except Exception:  # noqa: BLE001
                    logger.debug("cubo_scale_probe_failed")
                # If sample_date is wrapped in a NumPy array or object, flatten it to a clean string
                if isinstance(sample_date, (np.ndarray, np.datetime64)) or not hasattr(
                    sample_date, "split"
                ):
                    if hasattr(sample_date, "item"):
                        sample_date = sample_date.item()
                    # Clean any trailing time/dtype info to match 'YYYY-MM-DD'
                    sample_date = str(sample_date)[:10]
                return cube_data, sample_date

            sr_mod.download_sentinel_cubo = patched_download
        # =========================================================================

        sigpac_image_name = get_sr_image(
            lat, lon, start_date, end_date, bands, sr_size, geometry=geometry
        )

        return sigpac_image_name
    except Exception:
        logger.exception("Error while getting the SEN2SR image: ")
        raise


def download_parcel_image(cadastral_reference, geojson_data, list_zones_utm, year, month, bands):
    try:
        # Download image bands
        geometry = geojson_data["features"][0]["geometry"]
        rgb_images_path = download_tile_bands(list_zones_utm, year, month, bands, geometry)
        if not rgb_images_path or len(rgb_images_path) < len(bands):
            error_message = "No images are available for the selected date range. Please choose a different date range for seleceted parcel."
            logger.error(error_message)
            abort(404, description=error_message)

        __, png_paths, __ = get_rgb_parcel_image(cadastral_reference, geojson_data, rgb_images_path)

        sigpac_image_name = png_paths.pop()  # there should only be one file

        # Upload and fetch latest image
        sigpac_image_url = f"{os.getenv('API_URL')}/uploads/{os.path.basename(sigpac_image_name)}?v={int(time.time())}"
        return sigpac_image_url.split("?")[0]
    except Exception:
        logger.exception("An error occurred (download_parcel_image):\n")
        raise


def get_rgb_parcel_image(cadastral_reference, geojson_data, rgb_images_path):
    """
    Processes a list of RGB images by cropping them to the geometries specified in the provided GeoJSON data,
    ensuring all images are in the same format, and then generates output files for further use.
    Args:
        cadastral_reference (str): The cadastral reference identifier for the parcel.
        geojson_data (dict): A GeoJSON-like dictionary containing features with geometries to crop images by.
        rgb_images_path (list of str): List of file paths to the RGB images to be processed.
    Returns:
        tuple:
            out_dir (str): The output directory where processed images are saved.\n
            png_paths (list of str): List of file paths to the generated PNG images.\n
            rgb_tif_paths (list of str): List of file paths to the generated RGB TIFF images.
    Raises:
        ValueError: If the input images are not all in the same file format.
    """
    try:
        unique_formats = list(
            {f.split(".")[-1].lower() for f in rgb_images_path if isinstance(f, str) and "." in f}
        )
        if len(unique_formats) > 1:
            raise ValueError("Unsupported format. You must upload images in one unique format.")

        # Crop the parcel outline using the geomatry available
        cropped_parcel_masks_paths = []
        for feature in geojson_data["features"]:
            geometry = feature["geometry"]
            geometry_id = cadastral_reference
            cropped_parcel_masks_paths.extend(
                cut_from_geometry(geometry, unique_formats[0], rgb_images_path, geometry_id)
            )

        out_dir, png_paths, rgb_tif_paths = get_rgb_composite(
            cropped_parcel_masks_paths, geojson_data
        )

        return out_dir, png_paths, rgb_tif_paths
    except Exception:
        logger.exception("An error occurred (get_rgb_parcel_image):\n")
        raise
