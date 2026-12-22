"""
MuckRock FOIA MCP server.

Tools for tracking and filing public records requests through MuckRock's
API v2 (via the official python-muckrock library):

  account_status, my_requests, search_requests, get_request,
  get_communications, download_request_files, check_for_updates,
  search_agencies, get_agency, search_jurisdictions, my_organizations,
  prepare_request, submit_request

Filing is two-step: prepare_request returns a full preview and a one-time
confirmation token; submit_request files only with that token. Set
MUCKROCK_READ_ONLY=true to remove both filing tools.

Configuration (environment):
  MUCKROCK_USERNAME, MUCKROCK_PASSWORD   MuckRock account (required; the API
                                         refuses anonymous calls)
  MUCKROCK_READ_ONLY                     true = no filing tools
  MUCKROCK_DEFAULT_ORG                   organization ID to file under
  MUCKROCK_DEFAULT_EMBARGO               true = new requests embargoed by default
  DATA_DIR                               where downloads and state go
                                         (default ~/muckrock-foia-mcp; /data in Docker)
  MCP_TRANSPORT                          stdio (default) or http
  MCP_HOST, MCP_PORT                     HTTP listen address (0.0.0.0:8000)
  MCP_ALLOWED_HOSTS                      accepted Host headers, comma-separated
  MCP_BEARER_TOKEN                       optional; if set, HTTP calls must send
                                         "Authorization: Bearer <token>"
"""
from __future__ import annotations

import datetime as dt
import hashlib
import itertools
import json
import logging
import os
import re
import secrets
import sys
import threading
import time
from pathlib import Path
from typing import Any, Iterable, Optional

import requests as http
from mcp.server.fastmcp import FastMCP

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
    stream=sys.stderr,  # stdout is the MCP channel in stdio mode
)
log = logging.getLogger("muckrock-foia-mcp")


def env_true(name: str, default: bool = False) -> bool:
    v = os.getenv(name)
    if v is None or not v.strip():
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


READ_ONLY = env_true("MUCKROCK_READ_ONLY")
DEFAULT_ORG = os.getenv("MUCKROCK_DEFAULT_ORG", "").strip() or None
DEFAULT_EMBARGO = env_true("MUCKROCK_DEFAULT_EMBARGO")
DATA_DIR = Path(os.getenv("DATA_DIR") or (Path.home() / "muckrock-foia-mcp")).expanduser()
SITE = "https://www.muckrock.com"
TOKEN_TTL = 30 * 60  # seconds a filing preview stays valid
MAX_LIST = 100       # hard cap on items any list tool returns

mcp = FastMCP("MuckRock FOIA")

# ---------------------------------------------------------------------------
# Client, caches and helpers
# ---------------------------------------------------------------------------

_lock = threading.RLock()
_client = None
_me: Optional[dict] = None
_agency_names: dict[int, str] = {}
_jur_names: dict[int, str] = {}
_pending: dict[str, dict] = {}


class ToolError(Exception):
    pass


def client():
    """Log in on first use, so a bad password doesn't stop the server starting."""
    global _client
    with _lock:
        if _client is None:
            user = os.getenv("MUCKROCK_USERNAME", "").strip()
            pw = os.getenv("MUCKROCK_PASSWORD", "")
            if not user or not pw:
                raise ToolError(
                    "MUCKROCK_USERNAME and MUCKROCK_PASSWORD are not set. MuckRock's API "
                    "refuses anonymous calls, so every tool needs them."
                )
            from muckrock import MuckRock  # imported late: slow, and logs in lazily

            _client = MuckRock(user, pw)
        return _client


def raw(obj: Any) -> dict:
    """An API object as a plain dict (drop the private client handle)."""
    d = obj if isinstance(obj, dict) else vars(obj)
    out = {}
    for k, v in d.items():
        if k.startswith("_"):
            continue
        if isinstance(v, (dt.datetime, dt.date)):
            v = v.isoformat()
        out[k] = v
    return out


def take(results: Iterable, limit: int) -> list:
    """First `limit` items. APIResults iteration follows every page, so cap it."""
    return list(itertools.islice(results, max(1, min(int(limit), MAX_LIST))))


def me() -> dict:
    global _me
    with _lock:
        if _me is None:
            _me = raw(client().users.me())
        return _me


