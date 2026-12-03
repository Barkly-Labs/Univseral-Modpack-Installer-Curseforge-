# Dependency-resolution repair — build 2026.12.02.11

## Manifest-first provider matching

The resolver still processes all manifest-selected project/file pairs before draining required dependency items. It now builds a provider index after those selected JARs are staged, with separate identities for Forge mod IDs and Jar-in-Jar Maven artifacts. The index is refreshed after a separately downloaded dependency is installed so transitive resolution sees newly available providers.

For an unresolved CurseForge project, the resolver now checks the complete provider index before looking up/downloading the dependency file. Embedded artifacts are matched against exact normalized artifact-name tokens from the CurseForge project slug/name; they are not matched by numeric project ID or by version alone. The bundled `artifactVersion` must satisfy both the nested JAR's Jar-in-Jar `version.range` and any matching required Forge `versionRange` declared by the parent. A successful match records the parent, dependency project/file IDs, provider JAR, Maven group/artifact, version, ranges, and resolution status in the dependency graph/report. Incompatible embedded versions leave the parent unresolved with a `version_conflict` issue.

This is intended to cover the reported Estrogen → Botarium 2.3.4 case and the same pattern for MixinExtras/Flywheel. The tests exercise a synthetic Estrogen-like JAR whose Jar-in-Jar artifact is `botarium-forge`, with a bundled version and explicit JarJar range. They do **not** constitute a binary inspection of the user's Estrogen file.

## Download cache vs. installation policy

`DownloadManager._cached_or_download` now validates a cached archive's filename, archive integrity, size, and trusted hashes in a separate phase. Only failures in that phase invalidate the cache. The install commit callback runs after validation; a deterministic duplicate-mod or Jar-in-Jar conflict leaves the valid cache entry intact.

`InstallationConflictError` distinguishes deterministic install-policy rejection from network/archive errors. The CurseForge resolver stops the source fallback chain after that error: it does not retry a configured URL or invoke browser automation for the same valid archive. Genuine download, network, and integrity failures retain the existing fallback behavior.

Duplicate standalone mod IDs remain blocked. Exact byte-identical duplicates can continue reusing the existing identical artifact; different standalone providers with the same mod ID are rejected. Embedded provider compatibility remains range-negotiated rather than globally disabled.

## Common Storage Lib

The dependency edge is parent project/file `714958:9106214` to Common Storage Lib project `1028211` (file `8421542` when pinned by CurseForge metadata). The published dependency project currently lists Fabric and NeoForge files for Minecraft 1.21.1, not Forge 1.20.1. The resolver rejects the incompatible pinned file, reports the parent and dependency IDs, leaves the parent unresolved, and does not claim a complete pack. It does not substitute Fabric, NeoForge, or a newer Minecraft file.

## Regression coverage

- Botarium embedded provider accepted when the artifact identity and both declared version ranges match.
- Botarium embedded provider rejected when its version fails the parent's required range.
- Provider index keeps a plain Jar-in-Jar library separate from standalone mod identity.
- Flywheel artifact provider matching.
- Existing MixinExtras and Ponder/Flywheel transitive behavior retained.
- Multiple compatible embedded providers and incompatible ranges retained.
- Duplicate standalone mod IDs remain blocked.
- Valid cached archive retained after installation conflict.
- No browser retry after deterministic duplicate conflict.
- Common Storage Lib 1.21.1 Fabric/NeoForge file remains incompatible with Forge 1.20.1.
- Exact manifest pins, optional dependency exclusion, missing required dependencies, dependency cycles, and client-only filtering remain covered by the existing suite.

## Evidence limits

The upstream CurseForge listing identifies Estrogen 5.0.8+1.20.1 Forge as project `850410`, file `7531004`, and Minecraft 1.20.1 / Forge. The exact Estrogen JAR binary was not included in the supplied project workspace. A direct CDN download attempt could not resolve the host in this environment. Therefore the actual `META-INF/jarjar/metadata.json` bytes for that file have **not** been inspected, and the report does not claim binary verification. The Botarium tests use synthetic JARs that reproduce the Forge Jar-in-Jar metadata structure and the reported version/range scenario. Supply the exact Estrogen JAR if you want a definitive binary-level confirmation.

The workspace did not include the original modpack export, so no live pack install or Forge startup was performed. No `.git` directory or `.barkly-cache` download cache was present in the supplied workspace. Existing project files, configuration, logs, and Python cache files were retained.
