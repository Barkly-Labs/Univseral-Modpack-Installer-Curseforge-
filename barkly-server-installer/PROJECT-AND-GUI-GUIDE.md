# Barkly Server Installer: Project and GUI Guide

This guide describes the Windows desktop installer in this repository, its main workflow, and the five workspaces in its interface. The instructions follow the current implementation in `installer/main.py` and the backend modules under `installer/`.

## Project overview

Barkly Server Installer prepares a dedicated Minecraft server from a server-pack archive. It handles pack discovery and validation, Forge/NeoForge setup, mod compatibility decisions, dependency resolution, downloads, override assembly, optional world/resource-pack handling, and a required server startup validation before reporting a build as ready.

The installer is a Python desktop application built with Tkinter. `RUN-BARKLY-SERVER-INSTALLER.bat` starts `bootstrap/bootstrap.py`; the bootstrapper prepares the Python environment and launches `installer.main`. The GUI calls into the backend modules rather than performing installation work directly.

| Area | Main implementation |
| --- | --- |
| Desktop UI and user actions | `installer/main.py` |
| Pack inspection, mod filtering, dependency resolution, and assembly | `installer/server_installer.py`, `installer/loader_support.py`, `installer/mod_inspection.py` |
| Download queue and browser-assisted downloads | `installer/download_manager.py`, `installer/browser_download.py`, `installer/browser_metadata.py` |
| Resource pack validation and library | `installer/resource_pack_manager.py` |
| Server lifecycle and startup validation | `installer/server_controller.py`, `installer/java_manager.py` |
| Router, Dynamic DNS, and world helpers | `installer/upnp_manager.py`, `installer/namecheap_ddns.py`, `installer/world_manager.py` |
| Defaults and local preferences | `config/default.json`, generated `config/user.json` |

User preferences and server-pack URLs are stored locally in `config/user.json`. CurseForge API keys are not written to that file or to application logs; use the configured environment variable or the installer’s key prompt. The user is responsible for agreeing to the Minecraft EULA before accepting it for a server.

## Starting the application

From the project folder, double-click `RUN-BARKLY-SERVER-INSTALLER.bat`. If Python setup is already complete, the equivalent command is:

```powershell
.venv\Scripts\python.exe -m installer.main
```

The app opens on **Overview**. It loads saved preferences from `config/user.json` when present and otherwise uses defaults. Review the destination paths before starting a build, especially if this copy of the project has been moved to another PC.

## Overview and first build

![The running Barkly Server Installer Overview screen. Numbered arrows identify the main controls.](docs/assets/overview-annotated.png)

The screenshot was captured from the running desktop application. The two local paths were replaced with neutral examples in the image so that the guide does not publish machine-specific folders. The tab contents described below are taken from the current UI implementation; the desktop helper could capture the main screen but could not switch tabs because Windows marked the installer process as higher integrity.

1. **Server pack download page** — enter the dedicated server pack page. The installer opens the default browser and monitors the selected Downloads folder for the completed archive. It does not substitute a client pack URL or silently fetch a different pack.
2. **Downloads folder and Server installation folder** — set where the archive is collected and where the server files will be built. Use **Browse** to choose a folder. Keep the server installation folder separate from the project source folder.
3. **Memory, Player limit, Server message** — choose the maximum heap in MB, maximum players, and the server MOTD. The memory value must be at least 512 MB and the player count at least one.
4. **Prepare server** — starts pack inspection and installation after required prompts and validations. **Cancel active download** cancels the active transfer when possible. Download jobs can also be managed from Activity & Reports.
5. **Installation stages and status** — follow Manifest, Compatibility, Dependencies, Downloads, Assembly, Validation, and Ready. A build is not marked READY until its server startup validation reaches a successful state. A validation timeout or incomplete result remains pending or failed rather than being treated as success.

### Typical preparation flow

1. Enter the official dedicated-server pack page and choose Downloads and Server installation folders.
2. Set memory, player limit, and MOTD.
3. Review the Compatibility policy. Unknown mods default to exclude in the current interface and are reported for review.
4. Select **Prepare server**. Confirm any user-facing prompts, including the CurseForge API key prompt if the API requires it. Do not enter the key into this Markdown guide or a log.
5. When the browser opens, complete normal site interaction and download the requested server archive. If multiple matching archives are present, choose the intended one in the installer prompt.
6. Follow the stage indicators and Activity & Reports log. Review any unresolved required files or compatibility blockers.
7. Wait for startup validation to complete. A server that starts slowly may still succeed; read the final status and captured startup log rather than judging by the progress animation alone.