def agency_name(agency_id: Any) -> str:
    if agency_id in (None, ""):
        return ""
    if isinstance(agency_id, dict):
        return agency_id.get("name") or str(agency_id.get("id", ""))
    try:
        aid = int(agency_id)
    except (TypeError, ValueError):
        return str(agency_id)
    if aid not in _agency_names:
        try:
            a = raw(client().agencies.retrieve(aid))
            _agency_names[aid] = a.get("name") or str(aid)
        except Exception as e:  # don't fail a listing over a name
            log.warning("agency %s lookup failed: %s", aid, e)
            return f"agency {aid}"
    return _agency_names[aid]


def jurisdiction_name(jid: Any) -> str:
    if jid in (None, ""):
        return ""
    if isinstance(jid, dict):
        return jid.get("name") or str(jid.get("id", ""))
    try:
        j = int(jid)
    except (TypeError, ValueError):
        return str(jid)
    if j not in _jur_names:
        try:
            _jur_names[j] = raw(client().jurisdictions.retrieve(j)).get("name") or str(j)
        except Exception as e:
            log.warning("jurisdiction %s lookup failed: %s", j, e)
            return f"jurisdiction {j}"
    return _jur_names[j]


_jur_slugs: dict[int, str] = {}
_agency_jur: dict[int, Optional[int]] = {}


def _agency_jurisdiction(agency_id: Any) -> Optional[int]:
    try:
        aid = int(agency_id[0] if isinstance(agency_id, list) else agency_id)
    except (TypeError, ValueError, IndexError):
        return None
    if aid not in _agency_jur:
        try:
            a = raw(client().agencies.retrieve(aid))
            _agency_names.setdefault(aid, a.get("name") or str(aid))
            _agency_jur[aid] = a.get("jurisdiction")
        except Exception as e:
            log.warning("agency %s lookup failed: %s", aid, e)
            return None
    return _agency_jur[aid]


def request_url(r: dict) -> str:
    """https://www.muckrock.com/foi/<jurisdiction-slug>-<jurisdiction-id>/<slug>-<id>/"""
    for key in ("absolute_url", "url", "html_url"):
        v = r.get(key)
        if isinstance(v, str) and v:
            return v if v.startswith("http") else SITE + v
    slug, rid = r.get("slug"), r.get("id")
    jid = _agency_jurisdiction(r.get("agency"))
    if not (slug and rid and jid):
        return ""
    if jid not in _jur_slugs:
        try:
            j = raw(client().jurisdictions.retrieve(jid))
            _jur_names.setdefault(jid, j.get("name") or str(jid))
            _jur_slugs[jid] = j.get("slug") or ""
        except Exception as e:
            log.warning("jurisdiction %s lookup failed: %s", jid, e)
            return ""
    if not _jur_slugs[jid]:
        return ""
    return f"{SITE}/foi/{_jur_slugs[jid]}-{jid}/{slug}-{rid}/"


def short_date(v: Any) -> str:
    if not v:
        return ""
    s = str(v)
    return s[:10]


def fmt_request_line(r: dict) -> str:
    agencies = r.get("agency")
    if isinstance(agencies, list):
        ag = "; ".join(agency_name(a) for a in agencies)
    else:
        ag = agency_name(agencies)
    bits = [
        f"#{r.get('id')} — {r.get('title')}",
        f"  status: {r.get('status')}" + (f" | embargo: {r.get('embargo_status')}" if r.get("embargo_status") else ""),
        f"  agency: {ag}",
        f"  submitted {short_date(r.get('datetime_submitted'))} · updated {short_date(r.get('datetime_updated'))}"
        + (f" · due {short_date(r.get('date_due'))}" if r.get("date_due") else "")
        + (f" · done {short_date(r.get('datetime_done'))}" if r.get("datetime_done") else ""),
    ]
    extra = []
    if r.get("tracking_id"):
        extra.append(f"tracking #: {r['tracking_id']}")
    if r.get("price") not in (None, "", "0.00", 0, "0"):
        extra.append(f"price: ${r['price']}")
    if extra:
        bits.append("  " + " · ".join(extra))
    url = request_url(r)
    if url:
        bits.append(f"  {url}")
    return "\n".join(bits)


