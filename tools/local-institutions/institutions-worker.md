# Midwest Historic Institutions worker

Standalone local acquisition and offline builds, without Codex, AI APIs or tokens.
Scope: historic mental hospitals, asylums and psychiatric institutions, plus
abandoned or historic jails and prisons. All twelve Midwest states use the same
source and build contract. This worker does not install data into the map, change
production configuration, push GitHub or deploy.

## Identifiers and build contract

| Field | Value |
|---|---|
| Theme | `midwest` |
| Dataset / file slug | `historic-institutions` |
| Proposed discovery group | `historicInstitutions` |
| MVT source layer | `historic_institutions` |
| Reviewed feature types | `psychiatric_institution`, `asylum`, `jail`, `prison` |
| Stable source / record identifier | Wikidata Q ID / `wikidata:Q…` |
| Numeric MVT feature ID | Numeric part of that Q ID, unchanged across builds |
| Geometry / coordinates | Source point, WGS84 longitude/latitude; never a guessed geocode |
| Format / zooms | Vector MBTiles, z6–16, full detail 14 |
| Rendering | One thread; drop rate 1; no feature/tile limits; no clustering or simplification |
| Retention | Native entity JSON, original coordinates, all source claims and references retained |
| Verification | SQLite integrity, all payloads decoded, layer and zoom checks, exact maximum-zoom ID accounting |

The group is a dataset identifier reserved for later map integration. The live map
does not yet discover this group. Client display thresholds, label rules and icons
have not been changed by this worker.

Configuration: `~/AEM/local/institutions-sources.json`. The twelve states are IA,
IL, IN, KS, MI, MN, MO, ND, NE, OH, SD and WI. Source queries use state names and
state FIPS codes from this file; all build rules remain uniform.

## Storage and dependencies

Raw inputs, temporary files, retained build generations, review files, test fixtures
and source receipts are under:

`/media/ryan/659a5ffc-7124-4da1-b7ab-873c8e97c14c/AEM/local/state/acquisition/historic-institutions/`

The dataset is **Historic Institutions**, with real exported files at:

`/media/ryan/659a5ffc-7124-4da1-b7ab-873c8e97c14c/AEM/historic-institutions/<state>/tiles/<state>-historic-institutions.mbtiles`

Each of the twelve state directories has a `<state>-historic-institutions.layer.json`
identity contract. Tile directories and exported files are actual directories and
regular file copies, not canonical symlink aliases. Exports use the same names in
all twelve states; unreviewed files append `-candidates`. Embedded MBTiles `name`
is `Historic Institutions`, with `aem_dataset=historic-institutions`,
`aem_theme=midwest`, and the matching `aem_state`. MVT source-layer remains
`historic_institutions`. Verified exports have a named manifest and checksums.
Prior exports are retained under the state's `history/` directory.

The worker checks the mounted UUID, write access and actual filesystem before
processing. It pauses below 25 GB free and emits a warning below 15 GB. An absent
drive never falls back to the main SSD. Temporary paths are set to `tmp/` on the
second SSD. The Python guard handles findmnt's separate autofs and real-filesystem
rows rather than comparing their combined output with one UUID.

Python 3.12, Shapely and the MVT protobuf decoder are already installed in
`~/AEM/local/python`. Tippecanoe is the existing `~/AEM/local/bin/tippecanoe`.
No additional dependency download or package installation is needed.

## Sources and coverage limits

The initial discovery adapter traverses bounded English Wikipedia facility
categories for psychiatric hospitals, former hospitals, prisons, former prisons
and jails. It follows relevant facility subcategories, including historic jails,
and skips person-related subcategories. It requests category membership and
Wikidata item identifiers only, not article text, photos or patient/inmate records.
Discovery metadata has Wikipedia's CC BY-SA provenance recorded in the source
receipts; the normalized structured data comes from Wikidata's CC0 entity records.

Each source request and unmodified JSON response is retained with its SHA-256,
parameters, acquisition time and response headers. Full Wikidata entity revisions,
aliases, claims and reference URLs are retained. Census TIGERweb state polygons
are acquired to verify geographic attribution, not to create a new boundary layer.
Coordinates outside the state, ambiguous/missing coordinates, unconfirmed general
hospital matches and noninstitution entities are held rather than guessed or dropped.
Pages without Wikidata IDs remain in the discovery `leads.json` as unresolved.

