# Barkly Server Installer

Windows 10/11 installer and manager for a dedicated Forge Modded Minecraft servers Modpacks.

## Run

Double-click `RUN-BARKLY-SERVER-INSTALLER.bat`. The bootstrapper installs Python if missing,
creates a virtual environment, installs dependencies, and starts the interface.

Or launch from this directory in PowerShell:

```powershell
python bootstrap\bootstrap.py
```

For an existing virtual environment, launch directly from this directory with:

```powershell
.venv\Scripts\python.exe -m installer.main
```

## Browser download queue

The dashboard's download queue handles server-pack, CurseForge mod, and resource-pack downloads.
Direct HTTPS downloads show byte progress, retry transient network failures, and are validated in a
separate `.barkly-downloads` staging directory before installation. CurseForge jobs retain their
project/file IDs, expected filename, version, and trusted hash in the queue.

When Playwright and Chromium are available, the installer opens an isolated, visible Chromium
window for browser-assisted downloads. Use **Set up Browser** to install the configured Playwright
dependency and Chromium after confirming. If browser automation is unavailable, the default browser
opens instead and the selected Downloads folder is monitored. In either mode, complete downloads
must match the expected file and pass JAR/ZIP validation; temporary `.crdownload` and `.part` files
are ignored. If duplicate filenames are found, select the correct validated file.

The queue provides pause, resume, retry, and cancel controls. Server-pack fallback downloads tied
to a temporary installation are not retryable after that installation ends; restart the installation
to create a fresh safe staging area. Browser pages may require the user to click a download or
complete ordinary site interaction. The installer does not bypass authentication, CAPTCHA, or
download restrictions, and does not reuse saved browser credentials. Resource-pack URLs can be
entered in the Resource Packs dashboard; validated ZIPs go to the server's resource-pack library
without overwriting a different existing pack.

Direct HTTP downloads report byte percentages. Browser-managed and Downloads-folder transfers show
their waiting/working state until completion because those transfer APIs do not expose reliable
byte totals. Pausing or cancelling a browser transfer prevents validation/installation from
proceeding, but the browser may finish the transfer before that control takes effect.

## Required configuration

Enter the configured dedicated server pack download page in the interface. The installer opens
the default browser and monitors the selected Downloads folder for a new completed ZIP. It does
not attempt to retrieve the server pack itself or substitute a client modpack URL. If multiple ZIPs
finish downloading, select the correct archive in the prompt.

CurseForge exported server packs are inspected by their manifest and overrides directory even
when no startup script is included. The installer reads the Minecraft and Forge versions, downloads
required mod files through the CurseForge API, installs Forge into a staging directory, applies the
overrides, and validates the server launcher before replacing the target directory. Unresolved mod
downloads are reported and stop the installation; client-only exports are not treated as servers.

CurseForge mod downloads require a CurseForge API key. Set `CURSEFORGE_API_KEY` before starting
the installer, or enter the key when prompted. The installer can optionally store it in Windows
Credential Manager; it is not written to configuration or logs.

If the API does not provide a direct download URL, the installer opens the official file page
using the manifest's project and file IDs, explains which file is needed, and waits for a completed
download. Four known file IDs use verified official file-page
URLs; other projects use a configured verified file page or a project slug returned by the
CurseForge API. The installer does not guess slugs. Additional verified pages can be configured
under `curseforge_file_pages`, keyed as `"projectID:fileID"` and using the official
`https://www.curseforge.com/minecraft/mc-mods/<slug>/files/<fileID>` form. CurseForge's metadata
filename is canonical. A browser-generated UUID filename is accepted only when the file matches
an authoritative hash or file size; the JAR structure and supplied checksums are verified before
the canonical name is installed. A mismatch or unverifiable generated filename is reported and
left out of the server. Duplicate browser downloads require selection.

Administrators may provide individual official HTTPS download URLs in `config/user.json` or
`config/default.json` under `curseforge_file_urls`, keyed as `"projectID:fileID"`. For example,
the key `"79616:7092533"` refers only to that exact project/file pair. Only CurseForge or Forge
CDN hosts are accepted, and existing different files are never overwritten.

## Dedicated-server mod filtering

