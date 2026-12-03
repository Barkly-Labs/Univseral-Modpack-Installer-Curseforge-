import json
import logging
import os
import shutil
import subprocess
import sys
import threading
import tkinter as tk
import webbrowser
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import requests

from .browser_download import (
    open_download_page,
    validate_zip_archive,
    wait_for_jar_download,
)
from .download_manager import (
    DownloadManager,
    DownloadRequest,
    playwright_status,
    setup_playwright,
)
from .java_manager import ensure_compatible_java, recommended_java_version
from .logging_setup import color_tag_for_message, setup, shutdown
from .namecheap_ddns import update as update_ddns, verify as verify_ddns
from .network_manager import ensure_firewall_rule, possible_double_nat, public_ipv4
from .resource_pack_manager import (
    ResourcePackError,
    configure_resource_pack_distribution,
    install_resource_pack,
    list_resource_packs,
    read_resource_pack_report,
    remove_resource_pack,
)
from .server_controller import ServerController, validate_server_startup
from .server_installer import (
    configure_server,
    detect_pack_metadata,
    detect_server_directory,
    extract_prebuilt_server_pack,
    inspect_server_pack,
    install_forge,
    install_forge_installer,
    install_curseforge_server_pack,
    validate_server_pack,
)
from .system_detection import detect
from .upnp_manager import add_tcp_mapping
from .world_manager import install_world

ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "config" / "user.json"
DEFAULT_CONFIG = ROOT / "config" / "default.json"
EULA_URL = "https://www.minecraft.net/eula"
KEYRING_SERVICE = "Barkly Server Installer"
CURSEFORGE_KEYRING_USER = "curseforge-api-key"
LOGGER = logging.getLogger("barkly")


