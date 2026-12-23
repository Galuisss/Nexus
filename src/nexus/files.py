"""File copies between registered machines, relayed through the Nexus host."""

from __future__ import annotations

import asyncio
import base64
import logging
import mimetypes
import posixpath
import re
import secrets
import shlex
import shutil
import stat
import tempfile
from contextlib import aclosing
from pathlib import Path, PurePosixPath
from urllib.parse import quote

from pydantic import BaseModel, Field, TypeAdapter, ValidationError
from starlette.datastructures import UploadFile as StarletteUploadFile
from starlette.formparsers import MultiPartException, MultiPartParser, parse_options_header
from starlette.requests import ClientDisconnect, Request

from .errors import NexusError
from .ssh import SSH_OPTIONS, ssh_target

logger = logging.getLogger(__name__)
_BOOL_ADAPTER = TypeAdapter(bool)
_STAGING_PREFIXES = ("nexus-upload-", "nexus-transfer-", "nexus-download-")


class _UploadMultiPartParser(MultiPartParser):
    """Spool large multipart uploads into Nexus's staging root instead of system /tmp."""

    def __init__(self, headers, stream, *, spool_dir: str | None = None, **kwargs):
        super().__init__(headers, stream, **kwargs)
        self._spool_dir = spool_dir

    def on_headers_finished(self) -> None:
        super().on_headers_finished()
        upload = self._current_part.file
        if upload is not None and self._spool_dir is not None:
            old_file = upload.file
            spool = tempfile.SpooledTemporaryFile(max_size=self.spool_max_size, dir=self._spool_dir)
            upload.file = spool
            if self._files_to_close_on_error and self._files_to_close_on_error[-1] is old_file:
                self._files_to_close_on_error[-1] = spool
            else:
                self._files_to_close_on_error.append(spool)
            old_file.close()


async def parse_upload_request(request: Request, spool_dir: str | None = None):
    """Parse a multipart file-upload request, spooling large files under spool_dir."""
    content_type, _ = parse_options_header(request.headers.get("Content-Type"))
    if content_type != b"multipart/form-data":
        raise NexusError("请求内容有误", status_code=400)
    try:
        async with aclosing(request.stream()) as stream:
            parser = _UploadMultiPartParser(request.headers, stream, spool_dir=spool_dir)
            form = await parser.parse()
    except MultiPartException as exc:
        logger.warning("Upload multipart parse error: %s", exc.message)
        raise NexusError(exc.message, status_code=400) from exc
    except ClientDisconnect as exc:
        logger.info("Upload client disconnected before body completed")
        raise NexusError("已中断", status_code=400) from exc
    except OSError as exc:
        logger.exception("Upload spooling failed in %s", spool_dir or tempfile.gettempdir())
        raise NexusError(str(exc), status_code=500) from exc

    try:
        directory = form.get("directory")
        if not isinstance(directory, str) or not directory:
            raise NexusError("请提供机器上的绝对路径", status_code=422)
        overwrite_value = form.get("overwrite")
        if overwrite_value is None or overwrite_value == "":
            overwrite = False
        elif isinstance(overwrite_value, str):
            try:
                overwrite = _BOOL_ADAPTER.validate_python(overwrite_value)
            except ValidationError as exc:
                raise NexusError("请求内容有误", status_code=422) from exc
        else:
            raise NexusError("请求内容有误", status_code=422)
        uploads = [item for item in form.getlist("files") if isinstance(item, StarletteUploadFile)]
        relative_paths = [item for item in form.getlist("relativePaths") if isinstance(item, str)]
        directories = [item for item in form.getlist("directories") if isinstance(item, str)]
        if relative_paths and len(relative_paths) != len(uploads):
            raise NexusError("请求内容有误", status_code=422)
        if not uploads and not directories:
            raise NexusError("选择文件", status_code=422)
        return form, directory, uploads, overwrite, relative_paths, directories
    except BaseException:
        await form.close()
        raise


class TextFileEdit(BaseModel):
    path: str
    content: str
    original_content: str = Field(alias="originalContent")


class FileRename(BaseModel):
    path: str
    name: str = Field(min_length=1)


class FileCreate(BaseModel):
    directory: str
    name: str = Field(min_length=1)
    is_directory: bool = Field(alias="isDirectory")


class FilePreviewSession(BaseModel):
    path: str


