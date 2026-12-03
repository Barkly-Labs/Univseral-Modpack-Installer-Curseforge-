"""Browser-based CurseForge compatibility evidence fallback.

This module only reads publicly visible CurseForge pages. It never attempts to
solve CAPTCHAs, bypass authentication, or defeat access controls.
"""
from __future__ import annotations

import hashlib
import html
import json
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from html.parser import HTMLParser
from urllib.parse import urlparse

BROWSER_EVIDENCE_CACHE_SCHEMA = 1
BROWSER_EVIDENCE_ENGINE_VERSION = "1.0.0"
DEFAULT_TTL_SECONDS = 6 * 60 * 60


class _LinkParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links: list[dict] = []
        self._current: dict | None = None

    def handle_starttag(self, tag, attrs):
        if tag.casefold() != "a":
            return
        attributes = {str(k).casefold(): str(v) for k, v in attrs if v is not None}
        href = attributes.get("href", "")
        match = re.search(r"/minecraft/mc-mods/[^/]+/files/(\d+)", href)
        if not match:
            return
        self._current = {
            "file_id": int(match.group(1)),
            "url": href if href.startswith("http") else "https://www.curseforge.com" + href,
            "text_parts": [],
            "attributes": attributes,
        }

    def handle_data(self, data):
        if self._current is not None:
            value = re.sub(r"\s+", " ", data).strip()
            if value:
                self._current["text_parts"].append(value)

    def handle_endtag(self, tag):
        if tag.casefold() == "a" and self._current is not None:
            record = dict(self._current)
            record["text"] = " ".join(record.pop("text_parts", []))
            self.links.append(record)
            self._current = None


class _VisibleTextParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str):
        value = re.sub(r"\s+", " ", data).strip()
        if value:
            self.parts.append(value)


def _normalize_environment(value: str) -> str:
    normalized = re.sub(r"\s+", " ", html.unescape(str(value or ""))).strip().casefold()
    if normalized in {"client & server", "client and server", "server & client", "server and client"}:
        return "client & server"
    if normalized in {"client", "client only", "client-only"}:
        return "client"
    if normalized in {"server", "server only", "server-only"}:
        return "server"
    if normalized in {"not set", "not specified", "unknown"}:
        return "Not Set"
    return ""


def _extract_environment(page_html: str) -> str:
    decoded = html.unescape(page_html or "")
    candidates: list[str] = []
    for match in re.finditer(r"[\"']environment[\"']\s*:\s*[\"']([^\"']+)[\"']", decoded, re.I):
        candidates.append(match.group(1))
    parser = _VisibleTextParser()
    try:
        parser.feed(decoded)
    except Exception:
        pass
    parts = parser.parts
    pattern = re.compile(
        r"\benvironment\b\s*[:：-]?\s*(client\s*(?:&|and)\s*server|server\s*(?:&|and)\s*client|client(?:\s+only)?|server(?:\s+only)?|not\s+set|not\s+specified|unknown)",
        re.I,
    )
    for part in parts:
        match = pattern.search(part)
        if match:
            candidates.append(match.group(1))
    visible = re.sub(r"\s+", " ", re.sub(r"<[^>]*>", " ", decoded))
    match = pattern.search(visible)
    if match:
        candidates.append(match.group(1))
    for candidate in candidates:
        value = _normalize_environment(candidate)
        if value:
            return value
    return ""


def _extract_minecraft_versions(page_html: str) -> list[str]:
    decoded = html.unescape(page_html or "")
    found: list[str] = []
    # CurseForge structured page state frequently carries gameVersion/gameVersions.
    for pattern in (
        r"[\"']gameVersions?[\"']\s*:\s*\[([^\]]+)\]",
        r"[\"']gameVersion[\"']\s*:\s*[\"']([^\"']+)[\"']",
    ):
        for match in re.finditer(pattern, decoded, re.I):
            values = re.findall(r"\"([^\"]+)\"|'([^']+)'", match.group(1)) if "[" in pattern else [(match.group(1), "")]
            for first, second in values:
                value = first or second
                if re.fullmatch(r"\d+\.\d+(?:\.\d+)?(?:[-+][A-Za-z0-9._-]+)?", value.strip()):
                    found.append(value.strip())
    # Visible-label fallback. Keep this label-anchored so unrelated prose does not
    # become compatibility evidence.
    visible = re.sub(r"\s+", " ", re.sub(r"<[^>]*>", " ", decoded))
    for match in re.finditer(
        r"(?:game\s+version|minecraft\s+version|versions?)\s*[:\-]\s*([^|]{1,120})",
        visible,
        re.I,
    ):
        found.extend(re.findall(r"\b\d+\.\d+(?:\.\d+)?\b", match.group(1)))
    return sorted(set(found))