def comm_files(comm: Any) -> list[dict]:
    """Files on a communication; uses the embedded list when the API gives one."""
    d = raw(comm)
    files = d.get("files")
    if isinstance(files, list) and files and all(isinstance(f, dict) and f.get("ffile") for f in files):
        return [raw(f) for f in files]
    if isinstance(files, list) and not files:
        return []
    if isinstance(files, list) and all(isinstance(f, int) or (isinstance(f, str) and f.isdigit()) for f in files):
        return [raw(client().files.retrieve(int(f))) for f in files[:MAX_LIST]]
    return [raw(f) for f in take(client().files.list(communication=d["id"]), MAX_LIST)]


def party(v: Any) -> str:
    """from_user/to_user come back as user IDs; name the requester."""
    if v in (None, ""):
        return ""
    try:
        if int(v) == int(me().get("id")):
            return f"you (user {v})"
    except (TypeError, ValueError, ToolError):
        pass
    return f"user {v}" if str(v).isdigit() else str(v)


def all_communications(request_id: int) -> list:
    comms = list(itertools.islice(client().communications.list(foia=request_id), 500))
    comms.sort(key=lambda c: (str(raw(c).get("datetime") or ""), raw(c).get("id") or 0))
    return comms


SAFE = re.compile(r"[^A-Za-z0-9 ._-]+")


def safe_name(s: str, limit: int = 80) -> str:
    s = SAFE.sub("", (s or "").replace("/", "-")).strip(" .")
    s = re.sub(r"\s+", " ", s)
    if len(s) > limit:
        cut = s[:limit]
        s = cut.rsplit(" ", 1)[0] if " " in cut[limit // 2:] else cut
    return s.rstrip(" .") or "untitled"


MAGIC = [(b"%PDF", ".pdf"), (b"\x89PNG", ".png"), (b"\xff\xd8\xff", ".jpg"), (b"GIF8", ".gif"),
         (b"PK\x03\x04", ".zip"), (b"II*\x00", ".tif"), (b"MM\x00*", ".tif"), (b"\xd0\xcf\x11\xe0", ".doc")]


def sniff_ext(path: Path, content_type: str) -> str:
    """Pick an extension for a download whose URL has none."""
    import mimetypes

    with path.open("rb") as fh:
        head = fh.read(8)
    for sig, ext in MAGIC:
        if head.startswith(sig):
            return ext
    ct = (content_type or "").split(";")[0].strip().lower()
    if ct and ct not in ("application/octet-stream", "binary/octet-stream"):
        return mimetypes.guess_extension(ct) or ""
    return ""


def glob_escape(s: str) -> str:
    return re.sub(r"([*?\[])", r"[\1]", s)


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def state_path() -> Path:
    return DATA_DIR / "state.json"


def load_state() -> dict:
    try:
        return json.loads(state_path().read_text())
    except FileNotFoundError:
        return {}
    except Exception as e:
        log.warning("state.json unreadable (%s); starting fresh", e)
        return {}


def save_state(state: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = state_path().with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True))
    tmp.replace(state_path())


def guard(fn):
    """Turn exceptions into readable tool errors instead of stack traces."""
    import functools

    @functools.wraps(fn)
    def wrapper(*a, **kw):
        try:
            return fn(*a, **kw)
        except ToolError as e:
            return f"Error: {e}"
        except Exception as e:  # network/API errors
            log.exception("tool %s failed", fn.__name__)
            msg = str(e)
            if "401" in msg:
                msg += " (MuckRock rejected the login; check MUCKROCK_USERNAME/PASSWORD)"
            return f"Error from MuckRock: {msg}"

    return wrapper


# ---------------------------------------------------------------------------
# Account
# ---------------------------------------------------------------------------


@mcp.tool()
@guard
def account_status() -> str:
    """Check the MuckRock login, and show the account, its organizations and server settings."""
    u = me()
    orgs = u.get("organizations") or []
    lines = [
        f"Logged in as {u.get('username')} (user ID {u.get('id')})",
        f"Organizations (IDs): {', '.join(map(str, orgs)) or 'none'}",
        f"Filing: {'DISABLED (read-only mode)' if READ_ONLY else 'enabled (preview + confirm)'}",
        f"Default organization: {DEFAULT_ORG or 'not set'} · default embargo: {DEFAULT_EMBARGO}",
        f"Download folder: {DATA_DIR}",
    ]
    return "\n".join(lines)