The installer classifies mods from explicit CurseForge side/category metadata, strong compatibility
statements in project descriptions or dependency metadata, and supported loader metadata inside
JARs. It also examines prebuilt pack JARs and override asset contents. It skips mods explicitly
marked client-only, resource packs, shader packs, and clearly client-scoped override files; it does
not exclude mods based on their names. Unknown mods are included by default with a warning. The
Compatibility workspace also offers `exclude` and `ask` policies. `ask` prompts for each unknown
manifest file, required dependency, or unknown JAR found in a prebuilt pack/override. Optional and
recommended dependencies remain excluded unless explicitly selected in the manifest.

Manual decisions (the local compatibility database) go in `mod_compatibility_overrides`. Manifest mods use `"projectID:fileID"` keys;
mods shipped directly in `overrides/mods/` use `"file:mods/relative-name.jar"` keys. Values may be
`"SERVER_REQUIRED"`, `"BOTH_SIDES"`, `"CLIENT_ONLY"`, `"UNKNOWN"`, `"include"`, or `"exclude"`.
The Compatibility tab exposes these overrides as one `projectID:fileID=POLICY` entry per line;
individual overrides do not change the global unknown policy.
For example:

```json
{
  "unknown_mod_policy": "include_with_warning",
  "mod_compatibility_overrides": {
    "12345:67890": "BOTH_SIDES",
    "file:mods/example-client-mod.jar": "exclude"
  }
}
```

The installer leaves the downloaded ZIP untouched and writes `mod_filter_report.json` into a
successfully installed server directory. The report separates manifest-selected mods installed,
required dependencies installed, unknown-compatibility mods installed, client-only and positively
incompatible files skipped, optional dependencies skipped, failed downloads, and unresolved required
dependencies. Each unknown entry includes its filename, CurseForge project/file IDs when available,
and the reason compatibility could not be established. Explicitly incompatible Minecraft/loader
files are rejected before downloading; unknown compatibility is never treated as proof of
incompatibility. Valid resource-pack ZIPs from CurseForge are stored separately from mods.
Unknown ZIPs are retained in a sibling `<server-name>-pending-assets` folder with a
`mod_filter_report.json`; unresolved required archives stop installation until reviewed. To
intentionally exclude a particular unresolved manifest entry, set its `"projectID:fileID"` key
to `"exclude"` in `mod_compatibility_overrides` and rerun the installation.

Required CurseForge file dependencies are resolved recursively for server-compatible mods.
Optional dependencies are reported but are not downloaded unless they also appear in the pack
manifest. Client-only mods do not pull their dependency chains into a dedicated server, and shared
dependencies are downloaded once. The report includes the CurseForge dependency graph and a
separate check of installed Forge `mods.toml` requirements. If that check finds a missing or
incompatible mod ID, the installer searches CurseForge for Minecraft/loader-compatible files,
selects one ranked release per candidate project, and verifies its JAR mod ID and version before
accepting it through the existing download queue. It does not download every release while trying
to identify a project. Validation then repeats recursively. Version mismatches are replaced only
when the mod can be safely replaced; a second distinct JAR for an already-installed mod ID is
rejected. The report records discovered, downloaded, already-installed, optional, and unresolved
dependencies, with candidate decisions logged for diagnosis. An unresolved mandatory dependency or
failed Forge metadata check prevents the install from being reported as ready.

Forge Jar-in-Jar libraries are read from `META-INF/jarjar/metadata.json`, including Maven
coordinates, the bundled artifact version, and its accepted version range. A nested JAR is treated
as an installed Forge mod only when its JarJar entry is declared and the nested archive actually
contains Forge mod metadata; ordinary library JARs are not invented as standalone mod IDs. Multiple
embedded copies of the same artifact may coexist only when at least one bundled version satisfies
all declared ranges. Incompatible JarJar ranges are reported as errors. Duplicate standalone Forge
mod IDs remain blocked, including standalone-versus-embedded collisions.

The installer checks Java's minimum runtime requirement and reports the recommended runtime when
the selected Java differs (for example, Java 17 is recommended for Minecraft 1.20.1). The optional
**Validate Forge startup after installation** setting launches the server temporarily, captures
Forge output, detects dependency/mod-loading failures even if Java exits with status 0, and stops a
successfully started validation server. Its status, exit code, and captured output are saved in
`startup_validation_report.json`. EULA acceptance is still explicitly confirmed in the installer;
startup validation does not accept it automatically.

