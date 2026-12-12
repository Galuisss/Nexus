"""Automatic content-hash versioning and Service Worker manifest generation."""

from __future__ import annotations

import hashlib
import json
import mimetypes
import posixpath
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from fastapi import HTTPException, Request
from fastapi.responses import FileResponse, Response

HASH_LENGTH = 12
JS_RELATIVE_IMPORT_RE = re.compile(
    r"""(?P<prefix>(?:\bfrom\s+|\bimport\s*\(\s*|\bimport\s+))(?P<quote>['"])(?P<path>\./[^'"?#]+)(?P=quote)"""
)
JS_STATIC_LITERAL_RE = re.compile(r"""(?P<quote>['"])(?P<path>/static/[^'"?#]+)(?P=quote)""")
HTML_ATTR_RE = re.compile(
    r"""(?P<attr>\b(?:src|href))=(?P<quote>["'])(?P<path>[^"'?#]+)(?P=quote)"""
)
CSS_URL_RE = re.compile(r"""url\(\s*(?P<quote>['"]?)(?P<path>[^)'"?#]+)(?P=quote)\s*\)""")
SW_IMPORT_RE = re.compile(
    r"""(?P<prefix>\bfrom\s+)(?P<quote>['"])(?P<path>\./static/[^'"?#]+)(?P=quote)"""
)
SW_CONST_RE = {
    "BUILD": re.compile(r"""^const BUILD = '[^']*';$""", re.MULTILINE),
    "PRECACHE_ASSETS": re.compile(r"""^const PRECACHE_ASSETS = \[[\s\S]*?\];$""", re.MULTILINE),
    "IMMUTABLE_ASSETS": re.compile(r"""^const IMMUTABLE_ASSETS = \[[\s\S]*?\];$""", re.MULTILINE),
    "ICON": re.compile(r"""^const ICON = '([^']+)';$""", re.MULTILINE),
}

HTML_VERSIONED_SUFFIXES = {
    ".js",
    ".mjs",
    ".css",
    ".png",
    ".svg",
    ".webmanifest",
    ".html",
}
PRECACHE_ROOT_SUFFIXES = {".js", ".css", ".svg", ".png", ".webmanifest"}
PRECACHE_VENDOR_SUFFIXES = {".js", ".mjs", ".css", ".html"}
ON_DEMAND_VENDOR_PREFIXES = ("vendor/mermaid.js", "vendor/pdfjs-", "vendor/fonts/")
MEDIA_TYPES = {
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".webmanifest": "application/manifest+json; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".woff2": "font/woff2",
    ".woff": "font/woff",
    ".ttf": "font/ttf",
    ".wasm": "application/wasm",
    ".ftl": "text/plain; charset=utf-8",
}


def _short_hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:HASH_LENGTH]


def _media_type(path: Path) -> str:
    if path.suffix.lower() in MEDIA_TYPES:
        return MEDIA_TYPES[path.suffix.lower()]
    guessed, _ = mimetypes.guess_type(str(path))
    return guessed or "application/octet-stream"


def _normalize_rel(base_dir: str, target: str) -> str | None:
    if target.startswith("/static/"):
        raw = target[len("/static/") :]
    elif target.startswith("./") or target.startswith("../"):
        raw = posixpath.join(base_dir, target)
    elif "://" in target or target.startswith(("/", "#", "data:", "blob:", "mailto:")):
        return None
    else:
        raw = posixpath.join(base_dir, target)
    normalized = posixpath.normpath(raw)
    if normalized in {"", "."} or normalized.startswith("../") or normalized.startswith("/"):
        return None
    return normalized


def _is_on_demand_vendor(rel: str) -> bool:
    return any(rel == prefix or rel.startswith(prefix) for prefix in ON_DEMAND_VENDOR_PREFIXES)


@dataclass(frozen=True)
class AssetRecord:
    rel_path: str
    disk_path: Path
    version: str
    media_type: str
    content: bytes | None  # None means serve directly from disk_path