@mcp.tool()
@guard
def my_organizations() -> str:
    """List the organizations you can file under, with request credits where MuckRock reports them."""
    ids = me().get("organizations") or []
    if not ids:
        return "No organizations on this account."
    out = []
    for oid in ids:
        try:
            o = raw(client().organizations.retrieve(oid))
        except Exception as e:
            out.append(f"#{oid}: lookup failed ({e})")
            continue
        detail = ", ".join(
            f"{k}: {o[k]}"
            for k in ("individual", "entitlement", "monthly_requests", "number_requests", "private")
            if k in o
        )
        out.append(f"#{oid} — {o.get('name')}" + (f" ({detail})" if detail else ""))
    return "\n".join(out)


# ---------------------------------------------------------------------------
# Requests
# ---------------------------------------------------------------------------

@mcp.tool()
@guard
def my_requests(
    status: Optional[str] = None,
    agency_id: Optional[int] = None,
    updated_since: Optional[str] = None,
    search: Optional[str] = None,
    limit: int = 50,
) -> str:
    """
    List your own MuckRock requests, newest activity first.

    status: filter by MuckRock status code; several can be comma-separated.
      submitted (processing), ack (awaiting acknowledgement), processed (awaiting
      response), appealing, fix (fix required), payment (payment required),
      lawsuit, rejected, no_docs, done, partial, abandoned (withdrawn).
    agency_id: only requests to this agency.
    updated_since: YYYY-MM-DD; only requests updated on or after this date.
    search: words in the title or request text.
    """
    params: dict[str, Any] = {"user": me()["id"], "ordering": "-datetime_updated"}
    if status:
        params["status"] = status
    if agency_id:
        params["agency"] = agency_id
    if updated_since:
        params["datetime_updated__gte"] = updated_since
    if search:
        params["search"] = search
    rows = [raw(r) for r in take(client().requests.list(**params), limit)]
    if not rows:
        return "No matching requests."
    head = f"{len(rows)} request(s)" + (" (limit reached; narrow the filters to see more)" if len(rows) >= limit else "")
    return head + "\n\n" + "\n\n".join(fmt_request_line(r) for r in rows)


@mcp.tool()
@guard
def search_requests(
    query: Optional[str] = None,
    status: Optional[str] = None,
    agency_id: Optional[int] = None,
    jurisdiction_id: Optional[int] = None,
    user_id: Optional[int] = None,
    limit: int = 20,
) -> str:
    """
    Search all public MuckRock requests (anyone's), e.g. to find prior requests to an
    agency or wording that worked. Give at least one filter.
    """
    params: dict[str, Any] = {"ordering": "-datetime_updated"}
    if query:
        params["search"] = query
    if status:
        params["status"] = status
    if agency_id:
        params["agency"] = agency_id
    if jurisdiction_id:
        params["jurisdiction"] = jurisdiction_id
    if user_id:
        params["user"] = user_id
    if len(params) == 1:
        raise ToolError("give at least one of query, status, agency_id, jurisdiction_id, user_id")
    rows = [raw(r) for r in take(client().requests.list(**params), limit)]
    if not rows:
        return "No matching requests."
    return f"{len(rows)} request(s)\n\n" + "\n\n".join(fmt_request_line(r) for r in rows)


@mcp.tool()
@guard
def get_request(request_id: int) -> str:
    """Full details of one request: status, dates, tracking number, fees, agency and the complete request text."""
    r = raw(client().requests.retrieve(request_id))
    lines = [fmt_request_line(r), "", "Requested records:", (r.get("requested_docs") or "").strip()]
    skip = {"title", "requested_docs", "status", "agency", "datetime_submitted", "datetime_updated",
            "date_due", "datetime_done", "tracking_id", "price", "embargo_status", "id"}
    other = {k: v for k, v in r.items() if k not in skip and v not in (None, "", [], {})}
    if other:
        lines += ["", "Other fields:", json.dumps(other, indent=2, default=str)]
    return "\n".join(lines)


