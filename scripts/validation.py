"""Validate coordinates against the municipality declared by each postal code.

A located facility is valid when its point falls inside the municipality that
the CTT postal-code table assigns to its declared postal code. Doubtful cases
are flagged for manual review. Reviewer decisions are stored in a workbook,
keyed by equipment and reviewed point, so they survive later runs.
"""

from pathlib import Path
import re

import geopandas as gpd
import pandas as pd

PROJECTED_CRS = "EPSG:3763"
DECISIONS = ("accept", "correct", "reject")
# Validation values whose points may be published.
ACCEPTED_VALIDATIONS = ("valid", "accepted", "corrected")
VALIDATION_COLUMNS = ["declared_municipality", "declared_from", "point_municipality",
                      "distance_to_declared_m", "validation", "review_reason"]
REVIEW_COLUMNS = ["equipment_id", "lat", "lon", "address", "declared_municipality",
                  "declared_from", "point_municipality", "distance_to_declared_m",
                  "review_reason", "raw_addr", "provider", "cache_match",
                  "decision", "manual_lat", "manual_lon", "review_note"]


def load_postal_municipalities(path):
    """Read the CTT postal-code table as postal-code/municipality pairs.

    Args:
        path: CTT todos_cp.txt file (semicolon-separated, Latin-1, no header).

    Returns:
        pandas.DataFrame: Unique postal_code (NNNN-NNN), cp4, and dtmn, the
            four-digit district and municipality code used by CAOP.
    """
    table = pd.read_csv(path, sep=";", header=None, dtype="string", encoding="latin-1",
                        usecols=[0, 1, 14, 15], names=["dd", "cc", "cp4", "cp3"])
    table = table.dropna()
    result = pd.DataFrame({"postal_code": table["cp4"] + "-" + table["cp3"],
                           "cp4": table["cp4"], "dtmn": table["dd"] + table["cc"]})
    return result.drop_duplicates().reset_index(drop=True)


def load_municipalities(path, layer="cont_municipios"):
    """Read CAOP municipality polygons in the Portuguese metric CRS.

    Args:
        path: CAOP GeoPackage.
        layer: Municipality layer with dtmn and municipio fields.

    Returns:
        geopandas.GeoDataFrame: dtmn, municipio, and geometry in EPSG:3763.
    """
    return gpd.read_file(path, layer=layer, columns=["dtmn", "municipio"]).to_crs(PROJECTED_CRS)


def _declared_codes(addresses, postal):
    """Map equipment IDs to (candidate municipality codes, source)."""
    by_cp7 = postal.groupby("postal_code")["dtmn"].agg(lambda codes: sorted(set(codes))).to_dict()
    by_cp4 = postal.groupby("cp4")["dtmn"].agg(lambda codes: sorted(set(codes))).to_dict()
    localities = addresses["locality"] if "locality" in addresses else pd.Series("", index=addresses.index)
    declared = {}
    for identifier, code, locality in zip(addresses["equipment_id"].astype(str),
                                          addresses["postal_code"], localities):
        code = "" if pd.isna(code) else str(code)
        if not code:
            # Four-digit postal codes, e.g. "2625 FORTE DA CASA", give a CP4 only.
            match = re.match(r"\s*(\d{4})(?!\d)", "" if pd.isna(locality) else str(locality))
            code = match.group(1) if match else ""
        if code in by_cp7:
            declared[identifier] = (by_cp7[code], "cp7")
        elif code[:4] in by_cp4:
            declared[identifier] = (by_cp4[code[:4]], "cp4")
        else:
            declared[identifier] = ([], None)
    return declared


def validate_points(coordinates, addresses, municipalities, postal):
    """Check that each point falls inside its declared municipality.

    Args:
        coordinates: Output of geocode_addresses, one row per equipment ID.
        addresses: Output of prepare_addresses, providing postal_code and
            locality; a locality starting with four digits supplies a CP4
            when the full postal code is missing.
        municipalities: Output of load_municipalities.
        postal: Output of load_postal_municipalities.

    Returns:
        pandas.DataFrame: Copy of coordinates with declared_municipality,
            declared_from (cp7 or cp4), point_municipality,
            distance_to_declared_m, validation, and review_reason.
            validation is "valid" when the point lies inside the municipality
            declared by the full postal code (or by a four-digit code that
            maps to a single municipality), "review" for doubtful cases, and
            "no_point" without coordinates. review_reason is one of
            outside_declared_municipality, ambiguous_postal_code,
            unknown_postal_code, or outside_mainland.
    """
    result = coordinates.copy().reset_index(drop=True)
    result["equipment_id"] = result["equipment_id"].astype(str)
    declared = _declared_codes(addresses, postal)
    names = dict(zip(municipalities["dtmn"], municipalities["municipio"]))
    shapes = dict(zip(municipalities["dtmn"], municipalities.geometry))
    lat = pd.to_numeric(result["lat"], errors="coerce")
    lon = pd.to_numeric(result["lon"], errors="coerce")
    located = lat.between(-90, 90) & lon.between(-180, 180)
    points = gpd.GeoDataFrame(geometry=gpd.points_from_xy(lon[located], lat[located]),
                              index=result.index[located], crs="EPSG:4326").to_crs(PROJECTED_CRS)
    inside = gpd.sjoin(points, municipalities[["dtmn", "geometry"]], how="left", predicate="within")
    point_code = inside.loc[~inside.index.duplicated(), "dtmn"]
    values = {column: [] for column in VALIDATION_COLUMNS}
    for index, identifier in result["equipment_id"].items():
        codes, source = declared.get(identifier, ([], None))
        code = point_code.get(index) if located[index] else None
        code = None if pd.isna(code) else code
        distance, reason = None, None
        if not located[index]:
            status = "no_point"
        else:
            distances = [shapes[c].distance(points.geometry[index]) for c in codes if c in shapes]
            if distances:
                distance = round(min(distances), 1)
            if code is None:
                status, reason = "review", "outside_mainland"
            elif not codes:
                status, reason = "review", "unknown_postal_code"
            elif code not in codes:
                status, reason = "review", "outside_declared_municipality"
            elif source == "cp4" and len(codes) > 1:
                status, reason = "review", "ambiguous_postal_code"
            else:
                status = "valid"
        values["declared_municipality"].append(" | ".join(names.get(c, c) for c in codes) or None)
        values["declared_from"].append(source)
        values["point_municipality"].append(names.get(code) if code else None)
        values["distance_to_declared_m"].append(distance)
        values["validation"].append(status)
        values["review_reason"].append(reason)
    for column in VALIDATION_COLUMNS:
        result[column] = values[column]
    return result