CurseForge exports are read from the manifest and overrides. Required files are resolved against the target Minecraft and loader versions. Optional and recommended dependencies are not installed automatically. Client-only mods and unknown files excluded by policy are reported. Forge/NeoForge may supply dependency relationships for files already validated by the loader; embedded/tool relationships are not treated as missing required mods.

## Compatibility

This workspace controls server-side mod decisions. The current rules shown in the interface are:

- **Client-only:** skip before downloading.
- **Server-compatible** and **Both sides:** install when selected by the pack or required dependency graph.
- **Optional / recommended dependencies:** do not add automatically.
- **Unknown compatibility:** defaults to **Exclude until compatibility is verified**. Unknown files are reported. A required dependency whose side remains unknown stays unresolved until reviewed.

Barkly checks exact archive metadata first, then exact CurseForge file evidence and reviewed exact-file records. Client API class references are diagnostic evidence, not proof by themselves. The **Advanced: manual compatibility overrides** section is optional. Use entries in `projectID:fileID=POLICY` format only after checking that exact file. Confirmed client-only files cannot be overridden into a server install. Explicit client-only exclusions are also available for administrator-verified exceptions.

Select **Save compatibility preference** to persist changes. The normal installation flow does not require a hand-maintained client-only list.

## Activity & Reports

This workspace contains the download queue and installer log/live server console.

The queue displays file, source, CurseForge identity, status, progress, validation result, destination, and error. Select a row before using **Pause**, **Resume**, **Retry**, or **Cancel**. Direct HTTPS downloads can show byte percentages; browser-managed transfers may show a waiting/working state because they do not expose reliable byte totals.

**Set up Browser** installs the configured Playwright dependency and Chromium after a confirmation prompt. If browser automation is unavailable, the system browser and Downloads-folder monitoring are used. The app does not bypass authentication or CAPTCHA. Completed downloads are checked before installation; partial `.part` and `.crdownload` files are ignored.

Use the log to diagnose the current stage, compatibility decisions, validation messages, and startup output. Keep the complete startup validation log alongside its JSON report when reporting a startup problem.

## Resource Packs

This workspace manages a local library of validated resource-pack ZIP files. It can list ZIP validity, shader status, file size, SHA-1, and distribution state. Use **Add ZIP**, **Replace selected**, **Remove selected**, and **Refresh** to manage entries. A shader pack is excluded from server distribution.

The library itself is not served to players by the Minecraft server. For distribution, enable **Enable server resource-pack distribution**, provide a public HTTPS URL, and apply the selected pack’s configuration. **Download ZIP** can fetch a pack from a URL into the library after validation. Keep a reachable public HTTPS URL available to players.

## Settings

Settings groups optional network and server controls:

- **Validate server startup after installation** is required for the installer to report READY. The checkbox is disabled because the check cannot be turned off in the current UI.
- **Network and Dynamic DNS** configures a Namecheap hostname/domain, password, update interval, background updates, and a test/update action. Router port mapping is only changed after confirmation. LAN and public addresses are different.
- **Server controls** provides **Start server**, **Stop**, and **Restart** for the configured installation folder.

Treat the Dynamic DNS password as a secret. Enter it only in the password field; avoid putting it into screenshots or reports. UPnP or firewall changes can affect network exposure; read prompts before confirming them.

## Preferences, logs, and troubleshooting

The application stores user preferences in `config/user.json`; generated logs are under the configured logs location. Do not share these files without checking them for local paths, hostnames, and other private details.

If a download is missing, check the queue’s status and error columns, confirm the selected Downloads folder, and make sure the browser finished the download. If compatibility blocks a file, review the exact project/file pair and evidence before adding an override. If startup validation times out, inspect whether the process remained alive and whether the log eventually recorded the server-ready message. A slow first startup can take several minutes while Forge and mods initialize.

For the current verified project checks and implementation notes, see [README.md](README.md), [BUILD-VERIFICATION.md](BUILD-VERIFICATION.md), and [COMPATIBILITY-REPORT.md](COMPATIBILITY-REPORT.md).