@mcp.tool()
@guard
def get_communications(
    request_id: int,
    since: Optional[str] = None,
    responses_only: bool = False,
    include_autogenerated: bool = True,
    max_chars_each: int = 20000,
) -> str:
    """
    The full message thread for a request (oldest first), with each message's
    attached files and their download links.

    since: YYYY-MM-DD, only messages on or after this date.
    responses_only: only messages from the agency.
    include_autogenerated: include MuckRock's automatic follow-ups.
    """
    comms = all_communications(request_id)
    out = []
    n = 0
    for c in comms:
        d = raw(c)
        if since and str(d.get("datetime") or "")[:10] < since:
            continue
        if responses_only and not d.get("response"):
            continue
        if not include_autogenerated and d.get("autogenerated"):
            continue
        n += 1
        who = "AGENCY → requester" if d.get("response") else "requester → agency"
        if d.get("autogenerated"):
            who += " (automatic)"
        text = (d.get("communication") or "").strip()
        if len(text) > max_chars_each:
            text = text[:max_chars_each] + f"\n[… truncated, {len(d.get('communication') or '')} chars total]"
        block = [
            f"=== Communication {d.get('id')} · {d.get('datetime')} · {who}",
            f"From: {party(d.get('from_user'))}  To: {party(d.get('to_user'))}",
        ]
        if d.get("subject"):
            block.append(f"Subject: {d['subject']}")
        if d.get("status"):
            block.append(f"Status set: {d['status']}")
        block += ["", text or "(no text)"]
        files = comm_files(c)
        if files:
            block.append("")
            block.append(f"Files ({len(files)}):")
            for f in files:
                pages = f" · {f.get('pages')} pp" if f.get("pages") else ""
                block.append(f"  - [{f.get('id')}] {f.get('title') or 'untitled'}{pages} — {f.get('ffile')}")
        out.append("\n".join(block))
    if not out:
        return "No communications match."
    return f"{n} communication(s) on request #{request_id}\n\n" + "\n\n".join(out)


@mcp.tool()
@guard
def download_request_files(request_id: int, overwrite: bool = False) -> str:
    """
    Save a request's full record to the server's download folder:
    every attached file, the whole message thread as Markdown, and a
    manifest (JSON) with SHA-256 hashes. Files already saved are skipped.
    """
    r = raw(client().requests.retrieve(request_id))
    folder = DATA_DIR / "requests" / f"{request_id} - {safe_name(r.get('title') or '', 60)}"
    files_dir = folder / "files"
    files_dir.mkdir(parents=True, exist_ok=True)

    comms = all_communications(request_id)
    md = [f"# {r.get('title')} (MuckRock #{request_id})", "",
          f"- Status: {r.get('status')}",
          f"- Agency: {agency_name(r.get('agency'))}",
          f"- Submitted: {r.get('datetime_submitted')}",
          f"- Updated: {r.get('datetime_updated')}",
          f"- Tracking #: {r.get('tracking_id') or ''}",
          f"- URL: {request_url(r)}",
          f"- Exported: {dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')}",
          "", "## Requested records", "", (r.get("requested_docs") or "").strip(), "", "## Communications", ""]
    manifest = {"request": r, "exported": dt.datetime.now(dt.timezone.utc).isoformat(), "files": []}
    saved = skipped = failed = 0
    for c in comms:
        d = raw(c)
        who = "Agency" if d.get("response") else "Requester"
        md += [f"### {str(d.get('datetime'))[:16]} — {who}" + (" (automatic)" if d.get("autogenerated") else ""),
               "", f"From: {party(d.get('from_user'))} · To: {party(d.get('to_user'))}", "",
               (d.get("communication") or "").strip() or "(no text)", ""]
        for f in comm_files(c):
            url = f.get("ffile")
            if not url:
                continue
            ext = Path(url.split("?")[0]).suffix
            if not re.fullmatch(r"\.[A-Za-z0-9]{1,5}", ext or "") or ext.startswith("._"):
                ext = ""
            date = str(f.get("datetime") or d.get("datetime") or "")[:10]
            name = f"{date} {safe_name(f.get('title') or 'file', 70)} [{f.get('id')}]{ext}"
            dest = files_dir / name
            entry = {"file_id": f.get("id"), "communication_id": d.get("id"), "title": f.get("title"),
                     "url": url, "path": str(dest.relative_to(folder)), "pages": f.get("pages")}
            if not ext and not dest.exists():
                found = sorted(files_dir.glob(glob_escape(dest.name) + ".*"))
                found = [p for p in found if not p.name.endswith(".part")]
                if found:
                    dest = found[0]
                    entry["path"] = str(dest.relative_to(folder))
            if dest.exists() and not overwrite:
                skipped += 1
                entry["sha256"] = sha256_file(dest)
            else:
                try:
                    with http.get(url, stream=True, timeout=120) as resp:
                        resp.raise_for_status()
                        tmp = dest.with_suffix(dest.suffix + ".part")
                        with tmp.open("wb") as fh:
                            for chunk in resp.iter_content(1 << 20):
                                fh.write(chunk)
                        if not ext:
                            sniffed = sniff_ext(tmp, resp.headers.get("content-type", ""))
                            if sniffed:
                                dest = dest.with_name(dest.name + sniffed)
                                entry["path"] = str(dest.relative_to(folder))
                        tmp.replace(dest)
                    entry["sha256"] = sha256_file(dest)
                    saved += 1
                except Exception as e:
                    entry["error"] = str(e)
                    failed += 1
                    log.warning("download failed %s: %s", url, e)
            manifest["files"].append(entry)
            md.append(f"- File: {entry['path']}" + (f" ({f.get('pages')} pp)" if f.get("pages") else ""))
        md.append("")
    (folder / "communications.md").write_text("\n".join(md), encoding="utf-8")
    (folder / "manifest.json").write_text(json.dumps(manifest, indent=2, default=str), encoding="utf-8")
    return (f"Saved to {folder}\n- communications.md ({len(comms)} messages)\n- manifest.json\n"
            f"- files: {saved} downloaded, {skipped} already present, {failed} failed")


