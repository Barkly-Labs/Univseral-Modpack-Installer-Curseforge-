# Forge 1.20.1 startup validation and Decocraft investigation

## Decocraft evidence

The selected artifact referenced by the previous installer failure is CurseForge project `79616`, file `7092533`, `decocraft-3.0.4-1.20.1-slim.jar` (Forge, Minecraft 1.20.1, 90.0 MB):

- CurseForge file page: https://www.curseforge.com/minecraft/mc-mods/decocraft/files/7092533
- A public Forge 1.20.1 server log for the same Decocraft build independently reports `loot_tables:decocraft:blocks/school_desk_open_blue` and `_red` failing because `decocraft:school_desk_open_blue` and `_red` are unknown item IDs. It also reports many similar open-desk and open-cabinet IDs.
- That independent log continues through world preparation and reaches `Done (5.954s)!` after the loot-table errors. This demonstrates that these particular loot-table parse errors are not necessarily fatal to server startup; the affected loot tables cannot be parsed, so the corresponding loot/drop behavior is unavailable.
- The public Decocraft 1.20.1 catalog identifies build `3.0.4-1.20.1` and reports 3,403 items/blocks and 3,987 loot tables: https://mcmodwiki.com/decocraft/1.20.1

The exact installed JAR was not present in the supplied `.13` installer package or workspace. Therefore this investigation did **not** inspect that binary's loot-table JSON or bytecode/registration classes and cannot prove whether either ID exists in the installed JAR's item registrations. Public evidence is consistent with stale or incorrectly named loot-table references in Decocraft 3.0.4 for Forge 1.20.1, rather than a missing companion mod, but the exact JAR and full user's server log are still required to establish that conclusively. No mod was removed and no JAR was modified.

## Startup validation behavior

The previous implementation used a hard-coded 180-second deadline and unconditionally ran process cleanup in `finally`. That could terminate a Forge process still doing datapack/loot-table work and reported the timeout as a generic failure.

Build 2026.12.02.14 changes this to:

- Configurable `startup_validation_timeout_seconds`, default 600 seconds.
- Distinct statuses: `startup_success`, `startup_timeout_process_alive`, `startup_timeout_process_exited`, `unexpected_exit`, `unexpected_crash`, `mod_loading_failure`, `fatal_initialization_error`, and `eula_required`.
- A live process at timeout is not terminated. Barkly adopts that exact process into `ServerController` and continues to manage it as the server.
- Every line is written incrementally to `startup_validation.log`; the JSON report stores the captured snapshot, PID, exit state, configured timeout, and output completeness.
- If the timed-out process later exits, `startup_validation_exit.json` records the final exit code, timestamp, and log completion.

## Dependency completeness

The supplied `.13` package contains no latest Forge validation log, `latest.log`, `debug.log`, or installed `mods` directory. The only bundled `logs/barkly-installer.log` contains installer launch records, not the user's validation run. As a result, the two exact unresolved required dependency edges and their parent mods cannot be identified from the available artifacts. The resolver was not weakened: existing behavior and regression coverage continue to block server-pack completion when required dependencies remain unresolved (`test_unresolved_required_mod_prevents_server_install_completion`).
