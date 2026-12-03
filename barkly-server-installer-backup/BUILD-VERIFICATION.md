# Build verification — 2026-12-02 (build 2026.12.02.14)

## Automated checks

- `python -m compileall -q installer tests` — passed.
- `python -m unittest discover -q` — **194 tests passed**.
- `python -m unittest tests.test_dependency_resolution tests.test_download_manager -q` — **95 dependency/download tests passed**.
- New tests verify Botarium embedded-provider matching and version-range rejection, provider-index identity separation, Flywheel artifact matching, cached-archive preservation after install conflict, suppression of browser retries after deterministic duplicate conflicts, and exact CurseForge project-file generated browser filenames.
- Existing tests continue to cover MixinExtras Jar-in-Jar behavior, multiple compatible/incompatible embedded providers, standalone duplicate mod IDs, Common Storage Lib incompatibility, Create transitive dependencies, exact manifest pinning, optional dependencies, dependency cycles, and client-only filtering.
- No GUI layout changes were made. `xvfb-run` Tkinter construction smoke test passed: 5 workspaces instantiated and the `include_with_warning` default was preserved.
- No new runtime dependencies added.

## Not performed / evidence limits

- The exact Estrogen 5.0.8+1.20.1 Forge JAR (CurseForge project 850410/file 7531004) was not supplied. A CDN download attempt failed at DNS resolution, so its actual nested JAR and `META-INF/jarjar/metadata.json` were not binary-inspected. The new Botarium tests use synthetic JAR fixtures with explicit Forge Jar-in-Jar coordinates, versions, and ranges.
- No live CurseForge installation or Forge 47.4.28 startup validation was run; the current project workspace does not contain the user's 78-mod/2-resource-pack install manifest and binaries.
- The current project tree has no `.git` directory or `.barkly-cache` download cache. No Git history or persistent CurseForge cache was available to alter or include; the existing configuration, logs, and Python cache files were restored unchanged after verification.

## Files changed

- `installer/forge_metadata.py` — adds a provider index that separates standalone Forge mods from embedded Jar-in-Jar Maven libraries.
- `installer/server_installer.py` — defers provider matching until the manifest-selected JARs are staged; matches embedded artifacts using project aliases and version ranges; records provider details; treats deterministic install conflicts separately from download failures; suppresses browser retries after install conflicts.
- `installer/download_manager.py` — separates cached archive integrity validation from install commit policy so a valid cached archive survives duplicate/provider conflicts.
- `tests/test_dependency_resolution.py` — adds Botarium-compatible/incompatible, Flywheel, provider-index, and deterministic duplicate retry regressions; retains existing MixinExtras, Common Storage Lib, transitive and manifest-pin tests.
- `tests/test_download_manager.py` — adds cached-archive preservation regression.
- `installer/main.py` — build label, configurable startup-validation timeout, timeout-inconclusive handling, and adoption of the retained process; GUI layout unchanged.
- `installer/server_controller.py` — process-state classification, live-timeout preservation, process adoption, full startup log capture, and eventual-exit sidecar.
- `STARTUP-VALIDATION-AND-DECOCRAFT-INVESTIGATION.md` — external Decocraft corroboration and explicit evidence limits.
- `DEPENDENCY-METADATA-DISCREPANCY.md` — records the exact-file evidence, resolver decision, and binary-inspection limitation.
- `REPAIR-DEPENDENCY-RESOLUTION.md` — updated behavior and evidence limits.
- `BUILD-VERIFICATION.md` — actual verification results.
- `BOTARIUM-RESOLUTION-VERIFICATION.md` — focused investigation notes.

## Release archive

The release archive is made from the existing extracted project workspace and includes its existing configuration, logs, and Python cache files. It does not contain `.git` because no Git directory was supplied.

## Ad Astra: Giselle Addon dependency metadata reconciliation (build 2026.12.02.13)

- The reconciliation is deliberately scoped to the suspected exact edge `714958:9106214` → Common Storage Lib `1028211`; unrelated CurseForge dependency behavior is unchanged.
- When that exact selected JAR has successfully parsed Forge `mods.toml` and does not declare a matching mandatory non-client dependency, the report records the CurseForge/JAR metadata discrepancy and the edge is not queued.
- If the exact JAR metadata is unavailable or cannot be parsed, the CurseForge edge remains blocking. If the JAR declares the dependency, normal resolution continues and incompatible/missing files remain blockers.
- Regression coverage includes the exact absent-from-JAR case, compatible embedded Jar-in-Jar provider case, and genuinely-declared-required case.
- The published `9106214` binary was not present in the supplied project archive and could not be retrieved in this environment. See `DEPENDENCY-METADATA-DISCREPANCY.md`; the synthetic fixture is not claimed as a binary inspection.


## CurseForge browser-generated project/file filenames (build 2026.12.02.13)

- Fixed browser-assisted JAR downloads that arrive as `<projectID>-<fileID>.jar` rather than the published archive filename (the pattern shown by the latest failure for DecoCraft, Power Generators, Create Quarry, and Deadout Medical).
- The alternate filename is accepted only when its project ID and file ID exactly match the active `DownloadRequest`; a mismatch is rejected.
- The accepted alternate filename still requires trusted CurseForge SHA-1/SHA-256 or expected-size metadata, then undergoes normal JAR validation and authoritative destination naming.
- UUID-style generated browser filenames retain their existing validation behavior.
- Regression test covers exact identity acceptance, wrong file ID rejection, and rejection without trusted verification metadata.


## Forge startup validation lifecycle (build 2026.12.02.14)

- Default startup validation deadline is 600 seconds (`startup_validation_timeout_seconds`).
- A live process at timeout is reported as `startup_timeout_process_alive` and is not terminated by timeout cleanup. The report records PID, process state, exit code, timeout, output completeness and captured log lines.
- Process-exited timeout, unexpected exit/crash, mod-loading failure and fatal Forge/Minecraft initialization error are classified separately.
- The complete process stream is also written incrementally to `startup_validation.log`; for a live timeout, `startup_validation_report.json` is a point-in-time snapshot and an eventual-exit sidecar records the final exit code and log completion once the process exits.
- The Decocraft JAR and current validation log were not present in the supplied build archive, so binary registration inspection and identification of the two current unresolved dependency edges remain pending user-provided artifacts.
