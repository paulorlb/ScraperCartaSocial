# Dataset guide

All paths below are relative to the external data root in config.toml.
No dataset is read from or written into the repository by the active workflow.

## Inputs

Configure source locations in the inputs section of config.toml.

| Input | Required fields |
| --- | --- |
| Service CSV | Equipment ID, Morada, Código Postal, and service attributes described below |
| Equipment URL CSV | url; equipment_id is optional and is added or validated from the URL |
| Optional URL text log | One source URL per non-empty line |
| Optional coordinate cache | equipment_id, address, lat, lon |
| Optional selection workbook | Configured service and address worksheets using the corresponding source fields |
| Reference municipalities | CAOP GeoPackage, layer cont_municipios (dtmn, municipio); may lie outside the data root |
| Reference postal codes | CTT todos_cp.txt (district and municipality codes per postal code); may lie outside the data root |

The service CSV uses source labels, or standardized English fields where the
processing function accepts them. Equipment identifiers are read as strings.
Source category labels, addresses, and institution names retain their values.

The URL index maps equipment_id to url. It does not add URLs to the service
table. Several service rows can refer to one equipment URL. URL IDs without
matching service records are retained rather than assumed invalid. Parsing
an identifier does not verify that the live page is currently available.

## Standardized service fields

| Source field | Working field |
| --- | --- |
| Equipment ID | equipment_id |
| Resposta Social | service_type |
| Capacidade | capacity |
| Utentes | users |
| Horário | opening_hours |
| Última Atualização | last_updated |
| Certificações | certifications |
| Morada | street |
| Código Postal | postal_address |
| Telefone / Fax | telephone_fax |
| Email | email |
| Entidade proprietária | owner |
| Natureza Jurídica | legal_status |
| LocationCoordinates, if present | source_coordinates |

Cleaning adds capacity_invalid, users_invalid, and last_updated_invalid.
Address preparation derives address, postal_code, locality, and postal_code_valid.
Geocoding adds lat, lon, raw_addr, provider, status, precision, and cache_match.
Validation adds declared_municipality, declared_from, point_municipality,
distance_to_declared_m, validation, and review_reason.

## Generated files

| Relative path | Contents |
| --- | --- |
| raw/scraping/snapshots/SNAPSHOT/manifest.json | Snapshot status (in_progress, partial, complete), ID range, request settings, and ok/no_data/restricted/error counts |
| raw/scraping/snapshots/SNAPSHOT/html/equipment_ID.html | Collected page |
| raw/scraping/snapshots/SNAPSHOT/json/equipment_ID.json | Parsed equipment data, source URL, and UTC retrieval timestamp |
| raw/scraping/snapshots/SNAPSHOT/state/equipment_ID.json | Per-equipment request state: ok, no_data, restricted, or error |
| raw/scraping/snapshots/SNAPSHOT/maps/equipment_ID.html | Optional "Ver no mapa" page |
| raw/scraping/snapshots/SNAPSHOT/maps/equipment_ID.json | Optional map result: ok (lat, lon), no_coordinates, invalid_coordinates (impossible marker, kept in error), or error, with URL and UTC time |
| raw/scraping/snapshots/SNAPSHOT/maps/summary.json | Map collection status and counts |
| interim/scraping/SNAPSHOT/equipments.csv | Service records rebuilt from one snapshot |
| interim/scraping/SNAPSHOT/equipment_urls.csv | Equipment ID/URL mappings rebuilt from one snapshot |
| interim/scraping/SNAPSHOT/portal_coordinates.csv | Portal map coordinates (equipment_id, lat, lon, retrieved_at), when maps were collected |
| interim/scraping/SNAPSHOT/build.json | Rebuild source (json or html), time, counts, and no_data, restricted, and unparsable IDs |
| interim/services_clean.csv | Full cleaned input table |
| interim/services_selected.csv | Configured service subset used by subsequent steps |
| interim/equipment_coordinates.csv | One coordinate result per selected equipment, including unresolved cases |
| interim/geocoding_cache.json | Incremental results from new geocoding requests |
| interim/geocoding_review.xlsx | Doubtful points for manual review, with decision, manual_lat, manual_lon, and review_note |
| processed/carta_social_services.csv | All selected service records, including those without coordinates |
| processed/carta_social_service_locations.gpkg | All selected service records in service_locations, EPSG:4326; empty geometry where point_valid = 0 |
| processed/carta_social_dataset_metadata.json | Actual service categories, record counts, facility counts, and spatial coverage |

SNAPSHOT is a UTC identifier such as 20261118T151700Z, optionally followed by
a label. A snapshot is written only by its own collection and resume runs;
snapshot tables can be rebuilt at any time without modifying it.

Interim contains only outputs of the active workflow. A service record with
no usable point remains in both the CSV and the GeoPackage with point_valid 0,
a point_issue, and an empty geometry. Several records may share one facility
location.

Re-execution refreshes current outputs. A single-dataset GeoPackage is replaced
as a whole so obsolete layers do not persist. If the selection is empty, the
current export is removed and metadata reports its absence.