@mcp.tool()
@guard
def check_for_updates(mark_seen: bool = True, include_all_on_first_run: bool = False) -> str:
    """
    What's new on your requests since the last check: status changes and new
    messages (agency responses flagged). The first run records a baseline and,
    unless include_all_on_first_run, reports nothing as new.
    mark_seen=false previews without updating the baseline.
    """
    state = load_state()
    seen: dict = state.get("requests", {})
    first = not seen
    last_check = state.get("last_check")
    params: dict[str, Any] = {"user": me()["id"], "ordering": "-datetime_updated"}
    if last_check and not first:
        params["datetime_updated__gte"] = last_check[:10]
    reqs = [raw(r) for r in take(client().requests.list(**params), MAX_LIST)]
    report = []
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    for r in reqs:
        rid = str(r["id"])
        prev = seen.get(rid, {})
        comms = [raw(c) for c in all_communications(r["id"])]
        max_id = max([c.get("id") or 0 for c in comms], default=0)
        new = [c for c in comms if (c.get("id") or 0) > prev.get("last_comm_id", 0)]
        status_changed = prev and prev.get("status") != r.get("status")
        if (not first or include_all_on_first_run) and (new or status_changed or not prev):
            lines = [fmt_request_line(r)]
            if status_changed:
                lines.append(f"  STATUS CHANGED: {prev.get('status')} → {r.get('status')}")
            for c in new:
                tag = "AGENCY RESPONSE" if c.get("response") else ("automatic follow-up" if c.get("autogenerated") else "sent")
                snippet = re.sub(r"\s+", " ", (c.get("communication") or ""))[:240]
                lines.append(f"  · {str(c.get('datetime'))[:16]} {tag}: {snippet}")
            report.append("\n".join(lines))
        seen[rid] = {"status": r.get("status"), "last_comm_id": max(max_id, prev.get("last_comm_id", 0)),
                     "title": r.get("title"), "checked": now}
    if mark_seen:
        state["requests"] = seen
        state["last_check"] = now
        save_state(state)
    if first and not include_all_on_first_run:
        return (f"First check: baseline recorded for {len(reqs)} request(s). "
                "Later checks will report only what changes from here.")
    if not report:
        return f"No changes on your requests since {last_check or 'the last check'}."
    return f"{len(report)} request(s) with changes since {last_check}:\n\n" + "\n\n".join(report)


