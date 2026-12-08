"""Join and export geographic records for equipment and social services."""

from pathlib import Path
from uuid import uuid4

import geopandas as gpd
import pandas as pd

from .cleaning import standardize_columns
from .validation import ACCEPTED_VALIDATIONS

# point_issue for records with point_valid = 0, keyed by geocoding status.
_STATUS_ISSUES = {"pending": "not_geocoded", "missing_address": "missing_address",
                  "not_found": "not_found", "error": "geocoding_error"}


def join_coordinates(services, coordinates):
    """Join coordinates without multiplying or dropping service records.

    Args:
        services: Source or standardized service table with an equipment ID.
        coordinates: Table with equipment_id, lat, and lon; one row per ID.

    Returns:
        pandas.DataFrame: English field names, including services without coordinates.

    Raises:
        pandas.errors.MergeError: Multiple coordinate records share an equipment ID.
    """
    left = standardize_columns(services)
    left["equipment_id"] = left["equipment_id"].astype("string")
    right = coordinates.copy()
    right["equipment_id"] = right["equipment_id"].astype("string")
    return left.merge(right, on="equipment_id", how="left", validate="many_to_one")


def make_points(data):
    """Create WGS84 points from valid latitude and longitude pairs.

    Args:
        data: DataFrame with lat, lon, and optional metadata columns.

    Returns:
        geopandas.GeoDataFrame: EPSG:4326 points, retaining lat and lon.
    """
    result = data.copy()
    result["lat"] = pd.to_numeric(result["lat"], errors="coerce")
    result["lon"] = pd.to_numeric(result["lon"], errors="coerce")
    valid = result["lat"].between(-90, 90) & result["lon"].between(-180, 180)
    result = result.loc[valid].copy()
    return gpd.GeoDataFrame(result, geometry=gpd.points_from_xy(result["lon"], result["lat"]),
                            crs="EPSG:4326")


def flag_points(data):
    """Flag whether each record has a usable point and explain every exclusion.

    Args:
        data: Output of join_coordinates, with lat, lon, status, and, when
            notebook 02 validated the points, validation and review_reason.

    Returns:
        pandas.DataFrame: Copy with point_valid (1 or 0) and point_issue,
            missing when point_valid is 1. No record is removed. Issues:
            no_coordinate_record, not_geocoded, missing_address, not_found,
            geocoding_error, invalid_coordinates, awaiting_review:<reason>,
            rejected_in_review, or not_validated. Without a validation column,
            every numerically valid pair counts as a usable point.
    """
    result = data.copy()
    lat = pd.to_numeric(result["lat"], errors="coerce")
    lon = pd.to_numeric(result["lon"], errors="coerce")
    has_pair = lat.between(-90, 90) & lon.between(-180, 180)
    status = result["status"] if "status" in result else pd.Series(pd.NA, index=result.index)
    issue = pd.Series(pd.NA, index=result.index, dtype="string")
    issue[~has_pair & status.isna()] = "no_coordinate_record"
    for value, label in _STATUS_ISSUES.items():
        issue[~has_pair & status.eq(value)] = label
    issue[~has_pair & issue.isna()] = "invalid_coordinates"
    if "validation" in result:
        validation = result["validation"]
        reasons = result["review_reason"] if "review_reason" in result else pd.Series(pd.NA, index=result.index)
        review = has_pair & validation.eq("review")
        issue[review] = "awaiting_review:" + reasons[review].fillna("unspecified").astype("string")
        issue[has_pair & validation.eq("rejected")] = "rejected_in_review"
        issue[has_pair & ~validation.isin(ACCEPTED_VALIDATIONS) & issue.isna()] = "not_validated"
    result["point_valid"] = issue.isna().astype(int)
    result["point_issue"] = issue
    return result


def make_service_layer(data):
    """Build a layer with every record and a point only where point_valid is 1.

    Args:
        data: Output of flag_points.

    Returns:
        geopandas.GeoDataFrame: All records in EPSG:4326. Records with
            point_valid 0 keep their attributes (including any lat and lon
            under review) and have an empty (null) geometry.
    """
    result = data.copy()
    result["lat"] = pd.to_numeric(result["lat"], errors="coerce")
    result["lon"] = pd.to_numeric(result["lon"], errors="coerce")
    valid = result["point_valid"].eq(1)
    geometry = gpd.GeoSeries([None] * len(result), index=result.index, crs="EPSG:4326")
    geometry[valid] = gpd.points_from_xy(result.loc[valid, "lon"], result.loc[valid, "lat"])
    return gpd.GeoDataFrame(result, geometry=geometry, crs="EPSG:4326")


def save_geopackage(points, path, layer, metadata=None):
    """Replace a single-dataset GeoPackage through a temporary output file.

    Args:
        points: GeoDataFrame containing the points to export.
        path: Destination GeoPackage path; any existing file is replaced in full.
        layer: Layer name inside the GeoPackage.
        metadata: Optional string-valued dataset metadata describing the export.

    Returns:
        Path: Written output path.

    Raises:
        ValueError: No valid points are available for export.
    """
    if points.empty:
        raise ValueError("No valid coordinates are available for export.")
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.stem}.{uuid4().hex}.gpkg")
    try:
        points.to_file(temporary, layer=layer, driver="GPKG", index=False, metadata=metadata)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    return path
