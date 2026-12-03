# Botarium resolution follow-up — build 2026.12.02.11

## What the resolver now does

For a required CurseForge dependency such as Botarium project `704113`, file `5486070`, the resolver waits until the complete manifest-selected set has been staged. It then scans the provider index for a Jar-in-Jar artifact whose Maven artifact token matches the exact project slug/name. It verifies the bundled artifact version against the embedded Jar-in-Jar range and the parent mod's Forge dependency version range. A match marks the edge `embedded_provider_found`, records the provider JAR/version/coordinates, and bypasses the separate file lookup/download. A non-matching version creates a `version_conflict` and leaves the parent unresolved.

The Botarium test fixture models the reported Estrogen provider as an embedded `botarium-forge` artifact at version `2.3.4`, with an explicit Jar-in-Jar range. A second fixture uses `2.3.3` and a parent range requiring `2.3.4`, verifying that a version mismatch does not satisfy the dependency.

## Exact JAR verification status

CurseForge identifies Estrogen 5.0.8+1.20.1 Forge as project `850410`, file `7531004`. That upstream file metadata confirms the release identity and platform, but not the contents of the JAR. The actual JAR was not present in the project archive or local workspace, and the environment could not resolve `cdn.modrinth.com` to retrieve the public mirror. Therefore the exact nested Botarium bytes, Maven coordinates, and version range from that Estrogen binary remain unverified. The user's installation log reports Botarium 2.3.4; the tests validate the resolver's behavior for that reported metadata shape, not the exact binary.

## Cache and retry behavior

Archive integrity/hash validation is performed before the installation commit callback. If a cached JAR passes archive validation but `_commit_mod_file` rejects it because of a duplicate standalone mod ID or Jar-in-Jar version conflict, the cache remains intact. The resolver records `archive_integrity: verified`, reports the deterministic installation conflict, and does not invoke browser automation for the same file.

## Related unresolved dependency

The Ad Astra: Giselle Addon edge `714958:9106214` → Common Storage Lib project `1028211` remains unresolved for Forge 1.20.1. The published Common Storage Lib file listing shows Fabric and NeoForge releases for 1.21.1 only; the resolver must not install those files into the Forge 1.20.1 pack.
