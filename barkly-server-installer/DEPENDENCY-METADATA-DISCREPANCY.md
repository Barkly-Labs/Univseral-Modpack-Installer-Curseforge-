# Dependency Metadata Discrepancy — Ad Astra: Giselle Addon

## Target artifact

- CurseForge project: `714958` — Ad Astra: Giselle Addon
- Exact selected file: `9106214`
- Published filename: `Ad-Astra-Giselle-Addon-forge-1.20.1-6.27.jar`
- Published target: Minecraft `1.20.1`, Forge

## Evidence gathered

1. The public CurseForge file page identifies file `9106214`, the filename above, Forge loader, Minecraft `1.20.1`, and a 493.2 KB artifact uploaded October 9, 2026.
2. The public project Relations/Dependencies page lists Common Storage Lib (project `1028211`) as a required project relation.
3. The public file-specific dependencies page for `9106214` renders the generic dependency-section controls but does not expose a named Common Storage Lib entry in its readable page content. This is not equivalent to the authenticated CurseForge file API response and cannot prove that the API's file-level `dependencies` array is empty.
4. The supplied Barkly installer archive does not contain the downloaded `9106214` JAR. The environment could not retrieve the binary or access the authenticated CurseForge file API. Therefore this investigation did **not** inspect the exact JAR's `META-INF/mods.toml` or `META-INF/jarjar/metadata.json` bytes.

## Resolver behavior change

The resolver previously queued every CurseForge `required` edge without comparing it to the selected JAR's own Forge dependency declarations. It now reconciles a required CurseForge edge against the exact selected archive:

- If `META-INF/mods.toml` is successfully parsed and has a matching mandatory, non-client dependency declaration, normal dependency resolution continues. Incompatible or missing required dependencies still block completion.
- If `META-INF/mods.toml` is successfully parsed and has no matching required declaration, the resolver first checks `META-INF/jarjar/metadata.json`. A matching embedded Common Storage Lib artifact satisfies the edge only when its `artifactVersion` satisfies the Jar-in-Jar range. An incompatible matching embedded artifact remains a version conflict.
- If neither a required Forge declaration nor a valid embedded provider exists, the edge is recorded as a metadata discrepancy (`curseforge_file_metadata` says required; the JAR metadata does not establish it) and is not queued as a blocker.
- If the JAR is absent, has no readable Forge metadata, or parsing fails, the resolver retains the CurseForge required edge. It does not silently discard a possibly genuine dependency when JAR evidence is unavailable.

Discrepancies are written to `dependency_metadata_discrepancies` in the compatibility/dependency report and the corresponding graph edge is marked `metadata_disagreement` / `not_required_by_selected_file`.

## Regression coverage

`tests/test_dependency_resolution.py` now covers the exact relationship `714958:9106214` → `1028211` in three cases: a parseable Forge JAR fixture that omits Common Storage Lib (report discrepancy and do not queue); a JAR that bundles a compatible Common Storage Lib Jar-in-Jar artifact (satisfy from embedded provider); and a JAR that actually declares `common_storage_lib` as a required Forge dependency (continue normal resolution and block on an incompatible release).

The fixture is synthetic. It tests resolver behavior; it is not a substitute for binary inspection of the published file `9106214`.

## Outstanding verification

To conclusively classify the published `9106214` binary, inspect its actual `META-INF/mods.toml` and `META-INF/jarjar/metadata.json` (if present), then compare the file-specific CurseForge API `dependencies` array. Until that binary/API evidence is available, the discrepancy is suspected and the implementation is evidence-driven, but the exact published JAR's dependency declaration remains unverified.