The facility ID inventory is acquired again and compared before a snapshot is
accepted. Requests are sequential and paced, with bounded timeouts/retries,
continuation checks and no silent truncation. Snapshots are not transactional:
entity revision IDs and source responses document what was actually retrieved.

This is a candidate-discovery source, **not an exhaustive inventory** of every
historic institution or proof of complete statewide coverage. Official historical
and preservation records are needed during review and to identify missing sites.
Additional known items can be added explicitly to `sources.wikidata.additional_items`
as `{ "qid": "Q…", "family": "psychiatric_institution" }` or
`{ "qid": "Q…", "family": "correctional_institution" }`, grouped by state;
changing source configuration requires a fresh acquisition snapshot.

The SPARQL discovery adapter remains available through explicit configuration,
but is not the default: the first live query-service pilot encountered timeouts
and HTTP errors. There is no silent source substitution in an active snapshot.

## Run without this chat

Acquire and build the twelve-state queue, retaining verified snapshots:

```bash
bash ~/AEM/local/institutions-worker.sh run
```

Other operations:

```bash
bash ~/AEM/local/institutions-worker.sh status
bash ~/AEM/local/institutions-worker.sh migrate-layout
bash ~/AEM/local/institutions-worker.sh acquire --state ia
bash ~/AEM/local/institutions-worker.sh build --state ia
bash ~/AEM/local/institutions-worker.sh verify --state ia
bash ~/AEM/local/institutions-worker.sh run --state ia --refresh
```

`acquire` and `run` require internet; `build` and `verify` never make a network
request. AEM's `state/offline` marker blocks acquisition but permits retained-data
rebuilds. Completed snapshots are reused until `--refresh` is requested. Failed
requests resume from receipt-verified retained pages in the pending snapshot;
failed checksum/inventory consistency checks preserve evidence and require a new
snapshot. `--refresh` retains all older sources and builds.

`touch <worker-root>/pause` pauses at the next checkpoint; remove that file before
resuming. SIGTERM/SIGINT also stop safely, and a renderer child is stopped with its
process group. One lock prevents concurrent writers. A failed or interrupted build
never replaces the previous verified `current` generation. No raw data is deleted.

## Explicit reviews, including current facilities

Each state build produces `builds/<state>/current/review.html`. Open that local
file in a browser; it works without internet except for external evidence links.
It shows names, source descriptions, coordinates, source revisions, historical
facts and held issues. Decisions are not submitted by the page: it generates a
quoted local command to execute after Ryan makes the decision.

All inclusions require an individual review by Ryan, compatible feature type,
historical evidence URL, review note and known site status. **Current facilities
also require an explicit per-record `--allow-current` decision.** The checkbox in
the review page starts unchecked. Unknown status blocks inclusion. A founding
date, closure, heritage value or category match never automatically approves a
facility. There is no arbitrary historical age cutoff. A dissolution/demolition
date is retained under its original meaning and is not assumed to mean closure
or abandonment. A still-operating historically significant site must be reviewed
as `current`, not mislabeled closed.

Reviews are bound to the exact displayed record fingerprint. The command requires
`--record-sha256`; a changed record is rejected before a decision is saved. Source
changes invalidate earlier reviews. Superseded decisions are retained in
`reviews/history/`. Exclusions also need a note. Geometry/identity issues must be
resolved in the source, followed by reacquisition; there is no force-inclusion flag.

After running a generated review command, run `build --state <state>` to produce a
new generation. This data-review decision is separate from approval to publish.
The worker never invents or supplies Ryan's approval on real records.

## Outputs and validation

For each state, `sources/<state>/current` points to the complete verified snapshot.
`builds/<state>/current` points to an immutable verified build containing:

- `ledger.json`: every acquired entity and its mapped, held, reviewed or excluded status.
- `candidates.geojson` and `<state>-historic-institutions-candidates.mbtiles`: unreviewed
  drawable discovery matches, kept separate from the reviewed layer.