# ---------------------------------------------------------------------------
# Agencies and jurisdictions
# ---------------------------------------------------------------------------


@mcp.tool()
@guard
def search_agencies(query: str, jurisdiction_id: Optional[int] = None, limit: int = 15) -> str:
    """Find agencies to file with (MuckRock agency IDs are what filing needs)."""
    params: dict[str, Any] = {"search": query}
    if jurisdiction_id:
        params["jurisdiction__id"] = jurisdiction_id
    rows = [raw(a) for a in take(client().agencies.list(**params), limit)]
    if not rows:
        return "No agencies found. Try fewer words, or search_jurisdictions first and filter by it."
    out = []
    for a in rows:
        flags = []
        if a.get("exempt"):
            flags.append("EXEMPT from FOIA per MuckRock")
        if a.get("requires_proxy"):
            flags.append("requires in-state proxy")
        if a.get("status") and a.get("status") != "approved":
            flags.append(f"status {a['status']}")
        out.append(f"#{a.get('id')} — {a.get('name')} ({jurisdiction_name(a.get('jurisdiction'))})"
                   + (f" [{'; '.join(flags)}]" if flags else ""))
    return "\n".join(out)


@mcp.tool()
@guard
def get_agency(agency_id: int) -> str:
    """Full details for one agency, including its appeal agency."""
    a = raw(client().agencies.retrieve(agency_id))
    a["jurisdiction_name"] = jurisdiction_name(a.get("jurisdiction"))
    if a.get("appeal_agency"):
        a["appeal_agency_name"] = agency_name(a["appeal_agency"])
    return json.dumps(a, indent=2, default=str)


@mcp.tool()
@guard
def search_jurisdictions(name: str, limit: int = 15) -> str:
    """Find jurisdiction IDs (states, counties, townships) to narrow agency searches."""
    rows = [raw(j) for j in take(client().jurisdictions.list(name=name), limit)]
    if not rows:
        return "No jurisdictions found."
    return "\n".join(f"#{j.get('id')} — {j.get('name')}" + (f" ({j.get('level')})" if j.get("level") else "")
                     + (f", parent {j.get('parent')}" if j.get("parent") else "") for j in rows)


# ---------------------------------------------------------------------------
# Filing (two-step)
# ---------------------------------------------------------------------------


def _purge_pending() -> None:
    now = time.time()
    for k in [k for k, v in _pending.items() if v["expires"] < now]:
        _pending.pop(k, None)


def prepare_request(
    title: str,
    requested_docs: str,
    agency_ids: list[int],
    organization_id: Optional[int] = None,
    embargo: Optional[bool] = None,
    edited_boilerplate: bool = False,
) -> str:
    """
    Step 1 of filing. Checks the agencies and returns a full preview of what
    will be sent, plus a one-time confirmation token valid for 30 minutes.
    Nothing is filed. Show the preview to the person and get a clear yes
    before calling submit_request with the token.

    requested_docs: the body of the request (MuckRock adds its standard
      salutation, statute citation and closing unless edited_boilerplate=true).
    embargo: keep the request private for now (needs a paid MuckRock plan).
      Defaults to MUCKROCK_DEFAULT_EMBARGO.
    organization_id: defaults to MUCKROCK_DEFAULT_ORG, or your only organization.
    """
    if not title.strip() or not requested_docs.strip():
        raise ToolError("title and requested_docs are required")
    if not agency_ids:
        raise ToolError("at least one agency ID is required (use search_agencies)")
    orgs = me().get("organizations") or []
    org = organization_id or (int(DEFAULT_ORG) if DEFAULT_ORG else None)
    if org is None:
        if len(orgs) == 1:
            org = orgs[0]
        else:
            raise ToolError(f"several organizations on this account ({orgs}); pass organization_id")
    if orgs and org not in orgs:
        raise ToolError(f"organization {org} is not one of yours ({orgs})")
    emb = DEFAULT_EMBARGO if embargo is None else bool(embargo)

    warnings, agencies = [], []
    for aid in agency_ids:
        a = raw(client().agencies.retrieve(aid))
        agencies.append(f"#{aid} — {a.get('name')} ({jurisdiction_name(a.get('jurisdiction'))})")
        if a.get("exempt"):
            warnings.append(f"{a.get('name')} is marked EXEMPT from public records law on MuckRock.")
        if a.get("requires_proxy"):
            warnings.append(f"{a.get('name')} requires an in-state requester; MuckRock will use a proxy.")
        if a.get("status") and a.get("status") != "approved":
            warnings.append(f"{a.get('name')} has MuckRock status '{a.get('status')}'.")

    payload = {
        "title": title.strip(),
        "requested_docs": requested_docs.strip(),
        "organization": org,
        "agencies": list(agency_ids),
        "embargo_status": "embargo" if emb else "public",
    }
    if edited_boilerplate:
        payload["edited_boilerplate"] = True
    _purge_pending()
    token = secrets.token_urlsafe(9)
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:12]
    _pending[token] = {"payload": payload, "expires": time.time() + TOKEN_TTL, "digest": digest}
    preview = [
        "PREVIEW — nothing has been filed.",
        f"Title: {payload['title']}",
        "Agencies:", *[f"  {a}" for a in agencies],
        f"Organization: {org}",
        f"Visibility: {'EMBARGOED (private until you lift it)' if emb else 'PUBLIC on MuckRock as soon as it is filed'}",
        f"Boilerplate: {'your text only' if edited_boilerplate else 'MuckRock adds its standard opening, statute citation and closing'}",
        "", "Request text:", payload["requested_docs"], "",
    ]
    if warnings:
        preview += ["Warnings:", *[f"  ! {w}" for w in warnings], ""]
    preview += [f"Confirmation token: {token} (valid 30 minutes; preview id {digest})",
                "To file, call submit_request with this token after the person approves."]
    return "\n".join(preview)


