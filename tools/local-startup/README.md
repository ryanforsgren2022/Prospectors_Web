# Local AEM startup fixes

These are source copies of the approved startup repairs for the existing Linux Mint AEM installation. The website build does not run them.

- `env.sh` resolves its own symlink before locating the shared path configuration. Startup through `~/AEM/local` and the canonical installation therefore uses the same backend data paths.
- `UNLOCK_AEM.sh` uses the supported `udisksctl unlock --read-only` option. The previous `-r` option exited before asking for the archive passphrase.

## Existing installation

The installed files live in `~/AEM/infrastructure/deployment/local/`; the compatibility files in `~/AEM/local/` are symlinks to them. These scripts require the existing `infrastructure/configuration/paths.sh`, mount helper, services, toolchain, and encrypted archive. They are not a standalone installer. Keep that configuration and the existing symlinks when restoring these files.

Run the integration checks against the existing installation:

```bash
source ~/AEM/local/env.sh
python3 ~/AEM/src/Prospectors_Web/tools/local-startup/test_local_environment.py
bash ~/AEM/local/START_AEM.sh --no-browser
```

The tests first verify that the installed scripts match these source copies. They check both entry paths and simulate the read-only unlock command without unlocking a device. Test temporary files stay on the configured second SSD. The tests skip when the local installation or processing SSD is unavailable; a skip does not verify a working map.

The actual archive unlock still requires the owner's encryption passphrase, and the read-only bind mount may request the Linux password. Enter passwords only in the local terminal. No passwords, signing keys, runtime state, archive data, or production configuration are included here.

Local verification also checked the running map at `http://localhost:8780/map/`: all 168 registered archive paths resolved, sample claims/withdrawals/parcels/PLSS tile requests succeeded, enabled overlays remained visible through appearance/terrain/2D changes, and land management and claims rendered in a covered view.