def _extract_loaders(page_html: str) -> list[str]:
    decoded = html.unescape(page_html or "")
    values: list[str] = []
    for match in re.finditer(r"[\"'](?:modLoaders|loaders|modLoader)[\"']\s*:\s*\[([^\]]+)\]", decoded, re.I):
        values.extend(re.findall(r"[\"']([^\"']+)[\"']", match.group(1)))
    return sorted({value.strip().casefold() for value in values if value.strip()})


def _looks_like_access_challenge(text: str) -> bool:
    lowered = re.sub(r"\s+", " ", text or "").casefold()
    markers = (
        "verify you are human",
        "checking your browser",
        "captcha",
        "access denied",
        "sign in to continue",
        "log in to continue",
    )
    return any(marker in lowered for marker in markers)


def extract_page_evidence(page_html: str, url: str, scope: str, retrieved_at: str | None = None) -> dict:
    if scope not in {"exact_file", "project"}:
        raise ValueError("Browser evidence scope must be exact_file or project.")
    content_hash = hashlib.sha256((page_html or "").encode("utf-8", "replace")).hexdigest()
    environment = _extract_environment(page_html)
    evidence = {
        "compatibility_page_url": url,
        "source_url": url,
        "retrieval_method": "playwright_browser",
        "retrieved_at": retrieved_at or datetime.now(timezone.utc).isoformat(),
        "evidence_scope": scope,
        "page_content_sha256": content_hash,
        "browser_evidence_engine_version": BROWSER_EVIDENCE_ENGINE_VERSION,
        "environment": environment or "Not Set",
        "supported_minecraft_versions": _extract_minecraft_versions(page_html),
        "declared_loaders": _extract_loaders(page_html),
        "lookup_status": "success",
        "environment_evidence_available": bool(environment and environment != "Not Set"),
    }
    if not evidence["environment_evidence_available"]:
        evidence["lookup_status"] = "loaded_without_environment"
    return evidence


class BrowserMetadataCache:
    """Persistent exact-URL browser evidence cache with bounded freshness."""

    def __init__(self, path: str | Path, ttl_seconds: int = DEFAULT_TTL_SECONDS):
        self.path = Path(path)
        self.ttl_seconds = max(0, int(ttl_seconds))
        self._data = {"schema_version": BROWSER_EVIDENCE_CACHE_SCHEMA, "entries": {}}
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
            if payload.get("schema_version") == BROWSER_EVIDENCE_CACHE_SCHEMA and isinstance(payload.get("entries"), dict):
                self._data = payload
        except (OSError, ValueError, AttributeError):
            pass

    def get(self, url: str, scope: str) -> dict | None:
        if scope not in {"exact_file", "project", "project_files"}:
            return None
        key = f"{scope}|{url}"
        record = self._data["entries"].get(key)
        if not isinstance(record, dict):
            return None
        try:
            retrieved = datetime.fromisoformat(str(record.get("retrieved_at", "")).replace("Z", "+00:00"))
            age = (datetime.now(timezone.utc) - retrieved).total_seconds()
        except (TypeError, ValueError):
            age = float("inf")
        if age > self.ttl_seconds:
            self._data["entries"].pop(key, None)
            self._save()
            return None
        return dict(record)

    def put(self, evidence: dict) -> dict:
        url = str(evidence.get("source_url") or evidence.get("compatibility_page_url") or "")
        scope = str(evidence.get("evidence_scope") or "")
        if not url or scope not in {"exact_file", "project", "project_files"}:
            raise ValueError("Browser evidence requires a source URL and evidence scope.")
        key = f"{scope}|{url}"
        previous = self._data["entries"].get(key)
        if isinstance(previous, dict) and previous.get("page_content_sha256") != evidence.get("page_content_sha256"):
            evidence = dict(evidence)
            evidence["cache_replaced_previous_hash"] = previous.get("page_content_sha256")
            evidence["cache_invalidated_reason"] = "browser_page_content_changed"
        self._data["entries"][key] = dict(evidence)
        self._save()
        return dict(evidence)

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(prefix=".curseforge-browser-", suffix=".tmp", dir=self.path.parent)
        try:
            with open(fd, "w", encoding="utf-8", closefd=True) as stream:
                json.dump(self._data, stream, indent=2, sort_keys=True)
                stream.write("\n")
                stream.flush()
            Path(temp_name).replace(self.path)
        finally:
            try:
                Path(temp_name).unlink()
            except FileNotFoundError:
                pass