def _point_key(frame):
    """Key a reviewed point by equipment ID and coordinates rounded to ~0.1 m."""
    lat = pd.to_numeric(frame["lat"], errors="coerce").round(6).astype(str)
    lon = pd.to_numeric(frame["lon"], errors="coerce").round(6).astype(str)
    return frame["equipment_id"].astype(str) + "|" + lat + "|" + lon


def apply_manual_review(validated, review_path):
    """Apply stored reviewer decisions and refresh the review workbook.

    Args:
        validated: Output of validate_points.
        review_path: Excel workbook (.xlsx) holding cases to review. Fill
            decision with accept, correct, or reject; correct also requires
            manual_lat and manual_lon in decimal degrees (WGS84).

    Returns:
        pandas.DataFrame: Copy of validated where reviewed points have
            validation accepted, corrected (coordinates replaced, provider
            manual), or rejected.

    Raises:
        ValueError: A decision is unknown, or a correction lacks valid coordinates.

    Notes:
        A decision applies only while the reviewed point stays the same; a new
        point for that equipment returns to review. The workbook is rewritten
        with every current review case, keeping decisions already made,
        including those for equipment outside the current selection.
    """
    review_path = Path(review_path)
    result = validated.copy()
    stored = pd.DataFrame(columns=REVIEW_COLUMNS)
    if review_path.exists():
        stored = pd.read_excel(review_path, dtype={"equipment_id": str, "decision": str,
                                                   "review_note": str})
        stored = stored.reindex(columns=REVIEW_COLUMNS)
        stored["decision"] = stored["decision"].astype("string").str.strip().str.lower().replace("", pd.NA)
        unknown = set(stored["decision"].dropna()) - set(DECISIONS)
        if unknown:
            raise ValueError(f"Unknown review decisions: {sorted(unknown)}; use {list(DECISIONS)}.")
    decided = stored[stored["decision"].notna()].copy()
    decided["key"] = _point_key(decided)
    decided = decided.drop_duplicates("key", keep="last").set_index("key")
    result["key"] = _point_key(result)
    pending = result["validation"].eq("review")
    for index in result.index[pending & result["key"].isin(decided.index)]:
        decision = decided.loc[result.at[index, "key"]]
        if decision["decision"] == "accept":
            result.at[index, "validation"] = "accepted"
        elif decision["decision"] == "reject":
            result.at[index, "validation"] = "rejected"
        else:
            manual_lat = pd.to_numeric(decision["manual_lat"], errors="coerce")
            manual_lon = pd.to_numeric(decision["manual_lon"], errors="coerce")
            if not (-90 <= manual_lat <= 90 and -180 <= manual_lon <= 180):
                raise ValueError(f"Correction for equipment {result.at[index, 'equipment_id']} "
                                 "needs manual_lat and manual_lon.")
            result.loc[index, ["lat", "lon", "provider", "validation"]] = [
                manual_lat, manual_lon, "manual", "corrected"]
    current = validated.loc[pending, [c for c in REVIEW_COLUMNS if c in validated]].copy()
    current["key"] = _point_key(current)
    for column in ["decision", "manual_lat", "manual_lon", "review_note"]:
        current[column] = current["key"].map(decided[column]) if len(decided) else None
    previous = decided[~decided.index.isin(current["key"])].reset_index()
    workbook = pd.concat([current.drop(columns="key"), previous.drop(columns="key")],
                         ignore_index=True).reindex(columns=REVIEW_COLUMNS)
    review_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = review_path.with_name(review_path.stem + ".tmp.xlsx")
    workbook.to_excel(temporary, index=False, sheet_name="review")
    temporary.replace(review_path)
    return result.drop(columns="key")
