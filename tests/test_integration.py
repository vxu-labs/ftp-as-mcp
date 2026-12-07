import asyncio
import os
import socket
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import paramiko as p
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from ftp_as_mcp import __main__ as app


def result(fn):
    try:
        return fn()
    except OSError as exc:
        return p.SFTPServer.convert_errno(exc.errno)


class Files(p.SFTPServerInterface):
    def __init__(self, server, root):
        super().__init__(server)
        self.root = root

    def path(self, name):
        return self.root / name.lstrip("/")

    def lstat(self, name):
        return result(lambda: p.SFTPAttributes.from_stat(self.path(name).lstat()))

    def canonicalize(self, name):
        relative = self.path(name).resolve().relative_to(self.root)
        return "/" + "/".join(relative.parts)

    def list_folder(self, name):
        return result(lambda: [
            p.SFTPAttributes.from_stat(x.lstat(), x.name) for x in self.path(name).iterdir()
        ])

    def mkdir(self, name, attr):
        return result(lambda: self.path(name).mkdir() or p.SFTP_OK)

    def remove(self, name):
        return result(lambda: self.path(name).unlink() or p.SFTP_OK)

    def rename(self, old, new):
        if self.path(new).exists():
            return p.SFTP_FAILURE
        return result(lambda: self.path(old).rename(self.path(new)) and p.SFTP_OK)

    def posix_rename(self, old, new):
        return result(lambda: self.path(old).replace(self.path(new)) and p.SFTP_OK)

    def open(self, name, flags, attr):
        def open_file():
            handle = p.SFTPHandle(flags)
            mode = "wb" if flags & os.O_WRONLY else "rb"
            stream = os.fdopen(os.open(self.path(name), flags, 0o600), mode)
            handle.readfile = handle.writefile = stream
            return handle
        return result(open_file)


class Login(p.ServerInterface):
    def check_auth_password(self, username, password):
        return p.AUTH_SUCCESSFUL if (username, password) == ("fixture", "test-only") else p.AUTH_FAILED

    def check_channel_request(self, kind, channel_id):
        return p.OPEN_SUCCEEDED if kind == "session" else p.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED

    def check_channel_exec_request(self, channel, command):
        if command != b"LC_ALL=C php --version":
            return False
        channel.send(b"PHP 8.4 fixture\n")
        channel.send_exit_status(0)
        return True


class Integration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.key = p.RSAKey.generate(2048)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.remote = root / "remote"
        self.local = root / "local"
        for folder in [self.remote, self.remote / "staging", self.local]:
            folder.mkdir()
        (self.remote / "outside").write_text("outside")
        (self.remote / "staging" / "link").symlink_to("../outside")
        (self.remote / "staging" / "hello.txt").write_text("hello")
        (self.local / "src.txt").write_bytes(b"new bytes" * 200_000)
        auth = root / "password"
        auth.touch(mode=0o600)
        auth.write_text("test-only")
        known = root / "known"
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen()
        self.listener.settimeout(0.2)
        port = self.listener.getsockname()[1]
        known.write_text(f"[127.0.0.1]:{port} {self.key.get_name()} {self.key.get_base64()}\n")
        self.active = []
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop_server)
        self.env = {
            "FTP_MCP_HOST": "127.0.0.1", "FTP_MCP_PORT": str(port),
            "FTP_MCP_USER": "fixture", "FTP_MCP_KNOWN_HOSTS": str(known),
            "FTP_MCP_PASSWORD_FILE": str(auth), "FTP_MCP_REMOTE_ROOT": "/staging",
            "FTP_MCP_LOCAL_ROOT": str(self.local), "FTP_MCP_WRITE": "1",
            "FTP_MCP_DOWNLOAD": "1", "FTP_MCP_REPLACE": "1", "FTP_MCP_SSH": "1",
        }

    def serve(self):
        while not self.stop.is_set():
            try:
                sock, _ = self.listener.accept()
            except TimeoutError:
                continue
            transport = p.Transport(sock)
            self.active.append(transport)
            transport.add_server_key(self.key)
            transport.set_subsystem_handler("sftp", p.SFTPServer, Files, root=self.remote)
            transport.start_server(event=threading.Event(), server=Login())

    def stop_server(self):
        self.stop.set()
        self.thread.join(2)
        self.listener.close()
        for transport in self.active:
            transport.close()

    def test_live_stdio_sftp_and_optional_ssh(self):
        async def run():
            params = StdioServerParameters(command=sys.executable, args=["-m", "ftp_as_mcp"], env=self.env)
            async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as client:
                await client.initialize()
                self.assertEqual(len((await client.list_tools()).tools), 6)

                async def call(tool, **kwargs):
                    res = await client.call_tool(tool, kwargs)
                    self.assertFalse(res.isError, repr(res.content))
                    return res.structuredContent

                self.assertEqual(len((await call("list_files"))["entries"]), 2)
                self.assertEqual((await call("read_text", path="hello.txt", max_bytes=3))["text"], "hel")
                await call("make_directory", path="new")
                args = {"local": "src.txt", "remote": "new/test.txt"}
                await call("upload_file", **args)
                self.assertTrue((await client.call_tool("upload_file", args)).isError)
                await call("upload_file", replace=True, **args)
                await call("download_file", remote="new/test.txt", local="copy.txt")
                self.assertEqual((self.local / "copy.txt").read_bytes(), (self.local / "src.txt").read_bytes())
                self.assertIn("PHP 8.4 fixture", (await call("ssh_diagnostic", check="php_version"))["output"])
                self.assertTrue((await client.call_tool("ssh_diagnostic", {"check": "arbitrary"})).isError)

        asyncio.run(asyncio.wait_for(run(), 25))

    def test_sftp_without_shell_flag_and_path_rejection(self):
        with patch.dict(os.environ, dict(self.env, FTP_MCP_SSH="0", FTP_MCP_WRITE="0"), clear=True):
            self.assertEqual(app.read_text("hello.txt")["text"], "hello")
            for name in ["../outside", "/outside", "link", "a//b"]:
                with self.assertRaises(ValueError):
                    app.read_text(name)
            with self.assertRaises(PermissionError):
                app.make_directory("new")
            with self.assertRaises(PermissionError):
                app.ssh_diagnostic("php_version")

    def test_unknown_host_fails_closed(self):
        Path(self.env["FTP_MCP_KNOWN_HOSTS"]).write_text("")
        with patch.dict(os.environ, self.env, clear=True), self.assertRaisesRegex(p.SSHException, "known_hosts"):
            app.list_files()
