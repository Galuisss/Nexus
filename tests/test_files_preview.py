import tempfile
import unittest
from pathlib import Path

import httpx

from nexus.app import create_app


class HtmlPreviewTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = tempfile.TemporaryDirectory()
        self.base = Path(self.root.name)
        self.app = create_app(data_dir=self.base / "data")
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app),
            base_url="http://127.0.0.1:8765",
        )

    async def asyncTearDown(self):
        await self.client.aclose()
        self.root.cleanup()

    async def test_preview_session_scopes_to_project_or_parent_and_blocks_escape(self):
        project = self.base / "proj"
        sub = project / "pages"
        assets = project / "assets"
        outside = self.base / "outside"
        for directory in (sub, assets, outside):
            directory.mkdir(parents=True)

        index = sub / "index.html"
        index.write_text("<h1>Hello</h1>", encoding="utf-8")
        script = assets / "app.mjs"
        script.write_text("export const ok = true;\n", encoding="utf-8")
        secret = outside / "secret.txt"
        secret.write_text("top-secret", encoding="utf-8")
        escaped_link = sub / "escape.txt"
        escaped_link.symlink_to(secret)
        loose = outside / "report.html"
        loose.write_text("<p>Loose</p>", encoding="utf-8")

        self.app.state.service.machine("local")["projects"] = [str(project)]

        # File inside registered project scopes to project root.
        res = await self.client.post(
            "/api/machines/local/files/preview-session",
            json={"path": str(index)},
            headers={"Origin": "http://127.0.0.1:8765"},
        )
        self.assertEqual(res.status_code, 200, res.text)
        payload = res.json()
        self.assertEqual(payload["root"], str(project))
        self.assertTrue(payload["url"].endswith("/pages/index.html"))
        token = payload["url"].split("/")[3]

        # HTML is served inline with sandbox CSP (no allow-same-origin).
        html_res = await self.client.get(payload["url"])
        self.assertEqual(html_res.status_code, 200)
        self.assertIn("text/html", html_res.headers["content-type"])
        self.assertTrue(html_res.headers["content-disposition"].startswith("inline"))
        csp = html_res.headers["content-security-policy"]
        self.assertIn("sandbox", csp)
        self.assertIn("allow-scripts", csp)
        self.assertNotIn("allow-same-origin", csp)
        self.assertEqual(html_res.headers["referrer-policy"], "no-referrer")
        self.assertEqual(html_res.headers["x-content-type-options"], "nosniff")

        # Sibling asset inside project loads with Origin: null (ES modules / fetch).
        mod_res = await self.client.get(
            f"/api/preview/{token}/assets/app.mjs",
            headers={"Origin": "null"},
        )
        self.assertEqual(mod_res.status_code, 200)
        self.assertIn("text/javascript", mod_res.headers["content-type"])
        self.assertEqual(mod_res.headers.get("access-control-allow-origin"), "*")

        # Path traversal (raw and percent-encoded) and symlink escapes outside root are blocked.
        self.assertEqual(
            (await self.client.get(f"/api/preview/{token}/../outside/secret.txt")).status_code, 404
        )
        self.assertEqual(
            (await self.client.get(f"/api/preview/{token}/%2e%2e/outside/secret.txt")).status_code,
            404,
        )
        self.assertEqual(
            (await self.client.get(f"/api/preview/{token}/pages/escape.txt")).status_code, 404
        )

        # Foreign Origin is still rejected on preview routes; Origin: null is rejected on other APIs.
        self.assertEqual(
            (
                await self.client.get(
                    f"/api/preview/{token}/assets/app.mjs",
                    headers={"Origin": "https://evil.example"},
                )
            ).status_code,
            403,
        )
        self.assertEqual(
            (
                await self.client.get(
                    "/api/machines/local/files",
                    headers={"Origin": "null"},
                )
            ).status_code,
            403,
        )

        # Loose file outside registered projects scopes to its parent directory.
        loose_res = await self.client.post(
            "/api/machines/local/files/preview-session",
            json={"path": str(loose)},
            headers={"Origin": "http://127.0.0.1:8765"},
        )
        self.assertEqual(loose_res.status_code, 200, loose_res.text)
        self.assertEqual(loose_res.json()["root"], str(outside))
        self.assertTrue(loose_res.json()["url"].endswith("/report.html"))
        self.assertNotEqual(loose_res.json()["url"].split("/")[3], token)