def submit_request(confirmation_token: str) -> str:
    """
    Step 2 of filing: files the request exactly as previewed by prepare_request.
    Only call this after the person has seen the preview and said to file it.
    Each token works once. MuckRock holds new requests about 30 minutes before
    sending, during which they can still be edited or deleted on muckrock.com.
    """
    _purge_pending()
    item = _pending.pop((confirmation_token or "").strip(), None)
    if not item:
        raise ToolError("unknown or expired confirmation token; run prepare_request again")
    url = client().requests.create(**item["payload"])
    log.info("filed request %s -> %s", item["digest"], url)
    return (f"Filed: {item['payload']['title']}\n{url}\n"
            "MuckRock holds new requests for about 30 minutes before sending; "
            "it can be edited or deleted on muckrock.com until then.")


if READ_ONLY:
    log.warning("Read-only mode: prepare_request and submit_request are not registered")
else:
    mcp.tool()(guard(prepare_request))
    mcp.tool()(guard(submit_request))


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------


def run_http() -> None:
    import uvicorn

    mcp.settings.host = os.getenv("MCP_HOST", "0.0.0.0")
    mcp.settings.port = int(os.getenv("MCP_PORT", "8000"))
    allowed = [h.strip() for h in os.getenv("MCP_ALLOWED_HOSTS", "").split(",") if h.strip()]
    sec = getattr(mcp.settings, "transport_security", None)
    if sec is not None:
        sec.enable_dns_rebinding_protection = bool(allowed)
        if allowed:
            sec.allowed_hosts = allowed
    app = mcp.streamable_http_app()

    token = os.getenv("MCP_BEARER_TOKEN", "").strip()
    if token:
        inner = app

        async def app(scope, receive, send):  # type: ignore[no-redef]
            if scope["type"] == "http":
                hdrs = dict(scope.get("headers") or [])
                got = hdrs.get(b"authorization", b"").decode()
                if not secrets.compare_digest(got, f"Bearer {token}"):
                    await send({"type": "http.response.start", "status": 401,
                                "headers": [(b"content-type", b"text/plain")]})
                    await send({"type": "http.response.body", "body": b"unauthorized"})
                    return
            await inner(scope, receive, send)

    uvicorn.run(app, host=mcp.settings.host, port=mcp.settings.port, log_level="info")


def main() -> None:
    if os.getenv("MCP_TRANSPORT", "stdio").strip().lower() in ("http", "streamable-http"):
        run_http()
    else:
        mcp.run()


if __name__ == "__main__":
    main()
