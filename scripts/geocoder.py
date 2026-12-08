"""Geocode addresses with caching, request limits, and offline defaults."""

import json
import re
from pathlib import Path
from time import sleep
from urllib.parse import urlparse

import pandas as pd
import requests

from .utils import INTERIM, write_json

COORD_COLUMNS = ["equipment_id", "address", "lat", "lon", "raw_addr",
                 "provider", "status", "precision", "cache_match"]
MATCH_MODES = ("id_and_address", "id")
PORTAL_PRIORITIES = ("fallback", "first")
PORTAL_PROVIDER = "cartasocial"


def _address_key(value):
    """Normalize address text for cache comparisons only.

    Args:
        value: Address text or a missing value.

    Returns:
        str: Case-folded text with normalized whitespace.
    """
    if pd.isna(value):
        return ""
    return re.sub(r"\s+", " ", str(value)).strip().casefold()


def load_coordinate_cache(paths):
    """Load JSON or Parquet caches, giving the first valid source priority.

    Args:
        paths: Ordered paths. Missing files are ignored.

    Returns:
        pandas.DataFrame: Valid coordinate pairs, unique by equipment_id.
            Records without precision metadata use unknown.

    Raises:
        ValueError: An existing cache is missing required fields.
    """
    frames = []
    for item in paths:
        path = Path(item)
        if not path.exists():
            continue
        if path.suffix == ".parquet":
            frame = pd.read_parquet(path)
        else:
            frame = pd.DataFrame(json.loads(path.read_text(encoding="utf-8")))
        if frame.empty:
            continue
        required = {"equipment_id", "address", "lat", "lon"}
        if not required.issubset(frame.columns):
            raise ValueError(f"Cache sem colunas obrigatórias: {path.name}")
        frame["equipment_id"] = frame["equipment_id"].astype("string")
        for column in ["lat", "lon"]:
            frame[column] = pd.to_numeric(frame[column], errors="coerce")
        valid = frame["lat"].between(-90, 90) & frame["lon"].between(-180, 180)
        frame = frame.loc[valid].copy()
        if "provider" not in frame:
            frame["provider"] = "google" if "google" in path.name else "unspecified"
        if "precision" not in frame:
            frame["precision"] = "unknown"
        frame["status"] = "ok"
        frames.append(frame.reindex(columns=COORD_COLUMNS))
    if not frames:
        return pd.DataFrame(columns=COORD_COLUMNS)
    return pd.concat(frames, ignore_index=True).drop_duplicates("equipment_id", keep="first")


def load_portal_coordinates(path):
    """Read coordinates collected from the portal's "Ver no mapa" pages.

    Args:
        path: portal_coordinates.csv written by scripts.scraper.

    Returns:
        pandas.DataFrame: equipment_id (string), lat, and lon for valid pairs,
            one row per equipment. Missing files give an empty table.
    """
    path = Path(path)
    if not path.exists():
        return pd.DataFrame(columns=["equipment_id", "lat", "lon"])
    frame = pd.read_csv(path, dtype={"equipment_id": "string"})
    for column in ["lat", "lon"]:
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    valid = frame["lat"].between(-90, 90) & frame["lon"].between(-180, 180)
    frame = frame.loc[valid, ["equipment_id", "lat", "lon"]]
    return frame.drop_duplicates("equipment_id", keep="first").reset_index(drop=True)


def replace_located(coordinates, retry):
    """Replace coordinate rows with re-geocoded results that found a point.

    Args:
        coordinates: One row per equipment ID, e.g. validated results.
        retry: Results for a subset of the same IDs, e.g. a second
            geocode_addresses call with the current addresses.

    Returns:
        pandas.DataFrame: coordinates in their original order, where each
            equipment with a retry row of status ok takes that row; other
            rows, including unsuccessful retries, are unchanged.
    """
    located = {str(record["equipment_id"]): record
               for record in retry.to_dict("records") if record.get("status") == "ok"}
    rows = [located.get(str(record["equipment_id"]), record) for record in coordinates.to_dict("records")]
    columns = list(coordinates.columns) + [c for c in retry.columns if c not in coordinates.columns]
    return pd.DataFrame(rows, columns=columns)