class BarklyInstaller(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Barkly Chem Lab Server Installer — build 2026.12.03.01")
        self.geometry("1060x820")
        self.minsize(900, 700)
        self.configure(bg="#10081f")
        self.config = json.loads(DEFAULT_CONFIG.read_text(encoding="utf-8"))
        if CONFIG_PATH.exists():
            self.config.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
        # Strict server builds never install unknown-compatibility mods by default.
        if not self.config.get("unknown_mod_policy_user_set", False):
            self.config["unknown_mod_policy"] = "exclude"
        self.logger = setup(ROOT / "logs")
        LOGGER.info("Barkly Server Installer build 2026.12.03.01 started.")
        self.controller = None
        self._console_cursor = 0
        self._was_running = False
        self._monitor_cancel = threading.Event()
        self._build_ui()
        self.download_manager = DownloadManager(
            self.download_dir.get(),
            on_update=self._download_job_updated,
            max_workers=int(self.config.get("download_workers", 3)),
            retries=int(self.config.get("download_retries", 2)),
            browser_timeout=float(self.config.get("download_timeout_seconds", 900)),
        )
        self._refresh_playwright_status()
        self.protocol("WM_DELETE_WINDOW", self._close_app)
        self.after(500, self._refresh_console)
        try:
            initial_ddns_interval = max(
                60, int(self.config.get("ddns_update_interval", 300))
            )
        except (TypeError, ValueError):
            initial_ddns_interval = 300
        self.after(initial_ddns_interval * 1000, self._auto_ddns_tick)

    def _build_ui(self):
        """Build the Barkly Labs human-centered workspace around existing actions."""
        colors = {
            "bg": "#09070f",
            "surface": "#12101b",
            "surface2": "#1a1626",
            "surface3": "#241d34",
            "text": "#f5f1fb",
            "muted": "#c2b8d2",
            "purple": "#a879ff",
            "purple_dark": "#7042bd",
            "pink": "#ff79c8",
            "border": "#393047",
            "green": "#8de0b2",
            "amber": "#ffd18a",
            "red": "#ff879c",
            "cyan": "#85d9ef",
        }
        self.palette = colors
        self.title("Barkly Labs | Server Installer — build 2026.12.03.01")
        self.geometry("1240x900")
        self.minsize(980, 720)
        self.configure(bg=colors["bg"])

        style = ttk.Style(self)
        style.theme_use("clam")
        style.configure("TFrame", background=colors["bg"])
        style.configure("Surface.TFrame", background=colors["surface"])
        style.configure("Inset.TFrame", background=colors["surface2"])
        style.configure(
            "TLabel",
            background=colors["bg"],
            foreground=colors["text"],
            font=("Segoe UI", 10),
        )
        style.configure("Muted.TLabel", foreground=colors["muted"])
        style.configure(
            "Eyebrow.TLabel", foreground=colors["pink"], font=("Segoe UI", 9, "bold")
        )
        style.configure(
            "Title.TLabel", foreground=colors["text"], font=("Segoe UI", 22, "bold")
        )
        style.configure(
            "Section.TLabel", foreground=colors["purple"], font=("Segoe UI", 15, "bold")
        )
        style.configure(
            "CardTitle.TLabel", foreground=colors["muted"], font=("Segoe UI", 9, "bold")
        )
        style.configure(
            "TButton",
            background=colors["surface3"],
            foreground=colors["text"],
            padding=(12, 8),
            borderwidth=1,
            relief="flat",
            font=("Segoe UI", 10),
        )
        style.map(
            "TButton",
            background=[("active", "#34264b"), ("disabled", colors["surface"])],
            foreground=[("disabled", "#82798e")],
        )
        style.configure(
            "Accent.TButton",
            background=colors["purple_dark"],
            foreground="#ffffff",
            padding=(15, 10),
            font=("Segoe UI", 10, "bold"),
        )
        style.map(
            "Accent.TButton",
            background=[("active", "#8958dc"), ("disabled", "#46365f")],
        )
        style.configure("Danger.TButton", background="#512635", foreground="#ffeef2")
        style.configure(
            "TEntry",
            fieldbackground=colors["surface2"],
            foreground=colors["text"],
            insertcolor=colors["pink"],
            bordercolor=colors["border"],
            padding=7,
        )
        style.configure(
            "TCheckbutton",
            background=colors["bg"],
            foreground=colors["text"],
            font=("Segoe UI", 10),
            padding=4,
        )
        style.map(
            "TCheckbutton",
            foreground=[("disabled", "#82798e"), ("active", colors["pink"])],
        )
        style.configure(
            "TRadiobutton",
            background=colors["surface"],
            foreground=colors["text"],
            padding=6,
            font=("Segoe UI", 10),
        )
        style.map("TRadiobutton", foreground=[("active", colors["pink"])])
        style.configure(
            "TNotebook", background=colors["bg"], borderwidth=0, tabmargins=(0, 0, 0, 0)
        )
        style.configure(
            "TNotebook.Tab",
            background=colors["surface"],
            foreground=colors["muted"],
            padding=(18, 11),
            font=("Segoe UI", 10, "bold"),
            borderwidth=0,
        )
        style.map(
            "TNotebook.Tab",
            background=[("selected", colors["surface3"]), ("active", "#2a2139")],
            foreground=[("selected", colors["pink"]), ("active", colors["text"])],
        )
        style.configure(
            "Treeview",
            background=colors["surface2"],
            fieldbackground=colors["surface2"],
            foreground=colors["text"],
            rowheight=29,
            bordercolor=colors["border"],
            font=("Segoe UI", 9),
        )
        style.configure(
            "Treeview.Heading",
            background=colors["surface3"],
            foreground=colors["text"],
            font=("Segoe UI", 9, "bold"),
            padding=7,
        )
        style.map(
            "Treeview",
            background=[("selected", "#49316c")],
            foreground=[("selected", "#ffffff")],
        )
        style.configure(
            "Horizontal.TProgressbar",
            troughcolor=colors["surface3"],
            background=colors["purple"],
            bordercolor=colors["surface3"],
            lightcolor=colors["purple"],
            darkcolor=colors["purple"],
        )
        style.configure(
            "TLabelframe",
            background=colors["surface"],
            foreground=colors["purple"],
            bordercolor=colors["border"],
            padding=12,
        )
        style.configure(
            "TLabelframe.Label",
            background=colors["surface"],
            foreground=colors["purple"],
            font=("Segoe UI", 10, "bold"),
        )

        # Persistent configuration variables are initialized once and shared by every page.
        self.install_dir = tk.StringVar(
            value=self.config.get("install_dir") or str(Path.home() / "BarklyServer")
        )
        self.download_dir = tk.StringVar(
            value=self.config.get("download_dir") or str(Path.home() / "Downloads")
        )
        self.pack_page = tk.StringVar(value=self.config.get("server_pack_url", ""))
        self.ram = tk.StringVar(value=str(self.config.get("max_ram_mb", 4096)))
        self.max_players = tk.StringVar(value=str(self.config.get("max_players", 20)))
        self.motd = tk.StringVar(value=self.config.get("motd", "Barkly Chem Lab"))
        # A build is not READY until Forge has reported a successful startup.
        self.validate_startup = tk.BooleanVar(value=True)
        self.resource_pack_url = tk.StringVar(
            value=self.config.get("resource_pack_distribution_url", "")
        )
        self.resource_pack_distribution_enabled = tk.BooleanVar(
            value=bool(self.config.get("resource_pack_distribution_enabled", False))
        )
        self.resource_pack_distribution_filename = self.config.get(
            "resource_pack_distribution_filename", ""
        )
        self.resource_pack_feedback = tk.StringVar(
            value="Local resource packs are not automatically downloadable by players."
        )
        self.resource_pack_details = tk.StringVar(value="")
        self.unknown_mod_policy = tk.StringVar(value="exclude")
        configured_hostname = self.config.get("namecheap_hostname", "")
        configured_host, configured_domain = (
            (configured_hostname.split(".", 1) + [""])[:2]
            if "." in configured_hostname
            else (configured_hostname, "")
        )
        self.hostname = tk.StringVar(value=configured_host)
        self.domain = tk.StringVar(value=configured_domain)
        self.ddns_password = tk.StringVar()
        self.ddns_interval = tk.StringVar(
            value=str(self.config.get("ddns_update_interval", 300))
        )
        self.auto_ddns = tk.BooleanVar(value=False)

        header = ttk.Frame(self, padding=(26, 18, 26, 14))
        header.pack(fill="x")
        brand_row = ttk.Frame(header)
        brand_row.pack(fill="x")
        brand_mark = tk.Label(
            brand_row,
            text="B/",
            bg=colors["bg"],
            fg=colors["pink"],
            font=("Segoe UI", 25, "bold"),
        )
        brand_mark.pack(side="left", padx=(0, 12))
        brand_text = ttk.Frame(brand_row)
        brand_text.pack(side="left", fill="x", expand=True)
        ttk.Label(
            brand_text, text="BARKLY LABS  /  SERVER SYSTEMS", style="Eyebrow.TLabel"
        ).pack(anchor="w")
        ttk.Label(brand_text, text="Server Installer", style="Title.TLabel").pack(
            anchor="w"
        )
        ttk.Label(
            brand_row,
            text="PAW-HC  •  PEOPLE ARE WORTH DESIGNING FOR",
            style="Muted.TLabel",
        ).pack(side="right", anchor="center")
        tk.Frame(self, bg=colors["purple_dark"], height=2).pack(
            fill="x", padx=26, pady=(0, 12)
        )

        self.status = tk.StringVar(value="Ready when you are")
        statusbar = ttk.Frame(self, padding=(26, 5, 26, 10))
        statusbar.pack(fill="x", side="bottom")
        tk.Label(
            statusbar,
            text="●",
            bg=colors["bg"],
            fg=colors["green"],
            font=("Segoe UI", 10),
        ).pack(side="left")
        ttk.Label(statusbar, textvariable=self.status, style="Muted.TLabel").pack(
            side="left", padx=(7, 0)
        )
        ttk.Label(
            statusbar, text="BARKLY LABS  /  DETROIT, MI", style="Muted.TLabel"
        ).pack(side="right")

        self.workspace = ttk.Notebook(self)
        self.workspace.pack(fill="both", expand=True, padx=26, pady=(0, 4))
        overview = ttk.Frame(self.workspace, padding=18)
        compatibility = ttk.Frame(self.workspace, padding=18)
        activity = ttk.Frame(self.workspace, padding=18)
        resources = ttk.Frame(self.workspace, padding=18)
        settings = ttk.Frame(self.workspace, padding=18)
        self.workspace.add(overview, text="Overview")
        self.workspace.add(compatibility, text="Compatibility")
        self.workspace.add(activity, text="Activity & Reports")
        self.workspace.add(resources, text="Resource Packs")
        self.workspace.add(settings, text="Settings")

        # Overview: the few decisions needed to begin are visible first.
        ttk.Label(overview, text="YOUR SERVER WORKSPACE", style="Eyebrow.TLabel").pack(
            anchor="w"
        )
        ttk.Label(
            overview,
            text="Prepare a server, without the guesswork.",
            style="Title.TLabel",
        ).pack(anchor="w", pady=(3, 3))
        ttk.Label(
            overview,
            text="Choose the server pack and destination. Advanced options stay in Settings.",
            style="Muted.TLabel",
        ).pack(anchor="w", pady=(0, 16))
        setup_card = ttk.LabelFrame(overview, text="01  /  Server pack and destination")
        setup_card.pack(fill="x", pady=(0, 12))
        self._field(setup_card, "Dedicated server pack download page", self.pack_page)
        self._folder_field(setup_card, "Downloads folder", self.download_dir)
        self._folder_field(setup_card, "Server installation folder", self.install_dir)
        quick = ttk.Frame(overview)
        quick.pack(fill="x", pady=(0, 12))
        for label, variable in (
            ("MEMORY", self.ram),
            ("PLAYER LIMIT", self.max_players),
            ("SERVER MESSAGE", self.motd),
        ):
            card = ttk.LabelFrame(quick, text=label)
            card.pack(side="left", fill="both", expand=True, padx=(0, 9))
            ttk.Entry(card, textvariable=variable).pack(fill="x", padx=4, pady=4)
        actions = ttk.LabelFrame(overview, text="02  /  Ready to build")
        actions.pack(fill="x", pady=(0, 12))
        ttk.Label(
            actions,
            text="The installer will validate the archive, resolve required files, and report each stage.",
            style="Muted.TLabel",
            wraplength=920,
        ).pack(anchor="w", pady=(0, 10))
        action_row = ttk.Frame(actions)
        action_row.pack(fill="x")
        self.install_button = ttk.Button(
            action_row,
            text="Prepare server",
            style="Accent.TButton",
            command=self._begin_install,
        )
        self.install_button.pack(side="left")
        ttk.Button(
            action_row, text="Cancel active download", command=self._cancel_download
        ).pack(side="left", padx=(9, 0))
        self.progress = ttk.Progressbar(
            actions, mode="indeterminate", style="Horizontal.TProgressbar"
        )
        self.progress.pack(fill="x", pady=(12, 2))
        ttk.Label(
            overview,
            text="Required: server startup must reach its successful state before the installer marks the build READY.",
            style="Muted.TLabel",
            wraplength=920,
        ).pack(anchor="w", pady=(3, 0))
        stages = ttk.LabelFrame(overview, text="03  /  Installation stages")
        stages.pack(fill="x", pady=(14, 0))
        self._stage_names = (
            "Manifest",
            "Compatibility",
            "Dependencies",
            "Downloads",
            "Assembly",
            "Validation",
            "Ready",
        )
        self._stage_labels = []
        self._active_stage = 0
        for index, name in enumerate(self._stage_names):
            label = ttk.Label(
                stages, text=f"○  {index + 1:02d}  {name}", style="Muted.TLabel"
            )
            label.grid(
                row=index // 4, column=index % 4, sticky="w", padx=(4, 18), pady=6
            )
            self._stage_labels.append(label)
        for column in range(4):
            stages.columnconfigure(column, weight=1)

        # Compatibility: backend policy is explicit, persisted, and shared by both install paths.
        ttk.Label(
            compatibility, text="03  /  COMPATIBILITY RULES", style="Eyebrow.TLabel"
        ).pack(anchor="w")
        ttk.Label(
            compatibility,
            text="Install only what belongs on the server.",
            style="Title.TLabel",
        ).pack(anchor="w", pady=(3, 5))
        ttk.Label(
            compatibility,
            text="The same compatibility policy is passed to mod filtering and required-dependency resolution.",
            style="Muted.TLabel",
            wraplength=950,
        ).pack(anchor="w", pady=(0, 14))
        rules = ttk.LabelFrame(compatibility, text="Default decisions")
        rules.pack(fill="x", pady=(0, 12))
        for heading, description in (
            (
                "Client-only",
                "Skip before downloading. Client-only mods do not belong in a dedicated server pack.",
            ),
            (
                "Server-compatible",
                "Install when selected by the manifest or required dependency graph.",
            ),
            (
                "Both sides",
                "Install when selected. These mods support both client and server.",
            ),
            (
                "Optional / recommended dependencies",
                "Do not install automatically. Only required dependencies are resolved.",
            ),
        ):
            row = ttk.Frame(rules)
            row.pack(fill="x", pady=5)
            ttk.Label(row, text=heading, width=31).pack(side="left", anchor="nw")
            ttk.Label(row, text=description, style="Muted.TLabel", wraplength=690).pack(
                side="left", fill="x", expand=True
            )
        unknown = ttk.LabelFrame(compatibility, text="Unknown compatibility")
        unknown.pack(fill="x", pady=(0, 12))
        ttk.Label(
            unknown,
            text="When metadata cannot establish whether a mod is safe for a server:",
            style="Muted.TLabel",
        ).pack(anchor="w", pady=(0, 6))
        ttk.Radiobutton(
            unknown,
            text="Exclude until compatibility is verified (STRICT DEFAULT)",
            variable=self.unknown_mod_policy,
            value="exclude",
        ).pack(anchor="w")
        ttk.Label(
            unknown,
            text="Unknown files are reported for review and are never installed. A required dependency with unknown compatibility remains unresolved; set a verified SERVER_ONLY or CLIENT_AND_SERVER override to permit it.",
            style="Muted.TLabel",
            wraplength=900,
        ).pack(anchor="w", pady=(7, 0))
        detection = ttk.LabelFrame(
            compatibility, text="Automatic detection — used first"
        )
        detection.pack(fill="x", pady=(0, 12))
        ttk.Label(
            detection,
            text=(
                "No client-only blocklist is required. Barkly inspects the exact JAR first, then "
                "uses exact CurseForge project/file metadata and reviewed exact-file evidence. "
                "Fabric/Quilt environment declarations are authoritative; Forge/NeoForge dependency "
                "side fields are recorded without being mistaken for the parent's side. Client API "
                "references are diagnostic only. Anything still unproven is UNKNOWN and held for review."
            ),
            style="Muted.TLabel",
            wraplength=950,
        ).pack(anchor="w", padx=8, pady=(6, 8))
        ttk.Label(
            detection,
            text="Decision order: exact archive metadata → exact CurseForge file evidence → reviewed exact project/file record → UNKNOWN/review.",
            style="Muted.TLabel",
            wraplength=950,
        ).pack(anchor="w", padx=8, pady=(0, 8))

        # Manual compatibility controls are deliberately advanced. Normal
        # installation does not require maintaining a client-only blocklist.
        advanced_header = ttk.Frame(compatibility)
        advanced_header.pack(fill="x", pady=(0, 5))
        self.advanced_compatibility_open = tk.BooleanVar(value=False)
        advanced_body = ttk.Frame(compatibility, relief="flat")
        self._advanced_compatibility_body = advanced_body
        advanced_button = ttk.Button(
            advanced_header,
            text="Advanced: manual compatibility overrides ▸",
            command=lambda: self._toggle_advanced_compatibility(
                advanced_button, advanced_body
            ),
        )
        advanced_button.pack(anchor="w")

        overrides = ttk.LabelFrame(
            advanced_body, text="Manual compatibility overrides (optional)"
        )
        overrides.pack(fill="x", pady=(6, 12))
        ttk.Label(
            overrides,
            text=(
                "Use only after independently verifying an exact CurseForge project/file pair. "
                "These overrides are a fallback, not the primary detection mechanism. A confirmed "
                "CLIENT_ONLY classification cannot be overridden into a server install."
            ),
            style="Muted.TLabel",
            wraplength=900,
        ).pack(anchor="w", padx=8, pady=(6, 4))
        self.compatibility_overrides_text = tk.Text(
            overrides,
            height=4,
            wrap="none",
            undo=True,
            bg=colors["surface2"],
            fg=colors["text"],
            insertbackground=colors["text"],
            relief="flat",
        )
        self.compatibility_overrides_text.pack(fill="x", padx=8, pady=(0, 8))
        current_overrides = self.config.get("mod_compatibility_overrides", {})
        if isinstance(current_overrides, dict):
            self.compatibility_overrides_text.insert(
                "1.0",
                "\n".join(
                    f"{key}={'UNKNOWN' if str(value).strip().upper() in {'INCLUDE', 'INCLUDE_WITH_WARNING'} else value}"
                    for key, value in current_overrides.items()
                ),
            )

        exclusions = ttk.LabelFrame(
            advanced_body, text="Explicit client-only exclusions (optional)"
        )
        exclusions.pack(fill="both", expand=True, pady=(0, 12))
        ttk.Label(
            exclusions,
            text=(
                "Only use this for an administrator-verified exception when a particular exact file "
                "should be kept off the server even though its compatibility metadata says Client & Server. "
                "This list is not needed for ordinary client-only detection."
            ),
            style="Muted.TLabel",
            wraplength=900,
        ).pack(anchor="w", padx=8, pady=(6, 8))
        entry_row = ttk.Frame(exclusions)
        entry_row.pack(fill="x", padx=8, pady=(0, 8))
        self.client_exclusion_project = tk.StringVar()
        self.client_exclusion_file = tk.StringVar()
        ttk.Label(entry_row, text="Project ID").pack(side="left")
        ttk.Entry(entry_row, textvariable=self.client_exclusion_project, width=14).pack(
            side="left", padx=(6, 14)
        )
        ttk.Label(entry_row, text="File ID").pack(side="left")
        ttk.Entry(entry_row, textvariable=self.client_exclusion_file, width=14).pack(
            side="left", padx=(6, 14)
        )
        ttk.Button(
            entry_row,
            text="Add exclusion",
            style="Accent.TButton",
            command=self._add_client_exclusion,
        ).pack(side="left")
        self.client_exclusion_tree = ttk.Treeview(
            exclusions,
            columns=("project", "file", "policy"),
            show="headings",
            height=4,
            selectmode="extended",
        )
        self.client_exclusion_tree.heading("project", text="CurseForge project ID")
        self.client_exclusion_tree.heading("file", text="CurseForge file ID")
        self.client_exclusion_tree.heading("policy", text="Server action")
        self.client_exclusion_tree.column("project", width=190, anchor="center")
        self.client_exclusion_tree.column("file", width=190, anchor="center")
        self.client_exclusion_tree.column("policy", width=220, anchor="w")
        self.client_exclusion_tree.pack(fill="x", padx=8, pady=(0, 8))
        self.compatibility_overrides_text.bind(
            "<KeyRelease>", lambda _event: self._refresh_client_exclusions()
        )
        exclusion_actions = ttk.Frame(exclusions)
        exclusion_actions.pack(fill="x", padx=8, pady=(0, 8))
        ttk.Button(
            exclusion_actions,
            text="Remove selected",
            command=self._remove_client_exclusion,
        ).pack(side="left")
        ttk.Label(
            exclusion_actions,
            text="Explicit exclusions take priority over BOTH_SIDES metadata.",
            style="Muted.TLabel",
        ).pack(side="left", padx=12)
        self._refresh_client_exclusions()
        ttk.Button(
            compatibility,
            text="Save compatibility preference",
            command=self._save_settings,
        ).pack(anchor="w")

        # Activity and reporting: existing queue controls and console remain connected.
        ttk.Label(activity, text="INSTALLATION ACTIVITY", style="Eyebrow.TLabel").pack(
            anchor="w"
        )
        ttk.Label(
            activity, text="See what the installer is doing.", style="Title.TLabel"
        ).pack(anchor="w", pady=(3, 12))
        self._build_download_queue(activity)
        ttk.Label(
            activity,
            text="Installer log and live server console",
            style="Section.TLabel",
        ).pack(anchor="w", pady=(5, 5))
        log_frame = ttk.Frame(activity)
        log_frame.pack(fill="both", expand=True)
        self.log = tk.Text(
            log_frame,
            bg=colors["surface2"],
            fg=colors["text"],
            insertbackground=colors["pink"],
            selectbackground="#49316c",
            wrap="word",
            state="disabled",
            padx=13,
            pady=11,
            relief="flat",
            borderwidth=0,
            font=("Consolas", 10),
            highlightthickness=1,
            highlightbackground=colors["border"],
            highlightcolor=colors["purple"],
        )
        self.log.tag_configure("normal", foreground=colors["text"])
        self.log.tag_configure("error", foreground=colors["red"])
        self.log.tag_configure("warning", foreground=colors["amber"])
        self.log.tag_configure("success", foreground=colors["green"])
        self.log.tag_configure("download", foreground=colors["cyan"])
        self.log.tag_configure("dependency", foreground=colors["purple"])
        self.log.tag_configure("server", foreground=colors["pink"])
        self.log.pack(side="left", fill="both", expand=True)
        scrollbar = ttk.Scrollbar(log_frame, orient="vertical", command=self.log.yview)
        scrollbar.pack(side="right", fill="y")
        self.log.configure(yscrollcommand=scrollbar.set)

        self._build_resource_pack_dashboard(resources)

        # Settings: optional systems remain available without crowding the main workflow.
        ttk.Label(settings, text="CONFIGURATION", style="Eyebrow.TLabel").pack(
            anchor="w"
        )
        ttk.Label(settings, text="Make the server yours.", style="Title.TLabel").pack(
            anchor="w", pady=(3, 12)
        )
        server_options = ttk.LabelFrame(settings, text="Server behavior")
        server_options.pack(fill="x", pady=(0, 12))
        ttk.Checkbutton(
            server_options,
            text="Validate server startup after installation (required for READY)",
            variable=self.validate_startup,
            state="disabled",
        ).pack(anchor="w")
        ttk.Label(
            server_options,
            text="This required check launches the server temporarily and records the result. A timeout or incomplete startup keeps the build in a pending state.",
            style="Muted.TLabel",
            wraplength=900,
        ).pack(anchor="w", padx=4, pady=(3, 7))
        network = ttk.LabelFrame(settings, text="Network and Dynamic DNS")
        network.pack(fill="x", pady=(0, 12))
        ttk.Label(
            network,
            text="LAN and public IP addresses are different. Router port mapping is only changed after confirmation.",
            style="Muted.TLabel",
            wraplength=900,
        ).pack(anchor="w", pady=(0, 6))
        self._field(network, "Namecheap hostname (subdomain, e.g. play)", self.hostname)
        self._field(network, "Namecheap domain (e.g. example.com)", self.domain)
        ttk.Label(network, text="Namecheap Dynamic DNS password").pack(
            anchor="w", pady=(6, 0)
        )
        ttk.Entry(network, textvariable=self.ddns_password, show="*").pack(fill="x")
        self._field(network, "DDNS update interval (seconds)", self.ddns_interval)
        ttk.Checkbutton(
            network,
            text="Automatically update DDNS in the background",
            variable=self.auto_ddns,
        ).pack(anchor="w", pady=4)
        ttk.Button(
            network, text="Test / Update Namecheap DDNS", command=self._test_ddns
        ).pack(anchor="w", pady=(3, 0))
        server_controls = ttk.LabelFrame(settings, text="Server controls")
        server_controls.pack(fill="x", pady=(0, 12))
        controls = ttk.Frame(server_controls)
        controls.pack(fill="x")
        ttk.Button(
            controls,
            text="Start server",
            style="Accent.TButton",
            command=self._start_server,
        ).pack(side="left")
        ttk.Button(
            controls, text="Stop", style="Danger.TButton", command=self._stop_server
        ).pack(side="left", padx=7)
        ttk.Button(controls, text="Restart", command=self._restart_server).pack(
            side="left"
        )
        ttk.Label(
            settings,
            text="Advanced controls are grouped here so the primary installation path stays calm and focused.",
            style="Muted.TLabel",
            wraplength=900,
        ).pack(anchor="w")

        self._refresh_resource_packs()

    @staticmethod
    def _field(parent, label, variable, width=None):
        ttk.Label(parent, text=label).pack(anchor="w", pady=(5, 0))
        entry = ttk.Entry(parent, textvariable=variable)
        if width:
            entry.configure(width=width)
        entry.pack(fill="x")
        return entry

    def _folder_field(self, parent, label, variable):
        ttk.Label(parent, text=label).pack(anchor="w", pady=(5, 0))
        row = ttk.Frame(parent)
        row.pack(fill="x")
        ttk.Entry(row, textvariable=variable).pack(side="left", fill="x", expand=True)
        ttk.Button(
            row, text="Browse", command=lambda: self._browse_folder(variable)
        ).pack(side="left", padx=(4, 0))

    def _browse_folder(self, variable):
        selected = filedialog.askdirectory(
            initialdir=variable.get() or str(Path.home())
        )
        if selected:
            variable.set(selected)

    def _append_log(self, text):
        self.log.configure(state="normal")
        tag = color_tag_for_message(text)
        self.log.insert("end", str(text) + "\n", (tag,))
        self.log.see("end")
        self.log.configure(state="disabled")
        self.logger.info("%s", text)

    def _log(self, text):
        self.after(0, self._append_log, text)

    def _set_status(self, text):
        self.after(0, self.status.set, text)
        self.after(0, self._render_stage_status, text)

    def _render_stage_status(self, status_text):
        """Show honest discrete stages; never invent a percentage for unknown work."""
        normalized = status_text.casefold()
        if "failed" in normalized or "error" in normalized:
            active = getattr(self, "_active_stage", 0)
            for i, label in enumerate(self._stage_labels):
                if i < active:
                    label.configure(
                        text=f"✓  {i + 1:02d}  {self._stage_names[i]}",
                        foreground=self.palette["green"],
                    )
                elif i == active:
                    label.configure(
                        text=f"!  {i + 1:02d}  {self._stage_names[i]}",
                        foreground=self.palette["red"],
                    )
                else:
                    label.configure(
                        text=f"○  {i + 1:02d}  {self._stage_names[i]}",
                        foreground=self.palette["muted"],
                    )
            return
        if "ready to start" in normalized:
            active = len(self._stage_names) - 1
        elif (
            "server pack" in normalized
            or "waiting" in normalized
            or "opening" in normalized
        ):
            active = 0
        elif "validat" in normalized or "startup" in normalized:
            active = 5
        elif (
            "assembl" in normalized
            or "extract" in normalized
            or "installing server pack" in normalized
        ):
            active = 4
        elif "download" in normalized or "playwright" in normalized:
            active = 3
        elif "dependenc" in normalized:
            active = 2
        elif (
            "compatib" in normalized
            or "review" in normalized
            or "manifest" in normalized
        ):
            active = 1
        else:
            return
        self._active_stage = active
        for i, label in enumerate(self._stage_labels):
            if i < active:
                label.configure(
                    text=f"✓  {i + 1:02d}  {self._stage_names[i]}",
                    foreground=self.palette["green"],
                )
            elif i == active:
                label.configure(
                    text=f"→  {i + 1:02d}  {self._stage_names[i]}",
                    foreground=self.palette["purple"],
                )
            else:
                label.configure(
                    text=f"○  {i + 1:02d}  {self._stage_names[i]}",
                    foreground=self.palette["muted"],
                )

    def _read_compatibility_override_lines(self):
        """Parse the shared compatibility override editor into an ordered map."""
        overrides = {}
        for line_number, raw_line in enumerate(
            self.compatibility_overrides_text.get("1.0", "end").splitlines(), 1
        ):
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if "=" not in line:
                raise ValueError(
                    f"Compatibility override line {line_number} must use projectID:fileID=POLICY."
                )
            key, value = (part.strip() for part in line.split("=", 1))
            if not key or not value:
                raise ValueError(
                    f"Invalid compatibility override on line {line_number}."
                )
            overrides[key] = value.upper()
        return overrides

    def _write_compatibility_override_lines(self, overrides):
        self.compatibility_overrides_text.delete("1.0", "end")
        self.compatibility_overrides_text.insert(
            "1.0",
            "\n".join(f"{key}={value}" for key, value in sorted(overrides.items())),
        )
        self._refresh_client_exclusions()

    def _toggle_advanced_compatibility(self, button, body):
        """Show or hide optional manual compatibility controls."""
        if self.advanced_compatibility_open.get():
            body.pack_forget()
            self.advanced_compatibility_open.set(False)
            button.configure(text="Advanced: manual compatibility overrides ▸")
        else:
            body.pack(fill="x", pady=(0, 12))
            self.advanced_compatibility_open.set(True)
            button.configure(text="Advanced: manual compatibility overrides ▾")

    def _refresh_client_exclusions(self):
        if not hasattr(self, "client_exclusion_tree"):
            return
        for item in self.client_exclusion_tree.get_children():
            self.client_exclusion_tree.delete(item)
        try:
            overrides = self._read_compatibility_override_lines()
        except ValueError:
            return
        for key, value in sorted(overrides.items()):
            if (
                value not in {"CLIENT_ONLY", "EXCLUDE"}
                or ":" not in key
                or key.startswith("file:")
            ):
                continue
            project_id, file_id = key.split(":", 1)
            if project_id.isdigit() and file_id.isdigit():
                self.client_exclusion_tree.insert(
                    "",
                    "end",
                    iid=key,
                    values=(project_id, file_id, "Exclude from server"),
                )

    def _add_client_exclusion(self):
        project_id = self.client_exclusion_project.get().strip()
        file_id = self.client_exclusion_file.get().strip()
        if not project_id.isdigit() or not file_id.isdigit():
            messagebox.showerror(
                "Invalid CurseForge IDs", "Enter numeric project and file IDs."
            )
            return
        try:
            overrides = self._read_compatibility_override_lines()
        except ValueError as exc:
            messagebox.showerror("Compatibility rules need attention", str(exc))
            return
        overrides[f"{project_id}:{file_id}"] = "CLIENT_ONLY"
        self._write_compatibility_override_lines(overrides)
        self.client_exclusion_project.set("")
        self.client_exclusion_file.set("")
        self.status.set(
            f"Client-only exclusion added for {project_id}:{file_id} — save to keep it"
        )

    def _remove_client_exclusion(self):
        selected = self.client_exclusion_tree.selection()
        if not selected:
            messagebox.showinfo(
                "Choose an exclusion", "Select one or more exclusions to remove."
            )
            return
        try:
            overrides = self._read_compatibility_override_lines()
        except ValueError as exc:
            messagebox.showerror("Compatibility rules need attention", str(exc))
            return
        for key in selected:
            overrides.pop(key, None)
        self._write_compatibility_override_lines(overrides)
        self.status.set(
            "Selected client-only exclusions removed — save to keep the change"
        )

    def _save_settings(self):
        memory = int(self.ram.get())
        players = int(self.max_players.get())
        if memory < 512:
            raise ValueError("Maximum RAM must be at least 512 MB.")
        if players < 1:
            raise ValueError("Maximum players must be at least one.")
        parsed_overrides = self._read_compatibility_override_lines()
        overrides = {}
        for key, value in parsed_overrides.items():
            if value not in {
                "EXCLUDE",
                "SERVER_ONLY",
                "CLIENT_AND_SERVER",
                "SERVER_REQUIRED",
                "BOTH_SIDES",
                "CLIENT_ONLY",
                "UNKNOWN",
            }:
                raise ValueError(
                    f"Invalid compatibility override '{value}' for '{key}'."
                )
            if ":" not in key and not key.startswith("file:"):
                raise ValueError(
                    f"Override '{key}' must identify a project:file pair or file:path."
                )
            overrides[key] = {
                "SERVER_REQUIRED": "SERVER_ONLY",
                "BOTH_SIDES": "CLIENT_AND_SERVER",
            }.get(value, value)
        self.config.update(
            {
                "install_dir": self.install_dir.get().strip(),
                "download_dir": self.download_dir.get().strip(),
                "server_pack_url": self.pack_page.get().strip(),
                "max_ram_mb": memory,
                "max_players": players,
                "motd": self.motd.get(),
                "validate_server_startup": True,
                "namecheap_hostname": self._ddns_hostname(),
                "ddns_update_interval": int(self.ddns_interval.get()),
                "accept_eula": False,
                "unknown_mod_policy": self.unknown_mod_policy.get(),
                "unknown_mod_policy_user_set": True,
                "mod_compatibility_overrides": overrides,
            }
        )
        self._persist_config()

    def _persist_config(self):
        CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        CONFIG_PATH.write_text(json.dumps(self.config, indent=2), encoding="utf-8")

    def _build_download_queue(self, parent):
        panel = ttk.LabelFrame(parent, text="Download queue", padding=8)
        panel.pack(fill="x", pady=(0, 10))
        browser_row = ttk.Frame(panel)
        browser_row.pack(fill="x")
        self.playwright_status_text = tk.StringVar(
            value="Checking Playwright Chromium..."
        )
        ttk.Label(browser_row, textvariable=self.playwright_status_text).pack(
            side="left", fill="x", expand=True
        )
        self.playwright_setup_button = ttk.Button(
            browser_row,
            text="Set up Browser",
            command=self._setup_playwright,
        )
        self.playwright_setup_button.pack(side="right")

        columns = (
            "file",
            "source",
            "identity",
            "status",
            "progress",
            "validation",
            "destination",
            "error",
        )
        self.download_queue = ttk.Treeview(
            panel, columns=columns, show="headings", height=4, selectmode="browse"
        )
        widths = {
            "file": 130,
            "source": 90,
            "identity": 105,
            "status": 90,
            "progress": 60,
            "validation": 115,
            "destination": 150,
            "error": 180,
        }
        for column in columns:
            self.download_queue.heading(column, text=column.title())
            self.download_queue.column(
                column, width=widths[column], stretch=column == "error"
            )
        self.download_queue.pack(fill="x", pady=(5, 4))
        controls = ttk.Frame(panel)
        controls.pack(fill="x")
        ttk.Button(controls, text="Pause", command=self._pause_download).pack(
            side="left"
        )
        ttk.Button(controls, text="Resume", command=self._resume_download).pack(
            side="left", padx=(4, 0)
        )
        ttk.Button(controls, text="Retry", command=self._retry_download).pack(
            side="left", padx=(4, 0)
        )
        ttk.Button(
            controls, text="Cancel", command=self._cancel_selected_download
        ).pack(side="left", padx=(4, 0))

    def _download_job_updated(self, snapshot):
        try:
            self.after(0, self._render_download_job, snapshot)
        except tk.TclError:
            self.logger.info(
                "Download queue UI is closing; ignored an update for %s.",
                snapshot["job_id"],
            )

    def _render_download_job(self, snapshot):
        identity = ""
        if snapshot.get("project_id") is not None:
            identity = f"{snapshot['project_id']}:{snapshot['file_id']}"
        if snapshot.get("version"):
            identity += f" {snapshot['version']}"
        progress = snapshot.get("progress")
        progress_text = (
            f"{progress:.0f}%" if progress is not None and progress > 0 else "..."
        )
        values = (
            snapshot["file_name"],
            snapshot["source"],
            identity,
            snapshot["status"],
            progress_text,
            snapshot["validation_result"],
            snapshot["destination"],
            snapshot["error"],
        )
        job_id = snapshot["job_id"]
        if self.download_queue.exists(job_id):
            self.download_queue.item(job_id, values=values)
        else:
            self.download_queue.insert("", "end", iid=job_id, values=values)

    def _selected_download_job(self):
        selection = self.download_queue.selection()
        if not selection:
            messagebox.showinfo(
                "Select a download", "Select a download queue row first."
            )
            return None
        return selection[0]

    def _pause_download(self):
        job_id = self._selected_download_job()
        if job_id:
            try:
                self.download_manager.pause(job_id)
            except RuntimeError as exc:
                messagebox.showerror("Could not pause download", str(exc))

    def _resume_download(self):
        job_id = self._selected_download_job()
        if job_id:
            try:
                self.download_manager.resume(job_id)
            except RuntimeError as exc:
                messagebox.showerror("Could not resume download", str(exc))

    def _retry_download(self):
        job_id = self._selected_download_job()
        if job_id:
            try:
                job = self.download_manager.retry(job_id)
                self._render_download_job(job.snapshot())
                if self.download_queue.exists(job.job_id):
                    self.download_queue.selection_set(job.job_id)
                    self.download_queue.focus(job.job_id)
            except RuntimeError as exc:
                messagebox.showerror("Could not retry download", str(exc))

    def _cancel_selected_download(self):
        job_id = self._selected_download_job()
        if job_id:
            try:
                self.download_manager.cancel(job_id)
            except RuntimeError as exc:
                messagebox.showerror("Could not cancel download", str(exc))

    def _refresh_playwright_status(self):
        ready, description = playwright_status()
        self.playwright_status_text.set(description)
        self.playwright_setup_button.configure(state="disabled" if ready else "normal")

    def _setup_playwright(self):
        if not messagebox.askyesno(
            "Set up Playwright Chromium",
            "This installs Playwright (if needed) and its Chromium browser from the configured "
            "Python package and Playwright download sources. Continue?",
        ):
            return
        self.playwright_setup_button.configure(state="disabled")
        self.playwright_status_text.set("Installing Playwright Chromium...")

        def install():
            try:
                setup_playwright(sys.executable, ROOT / "requirements.txt")
            except (OSError, subprocess.CalledProcessError) as exc:
                LOGGER.exception("Playwright Chromium setup failed.")
                self.after(
                    0,
                    self._playwright_setup_finished,
                    f"Browser setup failed: {exc}",
                )
                return
            self.after(0, self._refresh_playwright_status)

        threading.Thread(target=install, name="playwright-setup", daemon=True).start()

    def _playwright_setup_finished(self, message):
        self.playwright_status_text.set(message)
        self.playwright_setup_button.configure(state="normal")
        messagebox.showerror("Playwright setup failed", message)

    def _close_app(self):
        if hasattr(self, "download_manager"):
            self.download_manager.cancel_active()
            self.download_manager.close(wait=False)
        self.destroy()
        shutdown(self.logger)

    def _resource_pack_library(self):
        configured = self.config.get("resource_pack_library_dir", "")
        if configured:
            if not isinstance(configured, str):
                raise ResourcePackError(
                    "Configured resource-pack library path must be a string."
                )
            return Path(configured).expanduser()
        return Path(self.install_dir.get()).expanduser() / "resource-pack-library"

    def _build_resource_pack_dashboard(self, parent):
        panel = ttk.LabelFrame(parent, text="Resource packs", padding=8)
        panel.pack(fill="x", pady=(0, 10))
        ttk.Label(
            panel,
            text=(
                "Validated ZIP resource packs are kept in a local library, not loaded by the dedicated server. "
                "Players need a publicly hosted HTTPS download URL for distribution."
            ),
            wraplength=680,
        ).pack(anchor="w")
        columns = ("validation", "shader", "size", "sha1", "distribution")
        self.resource_pack_tree = ttk.Treeview(
            panel, columns=columns, show="headings", height=4, selectmode="browse"
        )
        for column, title, width in (
            ("validation", "ZIP status", 90),
            ("shader", "Shader", 75),
            ("size", "Size", 75),
            ("sha1", "SHA-1", 205),
            ("distribution", "Distribution", 100),
        ):
            self.resource_pack_tree.heading(column, text=title)
            self.resource_pack_tree.column(
                column, width=width, stretch=column == "sha1"
            )
        self.resource_pack_tree.pack(fill="x", pady=(6, 4))
        self.resource_pack_tree.bind(
            "<<TreeviewSelect>>", self._show_selected_resource_pack
        )
        ttk.Label(panel, textvariable=self.resource_pack_details, wraplength=680).pack(
            anchor="w"
        )
        actions = ttk.Frame(panel)
        actions.pack(fill="x", pady=(4, 2))
        ttk.Button(actions, text="Add ZIP", command=self._add_resource_pack).pack(
            side="left"
        )
        ttk.Button(
            actions, text="Replace selected", command=self._replace_resource_pack
        ).pack(side="left", padx=(4, 0))
        ttk.Button(
            actions, text="Remove selected", command=self._remove_selected_resource_pack
        ).pack(side="left", padx=(4, 0))
        ttk.Button(actions, text="Refresh", command=self._refresh_resource_packs).pack(
            side="left", padx=(4, 0)
        )
        distribution = ttk.Frame(panel)
        distribution.pack(fill="x", pady=(5, 0))
        ttk.Checkbutton(
            distribution,
            text="Enable server resource-pack distribution",
            variable=self.resource_pack_distribution_enabled,
        ).pack(anchor="w")
        ttk.Label(distribution, text="Public HTTPS resource-pack URL").pack(anchor="w")
        download_row = ttk.Frame(distribution)
        download_row.pack(fill="x")
        self.resource_pack_download_url = tk.StringVar()
        ttk.Label(download_row, text="Download URL").pack(side="left")
        ttk.Entry(download_row, textvariable=self.resource_pack_download_url).pack(
            side="left", fill="x", expand=True, padx=(4, 0)
        )
        ttk.Button(
            download_row, text="Download ZIP", command=self._download_resource_pack
        ).pack(side="left", padx=(4, 0))
        url_row = ttk.Frame(distribution)
        url_row.pack(fill="x")
        ttk.Entry(url_row, textvariable=self.resource_pack_url).pack(
            side="left", fill="x", expand=True
        )
        ttk.Button(
            url_row, text="Apply", command=self._apply_resource_pack_distribution
        ).pack(side="left", padx=(4, 0))
        ttk.Label(
            panel,
            textvariable=self.resource_pack_feedback,
            foreground="#ff77c8",
            wraplength=680,
        ).pack(anchor="w", pady=(4, 0))

    def _resource_pack_rules(self):
        rules = self.config.get("resource_pack_exclusion_rules", [])
        if not isinstance(rules, list):
            raise ResourcePackError("Configured shader exclusion rules must be a list.")
        return rules

    @staticmethod
    def _format_resource_pack_size(size_bytes):
        if size_bytes < 1024 * 1024:
            return f"{size_bytes / 1024:.1f} KB"
        return f"{size_bytes / (1024 * 1024):.1f} MB"

    def _refresh_resource_packs(self):
        try:
            library = self._resource_pack_library()
            packs = list_resource_packs(library, self._resource_pack_rules())
            report = read_resource_pack_report(library)
        except (OSError, ResourcePackError) as exc:
            self.resource_pack_feedback.set(
                f"Could not read resource-pack library: {exc}"
            )
            self._append_log(f"Resource-pack library error: {exc}")
            return

        for item in self.resource_pack_tree.get_children():
            self.resource_pack_tree.delete(item)
        selected_filename = self.resource_pack_distribution_filename
        for info in packs:
            validation = (
                "Valid ZIP"
                if info.valid_zip
                else ("Shader excluded" if info.is_shader_pack else "Invalid ZIP")
            )
            distributed = (
                "Enabled"
                if self.resource_pack_distribution_enabled.get()
                and info.filename == selected_filename
                else (
                    "Enabled (other)"
                    if self.resource_pack_distribution_enabled.get()
                    else "Disabled"
                )
            )
            self.resource_pack_tree.insert(
                "",
                "end",
                iid=info.filename,
                values=(
                    validation,
                    "Excluded" if info.is_shader_pack else "No",
                    self._format_resource_pack_size(info.size_bytes),
                    info.sha1,
                    distributed,
                ),
            )
        latest_shader = next(
            (
                event
                for event in reversed(report["events"])
                if event.get("status") == "shader_excluded"
            ),
            None,
        )
        if latest_shader:
            self.resource_pack_feedback.set(
                f"Shader pack excluded: {latest_shader.get('filename', 'unknown file')}. "
                f"{latest_shader.get('reason', '')}"
            )
        else:
            self.resource_pack_feedback.set(
                "Local ZIPs stay in this server's library; remote players need a publicly hosted HTTPS URL."
            )
        if selected_filename in self.resource_pack_tree.get_children():
            self.resource_pack_tree.selection_set(selected_filename)

    def _show_selected_resource_pack(self, _event=None):
        selection = self.resource_pack_tree.selection()
        if not selection:
            self.resource_pack_details.set("")
            return
        filename = selection[0]
        try:
            packs = list_resource_packs(
                self._resource_pack_library(), self._resource_pack_rules()
            )
        except (OSError, ResourcePackError) as exc:
            self.resource_pack_details.set(str(exc))
            return
        for info in packs:
            if info.filename == filename:
                details = info.description or info.reason or "No description provided."
                self.resource_pack_details.set(
                    f"{filename}: {details}  SHA-1: {info.sha1}"
                )
                return

    def _choose_resource_pack_zip(self):
        selected = filedialog.askopenfilename(
            title="Select a resource-pack ZIP",
            initialdir=str(Path.home()),
            filetypes=[("ZIP resource packs", "*.zip")],
        )
        return Path(selected).expanduser() if selected else None

    def _add_resource_pack(self):
        source = self._choose_resource_pack_zip()
        if source is None:
            return
        try:
            try:
                result = install_resource_pack(
                    source,
                    self._resource_pack_library(),
                    self._resource_pack_rules(),
                )
            except FileExistsError as exc:
                if not messagebox.askyesno(
                    "Replace existing resource pack",
                    f"{exc}\n\nReplace the existing ZIP?",
                ):
                    return
                result = install_resource_pack(
                    source,
                    self._resource_pack_library(),
                    self._resource_pack_rules(),
                    replace_filename=source.name,
                    overwrite_confirmed=True,
                )
            self.resource_pack_feedback.set(
                f"{result.status.title()}: {result.info.filename} ({result.info.sha1})"
            )
            self._append_log(
                f"Resource pack {result.status}: {result.info.filename}, "
                f"{self._format_resource_pack_size(result.info.size_bytes)}, SHA-1 {result.info.sha1}."
            )
            self._refresh_resource_packs()
        except (OSError, ResourcePackError, ValueError) as exc:
            messagebox.showerror("Resource pack not installed", str(exc))

    def _download_resource_pack(self):
        url = self.resource_pack_download_url.get().strip()
        if not url:
            messagebox.showinfo(
                "Enter a download URL",
                "Enter an HTTPS URL for a resource-pack ZIP.",
            )
            return
        request = DownloadRequest(
            source="Resource pack URL",
            url=url,
            kind="resource_pack_zip",
        )
        try:
            library = self._resource_pack_library()
            rules = self._resource_pack_rules()
        except (OSError, ResourcePackError) as exc:
            messagebox.showerror("Resource pack download failed", str(exc))
            return

        def download():
            try:
                installed = self.download_manager.download_resource_pack(
                    request,
                    library,
                    rules,
                )
            except (
                OSError,
                ValueError,
                requests.RequestException,
                TimeoutError,
                RuntimeError,
            ) as exc:
                LOGGER.exception("Resource-pack download failed.")
                self.after(
                    0,
                    messagebox.showerror,
                    "Resource pack download failed",
                    str(exc),
                )
                return
            self.after(0, self._resource_pack_download_finished, installed)

        threading.Thread(
            target=download,
            name="resource-pack-download",
            daemon=True,
        ).start()

    def _resource_pack_download_finished(self, installed: Path):
        self.resource_pack_feedback.set(f"Downloaded and validated: {installed.name}")
        self._append_log(f"Resource pack downloaded and validated: {installed}.")
        self._refresh_resource_packs()

    def _replace_resource_pack(self):
        selection = self.resource_pack_tree.selection()
        if not selection:
            messagebox.showinfo(
                "Select a resource pack", "Select the ZIP to replace first."
            )
            return
        source = self._choose_resource_pack_zip()
        if source is None:
            return
        target_filename = selection[0]
        if not messagebox.askyesno(
            "Confirm replacement",
            f"Replace '{target_filename}' with '{source.name}'? The original ZIP will be replaced.",
        ):
            return
        try:
            result = install_resource_pack(
                source,
                self._resource_pack_library(),
                self._resource_pack_rules(),
                replace_filename=target_filename,
                overwrite_confirmed=True,
            )
            if self.resource_pack_distribution_filename == target_filename:
                self.resource_pack_distribution_filename = result.info.filename
                self._apply_resource_pack_distribution()
            self._append_log(
                f"Resource pack {result.status}: {result.info.filename}, SHA-1 {result.info.sha1}."
            )
            self._refresh_resource_packs()
        except (OSError, ResourcePackError, ValueError) as exc:
            messagebox.showerror("Resource pack not replaced", str(exc))

    def _remove_selected_resource_pack(self):
        selection = self.resource_pack_tree.selection()
        if not selection:
            messagebox.showinfo(
                "Select a resource pack", "Select the ZIP to remove first."
            )
            return
        filename = selection[0]
        if not messagebox.askyesno(
            "Remove resource pack",
            f"Remove '{filename}' from the local resource-pack library?",
        ):
            return
        try:
            if (
                self.resource_pack_distribution_enabled.get()
                and self.resource_pack_distribution_filename == filename
            ):
                server_properties = (
                    self._resource_pack_library().parent / "server.properties"
                )
                if server_properties.is_file():
                    configure_resource_pack_distribution(
                        server_properties.parent, False
                    )
                self.resource_pack_distribution_enabled.set(False)
                self.resource_pack_distribution_filename = ""
                self.config["resource_pack_distribution_enabled"] = False
                self.config["resource_pack_distribution_filename"] = ""
                self._persist_config()
            remove_resource_pack(self._resource_pack_library(), filename)
            self._append_log(f"Removed resource pack: {filename}.")
            self._refresh_resource_packs()
        except (OSError, ResourcePackError, ValueError) as exc:
            messagebox.showerror("Resource pack not removed", str(exc))

    def _apply_resource_pack_distribution(self):
        enabled = self.resource_pack_distribution_enabled.get()
        try:
            if enabled:
                selection = self.resource_pack_tree.selection()
                filename = (
                    selection[0]
                    if selection
                    else self.resource_pack_distribution_filename
                )
                if not filename:
                    raise ValueError(
                        "Select an installed resource pack before enabling distribution."
                    )
                pack_path = self._resource_pack_library() / filename
            else:
                pack_path = None
            result = configure_resource_pack_distribution(
                self._resource_pack_library().parent,
                enabled,
                self.resource_pack_url.get(),
                pack_path,
                self._resource_pack_rules(),
            )
            self.resource_pack_distribution_filename = result["filename"]
            self.config.update(
                {
                    "resource_pack_distribution_enabled": result["enabled"],
                    "resource_pack_distribution_url": result["url"],
                    "resource_pack_distribution_filename": result["filename"],
                }
            )
            self._persist_config()
            self.resource_pack_feedback.set(
                "Distribution enabled. Players must be able to access the public HTTPS URL."
                if enabled
                else "Resource-pack distribution disabled in server.properties."
            )
            self._append_log(
                "Resource-pack distribution "
                f"{'enabled' if enabled else 'disabled'}; SHA-1 {result['sha1'] or '(none)'}."
            )
            self._refresh_resource_packs()
        except (OSError, ResourcePackError, ValueError) as exc:
            messagebox.showerror("Resource-pack distribution not updated", str(exc))

    def _begin_install(self):
        if getattr(self, "_install_running", False):
            return
        try:
            self._save_settings()
        except (ValueError, OSError) as exc:
            messagebox.showerror("Settings error", str(exc))
            return
        if not self.pack_page.get().strip():
            messagebox.showerror(
                "Download page required",
                "Enter your dedicated server pack download page URL.",
            )
            return
        eula_prompt = (
            "Minecraft requires you to read and accept its EULA before running a server.\n\n"
            f"Official EULA: {EULA_URL}\n\n"
            "Open the EULA in your browser now. Continue only if you have read and agree to it."
        )
        webbrowser.open(EULA_URL, new=2)
        if not messagebox.askyesno("Minecraft EULA", eula_prompt):
            self._append_log(
                "Installation cancelled because EULA acceptance was not confirmed."
            )
            return
        settings = {
            "install_dir": Path(self.install_dir.get()).expanduser(),
            "download_dir": Path(self.download_dir.get()).expanduser(),
            "ram": int(self.ram.get()),
            "max_players": int(self.max_players.get()),
            "motd": self.motd.get(),
            "validate_startup": True,
            "startup_timeout": max(
                30, int(self.config.get("startup_validation_timeout_seconds", 600))
            ),
            "pack_url": self.pack_page.get().strip(),
        }
        try:
            self.download_manager.set_download_dir(settings["download_dir"])
        except (OSError, RuntimeError) as exc:
            messagebox.showerror("Downloads folder unavailable", str(exc))
            return
        self._monitor_cancel.clear()
        self._install_running = True
        self.install_button.configure(state="disabled")
        self._set_status("Waiting for server pack download")
        self.progress.start(12)
        self._append_log(
            "Starting the configured server-pack page in Playwright Chromium."
        )
        threading.Thread(
            target=self._install_worker, args=(settings,), daemon=True
        ).start()

    def _cancel_download(self):
        self._monitor_cancel.set()
        self.download_manager.cancel_active()
        self._append_log("Download monitoring cancellation requested.")

    def _ask_on_ui_thread(self, callback):
        completed = threading.Event()
        result = {}

        def run_callback():
            try:
                result["value"] = callback()
            except Exception as exc:
                result["error"] = exc
            finally:
                completed.set()

        self.after(0, run_callback)
        if not completed.wait(300):
            raise TimeoutError("Timed out waiting for the installer window.")
        if "error" in result:
            raise result["error"]
        return result.get("value")

    def _select_archive(self, candidates):
        def choose():
            return filedialog.askopenfilename(
                title="Select the downloaded Barkly server pack",
                initialdir=str(Path(self.download_dir.get()).expanduser()),
                filetypes=[("ZIP archives", "*.zip")],
            )

        selected = self._ask_on_ui_thread(choose)
        if not selected:
            raise InterruptedError("No server pack archive was selected.")
        return validate_zip_archive(selected)

    def _select_jar_download(self, candidates):
        def choose():
            return filedialog.askopenfilename(
                title="Select the downloaded CurseForge mod JAR",
                initialdir=str(Path(self.download_dir.get()).expanduser()),
                filetypes=[("Java archives", "*.jar")],
            )

        selected = self._ask_on_ui_thread(choose)
        if not selected:
            raise InterruptedError("No CurseForge mod JAR was selected.")
        selected_path = Path(selected).expanduser().resolve()
        if selected_path not in candidates:
            raise ValueError("Selected JAR was not one of the validated downloads.")
        return selected_path

    def _confirm(self, title, prompt):
        return bool(self._ask_on_ui_thread(lambda: messagebox.askyesno(title, prompt)))

    def _approve_unknown_required_dependency(self, dependency):
        """Legacy callback: unknown compatibility cannot be approved by a yes/no prompt."""
        name = (
            dependency.get("dependency_name")
            or dependency.get("filename")
            or "Unknown dependency"
        )
        project_id = dependency.get("project_id", "unknown")
        file_id = dependency.get("file_id", "unknown")
        self._log(
            f"Unknown compatibility file {name} ({project_id}:{file_id}) remains excluded; "
            "a manual compatibility classification is required before retrying."
        )
        return False

    def _manual_curseforge_download(self, project_id, file_id, filename, page_url):
        if self._monitor_cancel.is_set():
            raise InterruptedError("CurseForge mod downloads were cancelled.")
        download_dir = Path(
            self.config.get("download_dir") or Path.home() / "Downloads"
        ).expanduser()
        self._log(
            f"CurseForge API has no direct URL for project {project_id}, file {file_id}; "
            f"manual download required: {filename}"
        )
        self._ask_on_ui_thread(
            lambda: messagebox.showinfo(
                "Manual CurseForge download required",
                f"Download this exact file from the official CurseForge page:\n\n"
                f"{filename}\nProject ID: {project_id}\nFile ID: {file_id}\n\n"
                "The page will open after you continue. Save the JAR in the configured Downloads folder. "
                "Do not rename it or select a different mod version. "
                "The installer will wait for it and verify its name, archive integrity, and available hash "
                "before adding it to the server.",
            )
        )
        self._set_status(f"Waiting for mod download: {filename}")
        return wait_for_jar_download(
            download_dir,
            filename,
            cancel_event=self._monitor_cancel,
            selection_callback=self._select_jar_download,
            on_start=lambda: open_download_page(page_url),
        )

    def _curseforge_api_key(self):
        key = os.environ.get("CURSEFORGE_API_KEY", "").strip()
        if key:
            return key
        import keyring

        key = keyring.get_password(KEYRING_SERVICE, CURSEFORGE_KEYRING_USER)
        if key:
            return key

        from tkinter import simpledialog

        key = self._ask_on_ui_thread(
            lambda: simpledialog.askstring(
                "CurseForge API key",
                "This server-pack export references mod files hosted by CurseForge.\n"
                "Enter a CurseForge API key to resolve and download those files.\n"
                "The key is never written to installer logs or configuration.",
                show="*",
            )
        )
        if not key or not key.strip():
            raise ValueError(
                "A CurseForge API key is required to download the server pack's mods."
            )
        key = key.strip()
        if self._confirm(
            "Save API key securely?",
            "Store this API key in Windows Credential Manager for future installs?",
        ):
            keyring.set_password(KEYRING_SERVICE, CURSEFORGE_KEYRING_USER, key)
        return key

    def _report_java_runtime(self, installed_version, minecraft_version):
        recommended = recommended_java_version(minecraft_version)
        self._log(f"Using Java {installed_version}.")
        if installed_version != recommended:
            self._log(
                f"Minecraft {minecraft_version} recommends Java {recommended}; "
                f"Java {installed_version} meets the minimum but differs from that recommendation."
            )

    def _install_worker(self, settings):
        try:
            self._log(
                "Opening the configured server-pack page in the automated download queue."
            )
            self._set_status("Downloading server pack")
            server_pack_request = DownloadRequest(
                source="Configured server pack page",
                url=settings["pack_url"],
                kind="server_zip",
                expected_sha256=str(self.config.get("server_pack_sha256", "")),
                destination=str(settings["download_dir"]),
                retryable=True,
            )
            archive = self.download_manager.download_browser(
                server_pack_request,
                selection_callback=self._select_archive,
            )

            validate_zip_archive(archive)
            self._set_status("Reviewing manifest and compatibility")
            inspection = inspect_server_pack(archive)
            for diagnostic in inspection.diagnostics:
                self._log(diagnostic)
            validate_server_pack(archive)
            self._set_status("Resolving required dependencies")
            server_root = settings["install_dir"]
            manifest_backed_prebuilt = (
                inspection.kind == "prebuilt_server" and inspection.manifest is not None
            )
            if (
                inspection.kind in {"curseforge_server_export", "curseforge_modpack"}
                or manifest_backed_prebuilt
            ):
                if not inspection.loader_id:
                    raise ValueError(
                        "The CurseForge manifest does not declare a primary loader."
                    )
                minecraft = inspection.minecraft_version
                java = shutil.which("java")
                if java is None:
                    raise RuntimeError(
                        "Java was not found. Install the required Java runtime from https://adoptium.net/ and try again."
                    )
                installed_java = ensure_compatible_java(java, minecraft)
                self._report_java_runtime(installed_java, minecraft)
                if server_root.exists() and any(server_root.iterdir()):
                    replace_existing = self._confirm(
                        "Replace existing server installation?",
                        "Existing server files will be backed up first. World and server configuration will be "
                        "preserved where possible. Continue with the CurseForge server-pack installation?",
                    )
                    if not replace_existing:
                        raise InterruptedError(
                            "Server installation was cancelled; existing files were left untouched."
                        )
                else:
                    replace_existing = False
                server_dir = install_curseforge_server_pack(
                    archive,
                    server_root,
                    java,
                    self._curseforge_api_key(),
                    accept_eula=True,
                    memory_mb=settings["ram"],
                    replace_existing=replace_existing,
                    max_players=settings["max_players"],
                    motd=settings["motd"],
                    direct_download_urls=self.config.get("curseforge_file_urls", {}),
                    manual_download_callback=self._manual_curseforge_download,
                    verified_file_pages=self.config.get("curseforge_file_pages", {}),
                    compatibility_overrides=self.config.get(
                        "mod_compatibility_overrides", {}
                    ),
                    unknown_mod_policy=self.config.get("unknown_mod_policy", "exclude"),
                    download_manager=self.download_manager,
                    manual_selection_callback=self._select_jar_download,
                    unknown_required_dependency_callback=self._approve_unknown_required_dependency,
                )
                forge = inspection.loader_id.removeprefix("forge-")
                self._set_status("Assembling server")
            else:
                server_root.mkdir(parents=True, exist_ok=True)
                filter_report = {}
                extract_prebuilt_server_pack(
                    archive,
                    server_root,
                    compatibility_overrides=self.config.get(
                        "mod_compatibility_overrides", {}
                    ),
                    unknown_mod_policy=self.config.get("unknown_mod_policy", "exclude"),
                    filter_report=filter_report,
                    unknown_compatibility_callback=self._approve_unknown_required_dependency,
                    expected_minecraft_version=inspection.minecraft_version,
                    expected_loader_id=inspection.loader_id,
                )
                if filter_report.get(
                    "unknown_compatibility_files"
                ) or filter_report.get("skipped_incompatible_files"):
                    filter_report["installation_state"] = "PENDING_REVIEW"
                    filter_report["readiness_blockers"] = [
                        f"{entry.get('filename', 'unknown file')} (project {entry.get('project_id', 'unknown')}, "
                        f"file {entry.get('file_id', 'unknown')}): {entry.get('reason', 'compatibility review required')}"
                        for entry in (
                            filter_report.get("unknown_compatibility_files", [])
                            + filter_report.get("skipped_incompatible_files", [])
                        )
                    ]
                    (server_root / "mod_filter_report.json").write_text(
                        json.dumps(filter_report, indent=2, sort_keys=True) + "\n",
                        encoding="utf-8",
                    )
                    raise RuntimeError(
                        "Unreviewed or incompatible dedicated-server JAR decisions remain. "
                        "Affected JARs were excluded and the partial extraction was preserved; server is NOT READY."
                    )
                self._log(f"Verified and safely extracted: {archive.name}")
                self._set_status("Assembling server")
                minecraft, forge = detect_pack_metadata(server_root)
                java = shutil.which("java")
                if java is None:
                    raise RuntimeError(
                        "Java was not found. Install the required Java runtime from https://adoptium.net/ and try again."
                    )
                installed_java = ensure_compatible_java(java, minecraft)
                self._report_java_runtime(installed_java, minecraft)

                try:
                    server_dir = detect_server_directory(server_root)
                except FileNotFoundError:
                    server_dir = next(
                        (
                            path.parent
                            for path in server_root.rglob("forge-installer.jar")
                        ),
                        server_root,
                    )
                    installer_jar = server_dir / "forge-installer.jar"
                    if installer_jar.is_file():
                        server_dir = install_forge_installer(
                            server_dir, installer_jar, java
                        )
                    elif minecraft and forge:
                        server_dir = install_forge(server_dir, minecraft, forge, java)
                    else:
                        raise
                configure_server(
                    server_dir,
                    port=25565,
                    accept_eula=True,
                    max_players=settings["max_players"],
                    motd=settings["motd"],
                    view_distance=10,
                    simulation_distance=10,
                    server_ip="",
                )
                (server_dir / "mod_filter_report.json").write_text(
                    json.dumps(filter_report, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8",
                )
            self._set_status("Validating server output")
            self._log_compatibility_report(server_dir)
            startup_validation_process = None
            startup_validation_output = None
            startup_ready = False
            if settings["validate_startup"]:
                self._log("Running the required server startup validation.")
                startup_report = validate_server_startup(
                    server_dir,
                    java,
                    settings["ram"],
                    timeout=settings["startup_timeout"],
                )
                startup_validation_process = startup_report.pop("_process", None)
                startup_validation_output = startup_report.pop("_output_buffer", None)
                (server_dir / "startup_validation_report.json").write_text(
                    json.dumps(startup_report, indent=2) + "\n",
                    encoding="utf-8",
                )
                compatibility_report_path = server_dir / "mod_filter_report.json"
                if compatibility_report_path.is_file():
                    try:
                        compatibility_report = json.loads(
                            compatibility_report_path.read_text(encoding="utf-8")
                        )
                    except (OSError, ValueError):
                        compatibility_report = {}
                    compatibility_report["installation_state"] = (
                        "STARTUP_VALIDATED"
                        if startup_report["status"] == "startup_success"
                        else (
                            "STARTUP_PENDING"
                            if startup_report["status"]
                            == "startup_timeout_process_alive"
                            else "STARTUP_FAILED"
                        )
                    )
                    compatibility_report["startup_validation"] = startup_report
                    if startup_report["status"] != "startup_success":
                        compatibility_report.setdefault(
                            "readiness_blockers", []
                        ).append(
                            f"Server startup did not report success: {startup_report['status']}"
                        )
                    compatibility_report_path.write_text(
                        json.dumps(compatibility_report, indent=2, sort_keys=True)
                        + "\n",
                        encoding="utf-8",
                    )
                self._log(
                    f"Startup validation status: {startup_report['status']} "
                    f"(exit code {startup_report['exit_code']})."
                )
                self._log(
                    f"Startup process PID={startup_report.get('process_id')} "
                    f"alive={startup_report.get('process_alive')} "
                    f"output_complete={startup_report.get('output_complete')} "
                    f"cleanup={startup_report.get('cleanup_action')}."
                )
                for line in startup_report["output"]:
                    self._log(line)
                if startup_report["status"] == "startup_timeout_process_alive":
                    self._log(
                        "WARNING: Startup validation timed out while Forge was still alive. "
                        "The process has been retained and will be adopted as the managed server; "
                        "validation remains inconclusive until the live log reaches Done. READY is withheld."
                    )
                elif startup_report["status"] != "startup_success":
                    guidance = {
                        "eula_required": (
                            "The server requires EULA acceptance. Read the official EULA and "
                            "confirm it in the installer before retrying."
                        ),
                        "mod_loading_failure": (
                            "The server reported a mod-loading failure. Review the dependency and "
                            "startup output above."
                        ),
                        "startup_timeout_process_alive": (
                            "The startup validation deadline expired, but the server process is still running. "
                            "Barkly left it running rather than terminating active server initialization. "
                            "Check the live server console/log; startup may still complete."
                        ),
                        "startup_timeout_process_exited": (
                            "The startup deadline expired and the server process has exited before reporting success."
                        ),
                        "fatal_initialization_error": (
                            "Minecraft reported a fatal initialization error. Review the complete startup log."
                        ),
                        "timeout": "The server did not finish starting before the validation timeout.",
                        "unexpected_exit": (
                            "The server exited successfully at the process level without reporting "
                            "a successful startup."
                        ),
                        "unexpected_crash": "The server exited before reporting a successful startup.",
                    }.get(
                        startup_report["status"],
                        "The server did not report a successful startup.",
                    )
                    raise RuntimeError(
                        f"Required startup validation failed "
                        f"({startup_report['status']}): {guidance}"
                    )
                if startup_report["status"] == "startup_success":
                    startup_ready = True
                    self._log(
                        "Server startup validation succeeded; the validation server was stopped."
                    )
                else:
                    startup_ready = False
            self._log(
                f"Server configured for Minecraft {minecraft or 'pack-declared version'} / loader {inspection.loader_id or 'included files'}."
            )
            self.controller = ServerController(server_dir, java, settings["ram"])
            if settings["validate_startup"] and startup_validation_process is not None:
                self.controller.adopt(
                    startup_validation_process, startup_validation_output
                )
            report_path = server_dir / "mod_filter_report.json"
            if report_path.is_file():
                try:
                    compatibility_report = json.loads(
                        report_path.read_text(encoding="utf-8")
                    )
                except (OSError, ValueError):
                    compatibility_report = {}
                compatibility_report["installation_state"] = (
                    "READY" if startup_ready else "STARTUP_PENDING"
                )
                compatibility_report["startup_validation"] = (
                    startup_report
                    if settings["validate_startup"]
                    else {"status": "not_run"}
                )
                if not startup_ready:
                    compatibility_report.setdefault("readiness_blockers", []).append(
                        "Server startup has not yet reported its successful Done state."
                    )
                report_path.write_text(
                    json.dumps(compatibility_report, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8",
                )
            self.config["resource_pack_library_dir"] = str(
                server_dir / "resource-pack-library"
            )
            self._persist_config()
            self.after(0, self._refresh_resource_packs)
            self._set_status("Server pack installed")

            world_url = self.config.get("world_url", "").strip()
            if world_url and self._confirm(
                "Install Barkly world?",
                "Download and install the configured Barkly world archive?",
            ):
                replace_world = False
                if (server_dir / "world").exists():
                    replace_world = self._confirm(
                        "Replace existing world?",
                        "An existing world was found. It will be backed up before replacement. Replace it?",
                    )
                    if not replace_world:
                        self._log(
                            "Keeping the existing world; replacement was declined."
                        )
                if not (server_dir / "world").exists() or replace_world:
                    self._set_status("Installing Barkly world")
                    install_world(
                        world_url,
                        server_dir,
                        ROOT / "downloads" / "barkly-world.zip",
                        replace_existing=replace_world,
                    )
                    self._log("Barkly world installed.")
            else:
                self._log("World installation skipped.")

            self._configure_network(server_dir)
            if startup_ready:
                self._set_status("Ready to start")
                self._log(
                    "Installation complete. Server startup validation succeeded; use Start Server when ready."
                )
            else:
                self._set_status("Startup validation pending — NOT READY")
                self._log(
                    "The partial server build is retained and the live Forge process remains managed, "
                    "but the installer will not mark it READY until startup reports Done."
                )
            self.after(0, self.progress.stop)
            self.after(0, self._finish_install)
        except Exception as exc:
            self.logger.exception("Installer operation failed")
            self._set_status("Installation failed")
            self.after(0, self.progress.stop)
            self.after(0, self._finish_install)
            self._log(f"ERROR: {exc}")
            self.after(0, messagebox.showerror, "Installation failed", str(exc))

    def _log_compatibility_report(self, server_dir):
        """Surface real backend compatibility results in the Activity & Reports view."""
        report_path = Path(server_dir) / "mod_filter_report.json"
        if not report_path.is_file():
            self._log(
                "Compatibility report was not produced by this server-pack format."
            )
            return
        try:
            report = json.loads(report_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            self._log(f"WARNING: Could not read compatibility report: {exc}")
            return
        self._log("Compatibility report summary:")
        self._log(
            f"  Unknown compatibility policy: {report.get('unknown_mod_policy', 'not recorded')}"
        )
        summary = report.get("summary", {})
        for key, label in (
            ("files_discovered", "Files discovered"),
            ("files_found_in_cache", "Files found in cache"),
            ("files_downloaded", "Files downloaded"),
            ("files_inspected", "Files inspected"),
            ("server_compatible_files", "Server-compatible files"),
            ("client_only_files", "Client-only files"),
            ("incompatible_files", "Incompatible files"),
            ("manual_review_files", "Files requiring manual review"),
            (
                "dependencies_satisfied_by_standalone_providers",
                "Dependencies satisfied by standalone providers",
            ),
            (
                "dependencies_satisfied_by_embedded_providers",
                "Dependencies satisfied by embedded providers",
            ),
            ("inspection_cache_hits", "Inspection evidence cache hits"),
            ("inspection_cache_misses", "New archive inspections"),
            ("inspection_cache_invalidated", "Inspection cache entries invalidated"),
            ("manifest_selected_mods_installed", "Manifest-selected mods installed"),
            ("required_dependencies_installed", "Required dependencies installed"),
            ("server_only_mods_installed", "Server-only mods installed"),
            ("client_and_server_mods_installed", "Client-and-server mods installed"),
            (
                "unknown_mods_awaiting_review",
                "Mods awaiting server-compatibility review",
            ),
            (
                "prebuilt_mods_replaced_by_manifest",
                "Bundled mods replaced by pinned manifest files",
            ),
            ("client_only_mods_excluded", "Client-only mods excluded"),
            ("incompatible_mods_excluded", "Incompatible mods excluded"),
            ("optional_dependencies_skipped", "Optional dependencies skipped"),
            ("failed_downloads", "Failed downloads"),
            ("unresolved_dependencies", "Unresolved required dependencies"),
        ):
            if key in summary:
                self._log(f"  {label}: {summary[key]}")
        if summary.get("cached_files_are_not_necessarily_installed"):
            self._log(
                "  Note: a cached file is not necessarily installed; each file still passes validation and policy."
            )
        for cause, count in sorted(report.get("unknown_reason_groups", {}).items()):
            self._log(f"  UNKNOWN review group — {cause}: {count}")
        unknown_entries = report.get("unknown_compatibility_files", [])
        if unknown_entries:
            self._log(
                "  Note: UNKNOWN describes an unverified server-side compatibility decision, "
                "not an unidentified mod. The mod identity is shown below."
            )
        for entry in unknown_entries:
            evidence = "; ".join(
                str(item.get("detail", ""))
                for item in entry.get("evidence", [])
                if isinstance(item, dict) and item.get("detail")
            )
            display_name = (
                entry.get("mod_name")
                or entry.get("display_name")
                or entry.get("name")
                or entry.get("filename")
                or "Unidentified archive"
            )
            self._log(
                f"  REVIEW — {display_name} "
                f"| mod ID: {entry.get('mod_id', 'unknown')} "
                f"| file: {entry.get('filename', 'unnamed')} "
                f"| CurseForge project/file: {entry.get('project_id', 'unknown')}/{entry.get('file_id', 'unknown')} "
                f"| inspected={entry.get('archive_inspected', False)} "
                f"| Minecraft {entry.get('minecraft_version', 'unknown')} "
                f"| loader {entry.get('loader', 'unknown')} "
                f"| cause={entry.get('unknown_reason_category', 'unclassified')} "
                f"| {entry.get('reason', 'No reason recorded')}"
            )
            if evidence:
                self._log(f"    Evidence: {evidence}")
            if entry.get("review_archive"):
                self._log(
                    f"    Preserved for review (not installed): {entry['review_archive']}"
                )

    def _finish_install(self):
        self._install_running = False
        self.install_button.configure(state="normal")

    def _configure_network(self, server_dir):
        try:
            lan_address = detect()["lan_ipv4"]
        except OSError as exc:
            lan_address = "unavailable"
            self._log(f"LAN address detection failed: {exc}")
        try:
            wan_address = public_ipv4()
        except Exception as exc:
            wan_address = "unavailable"
            self._log(f"Public IP lookup failed: {exc}")
        self._log(f"LAN connection: {lan_address}:25565")
        self._log(
            f"Public connection: {wan_address}:25565 (requires router/NAT forwarding)"
        )
        if self._confirm(
            "Windows Firewall", "Add the inbound TCP 25565 Windows Firewall rule?"
        ):
            try:
                self._log(ensure_firewall_rule(25565))
            except (OSError, RuntimeError) as exc:
                self._log(f"Firewall configuration failed: {exc}")
        if self._confirm(
            "Router UPnP", "Ask your router to forward TCP port 25565 using UPnP?"
        ):
            result = add_tcp_mapping(
                25565, lan_address if lan_address != "unavailable" else None
            )
            self._log("UPnP: " + result.get("message", result.get("status", "unknown")))
            external_ip = result.get("external_ip")
            if possible_double_nat(
                external_ip, wan_address if wan_address != "unavailable" else None
            ):
                self._log(
                    "Possible double NAT or CGNAT detected; router forwarding may not be reachable from the internet."
                )
        else:
            self._log("UPnP was not requested. No router settings were changed.")

    def _start_server(self):
        if not self.controller:
            messagebox.showerror(
                "Server not installed",
                "Complete server installation before starting it.",
            )
            return
        try:
            if self.controller.is_running():
                self._append_log("Server is already running.")
                return
            self.controller.start()
            self._was_running = True
            self.status.set("Starting server")
            self._append_log("Server startup requested.")
        except (OSError, RuntimeError, ValueError) as exc:
            self.status.set("Server failed to start")
            self._append_log(f"ERROR: {exc}")
            messagebox.showerror("Could not start server", str(exc))

    def _stop_server(self):
        if self.controller:
            try:
                self.controller.stop()
                self.status.set("Stopped")
                self._append_log("Graceful server stop requested.")
            except (OSError, RuntimeError) as exc:
                self._append_log(f"ERROR stopping server: {exc}")
                messagebox.showerror("Could not stop server", str(exc))

    def _restart_server(self):
        if not self.controller:
            messagebox.showerror(
                "Server not installed",
                "Complete server installation before restarting it.",
            )
            return
        self._stop_server()
        self.after(500, self._start_server)

    def _refresh_console(self):
        if self.controller:
            lines = list(self.controller.output)
            if self._console_cursor > len(lines):
                self._console_cursor = 0
            for line in lines[self._console_cursor :]:
                self._append_log(line)
            self._console_cursor = len(lines)
            running = self.controller.is_running()
            if self._was_running and not running:
                process = self.controller.process
                code = process.poll() if process else None
                self.status.set(
                    "Server stopped" if code == 0 else f"Server crashed (exit {code})"
                )
                self._append_log(f"Server process exited with status {code}.")
                self._was_running = False
            elif running:
                self.status.set("Server running")
        self.after(500, self._refresh_console)

    @staticmethod
    def _store_ddns_secret(hostname, password):
        import keyring

        keyring.set_password(KEYRING_SERVICE, hostname, password)

    def _test_ddns(self):
        hostname = self._ddns_hostname()
        password = self.ddns_password.get()
        if not hostname or not password:
            messagebox.showerror(
                "DDNS settings required",
                "Enter a hostname and Namecheap Dynamic DNS password.",
            )
            return
        try:
            self._save_settings()
            self._store_ddns_secret(hostname, password)
        except Exception as exc:
            messagebox.showerror(
                "Could not save credentials",
                f"Windows credential storage failed: {exc}",
            )
            return
        threading.Thread(
            target=self._ddns_worker, args=(hostname, password), daemon=True
        ).start()

    def _ddns_worker(self, hostname, password):
        try:
            address = update_ddns(hostname, password)
            resolved = verify_ddns(hostname)
            if resolved != address:
                raise RuntimeError(
                    f"DDNS update returned {address}, but DNS currently resolves to {resolved}."
                )
            self._log(f"Namecheap DDNS verified for {hostname} ({resolved}).")
            self.after(0, self.ddns_password.set, "")
        except Exception as exc:
            self.logger.exception("Namecheap DDNS update failed")
            self._log(f"Namecheap DDNS failed: {exc}")
            self.after(0, messagebox.showerror, "Namecheap DDNS failed", str(exc))

    def _auto_ddns_tick(self):
        hostname = self._ddns_hostname()
        if self.auto_ddns.get() and hostname:
            try:
                import keyring

                password = keyring.get_password(KEYRING_SERVICE, hostname)
                if password:
                    threading.Thread(
                        target=self._ddns_if_changed,
                        args=(hostname, password),
                        daemon=True,
                    ).start()
                else:
                    self._append_log(
                        "Automatic DDNS update is enabled, but no saved credential was found."
                    )
            except Exception as exc:
                self._append_log(f"Automatic DDNS credential lookup failed: {exc}")
        try:
            interval = max(60, int(self.ddns_interval.get()))
        except ValueError:
            interval = 300
        self.after(interval * 1000, self._auto_ddns_tick)

    def _ddns_hostname(self):
        hostname = self.hostname.get().strip()
        domain = self.domain.get().strip()
        if domain:
            if not hostname or hostname == "@":
                return domain
            return f"{hostname}.{domain}"
        return hostname

    def _ddns_if_changed(self, hostname, password):
        try:
            current_ip = public_ipv4()
            if getattr(self, "_last_ddns_ip", None) == current_ip:
                return
            updated_ip = update_ddns(hostname, password)
            resolved_ip = verify_ddns(hostname)
            if updated_ip != resolved_ip:
                raise RuntimeError(
                    f"DDNS updated to {updated_ip}, but DNS resolves to {resolved_ip}."
                )
            self._last_ddns_ip = current_ip
            self._log(
                f"Namecheap DDNS updated after public IP change: {hostname} ({resolved_ip})."
            )
        except Exception as exc:
            self.logger.exception("Automatic Namecheap DDNS update failed")
            self._log(f"Automatic Namecheap DDNS update failed: {exc}")


if __name__ == "__main__":
    BarklyInstaller().mainloop()
