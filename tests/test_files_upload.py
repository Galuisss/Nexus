import errno
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from nexus.app import create_app
from nexus.errors import NexusError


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

    async def test_upload_nested_folder_tree_and_empty_directories(self):
        response = await self.client.post(
            "/api/machines/local/files",
            data={
                "directory": str(self.target_dir),
                "relativePaths": ["docs/readme.md", "docs/sub/note.txt"],
                "directories": ["docs/empty"],
            },
            files=[
                ("files", ("readme.md", b"# Hello", "text/markdown")),
                ("files", ("note.txt", b"nested", "text/plain")),
            ],
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(
            [item["path"] for item in body["files"]],
            [
                str(self.target_dir / "docs/readme.md"),
                str(self.target_dir / "docs/sub/note.txt"),
            ],
        )
        self.assertEqual(body["directories"], [str(self.target_dir / "docs/empty")])
        self.assertEqual((self.target_dir / "docs/readme.md").read_bytes(), b"# Hello")
        self.assertEqual((self.target_dir / "docs/sub/note.txt").read_bytes(), b"nested")
        self.assertTrue((self.target_dir / "docs/empty").is_dir())

        empty_only = await self.client.post(
            "/api/machines/local/files",
            headers={"Content-Type": "multipart/form-data; boundary=emptybound"},
            content=(
                b'--emptybound\r\nContent-Disposition: form-data; name="directory"\r\n\r\n'
                + str(self.target_dir).encode()
                + b'\r\n--emptybound\r\nContent-Disposition: form-data; name="directories"\r\n\r\n'
                + b"solo-empty/nested\r\n--emptybound--\r\n"
            ),
        )
        self.assertEqual(empty_only.status_code, 200, empty_only.text)
        self.assertTrue((self.target_dir / "solo-empty/nested").is_dir())

    async def test_upload_nested_conflicts_are_atomic_and_overwrite_merges(self):
        (self.target_dir / "docs").mkdir(parents=True)
        (self.target_dir / "docs/keep.txt").write_bytes(b"keep")
        (self.target_dir / "docs/existing.txt").write_bytes(b"old")

        conflict = await self.client.post(
            "/api/machines/local/files",
            data={
                "directory": str(self.target_dir),
                "relativePaths": ["docs/new.txt", "docs/existing.txt"],
            },
            files=[
                ("files", ("new.txt", b"fresh", "text/plain")),
                ("files", ("existing.txt", b"updated", "text/plain")),
            ],
        )
        self.assertEqual(conflict.status_code, 409)
        self.assertFalse((self.target_dir / "docs/new.txt").exists())
        self.assertEqual((self.target_dir / "docs/existing.txt").read_bytes(), b"old")

        replaced = await self.client.post(
            "/api/machines/local/files",
            data={
                "directory": str(self.target_dir),
                "overwrite": "true",
                "relativePaths": ["docs/new.txt", "docs/existing.txt"],
            },
            files=[
                ("files", ("new.txt", b"fresh", "text/plain")),
                ("files", ("existing.txt", b"updated", "text/plain")),
            ],
        )
        self.assertEqual(replaced.status_code, 200, replaced.text)
        self.assertEqual((self.target_dir / "docs/keep.txt").read_bytes(), b"keep")
        self.assertEqual((self.target_dir / "docs/new.txt").read_bytes(), b"fresh")
        self.assertEqual((self.target_dir / "docs/existing.txt").read_bytes(), b"updated")

        # Cannot replace an existing directory with a file, or a file with a directory.
        dir_as_file = await self.client.post(
            "/api/machines/local/files",
            data={"directory": str(self.target_dir), "overwrite": "true"},
            files=[("files", ("docs", b"nope", "text/plain"))],
        )
        self.assertEqual(dir_as_file.status_code, 409)

        file_as_dir = await self.client.post(
            "/api/machines/local/files",
            data={
                "directory": str(self.target_dir),
                "overwrite": "true",
                "relativePaths": ["docs/keep.txt/child.txt"],
            },
            files=[("files", ("child.txt", b"nope", "text/plain"))],
        )
        self.assertEqual(file_as_dir.status_code, 409)

    async def test_upload_rejects_invalid_relative_paths(self):
        for bad_path in ("../escape.txt", "/abs.txt", "a//b.txt", "a/./b.txt", "a\\b.txt"):
            response = await self.client.post(
                "/api/machines/local/files",
                data={"directory": str(self.target_dir), "relativePaths": [bad_path]},
                files=[("files", ("x.txt", b"data", "text/plain"))],
            )
            self.assertEqual(response.status_code, 400, f"expected 400 for {bad_path}")

        mismatch = await self.client.post(
            "/api/machines/local/files",
            data={"directory": str(self.target_dir), "relativePaths": ["a.txt", "b.txt"]},
            files=[("files", ("a.txt", b"data", "text/plain"))],
        )
        self.assertEqual(mismatch.status_code, 422)

        collision = await self.client.post(
            "/api/machines/local/files",
            data={"directory": str(self.target_dir), "relativePaths": ["dup", "dup/child.txt"]},
            files=[
                ("files", ("dup", b"1", "text/plain")),
                ("files", ("child.txt", b"2", "text/plain")),
            ],
        )
        self.assertEqual(collision.status_code, 400)

    async def test_ssh_nested_upload_batches_prepare_and_recursive_scp(self):
        files_service = self.app.state.service.files
        ssh_machine = {"id": "remote", "transport": "ssh", "host": "devbox", "user": "alice"}
        shell_calls = []
        scp_calls = []

        async def fake_shell(machine, script):
            shell_calls.append(script)
            return b""

        async def fake_scp(machine, source, target, recursive=False):
            scp_calls.append((Path(source).name, Path(source).is_dir(), target, recursive))

        with (
            patch.object(files_service, "machine", return_value=ssh_machine),
            patch.object(files_service, "_shell", side_effect=fake_shell),
            patch.object(files_service, "_scp", side_effect=fake_scp),
        ):
            response = await self.client.post(
                "/api/machines/remote/files",
                data={
                    "directory": "/srv/work",
                    "relativePaths": ["pkg/a.py", "pkg/sub/b.py", "top.txt"],
                    "directories": ["pkg/empty"],
                },
                files=[
                    ("files", ("a.py", b"a", "text/x-python")),
                    ("files", ("b.py", b"b", "text/x-python")),
                    ("files", ("top.txt", b"t", "text/plain")),
                ],
            )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(len(shell_calls), 1)
        self.assertEqual(
            scp_calls,
            [
                ("pkg", True, "alice@devbox:/srv/work", True),
                ("top.txt", False, "alice@devbox:/srv/work", False),
            ],
        )

    async def test_list_file_path_reports_file_metadata_for_local_and_ssh(self):
        self.target_dir.mkdir(parents=True)
        note = self.target_dir / "note.md"
        note.write_text("# hi", encoding="utf-8")
        link = self.target_dir / "alias.md"
        link.symlink_to(note)

        # Local regular file -> 404 directory_not_found with isFile metadata.
        res = await self.client.get("/api/machines/local/files", params={"path": str(note)})
        self.assertEqual(res.status_code, 404)
        error = res.json()["error"]
        self.assertEqual(error["code"], "directory_not_found")
        self.assertEqual(
            error["data"],
            {"isFile": True, "path": str(note), "parent": str(self.target_dir)},
        )

        # Local symlink to a file -> same metadata.
        link_res = await self.client.get("/api/machines/local/files", params={"path": str(link)})
        self.assertEqual(link_res.status_code, 404)
        self.assertEqual(
            link_res.json()["error"]["data"],
            {"isFile": True, "path": str(link), "parent": str(self.target_dir)},
        )

        # Path beneath a file (not an existing file) and missing path -> no isFile metadata.
        child_res = await self.client.get(
            "/api/machines/local/files", params={"path": f"{note}/child"}
        )
        self.assertEqual(child_res.status_code, 404)
        self.assertNotIn("data", child_res.json()["error"])

        missing_res = await self.client.get(
            "/api/machines/local/files", params={"path": str(self.target_dir / "missing.md")}
        )
        self.assertEqual(missing_res.status_code, 404)
        self.assertNotIn("data", missing_res.json()["error"])

        # SSH regular file -> os error 20 resolves via parent fs/readDirectory without shell fallback.
        files_service = self.app.state.service.files
        ssh_machine = {"id": "remote", "transport": "ssh", "host": "devbox", "user": "alice"}

        async def fake_rpc(machine_id, method, params):
            if params["path"] == "/srv/docs/guide.md":
                raise NexusError("Not a directory (os error 20)", code=-32603)
            if params["path"] == "/srv/docs":
                return {
                    "entries": [
                        {"fileName": "guide.md", "isFile": True, "isDirectory": False},
                    ]
                }
            raise NexusError("No such file or directory (os error 2)", code=-32603)

        with (
            patch.object(files_service, "machine", return_value=ssh_machine),
            patch.object(files_service, "rpc", side_effect=fake_rpc),
        ):
            ssh_res = await self.client.get(
                "/api/machines/remote/files", params={"path": "/srv/docs/guide.md"}
            )
        self.assertEqual(ssh_res.status_code, 404)
        self.assertEqual(
            ssh_res.json()["error"]["data"],
            {"isFile": True, "path": "/srv/docs/guide.md", "parent": "/srv/docs"},
        )
