# Processing methodology

## Scope and observation unit

Each service record describes a social service offered by an equipment
(facility). Equipment identifiers can repeat across different service types.
The workflow accepts all available categories or any exact-label subset
configured in notebook 02. It does not assume a predefined category list.

An equipment is not necessarily an institution. Record counts, distinct
equipment counts, and owning-institution counts answer different questions.
An input collection does not establish complete national coverage or a
representative sample.

## Reproducibility

Machine-specific data paths come from root config.toml. All input and output
data remain under the configured external root. Root .env supplies credentials
to notebooks when needed, without embedding them in code or datasets.

The selected service table is saved once and used for both geocoding and
export. Category counts and spatial coverage in the metadata describe the
actual configured selection.

## Cleaning

Source labels are standardized to English. Surrounding whitespace is removed,
and empty strings become missing values. Capacity and user counts must be
non-negative integers. Invalid non-missing values receive quality flags.
Missing counts are not imputed as zero.

Dates use YYYY-MM-DD. Invalid non-missing dates receive a flag. Cleaning
preserves rows, including exact duplicates. Duplicate removal requires a
documented decision about the observation unit.

## Equipment addresses

Address preparation requires one consistent address per equipment identifier.
Conflicts trigger an explicit error rather than an arbitrary selection.

When optional workbook mode is used, its configured address worksheet is the
canonical address source. It is filtered to selected equipment, and coverage
is checked before geocoding. Otherwise addresses come from the service table.

## Source URLs

Equipment IDs are extracted from the source URL query parameter. A valid
mapping requires an absolute Carta Social URL with exactly one positive
equipment ID. Existing IDs are validated against the embedded parameter.
Malformed, ambiguous, or conflicting mappings raise errors.

The structured URL index remains separate from service records. Collection
snapshots preserve the actual request URL, including equipment without listed
services. Both CSV exports can be rebuilt from a chosen snapshot, either from
the stored JSON or by re-parsing the stored HTML with the current parser.

## Geocoding

By default, cache reuse requires both equipment ID and normalized address to
match. Normalization changes only case and whitespace for comparison. A
different address is not assigned a cached coordinate silently.

The optional `match_on = "id"` mode also reuses a located result of the same
equipment ID when the address text changed, e.g. coordinates from an earlier
collection, so only equipment without coordinates reaches the provider.
Column cache_match records whether a coordinate came from an ID and address
match or an ID-only match. ID-only coordinates belong to the earlier address
and are checked by the municipality validation below; when one fails, the
equipment is geocoded again with its current address (within the request
budget), and only a new point replaces it.

| Status | Interpretation |
| --- | --- |
| ok | Coordinates are available; accuracy is not certified |
| pending | No matching result and no new result available within the chosen request budget |
| missing_address | No usable street address |
| not_found | The selected provider returned no match |
| error | The query or response handling failed |

Coordinates without precision metadata are marked unknown. New Google
results retain location_type when available. There is no automatic postal
centroid substitution or paid-provider fallback.

Latitude and longitude are checked against global bounds. This is a numeric
check, not proof of correct facility location.

## Portal map coordinates

Optionally, collection also requests each stored equipment's "Ver no mapa"
page and keeps the marker position the portal shows. Pages without a map are
recorded as no_coordinates. A marker outside latitude/longitude bounds, usually
a coordinate typed without its decimal point, is recorded as
invalid_coordinates with the raw value; it is not corrected or retried, and
the equipment is geocoded like one without a map. These coordinates cost no geocoding requests,
but they are not certified: some markers lie far from the declared address.
With validation enabled, only portal points inside the declared municipality
are used, either as a fallback (after an ID and address match, before
ID-only reuse and any provider request) or in preference to cached
coordinates. They carry provider cartasocial.

## Municipality validation and manual review

Each located point must fall inside the municipality declared by the
facility's postal code. The CTT postal-code table assigns a municipality to
the full postal code; when the source gives only four digits, the CP4 is
used. CAOP polygons determine the municipality containing the point.

| validation | Rule |
| --- | --- |
| valid | Point inside the municipality of the full postal code, or of a CP4 belonging to a single municipality |
| review | Point outside the declared municipality, unknown postal code, CP4 shared by several municipalities, or point outside mainland CAOP |
| accepted, corrected, rejected | Decision recorded by a reviewer |
| no_point | No coordinates |

Doubtful cases are written to a review workbook with the distance to the
declared municipality. A reviewer accepts the point, corrects it with
manual coordinates, or rejects it. Decisions are keyed by equipment and
reviewed point, so they persist across runs and lapse when the point
changes. Inside the declared municipality does not prove the exact building;
sample inspection remains advisable.

## Geographic export

The join from service records to coordinates is many-to-one. Duplicate
coordinate IDs are rejected to prevent multiplication of records. A left join
retains every selected service in the complete table.

No service record is excluded. Each receives point_valid (1 when its point
was validated or accepted/corrected in review, 0 otherwise) and, for 0, a
point_issue: no_coordinate_record, not_geocoded, missing_address, not_found,
geocoding_error, invalid_coordinates, awaiting_review:<reason>, or
rejected_in_review. The CSV and the GeoPackage hold the same records; in the
GeoPackage, records with point_valid 0 have an empty geometry. The metadata
counts them by issue and service type. EPSG:4326 expresses
longitude and latitude in degrees, with longitude as x and latitude as y.
Services at the same equipment overlap on the map.

Unresolved records can be spatially uneven. Assess their distribution and
location quality before drawing territorial conclusions.

## Request management

Collection uses bounded retries and a configurable request delay. Each run
writes to its own versioned snapshot, so repeated collections remain
comparable rather than overwriting one another. Within a snapshot, existing
results are reused and failed requests can be retried by resuming it.
Explicit source unavailability is distinguished from unexpected pages.
Pages stating that the information is available from the Social Security
services are recorded as restricted: the equipment exists but its details
are not public. Like unavailable IDs, they are final and are not retried, so
a snapshot can be complete while containing restricted IDs.

Geocoding has a request budget and incremental caching. Credentials are
read from .env when needed and are not persisted in results. HTTP errors
from geocoding are stored as statuses rather than messages that could expose
credentials.

Provider terms, rate limits, and attribution requirements apply. Accessibility
matrices are outside this workflow's scope.