- `reviewed.geojson` and `<state>-historic-institutions.mbtiles`: explicitly included
  institutions only. When none are approved, GeoJSON is empty and **no reviewed
  MBTiles archive is fabricated**.
- `review.html`, the review snapshot, source/build configuration and render logs.
- `manifest.json`: identifiers, exact inputs and code/template fingerprints, source
  record accounting, checksums, tile validation and the coverage limitation.

Zero source records are recorded honestly; an empty source is not proof that a
state has no institutions. A failed request is never accepted as an empty source.
Maximum-zoom IDs must match the exact input set with zero unexplained omissions or
extras. Prior parcel-worker gap exceptions do not apply to institutions.

## Local systemd worker

The supplied unit limits this worker and its children to one CPU core and 2 GiB RAM.
It runs one queue pass without a recurring timer or a boot-time download schedule:

```bash
systemctl --user link ~/AEM/local/systemd/aem-institutions.service
systemctl --user start --no-block aem-institutions.service
systemctl --user status aem-institutions.service
journalctl --user -u aem-institutions.service -n 40 --no-pager
systemctl --user stop aem-institutions.service
```

There is no automatic deployment or retry loop hiding a failed queue pass.
`status` files remain on the second SSD after service exit.

## Verification commands

```bash
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=~/AEM/local/python \
  /usr/bin/python3 ~/AEM/local/test_institutions_worker.py
bash ~/AEM/local/institutions-worker.sh verify
/home/ryan/AEM/runtime/node_modules/.bin/node \
  ~/AEM/local/test_institutions_browser.mjs
```

Tests use fixtures on the second SSD, actual Tippecanoe output and the installed
MVT decoder. They cover current-facility gating, stale review rejection, invalid
coordinates, out-of-scope entities, safe category pagination, source tampering,
offline rebuilds, exact IDs and preservation of a previous generation after failure.
Browser verification of generated candidates on the local map is separate from
installing this layer into the application's menu or discovery catalog.

## Initial local verification, January 1, 2027

All 14 behavioral tests passed. Iowa's first source pass retained 32 entities:
29 drawable unreviewed candidates and three held records (two missing coordinates
and one out-of-scope general hospital). No real record has an inclusion decision.
The browser test displayed all 32 review records, verified the unchecked current
facility gate and record-fingerprint requirement, and rendered all 29 candidate
IDs in an isolated test canvas on `http://localhost:8780/midwest/`. This used the
existing map library and generated MBTiles, with test-only tile routes; it did not
install a new menu control or modify the application's production data catalog.
No review commands generated by the browser test were executed.

The browser test uses disposable local map/data signatures without creating an
account or a platform session, so the page's separate account-session requests
return HTTP 401 during the test. This does not verify a normal signed-in account
flow. Initial smoke checks also exposed a system Node 18 / Playwright mismatch
and missing gzip decoding in the test route; the supplied test uses the installed
Node 24 runtime and decodes tile responses correctly. The final smoke test passed.

The installed `aem-institutions.service` is running the twelve-state acquisition
queue. Per-state status and current manifests, rather than this initial note,
are the authoritative record of later queue completion or failures. The worker
is local-only and has not been pushed or deployed.

## Naming correction, January 1, 2027

Version 1.1.0 applies the Historic Institutions identity to physical exports and
embedded metadata for every Midwest state. `migrate-layout` is an offline local
worker operation: it physically renames the old processing workspace, retains a
legacy compatibility path for historical receipts, rebuilds verified retained
snapshots, and exports actual files into the layer/state/tiles structure above.
It preserves existing source bytes, review rules and old build generations.
It does not reacquire missing sources, approve facilities, push GitHub or deploy.
The compatibility path is not the dataset location; the new exported dataset
files and directories are real and contain no worker component in their names.
States without a verified source snapshot retain empty tile directories and their
common identity contract; no missing dataset is fabricated.

The updated suite has 17 tests, including every state's identity contract, real
export files, embedded metadata validation, physical workspace migration, byte
preservation and the current-facility approval gate. The naming correction needs
fresh approval before its revised code is pushed.
