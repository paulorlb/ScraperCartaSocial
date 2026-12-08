"""Extract Carta Social records at the equipment and social-service level.

HTML selectors target the portal detail layout and may need revision when
the portal changes. Each collection writes into its own snapshot folder
(see scripts/snapshots.py). Importing this module does not make network requests.
"""

import json
from datetime import datetime, timezone
from pathlib import Path
import re
from time import sleep

import pandas as pd
import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .snapshots import RESUMABLE_STATUSES, SNAPSHOT_SUBDIRS, export_dir_for, read_manifest, update_manifest
from .utils import replace_file, write_json
from .source_urls import add_equipment_ids

BASE_URL = "https://www.cartasocial.pt/resultados-da-pesquisa"
DETAIL_VIEW = "/views/socialLetter/list/view/equipment/equipment_detail.xhtml"
MAP_VIEW = "/views/socialLetter/list/view/equipment/equipment_maps.xhtml"
_MAP_MARKER = re.compile(r"google\.maps\.Marker\(\{position:new google\.maps\.LatLng\("
                         r"\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*\)")
# Map results that are final within a snapshot and are not requested again.
MAP_FINAL_STATUSES = ("ok", "no_coordinates", "invalid_coordinates")
PORTAL_COORDINATES_FILE = "portal_coordinates.csv"
SERVICE_COLUMNS = ["Resposta Social", "Capacidade", "Utentes", "Horário",
                   "Última Atualização", "Certificações"]
UNAVAILABLE_MESSAGE = "não se encontra disponível"
RESTRICTED_MESSAGE = "disponível junto dos serviços da segurança social"
# Per-ID states that are final within a snapshot and are not requested again.
FINAL_STATUSES = ("no_data", "restricted")


class RestrictedEquipment(Exception):
    """The portal withholds an equipment's details from public view.

    The page states that the information is available from the local Social
    Security services. Collection records it as "restricted", a final state
    like "no_data", rather than as a retryable error.
    """


class InvalidMapMarker(ValueError):
    """The portal's map marker lies outside latitude and longitude bounds.

    Typically a coordinate typed without its decimal point in the portal
    (for example 41512202,-7989329). Requesting the page again returns the
    same marker, so collection records the final status "invalid_coordinates"
    with the raw marker in the error text, and exports no point for it.
    """


def build_session(total_retries=3, user_agent="CartaSocialPipeline/1.0"):
    """Create a session with bounded retries for GET requests.

    Args:
        total_retries: Maximum retries for each HTTP request.
        user_agent: HTTP application identifier, optionally supplied from .env.

    Returns:
        requests.Session: Session that must be closed by the caller.
    """
    session = requests.Session()
    session.headers["User-Agent"] = user_agent
    retry = Retry(total=total_retries, backoff_factor=1,
                  status_forcelist=[429, 500, 502, 503, 504],
                  allowed_methods=["GET"], respect_retry_after_header=True)
    session.mount("https://", HTTPAdapter(max_retries=retry))
    return session


def _portal_url(equipment_id, view):
    """Build a portal URL rendering one equipment view."""
    prefix = "_SocialLetterPortlet_WAR_cartasocialportlet"
    params = {
        "p_p_id": "SocialLetterPortlet_WAR_cartasocialportlet",
        "p_p_lifecycle": "0", "p_p_state": "normal", "p_p_mode": "view",
        "p_p_col_id": "column-1", "p_p_col_count": "1",
        prefix + "__facesViewIdRender": view,
        prefix + "_idEquipment": int(equipment_id),
    }
    return requests.Request("GET", BASE_URL, params=params).prepare().url


def equipment_url(equipment_id):
    """Build the portal detail URL for an equipment identifier.

    Args:
        equipment_id: Integer identifier used by the source portal.

    Returns:
        str: URL with the original portal query parameters.
    """
    return _portal_url(equipment_id, DETAIL_VIEW)


def map_url(equipment_id):
    """Build the URL of an equipment's "Ver no mapa" page.

    Args:
        equipment_id: Integer identifier used by the source portal.

    Returns:
        str: URL of the portal map view for that equipment.
    """
    return _portal_url(equipment_id, MAP_VIEW)


