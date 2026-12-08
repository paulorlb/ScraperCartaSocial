"""Municipality validation and manual review with synthetic boundaries."""

import geopandas as gpd
import pandas as pd
import pytest
from shapely.geometry import Point, box

from scripts.validation import (apply_manual_review, load_postal_municipalities,
                                validate_points)

MUNICIPALITIES = gpd.GeoDataFrame(
    {"dtmn": ["0101", "0102"], "municipio": ["West", "East"]},
    geometry=[box(-10_000, 0, 0, 10_000), box(0, 0, 10_000, 10_000)], crs="EPSG:3763")
POSTAL = pd.DataFrame({"postal_code": ["1000-001", "2000-001", "2000-002", "3000-001"],
                       "cp4": ["1000", "2000", "2000", "3000"],
                       "dtmn": ["0101", "0101", "0102", "0102"]})


def lonlat(x, y):
    """Convert a point in EPSG:3763 metres to (lon, lat)."""
    point = gpd.GeoSeries([Point(x, y)], crs="EPSG:3763").to_crs("EPSG:4326").iloc[0]
    return point.x, point.y


def sample():
    places = {"1": (-5_000, 5_000), "2": (5_000, 5_000), "3": (-5_000, 5_000),
              "4": (-5_000, 5_000), "5": (5_000, 5_000), "6": None, "7": (500_000, 5_000),
              "8": (5_000, 5_000)}
    postal_codes = {"1": "1000-001", "2": "1000-001", "3": "9999-999", "4": "2000-999",
                    "5": "3000-999", "6": "1000-001", "7": "1000-001", "8": ""}
    rows = []
    for identifier, place in places.items():
        lon, lat = lonlat(*place) if place else (None, None)
        rows.append({"equipment_id": identifier, "address": f"Rua {identifier}", "lat": lat,
                     "lon": lon, "raw_addr": None, "provider": "google", "status": "ok",
                     "precision": "unknown", "cache_match": None})
    addresses = pd.DataFrame({"equipment_id": list(postal_codes),
                              "postal_code": list(postal_codes.values()),
                              "locality": [""] * 7 + ["3000 EAST TOWN"]})
    return pd.DataFrame(rows), addresses


def test_points_must_fall_in_the_municipality_of_their_postal_code():
    coordinates, addresses = sample()
    result = validate_points(coordinates, addresses, MUNICIPALITIES, POSTAL)
    assert result["validation"].tolist() == ["valid", "review", "review", "review",
                                             "valid", "no_point", "review", "valid"]
    assert result.loc[7, ["declared_from", "point_municipality"]].tolist() == ["cp4", "East"]
    assert result["review_reason"].tolist()[1:4] == [
        "outside_declared_municipality", "unknown_postal_code", "ambiguous_postal_code"]
    assert result["review_reason"].iloc[[0, 4, 5]].isna().all()
    assert result["review_reason"].iloc[6] == "outside_mainland"
    assert result.loc[0, ["declared_municipality", "declared_from", "point_municipality"]].tolist() == [
        "West", "cp7", "West"]
    assert result.loc[3, "declared_municipality"] == "West | East"
    assert result.loc[0, "distance_to_declared_m"] == 0
    assert result.loc[1, "distance_to_declared_m"] == pytest.approx(5_000, abs=1)
    assert len(result) == len(coordinates)


def test_manual_decisions_are_applied_and_kept_across_runs(tmp_path):
    coordinates, addresses = sample()
    validated = validate_points(coordinates, addresses, MUNICIPALITIES, POSTAL)
    path = tmp_path / "review.xlsx"
    first = apply_manual_review(validated, path)
    assert first["validation"].tolist() == validated["validation"].tolist()
    workbook = pd.read_excel(path, dtype={"equipment_id": str})
    assert workbook["equipment_id"].tolist() == ["2", "3", "4", "7"]
    workbook["decision"] = workbook["decision"].astype("object")
    workbook.loc[0, "decision"] = "accept"
    workbook.loc[1, ["decision", "manual_lat", "manual_lon"]] = ["Correct", 40.1, -8.2]
    workbook.loc[2, "decision"] = "reject"
    workbook.to_excel(path, index=False)

    second = apply_manual_review(validated, path)
    assert second["validation"].tolist() == ["valid", "accepted", "corrected", "rejected",
                                             "valid", "no_point", "review", "valid"]
    assert second.loc[2, ["lat", "lon", "provider"]].tolist() == [40.1, -8.2, "manual"]

    moved = validated.copy()
    moved.loc[3, "lat"] = moved.loc[3, "lat"] + 0.01
    subset = moved[moved["equipment_id"] != "2"]
    third = apply_manual_review(subset, path)
    assert third.set_index("equipment_id").loc["4", "validation"] == "review"
    kept = pd.read_excel(path, dtype={"equipment_id": str}).set_index("equipment_id")
    assert kept.loc["2", "decision"] == "accept"
    assert kept["decision"].isna().sum() == 2

    kept.loc["7", "decision"] = "maybe"
    kept.reset_index().to_excel(path, index=False)
    with pytest.raises(ValueError, match="Unknown review decisions"):
        apply_manual_review(validated, path)


def test_ctt_table_maps_postal_codes_to_caop_municipality_codes(tmp_path):
    path = tmp_path / "todos_cp.txt"
    fields = ";;;;;;;;;"
    path.write_text(f"01;01;249;Alcafaz;{fields};3750;011;AGADÃO\n"
                    f"01;01;250;Caselho;{fields};3750;011;AGADÃO\n"
                    f"13;12;1;Porto;{fields};4000;001;PORTO\n", encoding="latin-1")
    table = load_postal_municipalities(path)
    assert table.to_dict("records") == [
        {"postal_code": "3750-011", "cp4": "3750", "dtmn": "0101"},
        {"postal_code": "4000-001", "cp4": "4000", "dtmn": "1312"}]