def _is_located(record):
    """Return whether a cached record holds a usable coordinate pair."""
    return record.get("status") == "ok" and not pd.isna(record.get("lat")) and not pd.isna(record.get("lon"))


def geocode_addresses(addresses, cached=None, provider=None, api_key=None,
                      nominatim_url="http://localhost:8080", delay=1.1,
                      max_requests=5, cache_path=INTERIM / "geocoding_cache.json",
                      user_agent="CartaSocialPipeline/1.0",
                      nominatim_username=None, nominatim_password=None,
                      match_on="id_and_address", portal=None, portal_priority="fallback"):
    """Reuse matching coordinates and optionally query a geocoding provider.

    Args:
        addresses: Output of prepare_addresses, with one row per equipment ID.
        cached: Output of load_coordinate_cache, or None.
        provider: None for offline use, or google or nominatim for new requests.
        api_key: Google API key. Never written to results.
        nominatim_url: Nominatim instance URL; defaults to a local service.
        delay: Pause before each request, in seconds.
        max_requests: Maximum new requests in this call.
        cache_path: JSON results file updated after each request.
        user_agent: HTTP application identifier, optionally supplied from .env.
        nominatim_username: Optional username for private-instance HTTP Basic auth.
        nominatim_password: Optional matching password, never persisted in results.
        match_on: "id_and_address" reuses a cached result only when the
            equipment ID and normalized address both match. "id" also reuses
            any located result of the same equipment ID whose address differs,
            e.g. coordinates from an earlier collection, so that only
            equipment without coordinates is sent to the provider.
        portal: Optional coordinates from the portal map pages (equipment_id,
            lat, lon), e.g. load_portal_coordinates filtered to points that
            passed validation. They are matched by equipment ID.
        portal_priority: "fallback" uses a portal point when no cached result
            matches the ID and address, ahead of ID-only reuse and of any
            provider request; "first" prefers it over all cached results.

    Returns:
        pandas.DataFrame: One row per ID with status ok, pending, not_found,
            missing_address, or error. Coordinates remain estimates.
            cache_match is "id_and_address", "id", or "portal" for reused
            results and missing for new or unresolved ones; portal points have
            provider "cartasocial". A reused "id" row keeps the
            current address, while its coordinates and raw_addr belong to the
            earlier address.

    Notes:
        A located result for the same ID and address takes precedence over an
        ID-only match. Saved results from cache_path take precedence over the
        imported cache. Transient failures are retried on later runs. There is
        no automatic postal-centroid fallback or switch to a paid provider.
    """
    if provider not in (None, "google", "nominatim"):
        raise ValueError("provider must be None, 'google', or 'nominatim'.")
    if match_on not in MATCH_MODES:
        raise ValueError("match_on must be 'id_and_address' or 'id'.")
    if portal_priority not in PORTAL_PRIORITIES:
        raise ValueError("portal_priority must be 'fallback' or 'first'.")
    if max_requests < 0 or delay < 0:
        raise ValueError("Request limit and delay must be non-negative.")
    if addresses["equipment_id"].astype(str).duplicated().any():
        raise ValueError("Exactly one address per equipment is required.")
    if provider == "google" and not api_key:
        raise ValueError("Set GOOGLE_MAPS_API_KEY to use Google.")
    if provider == "nominatim" and nominatim_password and not nominatim_username:
        raise ValueError("NOMINATIM_USERNAME is required when a password is supplied.")
    if urlparse(nominatim_url).hostname == "nominatim.openstreetmap.org" and delay < 1.1:
        raise ValueError("This project requires a delay of at least 1.1 seconds for public Nominatim.")
    cache_path = Path(cache_path)
    saved = json.loads(cache_path.read_text(encoding="utf-8")) if cache_path.exists() else []
    lookup, located_by_id = {}, {}
    if cached is not None:
        for record in cached.to_dict("records"):
            lookup[(str(record["equipment_id"]), _address_key(record["address"]))] = record
            if _is_located(record):
                located_by_id.setdefault(str(record["equipment_id"]), record)
    # New results override imported caches only for a matching address;
    # for ID-only reuse, the latest saved located result wins.
    for record in saved:
        reusable = record["status"] == "ok"
        same_provider = provider is None or record.get("provider") == provider
        if reusable or (record["status"] == "not_found" and same_provider):
            lookup[(str(record["equipment_id"]), _address_key(record["address"]))] = record
        if _is_located(record):
            located_by_id[str(record["equipment_id"])] = record
    portal_by_id = {}
    if portal is not None:
        for record in portal.to_dict("records"):
            if not pd.isna(record["lat"]) and not pd.isna(record["lon"]):
                portal_by_id.setdefault(str(record["equipment_id"]), record)
    google = None
    output = []
    requests_used = 0
    with requests.Session() as session:
        session.headers["User-Agent"] = user_agent
        if provider == "nominatim" and nominatim_username:
            session.auth = (nominatim_username, nominatim_password or "")
        for _, row in addresses.iterrows():
            identifier, address = str(row["equipment_id"]), row["address"]
            key = (identifier, _address_key(address))
            exact = lookup.get(key)
            portal_point = portal_by_id.get(identifier)
            portal_record = None if portal_point is None else {
                "equipment_id": identifier, "address": address, "lat": float(portal_point["lat"]),
                "lon": float(portal_point["lon"]), "raw_addr": None, "provider": PORTAL_PROVIDER,
                "status": "ok", "precision": "unknown", "cache_match": "portal"}
            if portal_record is not None and portal_priority == "first":
                output.append(portal_record)
                continue
            if exact is not None and _is_located(exact):
                output.append({**exact, "cache_match": "id_and_address"})
                continue
            if portal_record is not None:
                output.append(portal_record)
                continue
            if match_on == "id" and identifier in located_by_id:
                output.append({**located_by_id[identifier], "address": address, "cache_match": "id"})
                continue
            if exact is not None:
                output.append({**exact, "cache_match": "id_and_address"})
                continue
            record = {"equipment_id": identifier, "address": address, "lat": None,
                      "lon": None, "raw_addr": None, "provider": provider,
                      "status": "pending", "precision": "unknown", "cache_match": None}
            if not address or not row["street"]:
                record["status"] = "missing_address"
            elif provider is not None and requests_used < max_requests:
                sleep(delay)
                requests_used += 1
                try:
                    if provider == "google":
                        if google is None:
                            from geopy.geocoders import GoogleV3
                            google = GoogleV3(api_key=api_key, timeout=15)
                        location = google.geocode(address, region="pt", language="pt")
                        if location:
                            record.update(lat=location.latitude, lon=location.longitude,
                                          raw_addr=location.address)
                            geometry = location.raw.get("geometry", {})
                            record["precision"] = geometry.get("location_type", "unknown")
                    else:
                        response = session.get(nominatim_url.rstrip("/") + "/search",
                                               params={"q": address, "format": "jsonv2",
                                                       "limit": 1, "countrycodes": "pt"},
                                               timeout=15)
                        if response.status_code == 404:
                            # PHP instances may expose only /search.php.
                            # The second request also counts towards the request limit.
                            if requests_used >= max_requests:
                                raise requests.RequestException("Request limit reached before trying the alternative endpoint.")
                            sleep(delay)
                            requests_used += 1
                            response = session.get(nominatim_url.rstrip("/") + "/search.php",
                                                   params={"q": address, "format": "jsonv2",
                                                           "limit": 1, "countrycodes": "pt"}, timeout=15)
                        response.raise_for_status()
                        hits = response.json()
                        if hits:
                            record.update(lat=float(hits[0]["lat"]), lon=float(hits[0]["lon"]),
                                          raw_addr=hits[0].get("display_name"))
                    record["status"] = "not_found" if record["lat"] is None else "ok"
                    if record["status"] == "ok":
                        if not (-90 <= record["lat"] <= 90 and -180 <= record["lon"] <= 180):
                            raise ValueError("Coordinates are outside global latitude and longitude bounds.")
                except ImportError:
                    raise
                except Exception:
                    # API exception messages may contain credentials; persist only the status.
                    record.update(status="error", lat=None, lon=None)
                saved = [old for old in saved if not (
                    str(old["equipment_id"]) == identifier and _address_key(old["address"]) == key[1])]
                saved.append(record)
                write_json(saved, cache_path)
            output.append(record)
    return pd.DataFrame(output, columns=COORD_COLUMNS)