def parse_map_html(html):
    """Extract the marker position from an equipment's "Ver no mapa" page.

    Args:
        html: HTML content of the map view.

    Returns:
        tuple[float, float] or None: (lat, lon) of the map marker, or None
            when the portal shows no map (or a 0,0 placeholder) for the equipment.

    Raises:
        ValueError: The page is not a recognizable portal page.
        InvalidMapMarker: The marker lies outside global latitude and
            longitude bounds (a ValueError subclass).
    """
    match = _MAP_MARKER.search(html)
    if match:
        lat, lon = float(match.group(1)), float(match.group(2))
        if (lat, lon) == (0.0, 0.0):
            return None
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise InvalidMapMarker(f"Map marker coordinates are outside global bounds: "
                                   f"{match.group(1)},{match.group(2)}.")
        return lat, lon
    title = BeautifulSoup(html, "html.parser").title
    if title and "Carta Social" in title.get_text():
        return None
    raise ValueError("Unexpected map page; check the HTML or portal access.")


def parse_equipment_html(html, equipment_id):
    """Extract contact, institutional, and social-service sections.

    Args:
        html: HTML content of an equipment detail page.
        equipment_id: Identifier of the requested equipment.

    Returns:
        dict or None: Structured source data, or None for explicit unavailability.

    Raises:
        RestrictedEquipment: The portal reserves the details for Social
            Security services.
        ValueError: The page does not contain the expected detail structure.
    """
    soup = BeautifulSoup(html, "html.parser")
    message = soup.find("div", class_="results-info-message")
    message_text = message.get_text(strip=True).lower() if message else ""
    if UNAVAILABLE_MESSAGE in message_text:
        return None
    if RESTRICTED_MESSAGE in message_text:
        raise RestrictedEquipment(f"Details of equipment {equipment_id} are restricted.")
    sections = soup.find_all("div", class_="span5")
    if not sections:
        raise ValueError("Expected detail sections are missing; check the HTML or portal access.")
    details = []
    for section in sections[:2]:
        values = {}
        for label, value in zip(section.find_all("label"), section.find_all("p")):
            values[label.get_text(strip=True)] = value.get_text(strip=True)
        details.append(values)
    if not any(details):
        raise ValueError("No recognized equipment detail fields were found.")
    table_data = []
    table = soup.find("table")
    body = table.find("tbody") if table else None
    if body:
        for row in body.find_all("tr"):
            cells = []
            for index, cell in enumerate(row.find_all("td")):
                link = cell.find("a", href=True)
                value = link["href"] if index == 5 and link else cell.get_text(strip=True)
                cells.append(value)
            if cells:
                table_data.append(cells)
    return {"equipment_id": int(equipment_id), "contact_data": details[0],
            "institutional_data": details[1] if len(details) > 1 else {},
            "table_data": table_data}


def flatten_entry(entry):
    """Convert an equipment record into social-service rows.

    Args:
        entry: Dictionary returned by parse_equipment_html.

    Returns:
        list[dict]: One row per service, retaining original source field labels.
            Equipment without listed services produces an empty list.
    """
    records = []
    for service in entry["table_data"]:
        record = dict(entry.get("contact_data", {}))
        record.update(entry.get("institutional_data", {}))
        record["Equipment ID"] = entry["equipment_id"]
        for index, name in enumerate(SERVICE_COLUMNS):
            record[name] = service[index] if index < len(service) else ""
        records.append(record)
    return records


def _equipment_paths(folder, suffix):
    """Return (id, path) pairs for equipment_<id>.<suffix> files, sorted by ID."""
    paths = []
    for path in Path(folder).glob(f"equipment_*.{suffix}"):
        identifier = path.stem.removeprefix("equipment_")
        if identifier.isdigit():
            paths.append((int(identifier), path))
    return sorted(paths)


