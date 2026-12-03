BARKLY CHEM LAB - ONE-RUN SERVER BUILDER

RUN THIS FILE: RUN-BARKLY-SERVER-BUILDER.bat

Extract the entire ZIP, then double-click that one BAT file. It starts the
online client-ZIP workflow, then calls the bundled PowerShell server builder.
You do not run the component scripts separately and do not manually upload a
mod list. CurseForge browser authentication or selecting a downloaded archive/JAR
may still be required if automated downloads are blocked.
The builder optionally offers a hidden CurseForge API-key prompt for API/CDN-assisted downloads.

IMPORTANT IMPLEMENTATION LIMITATIONS
This package is not yet a verified production-ready end-to-end extractor. The
current underlying classifier does not implement automatic discovery/download
of missing libraries, and the online downloader's browser fallback can rely on
modlist ordering. A Forge startup probe is requested, but it has not been run
in this packaging environment. Do not treat a generated pack as ready unless
all unresolved items are cleared and the startup probe passes on Windows.

Barkly Chem Lab — Automatic Server Pack Builder

This package includes:
- Barkly-Server-Pack-Builder/ — reusable automatic server pack generator
- Barkly-Chem-Lab-Windows-Server-Deployment/ — existing browser-assisted Windows deployment package

The original client/deployment source archive is preserved inside the package contents and is not modified by the builder.
