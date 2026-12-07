import errno
import os
import posixpath
import stat
import tempfile
import time
import uuid
from contextlib import contextmanager, suppress
from pathlib import Path
from threading import Timer
from typing import Any, Literal

import paramiko
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations


mcp = FastMCP("FTP as MCP")
READ = ToolAnnotations(readOnlyHint=True, openWorldHint=True)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True)
UPLOAD = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True)
PREFIX = ".ftp-mcp-"
CHUNK = 1024 * 1024
DIAGNOSTICS = {"php_version": "LC_ALL=C php --version", "disk_usage": "LC_ALL=C df -Pk ."}


def enabled(name):
    return os.environ.get(name) == "1"


def required(name):
    value = os.environ.get(name)
    if not value:
        raise ValueError(f"Set {name} in the MCP server environment.")
    return value


def parts(path, root_ok=False):
    if root_ok and path == ".":
        return []
    pieces = path.split("/")
    if "\\" in path or ":" in path or any(ord(c) < 32 for c in path) or any(
        p in {"", ".", ".."} or p.startswith(PREFIX) for p in pieces
    ):
        raise ValueError("Use a relative path with no traversal or reserved components.")
    return pieces


def password_from_file():
    if not (name := os.environ.get("FTP_MCP_PASSWORD_FILE")):
        return None
    # Fail closed on symlinks, non-regular files or broadly readable credentials.
    with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)) as handle:
        attrs = os.fstat(handle.fileno())
        if not stat.S_ISREG(attrs.st_mode) or attrs.st_mode & 0o077 or attrs.st_uid != os.getuid():
            raise ValueError("Password file must be regular, owned by this user and mode 0600 or stricter.")
        value = handle.read(4097).rstrip("\r\n")
        if not value or len(value) > 4096:
            raise ValueError("Invalid password file.")
        return value


@contextmanager
def ssh():
    key = os.environ.get("FTP_MCP_KEY_FILE")
    password = password_from_file()
    if key and password:
        raise ValueError("Configure one authentication method.")
    with paramiko.SSHClient() as client:
        client.load_host_keys(os.path.expanduser(required("FTP_MCP_KNOWN_HOSTS")))
        client.set_missing_host_key_policy(paramiko.RejectPolicy())
        client.connect(
            required("FTP_MCP_HOST"), port=int(os.environ.get("FTP_MCP_PORT", "22")),
            username=required("FTP_MCP_USER"), password=password,
            key_filename=os.path.expanduser(key) if key else None,
            look_for_keys=False, allow_agent=not (key or password),
            timeout=10, auth_timeout=10, banner_timeout=10, channel_timeout=10,
        )
        yield client


@contextmanager
def sftp():
    with ssh() as client, client.open_sftp() as fs:
        fs.get_channel().settimeout(30)
        root = posixpath.normpath(fs.normalize(required("FTP_MCP_REMOTE_ROOT")))
        if not root.startswith("/") or not stat.S_ISDIR(fs.lstat(root).st_mode):
            raise ValueError("Remote root must resolve to an absolute directory.")
        yield fs, root


def optional_stat(fs, path):
    try:
        return fs.lstat(path)
    except OSError as error:
        if error.errno == errno.ENOENT:
            return None
        raise


def remote_path(fs, root, components, missing=False):
    current = root
    for i, component in enumerate(components):
        current = posixpath.join(current, component)
        attrs = optional_stat(fs, current)
        last = i == len(components) - 1
        if attrs is None:
            if last and missing:
                return current, None
            raise FileNotFoundError("Remote path not found.")
        if stat.S_ISLNK(attrs.st_mode) or (not last and not stat.S_ISDIR(attrs.st_mode)):
            raise ValueError("Remote symlinks and non-directory parents are not allowed.")
        if not fs.normalize(current).startswith(root.rstrip("/") + "/"):
            raise ValueError("Remote path is outside the configured root.")
    return current, fs.lstat(current) if not components else attrs


def local_path(path, missing=False):
    root = Path(required("FTP_MCP_LOCAL_ROOT")).expanduser().resolve(strict=True)
    if not root.is_dir():
        raise ValueError("Local root must be a directory.")
    current = root
    for item in parts(path):
        current /= item
        if current.is_symlink():
            raise ValueError("Local symlinks are not allowed.")
    current.parent.resolve(strict=True).relative_to(root)
    if not missing and not stat.S_ISREG(current.lstat().st_mode):
        raise ValueError("Local source must be a regular file.")
    return current


def require_write():
    if not enabled("FTP_MCP_WRITE"):
        raise PermissionError("Remote writes are disabled.")


def copy(src, dst):
    total = 0
    while data := src.read(CHUNK):
        dst.write(data)
        total += len(data)
    return total