def export_records(snapshot_dir, output_dir=None, source="json"):
    """Rebuild service records and a separate ID/URL index from one snapshot.

    Args:
        snapshot_dir: Snapshot folder containing json/ and html/ subfolders.
        output_dir: Destination for the CSV files; defaults to
            interim/scraping/<snapshot_id>/.
        source: "json" reads the parsed snapshots stored at collection time.
            "html" re-parses the stored pages with the current parser, without
            modifying the snapshot (useful after revising HTML selectors).

    Returns:
        pandas.DataFrame: Service records with original source labels. Also writes
            equipment_urls.csv with equipment_id and url, including equipment
            without service rows, and build.json describing the rebuild
            (no_data, restricted, and unparsable IDs are listed for "html").
            The service CSV does not contain URL columns. When the snapshot
            holds map pages (maps/), portal_coordinates.csv is written too.

    Raises:
        ValueError: Unknown source, or conflicting URLs for one equipment ID.
    """
    if source not in ("json", "html"):
        raise ValueError("source must be 'json' or 'html'.")
    snapshot_dir = Path(snapshot_dir)
    output_dir = Path(output_dir) if output_dir is not None else export_dir_for(snapshot_dir)
    records, url_records, parse_errors, no_data, restricted = [], [], [], [], []
    if source == "json":
        for _, path in _equipment_paths(snapshot_dir / "json", "json"):
            payload = json.loads(path.read_text(encoding="utf-8"))
            records.extend(flatten_entry(payload["data"]))
            url_records.append({"equipment_id": payload["data"]["equipment_id"], "url": payload["url"]})
    else:
        for equipment_id, path in _equipment_paths(snapshot_dir / "html", "html"):
            try:
                data = parse_equipment_html(path.read_text(encoding="utf-8"), equipment_id)
            except RestrictedEquipment:
                restricted.append(equipment_id)
                continue
            except ValueError:
                parse_errors.append(equipment_id)
                continue
            if data is None:
                no_data.append(equipment_id)
                continue
            records.extend(flatten_entry(data))
            url_records.append({"equipment_id": equipment_id, "url": equipment_url(equipment_id)})
    columns = ["Equipment ID"] + SERVICE_COLUMNS
    result = pd.DataFrame(records) if records else pd.DataFrame(columns=columns)
    url_index = add_equipment_ids(pd.DataFrame(url_records, columns=["equipment_id", "url"]))
    url_index = url_index.drop_duplicates()
    if url_index["equipment_id"].duplicated().any():
        raise ValueError("Snapshots contain conflicting URLs for one equipment ID.")
    output_dir.mkdir(parents=True, exist_ok=True)
    portal_points = None
    if (snapshot_dir / "maps").is_dir():
        portal_points = len(export_map_coordinates(snapshot_dir, output_dir, source=source))
    temporary = output_dir / "equipments.csv.tmp"
    result.to_csv(temporary, index=False, encoding="utf-8")
    replace_file(temporary, output_dir / "equipments.csv")
    temporary_urls = output_dir / "equipment_urls.csv.tmp"
    url_index.to_csv(temporary_urls, index=False, encoding="utf-8")
    replace_file(temporary_urls, output_dir / "equipment_urls.csv")
    write_json({"snapshot_id": snapshot_dir.name, "source": source,
                "built_at": datetime.now(timezone.utc).isoformat(),
                "service_rows": len(result), "equipment": len(url_index),
                "no_data_ids": no_data, "restricted_ids": restricted,
                "parse_error_ids": parse_errors, "portal_coordinates": portal_points},
               output_dir / "build.json")
    return result


def export_map_coordinates(snapshot_dir, output_dir=None, source="json"):
    """Write the portal map coordinates stored in a snapshot to a CSV file.

    Args:
        snapshot_dir: Snapshot folder containing maps/.
        output_dir: Destination folder; defaults to interim/scraping/<snapshot_id>/.
        source: "json" reads stored map results; "html" re-parses stored map
            pages with the current parser. The snapshot is not modified.

    Returns:
        pandas.DataFrame: equipment_id, lat, lon, and retrieved_at for each
            equipment whose map shows a marker, also written to
            portal_coordinates.csv.

    Raises:
        ValueError: Unknown source.
    """
    if source not in ("json", "html"):
        raise ValueError("source must be 'json' or 'html'.")
    snapshot_dir = Path(snapshot_dir)
    maps_dir = snapshot_dir / "maps"
    output_dir = Path(output_dir) if output_dir is not None else export_dir_for(snapshot_dir)
    results = {identifier: json.loads(path.read_text(encoding="utf-8"))
               for identifier, path in _equipment_paths(maps_dir, "json")}
    rows = []
    if source == "json":
        for identifier, result in results.items():
            if result["status"] == "ok":
                rows.append({"equipment_id": identifier, "lat": result["lat"], "lon": result["lon"],
                             "retrieved_at": result.get("retrieved_at")})
    else:
        for identifier, path in _equipment_paths(maps_dir, "html"):
            try:
                point = parse_map_html(path.read_text(encoding="utf-8"))
            except ValueError:
                continue
            if point is not None:
                rows.append({"equipment_id": identifier, "lat": point[0], "lon": point[1],
                             "retrieved_at": results.get(identifier, {}).get("retrieved_at")})
    table = pd.DataFrame(rows, columns=["equipment_id", "lat", "lon", "retrieved_at"])
    output_dir.mkdir(parents=True, exist_ok=True)
    temporary = output_dir / (PORTAL_COORDINATES_FILE + ".tmp")
    table.to_csv(temporary, index=False, encoding="utf-8")
    replace_file(temporary, output_dir / PORTAL_COORDINATES_FILE)
    return table


