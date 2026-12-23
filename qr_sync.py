#!/usr/bin/env python3
"""Build QR redirects and a mapping page from the current Wiki.js page tree."""

from __future__ import annotations

import html
import json
import logging
import os
import posixpath
import re
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

LOG = logging.getLogger("qr-sync")
QR_CODE_RE = re.compile(r"\bHQR\d+\b", re.IGNORECASE)
MAX_PAGE_SIZE = 1000


class WikiJsApiError(RuntimeError):
    """Raised when the Wiki.js API cannot provide a complete page snapshot."""


class MappingConflictError(RuntimeError):
    """Raised when a QR code is assigned to multiple pages."""


def normalize_api_url(value: str) -> str:
    value = value.rstrip("/")
    if not value:
        raise ValueError("WIKIJS_BASE_URL must not be empty")
    if value.endswith("/_api"):
        return value
    return f"{value}/_api"


@dataclass(frozen=True)
class Page:
    id: str
    path: str
    title: str
    locale: str
    updated_at: str


class WikiJsApi:
    def __init__(
        self,
        base_url: str,
        site_id: str,
        token: str,
        locale: str,
        write_token: str | None = None,
        timeout: int = 30,
    ) -> None:
        self.base_url = normalize_api_url(base_url)
        self.site_id = urllib.parse.quote(site_id, safe="")
        self.token = token
        self.write_token = write_token or token
        self.locale = locale
        self.timeout = timeout

    def _get_json(self, path: str, query: dict[str, str | int] | None = None) -> dict | list:
        url = f"{self.base_url}{path}"
        if query:
            url += "?" + urllib.parse.urlencode(query)
        request = urllib.request.Request(
            url,
            headers={
                "Accept": "application/json",
                "Authorization": f"Bearer {self.token}",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                body = response.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")
            raise WikiJsApiError(f"Wiki.js API returned HTTP {exc.code}: {detail}") from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            raise WikiJsApiError(f"Could not reach Wiki.js API: {exc}") from exc
        try:
            result = json.loads(body)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise WikiJsApiError("Wiki.js API returned invalid JSON") from exc
        if not isinstance(result, (dict, list)):
            raise WikiJsApiError("Wiki.js API returned an unexpected response")
        return result

    def list_pages(self) -> list[Page]:
        pending_folders = [""]
        visited_folders = set()
        pages: dict[str, Page] = {}

        while pending_folders:
            parent_path = pending_folders.pop()
            if parent_path in visited_folders:
                continue
            visited_folders.add(parent_path)
            offset = 0

            while True:
                query: dict[str, str | int] = {
                    "types": "folder,page",
                    "locale": self.locale,
                    "depth": 1,
                    "limit": MAX_PAGE_SIZE,
                    "offset": offset,
                }
                if parent_path:
                    query["parentPath"] = parent_path
                entries = self._get_json(
                    f"/sites/{self.site_id}/tree",
                    query,
                )
                if not isinstance(entries, list):
                    raise WikiJsApiError("Wiki.js tree API returned an unexpected response")

                for entry in entries:
                    if not isinstance(entry, dict):
                        raise WikiJsApiError("Wiki.js tree API returned an invalid entry")
                    entry_type = entry.get("type")
                    name = entry.get("fileName")
                    folder_path = entry.get("folderPath") or ""
                    if not isinstance(name, str) or not isinstance(folder_path, str):
                        raise WikiJsApiError("Wiki.js tree entry is missing its path")
                    entry_path = posixpath.normpath(
                        posixpath.join(folder_path, name)
                    ).strip("/")

                    if entry_type == "folder":
                        pending_folders.append(entry_path)
                    elif entry_type == "page":
                        page_id = entry.get("id")
                        if not isinstance(page_id, str) or not page_id:
                            raise WikiJsApiError("Wiki.js page entry is missing its ID")
                        page = Page(
                            id=page_id,
                            path=entry_path,
                            title=str(entry.get("title") or name),
                            locale=str(entry.get("locale") or self.locale),
                            updated_at=str(entry.get("updatedAt") or ""),
                        )
                        if page_id in pages and pages[page_id].path != page.path:
                            raise WikiJsApiError(
                                f"Wiki.js returned page {page_id} at multiple paths"
                            )
                        pages[page_id] = page

                if len(entries) < MAX_PAGE_SIZE:
                    break
                offset += len(entries)

        if not pages:
            raise WikiJsApiError(
                "Wiki.js returned no pages; refusing to replace the current QR map"
            )
        return sorted(pages.values(), key=lambda page: page.path.casefold())

    def get_page_content(self, page: Page) -> str:
        page_id = urllib.parse.quote(page.id, safe="")
        result = self._get_json(
            f"/sites/{self.site_id}/pages/{page_id}",
            {"withContent": "true", "locale": page.locale},
        )
        if not isinstance(result, dict):
            raise WikiJsApiError(f"Wiki.js returned invalid page data for {page.path}")
        if isinstance(result.get("page"), dict):
            result = result["page"]
        content = result.get("content")
        if not isinstance(content, str):
            raise WikiJsApiError(
                f"Wiki.js did not return source content for {page.path}; "
                "check the token's page-source permissions"
            )
        return content

    def update_page_content(self, page: Page, content: str, render: str) -> None:
        page_id = urllib.parse.quote(page.id, safe="")
        request = urllib.request.Request(
            f"{self.base_url}/sites/{self.site_id}/pages/{page_id}",
            data=json.dumps(
                {
                    "content": content,
                    "render": render,
                    "reasonForChange": "Refresh QR code mapping",
                }
            ).encode("utf-8"),
            headers={
                "Accept": "application/json",
                "Authorization": f"Bearer {self.write_token}",
                "Content-Type": "application/json",
            },
            method="PATCH",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                body = response.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")
            raise WikiJsApiError(f"Wiki.js API returned HTTP {exc.code}: {detail}") from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            raise WikiJsApiError(f"Could not reach Wiki.js API: {exc}") from exc
        try:
            result = json.loads(body)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise WikiJsApiError("Wiki.js API returned invalid JSON after updating QR catalog") from exc
        if not isinstance(result, dict) or result.get("ok") is not True:
            detail = (
                result.get("message", "unexpected response")
                if isinstance(result, dict)
                else "unexpected response"
            )
            raise WikiJsApiError(f"Wiki.js did not update the QR catalog: {detail}")


def load_cache(path: Path) -> dict[str, dict]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError) as exc:
        LOG.warning("Ignoring unreadable QR cache: %s", exc)
        return {}
    if not isinstance(value, dict) or value.get("version") != 1:
        LOG.warning("Ignoring QR cache with an unknown format")
        return {}
    pages = value.get("pages")
    return pages if isinstance(pages, dict) else {}


def extract_codes(content: str) -> set[str]:
    return {match.group(0).upper() for match in QR_CODE_RE.finditer(content)}


def normalize_page_path(path: str) -> str:
    normalized = posixpath.normpath(path).strip("/")
    if normalized in {"", ".", ".."} or normalized.startswith("../"):
        raise ValueError(f"Invalid Wiki.js page path: {path!r}")
    return normalized


def build_mapping(
    pages: list[Page],
    cached_pages: dict[str, dict],
    api: WikiJsApi,
    excluded_paths: set[str],
    overrides: dict[str, str],
) -> tuple[dict[str, dict[str, str]], dict[str, dict]]:
    current_paths = set()
    codes_by_page: dict[str, set[str]] = {}
    new_cache: dict[str, dict] = {}

    normalized_exclusions = {normalize_page_path(path) for path in excluded_paths}
    for page in pages:
        path = normalize_page_path(page.path)
        if path in normalized_exclusions:
            continue
        if path in current_paths:
            raise WikiJsApiError(f"Wiki.js returned duplicate page path {path!r}")
        current_paths.add(path)
        cached = cached_pages.get(page.id)
        if (
            isinstance(cached, dict)
            and bool(page.updated_at)
            and cached.get("updated_at") == page.updated_at
            and cached.get("path") == path
            and isinstance(cached.get("codes"), list)
        ):
            codes = {
                code for code in cached["codes"]
                if isinstance(code, str) and QR_CODE_RE.fullmatch(code)
            }
        else:
            codes = extract_codes(api.get_page_content(page))
        codes_by_page[path] = codes
        new_cache[page.id] = {
            "updated_at": page.updated_at,
            "path": path,
            "codes": sorted(codes),
        }

    if not current_paths:
        raise WikiJsApiError(
            "No scannable pages remain after exclusions; refusing to replace the QR map"
        )

    owners: dict[str, set[str]] = {}
    for path, codes in codes_by_page.items():
        for code in codes:
            owners.setdefault(code, set()).add(path)

    normalized_overrides = {
        code.upper(): normalize_page_path(path)
        for code, path in overrides.items()
    }
    mapping = {}
    conflicts = {}
    for code, paths in owners.items():
        if len(paths) == 1:
            mapping[code] = {"path": next(iter(paths))}
        elif code in normalized_overrides and normalized_overrides[code] in paths:
            mapping[code] = {"path": normalized_overrides[code]}
        else:
            conflicts[code] = sorted(paths)

    for code, path in normalized_overrides.items():
        if path not in current_paths:
            raise ValueError(f"Override for {code} points to missing page {path!r}")
        if code not in owners:
            raise ValueError(f"Override code {code} was not found on any page")
        elif code not in mapping:
            mapping[code] = {"path": path}

    if conflicts:
        details = "; ".join(
            f"{code}: {', '.join(paths)}" for code, paths in sorted(conflicts.items())
        )
        raise MappingConflictError(
            "QR codes occur on multiple pages without a valid override: " + details
        )

    for code, entry in mapping.items():
        entry["title"] = next(
            page.title for page in pages
            if normalize_page_path(page.path) == entry["path"]
        )

    return mapping, new_cache


def target_url(prefix: str, path: str) -> str:
    parsed = urllib.parse.urlsplit(prefix)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("QR_PREFIX must be an absolute http(s) URL")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("QR_PREFIX must not contain credentials, query, or fragment")
    encoded_path = urllib.parse.quote(normalize_page_path(path), safe="/-._~")
    return f"{prefix.rstrip('/')}/{encoded_path}"


def render_redirect_map(mapping: dict[str, dict[str, str]], prefix: str, not_found_url: str) -> str:
    lines = [f"default {json.dumps(not_found_url)};"]
    codes = sorted(mapping, key=lambda code: int(code[3:]))
    for code in codes:
        url = target_url(prefix, mapping[code]["path"])
        lines.append(f"{json.dumps('/' + code)} {json.dumps(url)};")
    return "\n".join(lines) + "\n"


def render_json_map(mapping: dict[str, dict[str, str]], prefix: str) -> str:
    result = {
        code: {
            "path": mapping[code]["path"],
            "title": mapping[code]["title"],
            "url": target_url(prefix, mapping[code]["path"]),
        }
        for code in sorted(mapping, key=lambda value: int(value[3:]))
    }
    return json.dumps(result, ensure_ascii=False, indent=2) + "\n"


def format_last_updated(updated_at: datetime | None = None) -> str:
    timestamp = updated_at or datetime.now(timezone.utc)
    return timestamp.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def render_mapping_html(mapping: dict[str, dict[str, str]], prefix: str) -> str:
    rows = []
    last_updated = format_last_updated()
    for code in sorted(mapping, key=lambda value: int(value[3:])):
        entry = mapping[code]
        url = target_url(prefix, entry["path"])
        rows.append(
            "<tr><td><a href=\""
            + html.escape(url, quote=True)
            + "\">"
            + html.escape(code)
            + "</a></td><td><a href=\""
            + html.escape(url, quote=True)
            + "\">"
            + html.escape(entry["title"])
            + "</a></td><td>"
            + html.escape(entry["path"])
            + "</td></tr>"
        )
    return (
        "<!doctype html>\n<html lang=\"en\">\n<head>\n"
        "<meta charset=\"utf-8\">\n<meta name=\"viewport\" "
        "content=\"width=device-width, initial-scale=1\">\n"
        "<title>QR code mapping</title>\n"
        "<style>body{font:16px system-ui,sans-serif;max-width:70rem;margin:2rem auto;"
        "padding:0 1rem}table{border-collapse:collapse;width:100%}th,td{text-align:left;"
        "padding:.4rem .7rem;border-bottom:1px solid #ccc}code{white-space:nowrap}</style>\n"
        "</head>\n<body>\n<h1>QR code mapping</h1>\n"
        f"<p>Last updated: <time datetime=\"{last_updated}\">{last_updated}</time></p>\n"
        f"<p>{len(mapping)} codes</p>\n"
        "<table><thead><tr><th>Code</th><th>Page</th><th>Path</th></tr></thead><tbody>\n"
        + "\n".join(rows)
        + "\n</tbody></table>\n</body>\n</html>\n"
    )


def load_published_mapping(path: Path) -> dict[str, dict[str, str]]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(value, dict):
        raise ValueError("Published QR map is not a JSON object")
    mapping = {}
    for code, entry in value.items():
        if (
            not isinstance(code, str)
            or not QR_CODE_RE.fullmatch(code)
            or not isinstance(entry, dict)
            or not isinstance(entry.get("path"), str)
            or not isinstance(entry.get("title"), str)
        ):
            raise ValueError("Published QR map contains an invalid entry")
        mapping[code] = {"path": entry["path"], "title": entry["title"]}
    return mapping


def escape_markdown(value: str) -> str:
    escaped = html.escape(value, quote=False)
    for character in "\\`*_{}[]()#+-.!|>":
        escaped = escaped.replace(character, f"\\{character}")
    return escaped


def render_catalog(
    mapping: dict[str, dict[str, str]],
    prefix: str,
    error_message: str | None = None,
) -> tuple[str, str]:
    markdown_rows = []
    html_rows = []
    last_updated = format_last_updated()
    for code in sorted(mapping, key=lambda value: int(value[3:])):
        entry = mapping[code]
        url = target_url(prefix, entry["path"])
        escaped_title = escape_markdown(entry["title"])
        escaped_path = escape_markdown(entry["path"])
        markdown_rows.append(
            f"| [{code}]({url}) | [{escaped_title}]({url}) | {escaped_path} |"
        )
        html_rows.append(
            "<tr><td><a href=\""
            + html.escape(url, quote=True)
            + "\">"
            + html.escape(code)
            + "</a></td><td><a href=\""
            + html.escape(url, quote=True)
            + "\">"
            + html.escape(entry["title"])
            + "</a></td><td>"
            + html.escape(entry["path"])
            + "</td></tr>"
        )
    warning_markdown = ""
    warning_html = ""
    if error_message:
        safe_message = " ".join(error_message.split())
        warning_markdown = (
            f"> **QR mapping refresh issue:** {escape_markdown(safe_message)}\n>\n"
            "> The last valid mapping is shown below.\n\n"
        )
        warning_html = (
            '<p><strong>QR mapping refresh issue:</strong> '
            + html.escape(safe_message)
            + "</p>\n<p>The last valid mapping is shown below.</p>\n"
        )
    markdown = (
        "# QR code mapping\n\n"
        f"**Last updated:** {last_updated}\n\n"
        + warning_markdown
        + "| Code | Page | Path |\n| --- | --- | --- |\n"
        + "\n".join(markdown_rows)
        + "\n"
    )
    rendered = (
        "<h1>QR code mapping</h1>\n"
        f'<p>Last updated: <time datetime="{last_updated}">{last_updated}</time></p>\n'
        + warning_html
        + "<table><thead><tr><th>Code</th><th>Page</th><th>Path</th></tr></thead><tbody>\n"
        + "\n".join(html_rows)
        + "\n</tbody></table>\n"
    )
    return markdown, rendered


def atomic_write(path: Path, content: str) -> bool:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if path.read_text(encoding="utf-8") == content:
            return False
    except FileNotFoundError:
        pass
    temporary = path.with_name(path.name + ".tmp")
    try:
        with temporary.open("w", encoding="utf-8") as file:
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return True


class QrSynchronizer:
    def __init__(
        self,
        api: WikiJsApi,
        output_dir: Path,
        prefix: str,
        not_found_url: str,
        excluded_paths: set[str],
        overrides: dict[str, str],
        reload_nginx: Callable[[], None] | None = None,
        catalog_path: str | None = None,
    ) -> None:
        self.api = api
        self.output_dir = output_dir
        self.prefix = prefix
        self.not_found_url = not_found_url
        self.excluded_paths = excluded_paths
        self.overrides = overrides
        self.reload_nginx = reload_nginx
        self.catalog_path = (
            normalize_page_path(catalog_path) if catalog_path is not None else None
        )
        self.reload_pending = False

    def sync_once(self) -> bool:
        cache_path = self.output_dir / "cache.json"
        old_cache = load_cache(cache_path)
        pages = self.api.list_pages()
        mapping, new_cache = build_mapping(
            pages,
            old_cache,
            self.api,
            self.excluded_paths,
            self.overrides,
        )
        if self.catalog_path is not None:
            catalog_page = next(
                (
                    page for page in pages
                    if normalize_page_path(page.path) == self.catalog_path
                ),
                None,
            )
            if catalog_page is None:
                raise WikiJsApiError(
                    f"QR catalog page {self.catalog_path!r} does not exist"
                )
            catalog_content, catalog_render = render_catalog(mapping, self.prefix)
            if self.api.get_page_content(catalog_page) != catalog_content:
                self.api.update_page_content(
                    catalog_page, catalog_content, catalog_render
                )
        redirect_map = render_redirect_map(mapping, self.prefix, self.not_found_url)
        json_map = render_json_map(mapping, self.prefix)
        mapping_html = render_mapping_html(mapping, self.prefix)

        changed = atomic_write(self.output_dir / "redirect-map.conf", redirect_map)
        if changed:
            self.reload_pending = True
        atomic_write(self.output_dir / "qr-map.json", json_map)
        atomic_write(self.output_dir / "mapping.html", mapping_html)
        atomic_write(
            cache_path,
            json.dumps({"version": 1, "pages": new_cache}, ensure_ascii=False, indent=2) + "\n",
        )

        if self.reload_pending and self.reload_nginx is not None:
            self.reload_nginx()
            self.reload_pending = False
        LOG.info("Synchronized %d QR codes from %d pages", len(mapping), len(pages))
        return changed

    def report_failure(self, error: Exception) -> None:
        if self.catalog_path is None:
            return
        pages = self.api.list_pages()
        catalog_page = next(
            (
                page for page in pages
                if normalize_page_path(page.path) == self.catalog_path
            ),
            None,
        )
        if catalog_page is None:
            raise WikiJsApiError(f"QR catalog page {self.catalog_path!r} does not exist")
        mapping = load_published_mapping(self.output_dir / "qr-map.json")
        error_message = (
            str(error)
            if isinstance(error, MappingConflictError)
            else "The QR map refresh failed. Check service logs for details."
        )
        content, rendered = render_catalog(mapping, self.prefix, error_message)
        if self.api.get_page_content(catalog_page) != content:
            self.api.update_page_content(catalog_page, content, rendered)


def read_overrides(path: str | None) -> dict[str, str]:
    if not path:
        return {}
    value = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(value, dict) or not all(
        isinstance(code, str) and isinstance(page_path, str)
        for code, page_path in value.items()
    ):
        raise ValueError("QR_OVERRIDES_FILE must contain a JSON object of code-to-path strings")
    return value


def _wait_for_nginx(process: subprocess.Popen, timeout: int = 20) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"Nginx exited during startup with status {process.returncode}")
        try:
            with urllib.request.urlopen("http://127.0.0.1:8081/healthz", timeout=1):
                return
        except (urllib.error.URLError, TimeoutError):
            time.sleep(0.2)
    raise RuntimeError("Nginx did not become ready")


def _reload_nginx() -> None:
    subprocess.run(["nginx", "-s", "reload"], check=True, capture_output=True, text=True)


def run() -> int:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(message)s",
    )
    required = ("WIKIJS_SITE_ID", "WIKIJS_TOKEN")
    missing = [name for name in required if not os.environ.get(name)]
    if missing:
        LOG.error("Missing required environment variable(s): %s", ", ".join(missing))
        return 2

    try:
        base_url = os.environ.get("WIKIJS_BASE_URL", "http://127.0.0.1:3000")
        site_id = os.environ["WIKIJS_SITE_ID"]
        token = os.environ["WIKIJS_TOKEN"]
        write_token = os.environ.get("WIKIJS_WRITE_TOKEN") or token
        locale = os.environ.get("WIKIJS_LOCALE", "en")
        prefix = os.environ.get("QR_PREFIX", "https://wiki-js.hal9k.dk")
        not_found_url = os.environ.get(
            "QR_NOT_FOUND_URL",
            "https://wiki-js.hal9k.dk/infrastruktur/it-services/qr/qr-kode_infoside",
        )
        output_dir = Path(os.environ.get("QR_OUTPUT_DIR", "/var/lib/qr-redirect"))
        interval = int(os.environ.get("QR_POLL_INTERVAL_SECONDS", "300"))
        if interval < 15:
            raise ValueError("QR_POLL_INTERVAL_SECONDS must be at least 15")
        excluded_paths = {
            value.strip()
            for value in os.environ.get("QR_EXCLUDED_PATHS", "qr").split(",")
            if value.strip()
        }
        catalog_path = os.environ.get("QR_CATALOG_PATH", "qr").strip()
        if catalog_path:
            catalog_path = normalize_page_path(catalog_path)
            excluded_paths.add(catalog_path)
        else:
            catalog_path = None
        overrides = read_overrides(os.environ.get("QR_OVERRIDES_FILE"))
        target_url(prefix, "health-check")
        target_url(not_found_url, "health-check")
        api = WikiJsApi(base_url, site_id, token, locale, write_token)
        synchronizer = QrSynchronizer(
            api,
            output_dir,
            prefix,
            not_found_url,
            excluded_paths,
            overrides,
            _reload_nginx,
            catalog_path,
        )
    except (KeyError, ValueError, OSError, json.JSONDecodeError) as exc:
        LOG.error("Invalid configuration: %s", exc)
        return 2

    output_dir.mkdir(parents=True, exist_ok=True)
    initial_map = output_dir / "redirect-map.conf"
    if not initial_map.exists():
        atomic_write(initial_map, f"default {json.dumps(not_found_url)};\n")
    nginx = subprocess.Popen(["nginx", "-g", "daemon off;"])
    try:
        _wait_for_nginx(nginx)
        while True:
            if nginx.poll() is not None:
                return int(nginx.returncode or 1)
            try:
                synchronizer.sync_once()
            except Exception as exc:
                LOG.exception("QR map refresh failed; retaining the last valid map")
                try:
                    synchronizer.report_failure(exc)
                except Exception:
                    LOG.exception("Could not publish the QR refresh error to Wiki.js")
            for _ in range(interval):
                if nginx.poll() is not None:
                    return int(nginx.returncode or 1)
                time.sleep(1)
    except KeyboardInterrupt:
        return 0
    finally:
        if nginx.poll() is None:
            nginx.send_signal(signal.SIGTERM)
            try:
                nginx.wait(timeout=10)
            except subprocess.TimeoutExpired:
                nginx.kill()
                nginx.wait()


if __name__ == "__main__":
    sys.exit(run())
