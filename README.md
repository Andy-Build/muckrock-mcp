# muckrock-foia-mcp

An [MCP](https://modelcontextprotocol.io) server for working with public records requests on [MuckRock](https://www.muckrock.com). It lets an AI assistant track your requests, read the full correspondence, download released records with an audit trail, watch for new agency responses, and file new requests behind an explicit preview-and-confirm step.

It is built on MuckRock's API v2 through the official [python-muckrock](https://python-muckrock.readthedocs.io) library. It is not affiliated with MuckRock.

## Tools

| Tool | What it does |
|---|---|
| `account_status` | Checks the login; shows your user, organizations and server settings |
| `my_organizations` | Organizations you can file under |
| `my_requests` | Your requests, filterable by status, agency, update date or text; shows due dates, tracking numbers and fees |
| `search_requests` | Search everyone's public requests (useful for prior requests to an agency, or wording that worked) |
| `get_request` | Full details and request text for one request |
| `get_communications` | The whole message thread, oldest first, with each message's files and download links |
| `download_request_files` | Saves every file, the thread as Markdown, and a manifest with SHA-256 hashes |
| `check_for_updates` | What changed since the last check: new messages (agency responses flagged) and status changes |
| `search_agencies`, `get_agency` | Find agencies and their IDs; flags agencies MuckRock marks exempt or proxy-only; shows the appeal agency |
| `search_jurisdictions` | Find jurisdiction IDs to narrow agency searches |
| `prepare_request` | Step 1 of filing: validates agencies and returns a full preview and a one-time token. Nothing is sent |
| `submit_request` | Step 2: files exactly what was previewed, only with that token (valid 30 minutes, single use) |

`MUCKROCK_READ_ONLY=true` removes both filing tools.

### What MuckRock's API doesn't do

As far as MuckRock's published API documentation shows, follow-ups, appeals, replies to agencies, fee payments and file attachments are done on muckrock.com, not through the API, so this server doesn't offer them. If that changes, they'll be added.

MuckRock rate-limits the API (about 15 calls a minute for most endpoints and 5 a minute for users and organizations). python-muckrock waits out the limits, so large listings and first update checks can be slow.

## Install

Requires Python 3.10–3.12 (python-muckrock does not support 3.13 yet) and a MuckRock account: the API refuses anonymous calls.

### Docker (HTTP)

```bash
cp .env.example .env    # add your MuckRock username and password
docker compose up -d --build
```

The server listens on `127.0.0.1:8770` at `/mcp` and saves downloads to `./data`.

**Security.** The server acts as your MuckRock account and can file requests in your name. It has no user accounts of its own. Keep the port on localhost and put an authenticating proxy in front of it (for example Cloudflare Tunnel with Cloudflare Access), and/or set `MCP_BEARER_TOKEN`. Set `MCP_ALLOWED_HOSTS` to the hostname clients use; other Host headers are refused.

### Local (stdio, e.g. Claude Desktop)

```bash
pip install "git+https://github.com/Andy-Build/muckrock-mcp"
```

```json
{
  "mcpServers": {
    "muckrock": {
      "command": "muckrock-foia-mcp",
      "env": {
        "MUCKROCK_USERNAME": "you",
        "MUCKROCK_PASSWORD": "…",
        "MUCKROCK_READ_ONLY": "false"
      }
    }
  }
}
```

Or with Docker over stdio:

```json
{
  "mcpServers": {
    "muckrock": {
      "command": "docker",
      "args": ["run", "--rm", "-i", "--env-file", "/path/to/.env", "-v", "/path/to/data:/data", "muckrock-foia-mcp:local"]
    }
  }
}
```

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `MUCKROCK_USERNAME`, `MUCKROCK_PASSWORD` | — | Your MuckRock login (required) |
| `MUCKROCK_READ_ONLY` | `false` | `true` removes the filing tools |
| `MUCKROCK_DEFAULT_ORG` | — | Organization ID to file under when you have several |
| `MUCKROCK_DEFAULT_EMBARGO` | `false` | Embargo new requests unless told otherwise (needs a paid MuckRock plan) |
| `DATA_DIR` | `~/muckrock-foia-mcp` (`/data` in Docker) | Downloads and update-check state |
| `MCP_TRANSPORT` | `stdio` | `http` for streamable HTTP at `/mcp` |
| `MCP_HOST`, `MCP_PORT` | `0.0.0.0`, `8000` | HTTP listen address |
| `MCP_ALLOWED_HOSTS` | — | Accepted Host headers, comma-separated. Empty disables the check |
| `MCP_BEARER_TOKEN` | — | If set, HTTP clients must send `Authorization: Bearer <token>` |
| `LOG_LEVEL` | `INFO` | Logs go to stderr |

## Filing safely

Filing is deliberately two steps. `prepare_request` shows the title, agencies (with warnings for exempt or proxy-only agencies), organization, visibility and the full text, and returns a token. `submit_request` files only with that token, once. Assistants should show the preview and get a clear yes before submitting.

Requests are **public** on MuckRock unless embargoed. MuckRock holds new requests for about 30 minutes before sending them, and they can be edited or deleted on muckrock.com during that time.

## Downloads

`download_request_files` writes to `DATA_DIR/requests/<id> - <title>/`:

- `files/` — every attached file, named `<date> <title> [<file id>].<ext>`
- `communications.md` — the full thread
- `manifest.json` — request metadata and, per file, its source URL, communication, page count and SHA-256

Re-running skips files already saved (pass `overwrite=true` to refetch).

## Development

```bash
pip install -e ".[dev]"
ruff check src tests
pytest
```

The tests use a fake MuckRock client and make no network calls.

## License

MIT. See [LICENSE](LICENSE).
