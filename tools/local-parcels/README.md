# Local Midwest parcel tools

This directory preserves the reviewed local parcel worker and its review tools for an existing AEM installation. The runnable installation is `~/AEM/local`; the website build does not run these scripts. Publishing this code does not upload parcel archives or install datasets into the map.

The approved changes include:

- Load the Census `STATEFP` filter field alongside `GEOID`, and identify returned columns by name. This fixes the false zero-county inventory result.
- Preserve existing verified parcel archives while marking county reassignment for the first actual data update. That update acquires fresh inputs and avoids reusing normalization created without the corrected Census reference.
- Apply explicit review decisions only to their pinned state generations. Review rescans maximum-zoom parcel IDs, rejects any unexpected omissions or extra IDs, binds the decision and missing-ID list to the archive checksum, and retains the full normalized source cache.
- Keep ordinary builds strict. User-approved exceptions for specific existing archives are separate from the normal zero-missing-ID renderer check.

## Existing local installation

These are installation copies, intended to be placed together under `~/AEM/local`. They require the existing AEM paths, mount guard, Python/GDAL dependencies, renderer binaries and local service setup. Systemd resource settings and credentials are managed by that installation and are not changed by this source-code backup.

Review local changes before replacing installed files. From the repository root, the corresponding files are:

```text
tools/local-parcels/parcel-worker.py
tools/local-parcels/parcel-worker.sh
tools/local-parcels/parcel-review.py
tools/local-parcels/parcel-review.sh
tools/local-parcels/test_parcel_worker.py
tools/local-parcels/parcel-sources.json
tools/local-parcels/midwest-counties.json
tools/local-parcels/PARCEL_WORKER.md
```

Validate the installed copy without starting acquisition:

```bash
bash ~/AEM/local/parcel-worker.sh --check-config
bash ~/AEM/local/parcel-worker.sh --self-test
bash ~/AEM/local/parcel-worker.sh --status
```

Review commands in `PARCEL_WORKER.md` can change local dataset status and remove verified raw inputs. Run them only for the recorded user-approved decisions. The decision table contains exact generation IDs from the owner's existing installation; it does not authorize unrelated future data or other machines' candidates.

All acquisition, temporary files, tests and data builds belong on the UUID-mounted second SSD under `AEM/local/state/acquisition`. Archives, raw records, local decision reports, environment files, credentials and generated build files are not part of this repository directory.