PREVIEW_MEDIA_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".wasm": "application/wasm",
}


def preview_media_type(path: Path) -> str:
    return PREVIEW_MEDIA_TYPES.get(path.suffix.lower()) or file_info(path)["mimeType"]


def absolute_path(value: str) -> PurePosixPath:
    path = PurePosixPath(value)
    if not path.is_absolute() or "\0" in value:
        raise NexusError("请提供机器上的绝对路径")
    return path


def entry_name(name: str) -> str:
    if not name or name in (".", "..") or "/" in name or "\0" in name:
        raise NexusError("请输入文件名")
    return name


def relative_upload_path(value: str) -> PurePosixPath:
    if not value or value.startswith("/") or value.endswith("/") or "\\" in value or "\0" in value:
        raise NexusError("文件名无效")
    parts = value.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise NexusError("文件名无效")
    return PurePosixPath(*parts)


def file_info(path: Path, destination: str | None = None) -> dict:
    directory = path.is_dir()
    return {
        "name": path.name,
        "path": destination or str(path),
        "isDirectory": directory,
        "size": None if directory else path.stat().st_size,
        "mimeType": mimetypes.guess_type(path.name)[0] or "application/octet-stream",
    }


class FileTransfers:
    def __init__(self, machine, rpc, temp_dir: Path | None = None):
        self.machine = machine
        self.rpc = rpc
        self.temp_dir = Path(temp_dir) if temp_dir else None
        self._preview_tokens: dict[str, tuple[str, PurePosixPath]] = {}
        self._preview_roots: dict[tuple[str, str], str] = {}

    def staging_root(self) -> str | None:
        if self.temp_dir is None:
            return None
        self.temp_dir.mkdir(parents=True, exist_ok=True)
        return str(self.temp_dir)

    def cleanup_temp_dir(self) -> None:
        if self.temp_dir is None or not self.temp_dir.exists():
            return
        for entry in self.temp_dir.iterdir():
            if entry.name.startswith(_STAGING_PREFIXES):
                shutil.rmtree(entry, ignore_errors=True)

    async def create(self, machine_id: str, request: FileCreate) -> dict:
        machine = self.machine(machine_id)
        target = absolute_path(request.directory) / entry_name(request.name)
        try:
            if machine.get("transport") == "ssh":
                command = 'mkdir -- "$1"' if request.is_directory else '(set -C; : > "$1")'
                collision = (
                    'if test -e "$1" || test -L "$1"; then '
                    'printf "%s\\n" "名称已存在：$1" >&2; exit 17; fi'
                )
                script = f"{collision}; {command} || {{ {collision}; exit 1; }}"
                await self._shell(
                    machine, shlex.join(["sh", "-c", script, "nexus-create", str(target)])
                )
            elif request.is_directory:
                await asyncio.to_thread(Path(target).mkdir)
            else:
                await asyncio.to_thread(Path(target).touch, exist_ok=False)
        except FileExistsError as exc:
            raise NexusError("名称已存在：{0}", status_code=409, values=(str(target),)) from exc
        except FileNotFoundError as exc:
            raise NexusError(str(exc), status_code=404) from exc
        except PermissionError as exc:
            raise NexusError(str(exc), status_code=403) from exc
        except OSError as exc:
            raise NexusError(str(exc)) from exc
        return {"machineId": machine_id, "path": str(target)}

    async def rename(self, machine_id: str, request: FileRename) -> dict:
        machine = self.machine(machine_id)
        source = absolute_path(request.path)
        if not source.name:
            raise NexusError("请输入文件名")
        target = source.with_name(entry_name(request.name))
        if source == target:
            return {"machineId": machine_id, "path": str(target)}
        try:
            if machine.get("transport") == "ssh":
                script = (
                    'if test -e "$2" || test -L "$2"; then '
                    'printf "%s\\n" "名称已存在：$2" >&2; exit 17; fi; '
                    'mv -n -- "$1" "$2" || exit; '
                    'if test -e "$1" || test -L "$1"; then '
                    'printf "%s\\n" "名称已存在：$2" >&2; exit 17; fi'
                )
                await self._shell(
                    machine,
                    shlex.join(["sh", "-c", script, "nexus-rename", str(source), str(target)]),
                )
            else:

                def move():
                    destination = Path(target)
                    if destination.exists() or destination.is_symlink():
                        raise NexusError("名称已存在：{0}", status_code=409, values=(str(target),))
                    Path(source).rename(destination)

                await asyncio.to_thread(move)
        except FileNotFoundError as exc:
            raise NexusError(str(exc), status_code=404) from exc
        except PermissionError as exc:
            raise NexusError(str(exc), status_code=403) from exc
        except OSError as exc:
            raise NexusError(str(exc)) from exc
        return {"machineId": machine_id, "path": str(target)}

    async def _run(self, command: list[str] | tuple) -> bytes:
        try:
            process = await asyncio.create_subprocess_exec(
                *command,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            raise NexusError(str(exc), status_code=502) from exc
        try:
            stdout, stderr = await process.communicate()
        except asyncio.CancelledError:
            if process.returncode is None:
                process.kill()
            await process.wait()
            raise
        if process.returncode:
            raise NexusError(
                stderr.decode(errors="replace").strip() or "文件传输失败",
                status_code=409 if process.returncode == 17 else 400,
            )
        return stdout

    async def _shell(self, machine: dict, script: str) -> bytes:
        return await self._run(
            [
                "ssh",
                *SSH_OPTIONS,
                "-p",
                str(machine.get("port") or 22),
                "--",
                ssh_target(machine),
                script,
            ]
        )

    async def resolve_path(self, machine_id: str, value: str) -> PurePosixPath:
        if value == "~" or value.startswith("~/"):
            machine = self.machine(machine_id)
            home = (
                (await self._shell(machine, "printf '%s' \"$HOME\"")).decode().strip()
                if machine.get("transport") == "ssh"
                else str(Path.home())
            )
            value = str(PurePosixPath(home) / value[2:])
        return absolute_path(value)

    async def require_directory(self, machine: dict, value: str) -> None:
        path = absolute_path(value)
        not_directory = NexusError(
            "项目路径不是文件夹：{0}", code="not_directory", values=(str(value),)
        )
        if machine.get("transport") == "ssh":
            script = 'if test -d "$1"; then printf 1; elif test -e "$1" || test -L "$1"; then printf file; fi'
            exists = await self._shell(
                machine, shlex.join(["sh", "-c", script, "nexus-project", str(path)])
            )
            if exists == b"file":
                raise not_directory
        else:
            try:
                metadata = await asyncio.to_thread(Path(path).stat)
            except FileNotFoundError:
                exists = False
            except NotADirectoryError as exc:
                raise not_directory from exc
            except PermissionError as exc:
                raise NexusError(str(exc), status_code=403) from exc
            else:
                if not stat.S_ISDIR(metadata.st_mode):
                    raise not_directory
                exists = True
        if not exists:
            raise NexusError(
                "项目目录不存在：{0}",
                code="directory_not_found",
                status_code=404,
                values=(str(value),),
            )

    async def create_directory(self, machine: dict, value: str) -> None:
        path = absolute_path(value)
        try:
            if machine.get("transport") == "ssh":
                await self._shell(machine, shlex.join(["mkdir", "-p", "--", str(path)]))
            else:
                await asyncio.to_thread(Path(path).mkdir, parents=True, exist_ok=True)
        except PermissionError as exc:
            raise NexusError(str(exc), status_code=403) from exc
        except OSError as exc:
            raise NexusError(str(exc)) from exc

    def _remote(self, machine: dict, path: str, *, source: bool = False) -> str:
        host = machine["host"]
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        target = f"{machine['user']}@{host}" if machine.get("user") else host
        # SFTP expands source globs; these paths identify literal files.
        if source:
            path = re.sub(r"([\\*?\[\]])", r"\\\1", path)
        return f"{target}:{path}"

    async def _scp(self, machine: dict, source: str, target: str, recursive: bool = False) -> None:
        await self._run(
            [
                "scp",
                "-B",
                "-q",
                *SSH_OPTIONS,
                "-P",
                str(machine.get("port") or 22),
                *(["-r"] if recursive else []),
                "--",
                source,
                target,
            ]
        )

    async def _content_matches(self, machine: dict, paths: list[str], term: str) -> set[str]:
        if not paths:
            return set()
        script = (
            'query=$1; shift; for file in "$@"; do '
            'if grep -F -i -I -q -- "$query" "$file" 2>/dev/null; then '
            "printf '%s\\0' \"$file\"; fi; done"
        )
        command = ["sh", "-c", script, "nexus-file-search", term, *paths]
        output = (
            await self._shell(machine, shlex.join(command))
            if machine.get("transport") == "ssh"
            else await self._run(command)
        )
        return set(output.decode().split("\0"))

    async def _is_ssh_file(self, machine_id: str, machine: dict, path: PurePosixPath) -> bool:
        if path == path.parent:
            return False
        try:
            parent_listing = await self.rpc(
                machine_id, "fs/readDirectory", {"path": str(path.parent)}
            )
        except NexusError:
            return False
        match = next(
            (
                entry
                for entry in parent_listing.get("entries", [])
                if entry["fileName"] == path.name
            ),
            None,
        )
        if not match or match.get("isDirectory"):
            return False
        if match.get("isFile"):
            return True
        try:
            output = await self._shell(
                machine,
                shlex.join(
                    ["sh", "-c", 'if test -f "$1"; then printf 1; fi', "nexus-file", str(path)]
                ),
            )
        except NexusError:
            return False
        return output == b"1"

    async def list(
        self, machine_id: str, path: str = "~", search_term: str = "", mode: str = "title"
    ) -> dict:
        machine = self.machine(machine_id)
        directory = await self.resolve_path(machine_id, path)
        try:
            if machine.get("transport") == "ssh":
                result = await self.rpc(machine_id, "fs/readDirectory", {"path": str(directory)})
                entries = [
                    {
                        "name": entry["fileName"],
                        "path": str(directory / entry["fileName"]),
                        "isDirectory": entry["isDirectory"],
                    }
                    for entry in result["entries"]
                    if entry["isFile"] or entry["isDirectory"]
                ]
            else:

                def read():
                    target = Path(directory)
                    try:
                        children = list(target.iterdir())
                    except NotADirectoryError as exc:
                        data = (
                            {
                                "isFile": True,
                                "path": str(directory),
                                "parent": str(directory.parent),
                            }
                            if target.is_file()
                            else None
                        )
                        raise NexusError(
                            str(exc), code="directory_not_found", status_code=404, data=data
                        ) from exc
                    except FileNotFoundError as exc:
                        raise NexusError(
                            str(exc), code="directory_not_found", status_code=404
                        ) from exc
                    return [
                        file_info(entry) for entry in children if entry.is_file() or entry.is_dir()
                    ]

                entries = await asyncio.to_thread(read)
        except NexusError as exc:
            if exc.code == -32603 and re.search(r"\(os error (?:2|20)\)$", exc.message):
                data = None
                if "(os error 20)" in exc.message and await self._is_ssh_file(
                    machine_id, machine, directory
                ):
                    data = {
                        "isFile": True,
                        "path": str(directory),
                        "parent": str(directory.parent),
                    }
                raise NexusError(
                    str(exc), code="directory_not_found", status_code=404, data=data
                ) from exc
            raise
        except PermissionError as exc:
            raise NexusError(str(exc), status_code=403) from exc
        except OSError as exc:
            raise NexusError(str(exc), status_code=502) from exc
        if term := search_term.strip():
            titles = {
                entry["path"] for entry in entries if term.casefold() in entry["name"].casefold()
            }
            matches = (
                titles
                if mode == "title"
                else await self._content_matches(
                    machine,
                    [
                        entry["path"]
                        for entry in entries
                        if not entry["isDirectory"]
                        and (mode != "both" or entry["path"] not in titles)
                    ],
                    term,
                )
            )
            if mode == "both":
                matches |= titles
            entries = [entry for entry in entries if entry["path"] in matches]
        entries.sort(key=lambda entry: (not entry["isDirectory"], entry["name"].casefold()))
        return {
            "machineId": machine_id,
            "path": str(directory),
            "parent": str(directory.parent),
            "entries": entries,
        }

    async def _prepare(
        self, machine: dict, directory: PurePosixPath, names: list[str], overwrite: bool
    ) -> None:
        if machine.get("transport") == "ssh":
            script = [shlex.join(["mkdir", "-p", "--", str(directory)])]
            if not overwrite:
                for name in names:
                    target = shlex.quote(str(directory / name))
                    message = shlex.quote(f"文件已存在：{directory / name}")
                    script.append(
                        f"if test -e {target} || test -L {target}; then "
                        f"printf '%s\\n' {message} >&2; exit 17; fi"
                    )
            await self._shell(machine, " && ".join(script))
        else:
            folder = Path(directory)
            await asyncio.to_thread(folder.mkdir, parents=True, exist_ok=True)
            if not overwrite:
                for name in names:
                    target = folder / name
                    if target.exists() or target.is_symlink():
                        raise NexusError("文件已存在：{0}", status_code=409, values=(str(target),))

    async def _put(self, source: Path, machine: dict, destination: str, recursive: bool) -> None:
        if machine.get("transport") == "ssh":
            # Copy into the parent directory so SCP preserves the source filename.
            await self._scp(
                machine,
                str(source),
                self._remote(machine, str(PurePosixPath(destination).parent)),
                recursive,
            )
        elif source.is_dir():
            await asyncio.to_thread(shutil.copytree, source, destination, dirs_exist_ok=True)
        else:
            await asyncio.to_thread(shutil.copy2, source, destination)

    async def transfer(
        self,
        source_machine_id: str,
        source_paths: list[str],
        target_machine_id: str,
        target_directory: str,
        recursive: bool = False,
        overwrite: bool = False,
    ) -> dict:
        source_machine = self.machine(source_machine_id)
        target_machine = self.machine(target_machine_id)
        sources = [absolute_path(path) for path in source_paths]
        directory = absolute_path(target_directory)
        names = [path.name for path in sources]
        if not names or any(not name for name in names) or len(set(names)) != len(names):
            raise NexusError("请选择文件，且同次传输的文件名不能重复")
        try:
            with tempfile.TemporaryDirectory(
                prefix="nexus-transfer-", dir=self.staging_root()
            ) as staging:
                files = []
                for source in sources:
                    if source_machine.get("transport") == "ssh":
                        local = Path(staging) / source.name
                        await self._scp(
                            source_machine,
                            self._remote(source_machine, str(source), source=True),
                            str(local),
                            recursive,
                        )
                    else:
                        local = Path(source)
                    if not local.is_file() and not (recursive and local.is_dir()):
                        raise NexusError(
                            "无法读取文件：{0}；目录传输需启用 recursive", values=(str(source),)
                        )
                    files.append(local)
                await self._prepare(target_machine, directory, names, overwrite)
                result = []
                for local in files:
                    destination = str(directory / local.name)
                    await self._put(local, target_machine, destination, recursive)
                    result.append(file_info(local, destination))
        except OSError as exc:
            raise NexusError(str(exc)) from exc
        return {
            "sourceMachineId": source_machine_id,
            "targetMachineId": target_machine_id,
            "directory": str(directory),
            "files": result,
        }

    async def _prepare_tree(
        self,
        machine: dict,
        directory: PurePosixPath,
        rel_files: list[PurePosixPath],
        required_dirs: list[PurePosixPath],
        overwrite: bool,
    ) -> None:
        if machine.get("transport") == "ssh":
            script = (
                "folder=$1; overwrite=$2; dir_count=$3; shift 3; "
                'if (test -e "$folder" || test -L "$folder") && ! test -d "$folder"; then '
                'printf "%s\\n" "文件已存在：$folder" >&2; exit 17; fi; '
                'mkdir -p -- "$folder" || exit 1; '
                'i=0; while [ "$i" -lt "$dir_count" ]; do '
                "p=$1; shift; i=$((i + 1)); "
                'if (test -e "$p" || test -L "$p") && ! test -d "$p"; then '
                'printf "%s\\n" "文件已存在：$p" >&2; exit 17; fi; '
                "done; "
                'for p in "$@"; do '
                'if test -d "$p"; then '
                'printf "%s\\n" "文件已存在：$p" >&2; exit 17; fi; '
                'if [ "$overwrite" != "1" ] && (test -e "$p" || test -L "$p"); then '
                'printf "%s\\n" "文件已存在：$p" >&2; exit 17; fi; '
                "done"
            )
            args = [
                "sh",
                "-c",
                script,
                "nexus-prepare",
                str(directory),
                "1" if overwrite else "0",
                str(len(required_dirs)),
                *(str(directory / path) for path in required_dirs),
                *(str(directory / path) for path in rel_files),
            ]
            await self._shell(machine, shlex.join(args))
            return

        def prepare():
            folder = Path(directory)
            if (folder.exists() or folder.is_symlink()) and not folder.is_dir():
                raise NexusError("文件已存在：{0}", status_code=409, values=(str(folder),))
            folder.mkdir(parents=True, exist_ok=True)
            for rel_dir in required_dirs:
                target = folder / rel_dir
                if (target.exists() or target.is_symlink()) and not target.is_dir():
                    raise NexusError("文件已存在：{0}", status_code=409, values=(str(target),))
            for rel_file in rel_files:
                target = folder / rel_file
                if target.is_dir():
                    raise NexusError("文件已存在：{0}", status_code=409, values=(str(target),))
                if not overwrite and (target.exists() or target.is_symlink()):
                    raise NexusError("文件已存在：{0}", status_code=409, values=(str(target),))

        await asyncio.to_thread(prepare)

    async def upload(
        self,
        machine_id: str,
        directory: str,
        uploads,
        overwrite: bool = False,
        relative_paths: list[str] | None = None,
        directories: list[str] | None = None,
    ) -> dict:
        machine = self.machine(machine_id)
        folder = absolute_path(directory)
        if relative_paths:
            if len(relative_paths) != len(uploads):
                raise NexusError("请求内容有误", status_code=422)
            rel_files = [relative_upload_path(value) for value in relative_paths]
        else:
            names = [upload.filename or "" for upload in uploads]
            if any(
                name in {"", ".", ".."} or "/" in name or "\\" in name or "\0" in name
                for name in names
            ):
                raise NexusError("文件名无效")
            rel_files = [PurePosixPath(name) for name in names]
        rel_dirs = [relative_upload_path(value) for value in (directories or [])]
        if not rel_files and not rel_dirs:
            raise NexusError("选择文件", status_code=422)
        if len(set(rel_files)) != len(rel_files):
            raise NexusError("同次上传的文件名不能重复")
        required_dirs_set: set[PurePosixPath] = set()
        for path in rel_files:
            parent = path.parent
            while parent != PurePosixPath("."):
                required_dirs_set.add(parent)
                parent = parent.parent
        for path in rel_dirs:
            current = path
            while current != PurePosixPath("."):
                required_dirs_set.add(current)
                current = current.parent
        if any(path in required_dirs_set for path in rel_files):
            raise NexusError("同次上传的文件名不能重复")
        required_dirs = sorted(required_dirs_set, key=lambda item: (len(item.parts), str(item)))
        try:
            with tempfile.TemporaryDirectory(
                prefix="nexus-upload-", dir=self.staging_root()
            ) as staging:
                await self._prepare_tree(machine, folder, rel_files, required_dirs, overwrite)
                staging_root = Path(staging)

                def stage_dirs():
                    for rel_dir in required_dirs:
                        (staging_root / rel_dir).mkdir(parents=True, exist_ok=True)

                if required_dirs:
                    await asyncio.to_thread(stage_dirs)

                result = []
                for upload, rel_file in zip(uploads, rel_files):
                    local = staging_root / rel_file

                    def save(source_file=upload.file, target_path=local):
                        target_path.parent.mkdir(parents=True, exist_ok=True)
                        with target_path.open("wb") as stream:
                            shutil.copyfileobj(source_file, stream, length=1024 * 1024)

                    await asyncio.to_thread(save)
                    result.append(file_info(local, str(folder / rel_file)))

                top_names = list(dict.fromkeys(path.parts[0] for path in [*rel_files, *rel_dirs]))
                for top_name in top_names:
                    source = staging_root / top_name
                    destination = str(folder / top_name)
                    await self._put(source, machine, destination, source.is_dir())
        except OSError as exc:
            raise NexusError(str(exc)) from exc
        payload = {"machineId": machine_id, "directory": str(folder), "files": result}
        if rel_dirs:
            payload["directories"] = [str(folder / rel_dir) for rel_dir in rel_dirs]
        return payload

    async def download(self, machine_id: str, path: str):
        machine = self.machine(machine_id)
        source = absolute_path(path)
        staging = None
        try:
            if machine.get("transport") == "ssh":
                staging = tempfile.TemporaryDirectory(
                    prefix="nexus-download-", dir=self.staging_root()
                )
                local = Path(staging.name) / source.name
                await self._scp(
                    machine, self._remote(machine, str(source), source=True), str(local)
                )
            else:
                local = Path(source)
            if not local.is_file():
                raise NexusError("请选择可下载的文件", status_code=404)
            return local, staging
        except BaseException as exc:
            if staging:
                staging.cleanup()
            if isinstance(exc, OSError):
                raise NexusError(str(exc), status_code=404) from exc
            raise

    def _preview_root(self, machine: dict, target: PurePosixPath) -> PurePosixPath:
        candidates: list[PurePosixPath] = []
        for project in machine.get("projects") or []:
            if not isinstance(project, str) or not project.startswith("/") or "\0" in project:
                continue
            project_path = PurePosixPath(project)
            if target != project_path and target.is_relative_to(project_path):
                candidates.append(project_path)
        if candidates:
            return max(candidates, key=lambda item: len(item.parts))
        return target.parent

    def preview_session(self, machine_id: str, path: str) -> dict:
        machine = self.machine(machine_id)
        target = absolute_path(path)
        root = self._preview_root(machine, target)
        if machine.get("transport") != "ssh":
            root_real = Path(root).resolve()
            candidate = Path(target).resolve()
            if not candidate.is_relative_to(root_real) or not candidate.is_file():
                raise NexusError("请选择可下载的文件", status_code=404)
        relative = target.relative_to(root)
        if not relative.parts:
            raise NexusError("请选择可下载的文件", status_code=404)
        key = (machine_id, str(root))
        token = self._preview_roots.get(key)
        if token is None:
            token = secrets.token_urlsafe(18)
            self._preview_roots[key] = token
            self._preview_tokens[token] = (machine_id, root)
        encoded = "/".join(quote(part, safe="") for part in relative.parts)
        return {
            "url": f"/api/preview/{token}/{encoded}",
            "root": str(root),
            "path": str(target),
        }

    async def preview_file(self, token: str, rel_path: str):
        entry = self._preview_tokens.get(token)
        if entry is None or "\0" in rel_path:
            raise NexusError("请选择可下载的文件", status_code=404)
        machine_id, root = entry
        machine = self.machine(machine_id)
        normalized = posixpath.normpath(rel_path.lstrip("/"))
        if normalized in {"", "."} or normalized == ".." or normalized.startswith("../"):
            raise NexusError("请选择可下载的文件", status_code=404)
        target = root / PurePosixPath(normalized)
        if machine.get("transport") == "ssh":
            return await self.download(machine_id, str(target))
        try:
            root_real = Path(root).resolve()
            candidate = Path(target).resolve()
            if not candidate.is_relative_to(root_real):
                raise NexusError("请选择可下载的文件", status_code=404)
            if candidate.is_dir():
                index = (candidate / "index.html").resolve()
                if index.is_relative_to(root_real) and index.is_file():
                    candidate = index
            if not candidate.is_file():
                raise NexusError("请选择可下载的文件", status_code=404)
            return candidate, None
        except OSError as exc:
            raise NexusError(str(exc), status_code=404) from exc

    async def edit_text(self, machine_id: str, edit: TextFileEdit) -> dict:
        machine = self.machine(machine_id)
        path = absolute_path(edit.path)
        if "\0" in edit.content or "\0" in edit.original_content:
            raise NexusError("仅支持编辑 UTF-8 文本文件")
        content = edit.content.encode("utf-8")
        original = edit.original_content.encode("utf-8")

        def check(current: bytes):
            if current != original:
                raise NexusError(
                    "文件已被修改，请保留当前编辑并重新打开文件",
                    code="file_changed",
                    status_code=409,
                )

        def save():
            with Path(path).open("r+b") as stream:
                check(stream.read())
                stream.seek(0)
                stream.write(content)
                stream.truncate()

        try:
            if machine.get("transport") == "ssh":
                current = await self.rpc(machine_id, "fs/readFile", {"path": str(path)})
                check(base64.b64decode(current["dataBase64"]))
                await self.rpc(
                    machine_id,
                    "fs/writeFile",
                    {
                        "path": str(path),
                        "dataBase64": base64.b64encode(content).decode("ascii"),
                    },
                )
            else:
                await asyncio.to_thread(save)
        except FileNotFoundError as exc:
            raise NexusError(str(exc), status_code=404) from exc
        except PermissionError as exc:
            raise NexusError(str(exc), status_code=403) from exc
        except OSError as exc:
            raise NexusError(str(exc)) from exc
        return {"machineId": machine_id, "path": str(path)}
