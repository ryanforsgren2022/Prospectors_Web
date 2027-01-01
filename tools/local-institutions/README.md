# Local Midwest Historic Institutions worker

Source copies of the reviewed worker installed under `~/AEM/local`. This folder is not run by the website build. Copy its files together into an existing AEM local installation, retaining the `systemd/` subdirectory, before using the commands in [the worker guide](institutions-worker.md). Review local changes before replacing installed files.

The worker acquires and builds historic psychiatric institutions/asylums and historic or abandoned jails/prisons for the twelve Midwest states. Current facilities require Ryan's explicit individual review; discovery candidates are separate from reviewed data. The included source discovery is not an exhaustive historical inventory.

The existing installation supplies the SSD mount/path configuration, Python dependencies, renderer binaries, local server and service setup. Source snapshots, downloaded records, review decisions, credentials, browser profiles and generated datasets remain on the second SSD and are not included here. Publishing this directory does not install the layer into the map or publish its data.

For local validation, use the installed files and the commands in the guide. The systemd unit runs one queue pass with a one-core, 2 GiB limit; it does not create a recurring schedule.