@dataclass(frozen=True)
class AssetSnapshot:
    build_version: str
    assets: dict[str, AssetRecord]
    precache_assets: tuple[str, ...]
    immutable_assets: tuple[str, ...]
    watched_stats: dict[str, tuple[int, int]]
    dir_stats: dict[str, tuple[int, int]]


class FrontendAssets:
    """Computes Merkle content hashes, rewrites asset references, and serves static files."""

    def __init__(self, static_dir: Path, *, refresh_interval: float = 0.5):
        self.static_dir = Path(static_dir).resolve()
        self.refresh_interval = refresh_interval
        self._lock = threading.RLock()
        self._raw_hash_cache: dict[str, tuple[int, int, str]] = {}
        self._snapshot: AssetSnapshot | None = None
        self._last_checked = 0.0

    def snapshot(self, *, force: bool = False) -> AssetSnapshot:
        with self._lock:
            now = time.monotonic()
            if (
                not force
                and self._snapshot is not None
                and (now - self._last_checked < self.refresh_interval or not self._is_stale())
            ):
                if now - self._last_checked >= self.refresh_interval:
                    self._last_checked = now
                return self._snapshot
            self._snapshot = self._build_snapshot()
            self._last_checked = now
            return self._snapshot

    def _is_stale(self) -> bool:
        snap = self._snapshot
        if snap is None:
            return True
        for rel, expected in snap.dir_stats.items():
            target = self.static_dir if rel == "." else self.static_dir / rel
            try:
                st = target.stat()
            except OSError:
                return True
            if (st.st_mtime_ns, st.st_size) != expected:
                return True
        for rel, expected in snap.watched_stats.items():
            target = self.static_dir / rel
            try:
                st = target.stat()
            except OSError:
                return True
            if (st.st_mtime_ns, st.st_size) != expected:
                return True
        return False

    def _file_exists(self, rel: str) -> Path | None:
        candidate = (self.static_dir / rel).resolve()
        if not candidate.is_relative_to(self.static_dir) or not candidate.is_file():
            return None
        return candidate

    def _raw_hash(self, rel: str, disk_path: Path) -> tuple[str, tuple[int, int]]:
        st = disk_path.stat()
        key = (st.st_mtime_ns, st.st_size)
        cached = self._raw_hash_cache.get(rel)
        if cached and (cached[0], cached[1]) == key:
            return cached[2], key
        digest = _short_hash(disk_path.read_bytes())
        self._raw_hash_cache[rel] = (st.st_mtime_ns, st.st_size, digest)
        return digest, key

    def _managed_rewritten_paths(self) -> set[str]:
        managed: set[str] = set()
        if not self.static_dir.is_dir():
            return managed
        for entry in self.static_dir.iterdir():
            if not entry.is_file():
                continue
            name = entry.name
            if name == "sw.js":
                continue
            if entry.suffix in {".js", ".css"} or name in {
                "index.html",
                "offline.html",
                "manifest.webmanifest",
                "manifest.zh-CN.webmanifest",
            }:
                managed.add(name)
        vendor_dir = self.static_dir / "vendor"
        if vendor_dir.is_dir():
            for entry in vendor_dir.iterdir():
                if entry.is_file() and entry.suffix == ".css":
                    managed.add(entry.relative_to(self.static_dir).as_posix())
            for viewer in vendor_dir.glob("pdfjs-*/web/viewer.html"):
                if viewer.is_file():
                    managed.add(viewer.relative_to(self.static_dir).as_posix())
        return managed

    def _precache_static_paths(self) -> list[str]:
        paths: list[str] = []
        if not self.static_dir.is_dir():
            return paths
        for entry in sorted(self.static_dir.iterdir()):
            if not entry.is_file():
                continue
            name = entry.name
            if name in {"index.html", "offline.html", "manifest.webmanifest", "sw.js"}:
                continue
            if entry.suffix in PRECACHE_ROOT_SUFFIXES:
                paths.append(name)
        vendor_dir = self.static_dir / "vendor"
        if vendor_dir.is_dir():
            for entry in sorted(vendor_dir.iterdir()):
                if not entry.is_file():
                    continue
                rel = entry.relative_to(self.static_dir).as_posix()
                if _is_on_demand_vendor(rel):
                    continue
                if entry.suffix in PRECACHE_VENDOR_SUFFIXES:
                    paths.append(rel)
        return sorted(set(paths))

    def _build_snapshot(self) -> AssetSnapshot:
        watched_stats: dict[str, tuple[int, int]] = {}
        dir_stats: dict[str, tuple[int, int]] = {}
        for directory in (self.static_dir, self.static_dir / "vendor"):
            if directory.is_dir():
                st = directory.stat()
                rel = (
                    "."
                    if directory == self.static_dir
                    else directory.relative_to(self.static_dir).as_posix()
                )
                dir_stats[rel] = (st.st_mtime_ns, st.st_size)

        managed = self._managed_rewritten_paths()
        records: dict[str, AssetRecord] = {}
        referenced_static: set[str] = set()
        visiting: set[str] = set()

        def resolve(rel: str) -> AssetRecord:
            if rel in records:
                return records[rel]
            disk_path = self._file_exists(rel)
            if disk_path is None:
                raise FileNotFoundError(rel)
            raw_digest, stat_key = self._raw_hash(rel, disk_path)
            watched_stats[rel] = stat_key
            if rel not in managed:
                record = AssetRecord(
                    rel_path=rel,
                    disk_path=disk_path,
                    version=raw_digest,
                    media_type=_media_type(disk_path),
                    content=None,
                )
                records[rel] = record
                return record
            if rel in visiting:
                # Cycle fallback: use raw digest so resolution terminates safely.
                return AssetRecord(
                    rel_path=rel,
                    disk_path=disk_path,
                    version=raw_digest,
                    media_type=_media_type(disk_path),
                    content=None,
                )
            visiting.add(rel)
            try:
                rewritten = self._rewrite_file(rel, disk_path, resolve, referenced_static)
            finally:
                visiting.remove(rel)
            encoded = rewritten.encode("utf-8")
            record = AssetRecord(
                rel_path=rel,
                disk_path=disk_path,
                version=_short_hash(encoded),
                media_type=_media_type(disk_path),
                content=encoded,
            )
            records[rel] = record
            return record

        for rel in sorted(managed):
            resolve(rel)

        precache_static = self._precache_static_paths()
        for rel in precache_static:
            resolve(rel)

        precache_urls: list[str] = []
        for entry_name, route in (
            ("index.html", "/"),
            ("offline.html", "/offline.html"),
            ("manifest.webmanifest", "/manifest.webmanifest"),
        ):
            if entry_name in records:
                precache_urls.append(route)
        for rel in precache_static:
            precache_urls.append(f"/static/{rel}?v={records[rel].version}")

        immutable_rels = sorted(
            rel for rel in (set(precache_static) | referenced_static) if rel in records
        )
        immutable_urls = [f"/static/{rel}?v={records[rel].version}" for rel in immutable_rels]

        sw_path = self._file_exists("sw.js")
        sw_raw_hash = ""
        if sw_path is not None:
            sw_raw_hash, sw_stat = self._raw_hash("sw.js", sw_path)
            watched_stats["sw.js"] = sw_stat

        build_hasher = hashlib.sha256()
        for entry_name in ("index.html", "offline.html", "manifest.webmanifest"):
            if entry_name in records:
                build_hasher.update(f"{entry_name}:{records[entry_name].version}\n".encode())
        for url in immutable_urls:
            build_hasher.update(f"{url}\n".encode())
        build_hasher.update(f"sw:{sw_raw_hash}\n".encode())
        build_version = build_hasher.hexdigest()[:HASH_LENGTH]

        if sw_path is not None:
            sw_text = self._render_service_worker(
                sw_path, build_version, precache_urls, immutable_urls, resolve
            )
            sw_bytes = sw_text.encode("utf-8")
            records["sw.js"] = AssetRecord(
                rel_path="sw.js",
                disk_path=sw_path,
                version=_short_hash(sw_bytes),
                media_type="text/javascript; charset=utf-8",
                content=sw_bytes,
            )

        return AssetSnapshot(
            build_version=build_version,
            assets=records,
            precache_assets=tuple(precache_urls),
            immutable_assets=tuple(immutable_urls),
            watched_stats=watched_stats,
            dir_stats=dir_stats,
        )

    def _rewrite_file(
        self,
        rel: str,
        disk_path: Path,
        resolve,
        referenced_static: set[str],
    ) -> str:
        text = disk_path.read_text(encoding="utf-8")
        base_dir = posixpath.dirname(rel)

        def version_of(target_rel: str) -> str | None:
            if self._file_exists(target_rel) is None:
                return None
            record = resolve(target_rel)
            referenced_static.add(target_rel)
            return record.version

        if rel.endswith(".js"):

            def replace_relative(match: re.Match) -> str:
                target = _normalize_rel(base_dir, match.group("path"))
                ver = version_of(target) if target else None
                if not ver:
                    return match.group(0)
                return f"{match.group('prefix')}{match.group('quote')}{match.group('path')}?v={ver}{match.group('quote')}"

            def replace_static_literal(match: re.Match) -> str:
                target = _normalize_rel(base_dir, match.group("path"))
                ver = version_of(target) if target else None
                if not ver:
                    return match.group(0)
                return f"{match.group('quote')}{match.group('path')}?v={ver}{match.group('quote')}"

            text = JS_RELATIVE_IMPORT_RE.sub(replace_relative, text)
            text = JS_STATIC_LITERAL_RE.sub(replace_static_literal, text)
            return text

        if rel.endswith(".html"):

            def replace_html_attr(match: re.Match) -> str:
                raw_path = match.group("path")
                if not raw_path.startswith("/static/"):
                    suffix = posixpath.splitext(raw_path)[1].lower()
                    if suffix not in HTML_VERSIONED_SUFFIXES:
                        return match.group(0)
                target = _normalize_rel(base_dir, raw_path)
                ver = version_of(target) if target else None
                if not ver:
                    return match.group(0)
                return f"{match.group('attr')}={match.group('quote')}{raw_path}?v={ver}{match.group('quote')}"

            return HTML_ATTR_RE.sub(replace_html_attr, text)

        if rel.endswith(".css"):

            def replace_css_url(match: re.Match) -> str:
                raw_path = match.group("path").strip()
                target = _normalize_rel(base_dir, raw_path)
                ver = version_of(target) if target else None
                if not ver:
                    return match.group(0)
                quote = match.group("quote")
                return f"url({quote}{raw_path}?v={ver}{quote})"

            return CSS_URL_RE.sub(replace_css_url, text)

        if rel.endswith(".webmanifest"):
            data = json.loads(text)
            for icon in data.get("icons") or []:
                src = icon.get("src")
                if isinstance(src, str) and src.startswith("/static/"):
                    target = _normalize_rel("", src)
                    ver = version_of(target) if target else None
                    if ver:
                        icon["src"] = f"{src}?v={ver}"
            return json.dumps(data, ensure_ascii=False, indent=2) + "\n"

        return text

    def _render_service_worker(
        self,
        sw_path: Path,
        build_version: str,
        precache_urls: Iterable[str],
        immutable_urls: Iterable[str],
        resolve,
    ) -> str:
        text = sw_path.read_text(encoding="utf-8")

        def replace_sw_import(match: re.Match) -> str:
            raw_path = match.group("path")
            target = raw_path[len("./static/") :]
            if self._file_exists(target) is None:
                return match.group(0)
            ver = resolve(target).version
            return f"{match.group('prefix')}{match.group('quote')}{raw_path}?v={ver}{match.group('quote')}"

        def replace_icon(match: re.Match) -> str:
            raw_path = match.group(1)
            target = _normalize_rel("", raw_path)
            if not target or self._file_exists(target) is None:
                return match.group(0)
            ver = resolve(target).version
            return f"const ICON = '{raw_path}?v={ver}';"

        text = SW_IMPORT_RE.sub(replace_sw_import, text)
        text = SW_CONST_RE["BUILD"].sub(f"const BUILD = '{build_version}';", text, count=1)
        precache_json = json.dumps(list(precache_urls), ensure_ascii=False, indent=2)
        immutable_json = json.dumps(list(immutable_urls), ensure_ascii=False, indent=2)
        text = SW_CONST_RE["PRECACHE_ASSETS"].sub(
            f"const PRECACHE_ASSETS = {precache_json};", text, count=1
        )
        text = SW_CONST_RE["IMMUTABLE_ASSETS"].sub(
            f"const IMMUTABLE_ASSETS = {immutable_json};", text, count=1
        )
        text = SW_CONST_RE["ICON"].sub(replace_icon, text, count=1)
        return text

    def resolve_record(self, rel_path: str) -> AssetRecord | None:
        normalized = posixpath.normpath(rel_path.lstrip("/"))
        if normalized in {"", "."} or normalized.startswith("../"):
            return None
        snap = self.snapshot()
        record = snap.assets.get(normalized)
        if record is not None:
            return record
        disk_path = self._file_exists(normalized)
        if disk_path is None:
            return None
        with self._lock:
            version, _ = self._raw_hash(normalized, disk_path)
        return AssetRecord(
            rel_path=normalized,
            disk_path=disk_path,
            version=version,
            media_type=_media_type(disk_path),
            content=None,
        )

    def serve_entry(
        self, request: Request, name: str, *, media_type: str | None = None
    ) -> Response:
        record = self.resolve_record(name)
        if record is None:
            raise HTTPException(status_code=404, detail="Not Found")
        return self._build_response(
            request,
            record,
            cache_control="no-cache",
            media_type=media_type or record.media_type,
        )

    def serve_static(self, request: Request, path: str) -> Response:
        if "\x00" in path:
            raise HTTPException(status_code=404, detail="Not Found")
        record = self.resolve_record(path)
        if record is None:
            raise HTTPException(status_code=404, detail="Not Found")
        requested_version = request.query_params.get("v")
        cache_control = (
            "public, max-age=31536000, immutable"
            if requested_version == record.version
            else "no-cache"
        )
        return self._build_response(request, record, cache_control=cache_control)

    @staticmethod
    def _etag_matches(header: str | None, etag: str) -> bool:
        if not header:
            return False
        for tag in header.split(","):
            candidate = tag.strip()
            if candidate == "*" or candidate == etag or candidate == f"W/{etag}":
                return True
        return False

    def _build_response(
        self,
        request: Request,
        record: AssetRecord,
        *,
        cache_control: str,
        media_type: str | None = None,
    ) -> Response:
        etag = f'"{record.version}"'
        headers = {
            "Cache-Control": cache_control,
            "ETag": etag,
        }
        if self._etag_matches(request.headers.get("if-none-match"), etag):
            return Response(status_code=304, headers=headers)
        effective_media_type = media_type or record.media_type
        if record.content is not None:
            if request.method == "HEAD":
                headers["Content-Length"] = str(len(record.content))
                return Response(content=b"", media_type=effective_media_type, headers=headers)
            return Response(
                content=record.content, media_type=effective_media_type, headers=headers
            )
        return FileResponse(record.disk_path, media_type=effective_media_type, headers=headers)
