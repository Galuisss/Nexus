"""Tests for automatic content-hash asset versioning and Service Worker generation."""

from __future__ import annotations

import json
import re
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from nexus.app import create_app
from nexus.assets import (
    HTML_ATTR_RE,
    HTML_VERSIONED_SUFFIXES,
    JS_RELATIVE_IMPORT_RE,
    JS_STATIC_LITERAL_RE,
    FrontendAssets,
    _normalize_rel,
)

STATIC_DIR = Path(__file__).resolve().parents[1] / "src/nexus/static"
HARDCODED_VERSION_RE = re.compile(r"\?v=\d+")


class FrontendAssetsTests(unittest.TestCase):
    def test_no_hardcoded_version_queries_in_source(self):
        offenders: list[str] = []
        for path in sorted(STATIC_DIR.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(STATIC_DIR).as_posix()
            if rel.startswith("vendor/") and rel != "vendor/pdfjs-6.5.438/web/viewer.html":
                continue
            if path.suffix not in {".js", ".mjs", ".html", ".css", ".webmanifest"}:
                continue
            if HARDCODED_VERSION_RE.search(path.read_text(encoding="utf-8")):
                offenders.append(rel)
        self.assertEqual(offenders, [], f"Hardcoded ?v= found in: {offenders}")

    def test_all_frontend_asset_references_resolve_and_are_versioned(self):
        assets = FrontendAssets(STATIC_DIR)
        snap = assets.snapshot()

        # Verify every managed JS / HTML / manifest reference targets a real file.
        missing: list[str] = []
        for rel, record in snap.assets.items():
            if record.content is None or rel == "sw.js":
                continue
            raw_text = record.disk_path.read_text(encoding="utf-8")
            rewritten = record.content.decode("utf-8")
            base_dir = Path(rel).parent.as_posix()
            if base_dir == ".":
                base_dir = ""

            if rel.endswith(".js"):
                for pattern in (JS_RELATIVE_IMPORT_RE, JS_STATIC_LITERAL_RE):
                    for match in pattern.finditer(raw_text):
                        ref = match.group("path")
                        target = _normalize_rel(base_dir, ref)
                        if not target or not (STATIC_DIR / target).is_file():
                            missing.append(f"{rel} -> {ref}")
                        else:
                            expected_ver = snap.assets[target].version
                            self.assertIn(f"{ref}?v={expected_ver}", rewritten, rel)
            elif rel.endswith(".html"):
                for match in HTML_ATTR_RE.finditer(raw_text):
                    ref = match.group("path")
                    if not ref.startswith("/static/"):
                        if ref.startswith(("/", "#", "http://", "https://", "data:", "blob:")):
                            continue
                        if Path(ref).suffix.lower() not in HTML_VERSIONED_SUFFIXES:
                            continue
                    target = _normalize_rel(base_dir, ref)
                    if not target or not (STATIC_DIR / target).is_file():
                        missing.append(f"{rel} -> {ref}")
                    else:
                        expected_ver = snap.assets[target].version
                        self.assertIn(f"{ref}?v={expected_ver}", rewritten, rel)
            elif rel.endswith(".webmanifest"):
                data = json.loads(rewritten)
                for icon in data.get("icons") or []:
                    self.assertRegex(icon["src"], r"^/static/.+\?v=[0-9a-f]{12}$")

        self.assertEqual(missing, [])

        # Spot-check key rewritten entry points and dynamic asset references.
        index_html = snap.assets["index.html"].content.decode("utf-8")
        self.assertIn(f"/static/app.js?v={snap.assets['app.js'].version}", index_html)
        self.assertIn(f"/static/style.css?v={snap.assets['style.css'].version}", index_html)
        self.assertIn(f"/static/i18n.js?v={snap.assets['i18n.js'].version}", index_html)

        pdf_js = snap.assets["pdf-viewer.js"].content.decode("utf-8")
        viewer_rel = "vendor/pdfjs-6.5.438/web/viewer.html"
        worker_rel = "vendor/pdfjs-6.5.438/build/pdf.worker.mjs"
        self.assertIn(f"/static/{viewer_rel}?v={snap.assets[viewer_rel].version}", pdf_js)
        self.assertIn(f"/static/{worker_rel}?v={snap.assets[worker_rel].version}", pdf_js)

        mermaid_js = snap.assets["mermaid.js"].content.decode("utf-8")
        self.assertIn(
            f"./vendor/mermaid.js?v={snap.assets['vendor/mermaid.js'].version}", mermaid_js
        )

    def test_sw_splits_precache_and_on_demand_immutable_assets(self):
        assets = FrontendAssets(STATIC_DIR)
        snap = assets.snapshot()

        self.assertIn("/", snap.precache_assets)
        self.assertIn("/offline.html", snap.precache_assets)
        self.assertIn("/manifest.webmanifest", snap.precache_assets)
        self.assertTrue(any(item.startswith("/static/app.js?v=") for item in snap.precache_assets))
        # Large on-demand libraries stay out of install-time precache.
        self.assertFalse(any("vendor/mermaid.js" in item for item in snap.precache_assets))
        self.assertFalse(any("vendor/pdfjs-" in item for item in snap.precache_assets))
        # They remain tracked in IMMUTABLE_ASSETS so activate() can prune stale versions.
        self.assertTrue(any("vendor/mermaid.js?v=" in item for item in snap.immutable_assets))
        self.assertTrue(
            any("vendor/pdfjs-6.5.438/web/viewer.html?v=" in item for item in snap.immutable_assets)
        )
        self.assertTrue(
            any(
                "vendor/pdfjs-6.5.438/build/pdf.worker.mjs?v=" in item
                for item in snap.immutable_assets
            )
        )
        # Vendor KaTeX fonts stay out of precache, are versioned inside katex.css, and stay immutable.
        self.assertFalse(any("vendor/fonts/" in item for item in snap.precache_assets))
        self.assertTrue(
            any("vendor/fonts/KaTeX_AMS-Regular.woff2?v=" in item for item in snap.immutable_assets)
        )
        katex_css = snap.assets["vendor/katex.css"].content.decode("utf-8")
        font_ver = snap.assets["vendor/fonts/KaTeX_AMS-Regular.woff2"].version
        self.assertIn(f"url(fonts/KaTeX_AMS-Regular.woff2?v={font_ver})", katex_css)

        sw_source = snap.assets["sw.js"].content.decode("utf-8")
        self.assertIn(f"const BUILD = '{snap.build_version}';", sw_source)
        self.assertIn(f"./static/copy.js?v={snap.assets['copy.js'].version}", sw_source)
        self.assertIn(
            f"const ICON = '/static/icon-192.png?v={snap.assets['icon-192.png'].version}';",
            sw_source,
        )

    def test_merkle_hash_propagation_isolation_and_hot_reload(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "leaf.js").write_text("export const value = 1;\n", encoding="utf-8")
            (root / "parent.js").write_text(
                "import { value } from './leaf.js';\nconsole.log(value);\n", encoding="utf-8"
            )
            (root / "unrelated.js").write_text("export const other = 42;\n", encoding="utf-8")
            (root / "style.css").write_text("body { color: black; }\n", encoding="utf-8")
            (root / "index.html").write_text(
                '<link rel="stylesheet" href="/static/style.css">'
                '<script type="module" src="/static/parent.js"></script>\n',
                encoding="utf-8",
            )
            (root / "offline.html").write_text("<h1>offline</h1>\n", encoding="utf-8")
            (root / "manifest.webmanifest").write_text(
                '{"name":"Test","icons":[]}\n', encoding="utf-8"
            )
            (root / "sw.js").write_text(
                "const BUILD = 'dev';\n"
                "const PRECACHE_ASSETS = ['/'];\n"
                "const IMMUTABLE_ASSETS = [];\n"
                "const ICON = '/static/icon.png';\n",
                encoding="utf-8",
            )

            assets = FrontendAssets(root, refresh_interval=0)
            before = assets.snapshot()
            self.assertIn(
                f"./leaf.js?v={before.assets['leaf.js'].version}",
                before.assets["parent.js"].content.decode("utf-8"),
            )

            # Modify leaf.js; dependent files update, unrelated files keep their exact hashes.
            (root / "leaf.js").write_text("export const value = 2;\n", encoding="utf-8")
            after = assets.snapshot()

            self.assertNotEqual(before.assets["leaf.js"].version, after.assets["leaf.js"].version)
            self.assertNotEqual(
                before.assets["parent.js"].version, after.assets["parent.js"].version
            )
            self.assertNotEqual(
                before.assets["index.html"].version, after.assets["index.html"].version
            )
            self.assertNotEqual(before.build_version, after.build_version)
            self.assertEqual(
                before.assets["unrelated.js"].version, after.assets["unrelated.js"].version
            )
            self.assertEqual(before.assets["style.css"].version, after.assets["style.css"].version)

    def test_http_cache_headers_etag_head_and_path_traversal(self):
        with tempfile.TemporaryDirectory() as data_dir:
            app = create_app(data_dir=Path(data_dir), demo=True)
            with TestClient(app) as client:
                headers = {"Host": "127.0.0.1:8765"}

                index = client.get("/", headers=headers)
                self.assertEqual(index.status_code, 200)
                self.assertEqual(index.headers["cache-control"], "no-cache")
                self.assertIn("etag", index.headers)
                match = re.search(r"/static/app\.js\?v=([0-9a-f]{12})", index.text)
                self.assertIsNotNone(match)
                app_version = match.group(1)

                not_modified = client.get(
                    "/", headers={**headers, "If-None-Match": index.headers["etag"]}
                )
                self.assertEqual(not_modified.status_code, 304)

                # Matching ?v= receives long-lived immutable caching.
                immutable = client.get(f"/static/app.js?v={app_version}", headers=headers)
                self.assertEqual(immutable.status_code, 200)
                self.assertIn("immutable", immutable.headers["cache-control"])
                self.assertIn("text/javascript", immutable.headers["content-type"])
                self.assertRegex(immutable.text, r"from '\./feedback\.js\?v=[0-9a-f]{12}'")

                # Missing or stale ?v= falls back to no-cache.
                unversioned = client.get("/static/app.js", headers=headers)
                self.assertEqual(unversioned.status_code, 200)
                self.assertEqual(unversioned.headers["cache-control"], "no-cache")

                stale = client.get("/static/app.js?v=stale0000000", headers=headers)
                self.assertEqual(stale.status_code, 200)
                self.assertEqual(stale.headers["cache-control"], "no-cache")

                # HEAD works on rewritten modules and disk-backed vendor files.
                head = client.head(f"/static/app.js?v={app_version}", headers=headers)
                self.assertEqual(head.status_code, 200)
                self.assertEqual(head.content, b"")
                self.assertGreater(int(head.headers["content-length"]), 0)

                # Service worker and manifest endpoints.
                sw = client.get("/sw.js", headers=headers)
                self.assertEqual(sw.status_code, 200)
                self.assertEqual(sw.headers["cache-control"], "no-cache")
                self.assertIn("text/javascript", sw.headers["content-type"])
                self.assertIn(f"/static/app.js?v={app_version}", sw.text)

                manifest = client.get("/manifest.webmanifest", headers=headers)
                self.assertEqual(manifest.status_code, 200)
                self.assertIn("application/manifest+json", manifest.headers["content-type"])

                # Path traversal is rejected.
                traversal = client.get("/static/%2e%2e/app.py", headers=headers)
                self.assertEqual(traversal.status_code, 404)


if __name__ == "__main__":
    unittest.main()