## Resource-pack library and distribution

The dashboard accepts ZIP resource packs only. It validates `pack.mcmeta`, the `assets/`
directory, ZIP integrity, and archive paths; recognized shader packs and invalid archives are
rejected and logged. Valid original ZIPs are stored without extraction in the server's
`resource-pack-library` folder. This is a local library for management: Minecraft dedicated
servers do not load resource packs from that folder.

To offer a pack to players, host the ZIP at a publicly reachable HTTPS URL, select the pack in
the dashboard, enable distribution, enter the URL, and apply the setting. The installer writes
`resource-pack` and the ZIP's SHA-1 to `server.properties`, while preserving unrelated settings.
A local file path or a URL on a private/local host is not accepted. The installer cannot verify
that a public host serves the file successfully; hosting and public reachability remain the
administrator's responsibility. The dashboard can remove or explicitly replace library entries.

The supplied world download is configured in `config/default.json`. An existing world is retained
unless replacement is explicitly approved; replacement creates a timestamped backup first.

Before installation, the official Minecraft EULA page is opened and explicit acceptance is
required. Java is not installed automatically; if the compatible runtime is missing, the installer
shows the required Java version and the official Adoptium download page.

Namecheap Dynamic DNS credentials are stored with the operating-system credential store through
Python Keyring. They are not written to JSON or installer logs.

## Security and network behavior

- Downloaded ZIP archives are checked for path traversal.
- Existing files in the server directory are not overwritten by archive extraction.
- World replacement is blocked unless a backup succeeds.
- Minecraft EULA acceptance requires explicit confirmation.
- Firewall and UPnP changes are optional and require user confirmation.
- LAN and public addresses are displayed separately; UPnP mapping is not proof of public reachability.
- Possible double NAT / CGNAT is reported when the router address indicates it.
- No DMZ or unnecessary port rules are configured.

## Barkly Labs PAW-HC interface

The installer now groups its existing workflows into Overview, Compatibility, Activity & Reports, Resource Packs, and Settings workspaces. Unknown mod compatibility defaults to skip-and-report; this can be changed in the Compatibility workspace. See `DESIGN-PAW-HC.md` for the visual tokens and design rationale, and `BUILD-VERIFICATION.md` for the checks and known verification limits. Local `config/user.json` is generated by the application and is intentionally excluded from release archives.

For an end-to-end project overview and GUI walkthrough with an annotated screenshot, see [PROJECT-AND-GUI-GUIDE.md](PROJECT-AND-GUI-GUIDE.md).


### Dependency provider handling (build 2026.12.02.13)

The dependency resolver indexes manifest-selected standalone mods and Forge Jar-in-Jar libraries separately. Embedded providers are reused only when their Maven artifact identity and declared version ranges match the required dependency. Valid cached archives are retained when installation policy rejects them, and deterministic duplicate conflicts do not trigger a browser-download retry. See `REPAIR-DEPENDENCY-RESOLUTION.md`, `BOTARIUM-RESOLUTION-VERIFICATION.md`, and `DEPENDENCY-METADATA-DISCREPANCY.md` for current behavior and verification limits.


### CurseForge browser download filename handling (build 2026.12.02.13)

Some CurseForge browser downloads are saved as `<projectID>-<fileID>.jar` instead of the published mod filename. Barkly now recognizes this alternate name only for the exact requested project/file pair and only when trusted hash or file-size metadata is available. It still validates the JAR and installs it under the authoritative filename. Wrong IDs and unverified generated filenames remain rejected.


### Forge startup validation lifecycle (build 2026.12.02.14)

Startup validation uses `startup_validation_timeout_seconds` (default 600 seconds; configurable in `config/default.json` or the user's settings). A timeout while the process is still alive is reported as `startup_timeout_process_alive`; Barkly records its PID, current exit/process state, timeout and captured output, writes the complete stream to `startup_validation.log`, and deliberately does not terminate the process solely because the deadline elapsed. An eventual-exit sidecar records the final exit code after that retained process exits. A process that exits before the deadline is classified from its complete captured output and exit code. Fatal Forge/Minecraft initialization errors have a separate classification from dependency/mod-loading failures and unexpected process crashes.