def retrieve_page_evidence(
    url: str,
    scope: str,
    *,
    cache: BrowserMetadataCache | None = None,
    timeout_ms: int = 30000,
    force_refresh: bool = False,
) -> dict:
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.hostname != "www.curseforge.com":
        raise ValueError("Browser metadata retrieval only permits official HTTPS CurseForge pages.")
    if not force_refresh and cache is not None:
        cached = cache.get(url, scope)
        if cached is not None:
            cached["retrieval_method"] = "playwright_browser_cache"
            cached["cache_hit"] = True
            return cached
    try:
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise RuntimeError("Playwright is not installed; browser metadata fallback is unavailable.") from exc

    retrieved_at = datetime.now(timezone.utc).isoformat()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=False)
        context = browser.new_context()
        page = context.new_page()
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            page.wait_for_timeout(750)
            content = page.content()
            visible = page.locator("body").inner_text(timeout=min(timeout_ms, 10000))
            if _looks_like_access_challenge(visible):
                raise PermissionError("CurseForge page presented an authentication/CAPTCHA/access challenge; no bypass was attempted.")
            evidence = extract_page_evidence(content, url, scope, retrieved_at)
            if not evidence.get("environment_evidence_available"):
                # Visible text is authoritative for what the browser actually exposed;
                # do not manufacture a side classification from navigation success.
                evidence["visible_text_sha256"] = hashlib.sha256((visible or "").encode("utf-8", "replace")).hexdigest()
            if cache is not None:
                evidence = cache.put(evidence)
            return evidence
        except PlaywrightTimeoutError as exc:
            raise TimeoutError(f"CurseForge browser metadata page timed out: {url}") from exc
        except PlaywrightError as exc:
            raise RuntimeError(f"CurseForge browser metadata retrieval failed: {exc}") from exc
        finally:
            context.close()
            browser.close()


def extract_project_file_listing(page_html: str, url: str, retrieved_at: str | None = None) -> dict:
    """Extract visible CurseForge file links without trusting them as compatibility."""
    content_hash = hashlib.sha256((page_html or "").encode("utf-8", "replace")).hexdigest()
    parser = _LinkParser()
    try:
        parser.feed(html.unescape(page_html or ""))
    except Exception:
        pass
    files = []
    seen = set()
    for link in parser.links:
        file_id = int(link["file_id"])
        if file_id in seen:
            continue
        seen.add(file_id)
        text = str(link.get("text", "")).strip()
        files.append({
            "id": file_id,
            "fileName": text or f"curseforge-file-{file_id}.jar",
            "browser_file_url": link.get("url", ""),
            "browser_discovered": True,
        })
    return {
        "source_url": url,
        "compatibility_page_url": url,
        "retrieval_method": "playwright_browser",
        "retrieved_at": retrieved_at or datetime.now(timezone.utc).isoformat(),
        "evidence_scope": "project_files",
        "page_content_sha256": content_hash,
        "browser_evidence_engine_version": BROWSER_EVIDENCE_ENGINE_VERSION,
        "lookup_status": "success",
        "files": files,
    }


def retrieve_project_file_listing(
    url: str,
    *,
    cache: BrowserMetadataCache | None = None,
    timeout_ms: int = 30000,
    force_refresh: bool = False,
) -> dict:
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.hostname != "www.curseforge.com":
        raise ValueError("Browser file discovery only permits official HTTPS CurseForge pages.")
    if not force_refresh and cache is not None:
        cached = cache.get(url, "project_files")
        if cached is not None:
            cached["retrieval_method"] = "playwright_browser_cache"
            cached["cache_hit"] = True
            return cached
    try:
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise RuntimeError("Playwright is not installed; browser file discovery is unavailable.") from exc
    retrieved_at = datetime.now(timezone.utc).isoformat()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=False)
        context = browser.new_context()
        page = context.new_page()
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            page.wait_for_timeout(750)
            content = page.content()
            visible = page.locator("body").inner_text(timeout=min(timeout_ms, 10000))
            if _looks_like_access_challenge(visible):
                raise PermissionError("CurseForge page presented an authentication/CAPTCHA/access challenge; no bypass was attempted.")
            evidence = extract_project_file_listing(content, url, retrieved_at)
            evidence["visible_text_sha256"] = hashlib.sha256((visible or "").encode("utf-8", "replace")).hexdigest()
            if cache is not None:
                evidence = cache.put(evidence)
            return evidence
        except PlaywrightTimeoutError as exc:
            raise TimeoutError(f"CurseForge browser file listing timed out: {url}") from exc
        except PlaywrightError as exc:
            raise RuntimeError(f"CurseForge browser file discovery failed: {exc}") from exc
        finally:
            context.close()
            browser.close()
