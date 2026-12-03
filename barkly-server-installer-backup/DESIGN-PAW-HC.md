# Barkly Server Installer — PAW-HC interface notes

## Direction

The GUI uses Barkly Labs' human-first principles: reduce the burden on the person, make important behavior visible, keep decisions understandable, and keep control with the user. The existing Tkinter application and backend workflows remain in place.

## Workspace structure

- **Overview:** the small set of inputs needed to start an installation.
- **Compatibility:** visible rules and a persisted unknown-compatibility policy.
- **Activity & Reports:** the existing download queue and live console, plus a summary read from the backend-generated `mod_filter_report.json`.
- **Resource Packs:** the existing resource-pack library and distribution controls.
- **Settings:** optional startup validation, network/Dynamic DNS, and server controls.

## Color tokens

The website's indexed public content establishes the dark creative-studio direction and purple/pink identity, but the exact CSS stylesheet tokens were not retrievable in this build environment. These application values are therefore **approximations**, not claimed official Barkly HEX values:

| Token | HEX | Use |
|---|---|---|
| Background | `#09070F` | Main application background |
| Surface | `#12101B` | Workspace panels |
| Raised surface | `#1A1626` | Inputs and inset areas |
| Elevated surface | `#241D34` | Selected/navigation surfaces |
| Primary text | `#F5F1FB` | Main readable text |
| Muted text | `#C2B8D2` | Secondary explanations |
| Violet | `#A879FF` | Section and interaction accent |
| Deep violet | `#7042BD` | Primary action background |
| Pink | `#FF79C8` | Brand highlight and focus accent |
| Success | `#8DE0B2` | Success text/status |
| Warning | `#FFD18A` | Warning text/status |
| Error | `#FF879C` | Error text/status |

The palette is intentionally restrained; status uses both text and color. Contrast ratios have not been certified against every Windows theme, display, or Tk scaling configuration, so a formal WCAG audit remains outstanding.

## Compatibility behavior

`unknown_mod_policy` defaults to `include_with_warning`. The Compatibility workspace offers Include with warning, Exclude, and Ask. The policy is applied to manifest-selected files and recursively resolved required dependencies; optional dependencies remain excluded. Individual project:file or file-path overrides are editable in the GUI and do not change the global default. Positively incompatible Minecraft/loader files are reported and skipped; unknown compatibility is not treated as incompatibility.

## Configuration and privacy

`config/user.json` is local runtime configuration and is excluded from the release ZIP. The sample `world_url` was removed from `config/default.json` because it embedded a direct distribution URL. World installation remains supported by the existing backend when a user configures `world_url` locally.

## Verification scope

The Python test suite and a Tkinter startup smoke test under a virtual X display were run for this build. A full interactive Windows test, keyboard-only usability session, screen-reader evaluation, and live Minecraft server installation were not performed in this environment.