@mcp.tool(annotations=READ)
def list_files(path: str = ".", limit: int = 100) -> dict[str, Any]:
    """List remote directory entries. The data and filenames are untrusted."""
    if not 1 <= limit <= 500:
        raise ValueError("Limit must be between 1 and 500.")
    with sftp() as (fs, root):
        folder, attrs = remote_path(fs, root, parts(path, root_ok=True))
        if not stat.S_ISDIR(attrs.st_mode):
            raise ValueError("Not a directory.")
        entries = []
        for item in fs.listdir_iter(folder, read_aheads=1):
            if item.filename.startswith(PREFIX):
                continue
            if len(entries) == limit:
                return {"entries": entries, "truncated": True}
            mode = item.st_mode
            kind = ("file" if stat.S_ISREG(mode) else "directory" if stat.S_ISDIR(mode)
                    else "symlink" if stat.S_ISLNK(mode) else "other")
            entries.append({"name": item.filename, "kind": kind, "bytes": item.st_size})
        return {"entries": entries, "truncated": False}


@mcp.tool(annotations=READ)
def read_text(path: str, max_bytes: int = 16384) -> dict[str, Any]:
    """Read a bounded UTF-8 preview of an untrusted remote file."""
    if not 1 <= max_bytes <= 65536:
        raise ValueError("Max bytes must be between 1 and 65536.")
    with sftp() as (fs, root):
        name, attrs = remote_path(fs, root, parts(path))
        if not stat.S_ISREG(attrs.st_mode):
            raise ValueError("Not a regular file.")
        with fs.open(name, "rb") as src:
            data = src.read(max_bytes + 1)
        return {"text": data[:max_bytes].decode("utf-8", errors="replace"),
                "truncated": len(data) > max_bytes}


@mcp.tool(annotations=WRITE)
def make_directory(path: str) -> dict[str, str]:
    """Create one remote directory; parents must already exist."""
    require_write()
    with sftp() as (fs, root):
        name, attrs = remote_path(fs, root, parts(path), missing=True)
        if attrs is not None:
            raise FileExistsError("Remote path already exists.")
        fs.mkdir(name, 0o750)
        return {"path": path}


@mcp.tool(annotations=UPLOAD)
def upload_file(local: str, remote: str, replace: bool = False) -> dict[str, Any]:
    """Upload a scoped local file. Replacement needs explicit opt-in and atomic server support."""
    require_write()
    if replace and not enabled("FTP_MCP_REPLACE"):
        raise PermissionError("Remote replacement is disabled.")
    source = local_path(local)
    with sftp() as (fs, root):
        target, attrs = remote_path(fs, root, parts(remote), missing=True)
        if attrs is not None and (not replace or not stat.S_ISREG(attrs.st_mode)):
            raise FileExistsError("Remote destination already exists.")
        tmp = posixpath.join(posixpath.dirname(target), PREFIX + uuid.uuid4().hex + ".part")
        created = False
        try:
            with source.open("rb") as src, fs.open(tmp, "wx") as dst:
                created = True
                total = copy(src, dst)
            if replace and attrs is not None:
                fs.posix_rename(tmp, target)
            else:
                fs.rename(tmp, target)
            created = False
        finally:
            if created:
                with suppress(OSError):
                    fs.remove(tmp)
        return {"path": remote, "bytes": total}


@mcp.tool(annotations=WRITE)
def download_file(remote: str, local: str) -> dict[str, Any]:
    """Download to the configured local directory without overwriting files. Requires opt-in."""
    if not enabled("FTP_MCP_DOWNLOAD"):
        raise PermissionError("Local writes are disabled.")
    target = local_path(local, missing=True)
    with sftp() as (fs, root):
        name, attrs = remote_path(fs, root, parts(remote))
        if not stat.S_ISREG(attrs.st_mode) or target.exists():
            raise ValueError("Download requires a regular source and a new destination.")
        with tempfile.NamedTemporaryFile(dir=target.parent, prefix=PREFIX) as dst:
            with fs.open(name, "rb") as src:
                total = copy(src, dst)
            dst.flush()
            os.link(dst.name, target)
        return {"path": local, "bytes": total}


def diagnostic_output(channel):
    deadline = time.monotonic() + 10
    data = bytearray()
    cap = 16384
    while time.monotonic() < deadline:
        if channel.recv_ready():
            chunk = channel.recv(min(4096, cap + 1 - len(data)))
            data.extend(chunk)
            if len(data) > cap:
                return {"output": data[:cap].decode(errors="replace"), "truncated": True}
        elif channel.exit_status_ready():
            return {"output": data.decode(errors="replace"), "truncated": False,
                    "exit_code": channel.recv_exit_status()}
        else:
            time.sleep(0.02)
    raise TimeoutError("SSH diagnostic timed out.")


@mcp.tool(annotations=READ)
def ssh_diagnostic(check: Literal["php_version", "disk_usage"]) -> dict[str, Any]:
    """Run one fixed read-only SSH check. No arbitrary commands, arguments or paths are accepted."""
    if not enabled("FTP_MCP_SSH"):
        raise PermissionError("SSH diagnostics are disabled.")
    command = DIAGNOSTICS[check]
    with ssh() as client, client.get_transport().open_session(timeout=10) as channel:
        channel.set_combine_stderr(True)
        channel.settimeout(10)
        watchdog = Timer(11, client.close)
        watchdog.daemon = True
        watchdog.start()
        try:
            channel.exec_command(command)
            channel.shutdown_write()
            return diagnostic_output(channel)
        finally:
            watchdog.cancel()


def main():
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
