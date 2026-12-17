# Midwest expansion baseline

The Midwest subscription uses `map_entitlements.map_slug = 'prospectors-midwest'`. The existing Western map retains `prospectors`. The standard twelve states are Illinois, Indiana, Iowa, Kansas, Michigan, Minnesota, Missouri, Nebraska, North Dakota, Ohio, South Dakota, and Wisconsin. Their codes are defined in `lib/map-access.js`.

Requests under `/midwest` require a signed cookie scoped to `prospectors-midwest`. Authorization requires an active Midwest entitlement. Western Prospectors stays available to every signed-in account. A Western map cookie does not authorize Midwest routes, and a Midwest map cookie does not authorize Western routes.

This is an access foundation, not a Midwest map release. The Midwest page and state data are not yet present. The tile and discovery origins now check the signed data cookie at Cloudflare's edge, with a second check on the VM. Before Midwest search indexes are published, restrict searches without an explicit state and location research results to the caller's allowed states.

## Shared map overlays

State boundaries and roads must render in Satellite, 3D terrain, and 2D for every supported Western and Midwest state. Theme controls may change imagery, hillshade, pitch, and terrain, but must keep the same road and boundary sources, style layers, zoom thresholds, and visibility rules. Use the shared state loader and shared road presentation path; do not add state-specific rendering exceptions. Keep the road visibility control effective in every theme. Add a regression check before each release that all 23 supported states appear in discovery with a boundary dataset and the appropriate road coverage, and that switching among the three themes leaves both overlays visible when roads are enabled.

The current Western roads archive and low-zoom overview cover only the eleven Western states. The live data directory has no Midwest archives yet, so the Midwest portion of this requirement cannot be marked complete until those sources are built and served behind the Midwest entitlement.

## Dataset access boundary

Sign-in is mandatory before any dataset permission is established. Every signed-in account retains Western Prospectors access. Roads and state boundaries are shared across signed-in mapping/navigation, Western, and Midwest accounts. Midwest detail datasets require the Midwest entitlement, currently assigned only to the owner's `forsgrenr@icloud.com` account. Anonymous requests must receive no dataset bytes or discovery results, regardless of the map page's access rules.

The mapping/navigation entitlement slug is `mapping-navigation`; the shared policy and 23-state coverage are defined in `lib/dataset-access.js`. The production VM and Cloudflare gate code implement the same signed-in and regional rules.

The access check protects dataset bytes and discovery responses, not just HTML and JavaScript. Before the gate was deployed on 2026-12-16, unauthenticated requests returned HTTP 206 for the Western roads PMTiles archive and HTTP 200 for state discovery and an Arizona boundary tile. After deployment, those requests return HTTP 401 at the edge. A direct VM request without a cookie also returns HTTP 401.

The release gate covers `data.americanexplorationmaps.com/prospectors/` PMTiles objects, all routes on `tiles.americanexplorationmaps.com`, and the bundled Western low-zoom overview tiles. The map receives a signed, 12-hour data cookie after server-side sign-in verification. The edge and VM check that cookie before returning data, with Midwest detail restricted to the owner's entitlement. Responses use private, non-stored cache headers. Explicit Midwest search requests without the entitlement return HTTP 403. No Midwest data archives are published yet.

Midwest boundary archives are stored under the VM's shared tree at `data/shared/state-boundaries/{state}-boundary.mbtiles`; their internal vector layer is `AEM_State_Boundries`. Discovery keeps each state's extent and points its boundary source to the gated VM tile endpoint. The old per-state copies were removed after checksum comparison. The western roads archive is stored only at the shared R2 key `shared/roads/western-roads-z4-filtered-20261030.pmtiles`, and the app requests that shared URL. The old Prospectors-prefixed object was deleted after the shared copy was verified; build logs and local build artifacts were retained.

The route planning graph is exposed through `data/shared/routing/routes.sqlite` as a symlink to the existing 26 GB graph, avoiding a second copy. Route planning APIs remain behind the signed-in tile-service gate. Recorded trips remain per-device browser storage; they are personal recordings rather than shared map datasets. The access policy requires a signed-in cookie for roads and boundaries, while Midwest parcels, claims, PLSS, and other detail require `prospectors-midwest`.

The old `aem-live-tiles` Worker had a public `workers.dev` Arizona parcel route. Its `workers.dev` and preview URLs were disabled on 2026-12-16; an anonymous parcel request then returned HTTP 404. The owner checked the `american-exploration-maps-data` R2 bucket in Cloudflare on 2026-12-16 and reported that its separate `r2.dev` Public Development URL was already disabled. The `data.americanexplorationmaps.com` custom domain remained Active and Enabled. No R2 settings were changed.

The production app and both data gates must verify `DATA_ACCESS_SECRET` with the same key bytes. Load the Vercel production variable from the VM signing configuration through protected input. Apply the variable with the next Git-triggered production deployment. Verify signed state discovery and a road byte-range request before closing the incident.