def _collect_maps(snapshot_dir, session, sleep_interval, timeout):
    """Request missing or failed map pages for equipment stored in json/."""
    maps_dir = Path(snapshot_dir) / "maps"
    maps_dir.mkdir(exist_ok=True)
    for equipment_id, _ in _equipment_paths(Path(snapshot_dir) / "json", "json"):
        result_path = maps_dir / f"equipment_{equipment_id}.json"
        if result_path.exists():
            if json.loads(result_path.read_text(encoding="utf-8"))["status"] in MAP_FINAL_STATUSES:
                continue
        url = map_url(equipment_id)
        result = {"equipment_id": equipment_id, "url": url, "status": "error",
                  "lat": None, "lon": None, "error": None}
        try:
            response = session.get(url, timeout=timeout)
            response.raise_for_status()
            (maps_dir / f"equipment_{equipment_id}.html").write_text(response.text, encoding="utf-8")
            point = parse_map_html(response.text)
            if point is None:
                result["status"] = "no_coordinates"
            else:
                result.update(status="ok", lat=point[0], lon=point[1])
        except InvalidMapMarker as exc:
            result.update(status="invalid_coordinates", error=str(exc))
        except (requests.RequestException, ValueError) as exc:
            result["error"] = str(exc)
        result["retrieved_at"] = datetime.now(timezone.utc).isoformat()
        write_json(result, result_path)
        print(f"Map {equipment_id}: {result['status']}")
        sleep(sleep_interval)
    counts = {"ok": 0, "no_coordinates": 0, "invalid_coordinates": 0, "error": 0}
    for _, path in _equipment_paths(maps_dir, "json"):
        status = json.loads(path.read_text(encoding="utf-8"))["status"]
        counts[status] = counts.get(status, 0) + 1
    write_json({"status": "partial" if counts["error"] else "complete", "counts": counts,
                "finished_at": datetime.now(timezone.utc).isoformat()}, maps_dir / "summary.json")
    return counts


def collect_map_coordinates(snapshot_dir, sleep_interval=5, timeout=30,
                            user_agent="CartaSocialPipeline/1.0", output_dir=None):
    """Add portal map coordinates to a snapshot (optional collection step).

    Args:
        snapshot_dir: Existing snapshot; maps are requested for every
            equipment with a stored record in json/.
        sleep_interval: Pause after each requested map page, in seconds.
        timeout: Maximum request wait, in seconds.
        user_agent: HTTP application identifier, optionally supplied from .env.
        output_dir: Destination of portal_coordinates.csv; defaults to
            interim/scraping/<snapshot_id>/.

    Returns:
        pandas.DataFrame: Output of export_map_coordinates.

    Raises:
        ValueError: Invalid pause or timeout.
        FileNotFoundError: The folder is not a snapshot.

    Notes:
        Pages go to maps/equipment_<id>.html and results to
        maps/equipment_<id>.json with status ok (lat, lon), no_coordinates
        (the portal shows no map), invalid_coordinates (a marker outside
        latitude/longitude bounds, kept in the error text), or error. Final states are skipped and
        errors retried on the next call, so it can be repeated while or after
        the main collection runs. html/, json/, state/, and the manifest are
        not modified; maps/summary.json records the counts. Portal markers
        can be wrong; validate them before use.
    """
    if sleep_interval < 0 or timeout <= 0:
        raise ValueError("Invalid pause or timeout.")
    snapshot_dir = Path(snapshot_dir)
    read_manifest(snapshot_dir)
    with build_session(user_agent=user_agent) as session:
        _collect_maps(snapshot_dir, session, sleep_interval, timeout)
    return export_map_coordinates(snapshot_dir, output_dir=output_dir)


def _state_counts(state_dir):
    """Count per-ID request states recorded in a snapshot."""
    counts = {"ok": 0, "no_data": 0, "restricted": 0, "error": 0}
    for _, path in _equipment_paths(state_dir, "json"):
        status = json.loads(path.read_text(encoding="utf-8"))["status"]
        counts[status] = counts.get(status, 0) + 1
    return counts


