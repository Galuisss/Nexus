import errno
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from nexus.app import create_app


class FileUploadTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.root.name) / "data"
        self.target_dir = Path(self.root.name) / "uploads"
        self.app = create_app(data_dir=self.data_dir)
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app),
            base_url="http://127.0.0.1:8765",
        )

    async def asyncTearDown(self):
        await self.client.aclose()
        self.root.cleanup()

    async def test_large_upload_spools_under_data_dir_even_when_system_temp_is_unusable(self):
        payload = b"x" * (1024 * 1024 + 65536)
        real_temp_file = tempfile.TemporaryFile
        spool_dirs = []

        def tracked_temp_file(*args, **kwargs):
            spool_dirs.append(kwargs.get("dir"))
            if kwargs.get("dir") is None:
                raise OSError(errno.EDQUOT, "Disk quota exceeded")
            return real_temp_file(*args, **kwargs)

        with patch("tempfile.TemporaryFile", side_effect=tracked_temp_file):
            response = await self.client.post(
                "/api/machines/local/files",
                data={"directory": str(self.target_dir)},
                files=[("files", ("paper.pdf", payload, "application/pdf"))],
            )

        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(len(body["files"]), 1)
        saved = self.target_dir / "paper.pdf"
        self.assertEqual(saved.read_bytes(), payload)
        self.assertEqual(spool_dirs, [str(self.data_dir / "tmp")])

    async def test_upload_overwrite_flag_and_multiple_files(self):
        first = await self.client.post(
            "/api/machines/local/files",
            data={"directory": str(self.target_dir)},
            files=[
                ("files", ("a.txt", b"one", "text/plain")),
                ("files", ("b.txt", b"two", "text/plain")),
            ],
        )
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual((self.target_dir / "a.txt").read_bytes(), b"one")
        self.assertEqual((self.target_dir / "b.txt").read_bytes(), b"two")

        conflict = await self.client.post(
            "/api/machines/local/files",
            data={"directory": str(self.target_dir), "overwrite": "false"},
            files=[("files", ("a.txt", b"updated", "text/plain"))],
        )
        self.assertEqual(conflict.status_code, 409)

        replaced = await self.client.post(
            "/api/machines/local/files",
            data={"directory": str(self.target_dir), "overwrite": "true"},
            files=[("files", ("a.txt", b"updated", "text/plain"))],
        )
        self.assertEqual(replaced.status_code, 200, replaced.text)
        self.assertEqual((self.target_dir / "a.txt").read_bytes(), b"updated")

    async def test_upload_reports_real_os_error_instead_of_generic_body_parse_error(self):
        payload = b"y" * (1024 * 1024 + 4096)
        with patch(
            "tempfile.TemporaryFile",
            side_effect=OSError(errno.EDQUOT, "Disk quota exceeded"),
        ):
            response = await self.client.post(
                "/api/machines/local/files",
                data={"directory": str(self.target_dir)},
                files=[("files", ("big.bin", payload, "application/octet-stream"))],
            )

        self.assertEqual(response.status_code, 500)
        message = response.json()["error"]["message"]
        self.assertIn("Disk quota exceeded", message)
        self.assertNotIn("There was an error parsing the body", message)

    async def test_upload_validation_and_malformed_multipart(self):
        non_multipart = await self.client.post(
            "/api/machines/local/files",
            json={"directory": str(self.target_dir)},
        )
        self.assertEqual(non_multipart.status_code, 400)
        self.assertEqual(non_multipart.json()["error"]["message"], "请求内容有误")

        bad_multipart = await self.client.post(
            "/api/machines/local/files",
            content=b"not-valid-multipart",
            headers={"Content-Type": "multipart/form-data; boundary=abc"},
        )
        self.assertEqual(bad_multipart.status_code, 400)
        self.assertEqual(bad_multipart.json()["error"]["message"], "Invalid multipart data.")

        missing_files = await self.client.post(
            "/api/machines/local/files",
            headers={"Content-Type": "multipart/form-data; boundary=abc"},
            content=(
                b'--abc\r\nContent-Disposition: form-data; name="directory"\r\n\r\n'
                + str(self.target_dir).encode()
                + b"\r\n--abc--\r\n"
            ),
        )
        self.assertEqual(missing_files.status_code, 422)

    async def test_cleanup_temp_dir_removes_only_nexus_staging_directories(self):
        tmp = self.data_dir / "tmp"
        stale_upload = tmp / "nexus-upload-stale"
        stale_download = tmp / "nexus-download-stale"
        unrelated = tmp / "keep-me"
        for folder in (stale_upload, stale_download, unrelated):
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "file.txt").write_text("data")

        self.app.state.service.files.cleanup_temp_dir()

        self.assertFalse(stale_upload.exists())
        self.assertFalse(stale_download.exists())
        self.assertTrue(unrelated.exists())
