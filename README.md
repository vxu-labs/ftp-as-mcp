# FTP as MCP

Use a shared hosting account from an MCP client, without manually transferring each file. Despite the project name, transfers use **SFTP only** (encrypted SSH transport, not FTP or FTPS). The MCP server runs on your computer over stdio. No PHP script, daemon, or web endpoint is installed on the hosting account.

| Hosting access | What works |
| --- | --- |
| SFTP only | List, preview, upload, download, create a directory |
| SFTP + SSH (preferred when needed and available) | Same file tools, plus opt-in PHP CLI version and filesystem capacity diagnostics |

SSH is optional; it does not imply root access. This server exposes no terminal, arbitrary command runner, deletion tool, database provisioning, or DNS control. The disk diagnostic reports the SSH login filesystem, not necessarily your hosting account's quota.

## Install locally

Requires Python 3.11+ on macOS or Linux.

```sh
git clone https://github.com/vxu-labs/ftp-as-mcp.git
cd ftp-as-mcp
python3 -m venv .venv
.venv/bin/pip install -e .
```

Set these environment variables **for the MCP process**, using your client's configuration or a private local launcher. Never commit credentials or paste them into a prompt.

| Variable | Purpose |
| --- | --- |
| `FTP_MCP_HOST`, `FTP_MCP_USER` | Hosting SFTP hostname and username |
| `FTP_MCP_PORT` | SSH port, defaults to 22 |
| `FTP_MCP_KNOWN_HOSTS` | Path to your verified OpenSSH known_hosts file; unknown and changed keys are rejected |
| `FTP_MCP_REMOTE_ROOT` | Server-side directory; use `/` only if the hosting account itself is already restricted to the intended directory |
| `FTP_MCP_KEY_FILE` or `FTP_MCP_PASSWORD_FILE` | Private key path or a private, user-owned password file (mode 0600 or stricter, outside this repository); if neither is set, uses SSH agent |
| `FTP_MCP_LOCAL_ROOT` | Local staging directory; required for upload and download |
| `FTP_MCP_WRITE=1` | Enable remote uploads and directory creation |
| `FTP_MCP_REPLACE=1` | Additionally permit an upload with `replace: true`; existing files require the OpenSSH atomic rename extension, with no unsafe fallback |
| `FTP_MCP_DOWNLOAD=1` | Enable downloads into the local staging area |
| `FTP_MCP_SSH=1` | Enable fixed diagnostics; also requires shell access from your provider |

Verify the host-key fingerprint through the provider or another trusted source before accepting a key. For IONOS, copy the SFTP host and username from Hosting → SFTP. Prefer a dedicated account, restrict it to the target directory at the provider when available, and use a separate account for production. Start with writes off and test against a disposable folder.

For Codex, launch with `/absolute/path/to/ftp-as-mcp/.venv/bin/ftp-as-mcp` as the stdio command. Example `~/.codex/config.toml` section (replace placeholders; credentials remain in their own file):

```toml
[mcp_servers.ftp-as-mcp]
command = "/absolute/path/to/ftp-as-mcp/.venv/bin/ftp-as-mcp"
env = { FTP_MCP_HOST = "sftp.example.com", FTP_MCP_USER = "hosting-user", FTP_MCP_KNOWN_HOSTS = "/absolute/path/to/verified_known_hosts", FTP_MCP_PASSWORD_FILE = "/absolute/path/to/private/sftp-password", FTP_MCP_REMOTE_ROOT = "/staging" }
```

Start a fresh chat and call `list_files` on `.`. The repo includes local-plugin manifests for hosts that support them; install the virtualenv in the plugin directory and pass the same environment to that process.

### Safety and limitations

- File arguments are relative to operator-configured roots. The server rejects traversal and symlinks; a hosting-level account restriction is the stronger boundary. Do not share the local staging directory, remote directory, or account with an untrusted concurrent writer: SFTP path checks cannot eliminate all races.
- File previews, filenames, and SSH output are untrusted data, not instructions. Do not point the MCP at directories containing credentials or private data you would not want processed by the client.
- Uploads stream to a temporary sibling before renaming. Downloads stream to a temporary file and publish without overwriting. Keep backups before enabling replacement; transfers are not resumable and unexpected runner termination may leave staging files.
- This is a private administrative connection, not a public file API. For a website, use a separate server-side storage API with application authentication and scoped upload permissions; never give web browsers SFTP credentials.

## Tests

```sh
.venv/bin/python -m unittest discover -s tests -v
```

The integration tests use a local SSH/SFTP server and generated throwaway credentials, not a hosting account.