def run_scraper(start_id, end_id, snapshot_dir, sleep_interval=5, timeout=30,
                user_agent="CartaSocialPipeline/1.0", output_dir=None, collect_maps=False):
    """Collect an inclusive ID range into one snapshot, then export its CSVs.

    Args:
        start_id: First positive equipment identifier to request.
        end_id: Last equipment identifier, included in the range.
        snapshot_dir: Folder from scripts.snapshots.create_snapshot, or an
            unfinished snapshot to resume. Pages go to html/, parsed records
            to json/, and per-ID states (ok, no_data, restricted, error) to state/.
        sleep_interval: Pause after each requested equipment, in seconds.
        timeout: Maximum request wait, in seconds.
        user_agent: HTTP application identifier, optionally supplied from .env.
        output_dir: CSV destination passed to export_records.
        collect_maps: Also request each stored equipment's "Ver no mapa"
            page after the ID range (see collect_map_coordinates) and export
            portal_coordinates.csv.

    Returns:
        pandas.DataFrame: All service records stored in the snapshot.

    Raises:
        ValueError: Invalid parameters, a complete snapshot, or a resume with
            an ID range different from the one recorded in the snapshot.

    Notes:
        Within a snapshot, stored records and no_data or restricted IDs are
        skipped and failures are retried on the next execution. The manifest status becomes
        "complete" when no errors remain, otherwise "partial". An interrupted
        run stays "in_progress". Other snapshots are never read or modified.
    """
    if start_id < 1 or end_id < start_id or sleep_interval < 0 or timeout <= 0:
        raise ValueError("Invalid ID range, pause, or timeout.")
    snapshot_dir = Path(snapshot_dir)
    manifest = read_manifest(snapshot_dir)
    if manifest["status"] not in RESUMABLE_STATUSES:
        raise ValueError(f"Snapshot {snapshot_dir.name} is {manifest['status']}; create a new snapshot.")
    recorded = manifest.get("parameters", {})
    if recorded and (recorded["first_id"], recorded["last_id"]) != (start_id, end_id):
        raise ValueError(f"Snapshot {snapshot_dir.name} covers IDs {recorded['first_id']}-"
                         f"{recorded['last_id']}; resume it with the same range.")
    update_manifest(snapshot_dir, status="in_progress", parameters={
        "first_id": start_id, "last_id": end_id, "request_delay_seconds": sleep_interval,
        "timeout": timeout, "user_agent": user_agent, "collect_maps": collect_maps})
    html_dir, json_dir, state_dir = (snapshot_dir / name for name in SNAPSHOT_SUBDIRS)
    for folder in (html_dir, json_dir, state_dir):
        folder.mkdir(parents=True, exist_ok=True)
    with build_session(user_agent=user_agent) as session:
        for equipment_id in range(start_id, end_id + 1):
            snapshot = json_dir / f"equipment_{equipment_id}.json"
            state = state_dir / f"equipment_{equipment_id}.json"
            if snapshot.exists():
                continue
            if state.exists():
                previous = json.loads(state.read_text(encoding="utf-8"))
                if previous["status"] in FINAL_STATUSES:
                    continue
            url = equipment_url(equipment_id)
            status, error = "error", None
            try:
                response = session.get(url, timeout=timeout)
                response.raise_for_status()
                (html_dir / f"equipment_{equipment_id}.html").write_text(response.text, encoding="utf-8")
                data = parse_equipment_html(response.text, equipment_id)
                status = "no_data" if data is None else "ok"
                if data is not None:
                    write_json({"url": url, "retrieved_at": datetime.now(timezone.utc).isoformat(),
                                "data": data}, snapshot)
            except RestrictedEquipment:
                status = "restricted"
            except (requests.RequestException, ValueError) as exc:
                error = str(exc)
            write_json({"equipment_id": equipment_id, "status": status, "error": error,
                        "timestamp": datetime.now(timezone.utc).isoformat()}, state)
            print(f"ID {equipment_id}: {status}")
            sleep(sleep_interval)
        if collect_maps:
            _collect_maps(snapshot_dir, session, sleep_interval, timeout)
    counts = _state_counts(state_dir)
    update_manifest(snapshot_dir, counts=counts,
                    status="partial" if counts.get("error") else "complete",
                    finished_at=datetime.now(timezone.utc).isoformat())
    return export_records(snapshot_dir, output_dir=output_dir)
