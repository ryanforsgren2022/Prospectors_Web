# AEM mobile repository migration

## Repository ownership

| Repository | Responsibility |
| --- | --- |
| `Hub_Web` | Existing web hub, authentication, session and profile APIs. Production website remains on its existing branch. |
| `American_Exploration_Maps_Core` | Shared mobile shell, module catalog, web asset assembly and application version. |
| `American_Exploration_Maps_iOS` | Private iOS native project and independent macOS build pipeline. |
| `American_Exploration_Maps_Android` | Private Android native project and independent APK pipeline. |
| `Prospectors_Web` | Prospectors exploration module, existing map APIs/data, web production, and preserved mobile development history. |

Core pins Prospectors as its first exploration module through a Git submodule. Both platform repositories pin Core through Git submodules. Future modules register in Core's `modules.json` and can be included in both applications without creating a separate downloadable app. Platform builds consume one pinned Core version and its catalog. Native dependencies remain in their platform repositories.

## Preserved work

The `mobile-app` branch remains intact with the original Capacitor Android and iOS projects, build changes, successful iOS Simulator run, and screenshot at `QA-Portfolio/evidence/ios-simulator-launch.png`. Each new private native repository began from a `git subtree split` of its corresponding native directory, preserving native project history. The original repositories and branches were not deleted. The old Prospectors iOS workflow was removed from the current branch so it no longer runs the superseded packaging pipeline; its history remains available.

## Infrastructure and release boundary

AEM Hub continues to own account and profile services. Prospectors continues to own map APIs, data, and geographic archives. No backend service was copied into the Core build. No production domain, deployment, or updater configuration was changed. The Hub architecture note is on a separate branch and does not alter the production website.

The current Core shell packages the Prospectors map assets and links to the existing AEM Hub account page. Native authentication, browser-origin API calls, module navigation, and complete map functionality still require interactive testing. The new app identity `com.americanexplorationmaps.app` is proposed and must be confirmed before Apple or Google store registration. The iOS build is unsigned; the Android build is a debug build. Store signing and distribution remain separate work.

Private Core checkout in each CI pipeline uses a read-only deploy key stored as a repository secret. The Core-to-Prospectors submodule is public. The deploy key does not grant write access to Core.

## Hub repository naming correction

The existing private GitHub repository was renamed from `American_Exploration_Maps_Hub` through `AEM_Hub_Web` to `Hub_Web`. GitHub repository ID `1458270827`, `main` and `mobile-architecture` branches, and permissions were preserved. The existing Vercel project `american-exploration-maps-hub` (`prj_GhuManW4S2Az1XtuKD9GGXBmsHRR`) was reconnected to the renamed repository while retaining its project ID and `main` production branch. The production domain remained operational. The later web and legacy renames are listed below.

## Repository names after second correction

The current repositories are `Hub_Web`, `American_Exploration_Maps_Core`, `American_Exploration_Maps_iOS`, `American_Exploration_Maps_Android`, and `Prospectors_Web`. The older private repositories were renamed to `Prospectors_Legacy`, `Prospectors_Placeholder`, and `Empty_Backup_20261023`. These were in-place GitHub renames, preserving repository IDs and history. Vercel's existing Hub and Prospectors projects were reconnected to the renamed GitHub URLs with their production branches unchanged. Core and both platform repositories were updated to point to the renamed Prospectors source.
