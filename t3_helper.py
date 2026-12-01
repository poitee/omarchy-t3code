#!/usr/bin/env python3
"""Backend helper for poitee.t3code — Theo-inspired T3 Code Inbox & Live Island.

Portable across Omarchy 4.0+ desktops (supports T3CODE_HOME, AppImage/AUR/system
T3 Code installs, Hyprland 0.57+ Lua & classic dispatchers, single-machine and
SSH-linked multi-VM fleets). Zero non-stdlib Python dependencies.
"""

import base64
import concurrent.futures
import hashlib
import html
import json
import os
import re
import secrets
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit

HOME = Path.home()
T3_HOME = Path(os.environ.get("T3CODE_HOME") or (HOME / ".t3")).expanduser()
T3_USERDATA = T3_HOME / "userdata"
T3_CACHES = T3_HOME / "caches"
RUNTIME_JSON = T3_USERDATA / "server-runtime.json"
ENV_ID_FILE = T3_USERDATA / "environment-id"
STATE_DB = T3_USERDATA / "statev2.sqlite"
SERVICE_ENV_FILE = T3_HOME / "service.env"
XDG_CONFIG_HOME = Path(os.environ.get("XDG_CONFIG_HOME") or (HOME / ".config")).expanduser()
XDG_CACHE_HOME = Path(os.environ.get("XDG_CACHE_HOME") or (HOME / ".cache")).expanduser()
ENV_D_FILE = XDG_CONFIG_HOME / "environment.d" / "90-t3code-telemetry.conf"
APPIMAGE_PATH = HOME / ".local" / "share" / "t3code" / "T3-Code.AppImage"

_home_hash = hashlib.sha256(str(T3_HOME).encode("utf-8")).hexdigest()[:10]


def _resolve_private_runtime_dir() -> Path:
    """Return an owner-private runtime/cache directory (never falls back to shared /tmp)."""
    xdg_rt = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    if xdg_rt:
        p = Path(xdg_rt)
        try:
            st = os.lstat(str(p))
            if (
                p.is_absolute()
                and stat.S_ISDIR(st.st_mode)
                and st.st_uid == os.geteuid()
                and (st.st_mode & 0o077) == 0
            ):
                return p / "poitee-t3code"
        except OSError:
            pass
    return XDG_CACHE_HOME / "poitee-t3code"


def open_verified_private_dir(path: Path, create: bool = False):
    """Open `path` without following symlinks and verify it is an owner-only (0700) directory.

    Returns an open directory fd on success (caller must close) or None if unsafe/missing.
    """
    uid = os.geteuid()
    o_dir = getattr(os, "O_DIRECTORY", 0)
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        if create:
            if not path.parent.exists():
                path.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.mkdir(str(path), 0o700)
            except FileExistsError:
                pass
        dfd = os.open(str(path), os.O_RDONLY | o_dir | o_nofollow)
    except OSError:
        return None
    try:
        st = os.fstat(dfd)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != uid:
            os.close(dfd)
            return None
        if (st.st_mode & 0o077) != 0:
            if create:
                os.fchmod(dfd, 0o700)
                st = os.fstat(dfd)
            if (st.st_mode & 0o077) != 0:
                os.close(dfd)
                return None
        return dfd
    except OSError:
        try:
            os.close(dfd)
        except OSError:
            pass
        return None


PRIVATE_RUNTIME_DIR = _resolve_private_runtime_dir()
FLEET_CACHE_PATH = Path(
    os.environ.get("POITEE_T3CODE_CACHE")
    or (PRIVATE_RUNTIME_DIR / f"fleet-{_home_hash}.json")
).expanduser()
SSH_MUX_DIR = PRIVATE_RUNTIME_DIR / f"ssh-{_home_hash}"


def ssh_base_args(timeout_sec: int = 2) -> list:
    args = ["ssh", "-4", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={timeout_sec}"]
    dfd = open_verified_private_dir(SSH_MUX_DIR, create=True)
    if dfd is not None:
        try:
            os.close(dfd)
        except OSError:
            pass
        ctrl = str(SSH_MUX_DIR / "%C")
        args += [
            "-o", "ControlMaster=auto",
            "-o", "ControlPersist=300",
            "-o", f"ControlPath={ctrl}",
        ]
    return args

MAX_PROJECTS = 8
MAX_THREADS_PER_HOST = 10
MAX_TOTAL_THREADS = 40
MAX_ENVS = 16
MAX_MESSAGES = 3

SAFE_ID_RE = re.compile(r"^[A-Za-z0-9._:@/-]{1,200}$")
SAFE_ENV_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,80}$")
SAFE_HOST_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

ACTIVE_RUN_STATUSES = {"running", "queued", "preparing", "starting", "in_progress", "waiting", "pending"}

PHASE_RANK = {
    "approval": 0,
    "input": 1,
    "failed": 2,
    "working": 3,
    "ready": 4,
    "snoozed": 5,
    "settled": 6,
}

THREAD_QUERY_SQL = """
SELECT json_object(
  'id', t.thread_id,
  'projectId', t.project_id,
  'projectTitle', COALESCE((SELECT p.title FROM projection_projects p WHERE p.project_id = t.project_id LIMIT 1), ''),
  'title', COALESCE(t.title, 'Untitled thread'),
  'provider', COALESCE(t.provider_instance_id, t.default_provider, ''),
  'model', COALESCE(json_extract(t.payload_json, '$.modelSelection.model'), ''),
  'branch', COALESCE(json_extract(t.payload_json, '$.branch'), ''),
  'prNumber', COALESCE(
    (SELECT pr.number FROM projection_thread_pull_requests pr WHERE pr.thread_id = t.thread_id ORDER BY pr.linked_at DESC LIMIT 1),
    json_extract(t.payload_json, '$.linkedPullRequest.number'),
    json_extract(t.payload_json, '$.branchPullRequest.number')
  ),
  'prUrl', COALESCE(
    (SELECT pr.url FROM projection_thread_pull_requests pr WHERE pr.thread_id = t.thread_id ORDER BY pr.linked_at DESC LIMIT 1),
    json_extract(t.payload_json, '$.linkedPullRequest.url'),
    json_extract(t.payload_json, '$.branchPullRequest.url'),
    ''
  ),
  'prState', COALESCE((
    SELECT lower(COALESCE(json_extract(pr.snapshot_json, '$.state'), ''))
    FROM projection_thread_pull_requests pr
    WHERE pr.thread_id = t.thread_id
    ORDER BY pr.linked_at DESC LIMIT 1
  ), ''),
  'prChecks', COALESCE((
    SELECT lower(COALESCE(json_extract(pr.snapshot_json, '$.checksState'), ''))
    FROM projection_thread_pull_requests pr
    WHERE pr.thread_id = t.thread_id
    ORDER BY pr.linked_at DESC LIMIT 1
  ), ''),
  'prDraft', COALESCE((
    SELECT CASE WHEN json_extract(pr.snapshot_json, '$.isDraft') THEN 1 ELSE 0 END
    FROM projection_thread_pull_requests pr
    WHERE pr.thread_id = t.thread_id
    ORDER BY pr.linked_at DESC LIMIT 1
  ), 0),
  'settledAt', json_extract(t.payload_json, '$.settledAt'),
  'snoozedUntil', json_extract(t.payload_json, '$.snoozedUntil'),
  'pinnedAt', json_extract(t.payload_json, '$.pinnedAt'),
  'updatedAt', t.updated_at,
  'latestRunStatus', COALESCE((
    SELECT r.status FROM orchestration_v2_projection_runs r
    WHERE r.thread_id = t.thread_id
    ORDER BY r.ordinal DESC LIMIT 1
  ), ''),
  'activeRunCount', (
    SELECT count(*) FROM orchestration_v2_projection_runs r
    WHERE r.thread_id = t.thread_id
      AND (r.completed_at IS NULL OR lower(r.status) IN ('running','queued','preparing','starting','in_progress','waiting'))
  ),
  'activeSubagentCount', (
    SELECT count(*) FROM orchestration_v2_projection_subagents s
    WHERE s.thread_id = t.thread_id
      AND s.completed_at IS NULL
      AND lower(COALESCE(s.status, '')) IN ('running','pending','queued','starting','in_progress','waiting')
  ),
  'pendingInputCount', (
    SELECT count(*) FROM orchestration_v2_projection_runtime_requests q
    WHERE q.thread_id = t.thread_id
      AND q.resolved_at IS NULL
      AND lower(COALESCE(q.status, '')) NOT IN ('resolved','cancelled','canceled','denied','approved','completed','expired')
      AND lower(COALESCE(q.kind, '')) = 'user_input'
  ),
  'pendingApprovalCount', (
    SELECT count(*) FROM orchestration_v2_projection_runtime_requests q
    WHERE q.thread_id = t.thread_id
      AND q.resolved_at IS NULL
      AND lower(COALESCE(q.status, '')) NOT IN ('resolved','cancelled','canceled','denied','approved','completed','expired')
      AND lower(COALESCE(q.kind, '')) != 'user_input'
  ),
  'pendingApprovalId', COALESCE((
    SELECT q.runtime_request_id FROM orchestration_v2_projection_runtime_requests q
    WHERE q.thread_id = t.thread_id
      AND q.resolved_at IS NULL
      AND lower(COALESCE(q.status, '')) NOT IN ('resolved','cancelled','canceled','denied','approved','completed','expired')
      AND lower(COALESCE(q.kind, '')) != 'user_input'
    ORDER BY q.created_at ASC LIMIT 1
  ), ''),
  'pendingApprovalDetail', COALESCE((
    SELECT COALESCE(
      json_extract(q.payload_json, '$.command'),
      json_extract(q.payload_json, '$.title'),
      json_extract(q.payload_json, '$.toolName'),
      json_extract(q.payload_json, '$.detail'),
      q.kind
    )
    FROM orchestration_v2_projection_runtime_requests q
    WHERE q.thread_id = t.thread_id
      AND q.resolved_at IS NULL
      AND lower(COALESCE(q.status, '')) NOT IN ('resolved','cancelled','canceled','denied','approved','completed','expired')
      AND lower(COALESCE(q.kind, '')) != 'user_input'
    ORDER BY q.created_at ASC LIMIT 1
  ), ''),
  'pendingInputPrompt', COALESCE((
    SELECT COALESCE(
      json_extract(q.payload_json, '$.questions[0].question'),
      json_extract(q.payload_json, '$.questions[0].header'),
      json_extract(q.payload_json, '$.question'),
      json_extract(q.payload_json, '$.prompt'),
      json_extract(q.payload_json, '$.title'),
      ''
    )
    FROM orchestration_v2_projection_runtime_requests q
    WHERE q.thread_id = t.thread_id
      AND q.resolved_at IS NULL
      AND lower(COALESCE(q.status, '')) NOT IN ('resolved','cancelled','canceled','denied','approved','completed','expired')
      AND lower(COALESCE(q.kind, '')) = 'user_input'
    ORDER BY q.created_at ASC LIMIT 1
  ), '')
)
FROM orchestration_v2_projection_threads t
WHERE t.deleted_at IS NULL
  AND t.archived_at IS NULL
  AND t.thread_id NOT LIKE 'thread:delegated-task:%'
ORDER BY t.updated_at DESC
LIMIT 12;
"""

# Combined remote reader (SQLite threads + provider cache usage limits in one multiplexed SSH call)
REMOTE_SYNC_SCRIPT = r"""
import glob, hashlib, json, os, sqlite3, sys
from pathlib import Path

sql = sys.stdin.read()
t3_home = Path(os.environ.get("T3CODE_HOME") or (Path.home() / ".t3")).expanduser()
db_path = t3_home / "userdata" / "statev2.sqlite"
threads = []
if db_path.is_file():
    conn = None
    for uri in (f"{db_path.as_uri()}?mode=ro", f"{db_path.as_uri()}?mode=ro&immutable=1"):
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=1.0)
            break
        except sqlite3.Error:
            pass
    if conn is not None:
        try:
            for row in conn.execute(sql):
                if row and row[0]:
                    threads.append(json.loads(row[0]))
        except Exception:
            pass
        finally:
            try: conn.close()
            except Exception: pass

accounts = []
caches = t3_home / "caches"
if caches.is_dir():
    for path in sorted(caches.glob("*.json")):
        try:
            raw = json.loads(path.read_bytes()[:262144].decode("utf-8", errors="replace"))
        except Exception:
            continue
        if not isinstance(raw, dict) or not raw.get("enabled") or str(raw.get("status") or "").lower() != "ready":
            continue
        auth = raw.get("auth") if isinstance(raw.get("auth"), dict) else {}
        email = str(auth.get("email") or "").strip().lower()
        email_hash = hashlib.sha256(email.encode("utf-8")).hexdigest()[:12] if email else ""
        ul = raw.get("usageLimits") if isinstance(raw.get("usageLimits"), dict) else {}
        wins = []
        for w in ul.get("windows") or []:
            if isinstance(w, dict) and isinstance(w.get("usedPercent"), (int, float)):
                wins.append({
                    "id": str(w.get("id") or "")[:32],
                    "label": str(w.get("label") or w.get("kind") or "Quota")[:36],
                    "usedPercent": max(0, min(100, int(round(w["usedPercent"])))),
                    "resetsAt": str(w.get("resetsAt") or "")[:40],
                })
        accounts.append({
            "id": str(raw.get("instanceId") or path.stem)[:40],
            "label": str(raw.get("displayName") or raw.get("instanceId") or path.stem)[:24],
            "authLabel": str(auth.get("label") or auth.get("type") or "")[:36],
            "emailHash": email_hash,
            "windows": wins,
        })

source_urls = []
settings_path = t3_home / "userdata" / "settings.json"
if settings_path.is_file():
    try:
        st = json.loads(settings_path.read_bytes()[:262144].decode("utf-8", errors="replace"))
        uls = st.get("usageLimitSources") if isinstance(st, dict) else None
        if isinstance(uls, dict):
            for sid, cfg in uls.items():
                if isinstance(cfg, dict) and cfg.get("enabled", True) and cfg.get("url"):
                    source_urls.append(str(cfg["url"]).strip()[:160])
    except Exception:
        pass

print(json.dumps({"threads": threads, "accounts": accounts, "sourceUrls": source_urls[:8]}))
"""

# Self-contained remote/local usageLimitSources fetcher via T3 Code's subscribeServerConfig WS stream
REMOTE_ULS_SCRIPT = r"""
import base64, hashlib, json, os, shutil, socket, subprocess, sys, urllib.request
from pathlib import Path
from urllib.parse import quote, urlsplit

home = Path.home()
t3_home = Path(os.environ.get("T3CODE_HOME") or (home / ".t3")).expanduser()
rt = json.loads((t3_home / "userdata/server-runtime.json").read_text(encoding="utf-8"))
origin = rt.get("origin") or f"http://{rt.get('host', '127.0.0.1')}:{rt.get('port', 3773)}"
t3 = ""
for name in (("t3.cmd", "t3.exe", "t3") if os.name == "nt" else ("t3",)):
    found = shutil.which(name)
    if found:
        t3 = found
        break
if not t3:
    cands = (
        (t3_home / "bin" / "t3.cmd", t3_home / "bin" / "t3.exe", home / ".local" / "bin" / "t3.cmd", home / ".local" / "bin" / "t3.exe")
        if os.name == "nt"
        else (home / ".local" / "bin" / "t3", t3_home / "bin" / "t3")
    )
    for cand in cands:
        if cand.is_file() and (os.name == "nt" or os.access(str(cand), os.X_OK)):
            t3 = str(cand)
            break
t3 = t3 or "t3"
t3_prefix = ["cmd", "/c", t3] if (os.name == "nt" and t3.lower().endswith((".cmd", ".bat"))) else [t3]

out = subprocess.run(
    t3_prefix + ["auth", "session", "issue", "--scope", "orchestration:read", "--ttl", "1m", "--label", "omarchy-t3-usage", "--json"],
    capture_output=True, text=True, timeout=16, check=False,
)
if out.returncode != 0:
    print("[]")
    sys.exit(0)
sess = json.loads(out.stdout)
sid = sess.get("sessionId", "")
accounts = []
try:
    req = urllib.request.Request(
        f"{origin.rstrip('/')}/api/auth/websocket-ticket/rpc",
        method="POST", data=b"", headers={"Authorization": f"Bearer {sess['token']}"},
    )
    ticket = json.loads(urllib.request.urlopen(req, timeout=4).read().decode("utf-8"))["ticket"]
    u = urlsplit(origin)
    host, port = u.hostname or "127.0.0.1", u.port or 3773
    sock = socket.create_connection((host, port), timeout=5)
    sock.settimeout(3.5)
    try:
        key = base64.b64encode(os.urandom(16)).decode()
        sock.sendall((
            f"GET /ws?orchestrationProtocol=2&wsTicket={quote(ticket, safe='')} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
        ).encode())
        head = b""
        while b"\r\n\r\n" not in head:
            c = sock.recv(4096)
            if not c: break
            head += c
        buf = [head.split(b"\r\n\r\n", 1)[1]] if b"\r\n\r\n" in head else [b""]
        def send(txt, op=1):
            d = txt.encode(); m = os.urandom(4); n = len(d)
            h = bytes([0x80 | op]) + (bytes([0x80 | n]) if n < 126 else bytes([0x80 | 126]) + n.to_bytes(2, "big"))
            sock.sendall(h + m + bytes(b ^ m[i % 4] for i, b in enumerate(d)))
        def need(n):
            while len(buf[0]) < n:
                c = sock.recv(65536)
                if not c: raise EOFError()
                buf[0] += c
            r, buf[0] = buf[0][:n], buf[0][n:]
            return r
        send(json.dumps({"_tag": "Request", "id": "1", "tag": "subscribeServerConfig", "payload": {"usageLimitSources": True}, "headers": []}))
        msg_b = b""
        seen = 0
        while seen < 8:
            b0, b1 = need(2); op, n = b0 & 0x0F, b1 & 0x7F
            if n == 126: n = int.from_bytes(need(2), "big")
            elif n == 127: n = int.from_bytes(need(8), "big")
            d = need(n)
            if op == 8: break
            if op == 9: send(d.decode("utf-8", "replace"), 10); continue
            if op not in (0, 1): continue
            msg_b += d
            if not (b0 & 0x80): continue
            done = False
            for line in msg_b.decode("utf-8", "replace").splitlines():
                if not line.strip(): continue
                m = json.loads(line)
                tag = m.get("_tag")
                if tag == "Ping":
                    send(json.dumps({"_tag": "Pong"}))
                elif tag == "Chunk":
                    for ev in m.get("values") or []:
                        if not isinstance(ev, dict): continue
                        seen += 1
                        if ev.get("type") == "usageLimitSourcesUpdated":
                            for src in (ev.get("payload") or {}).get("sources") or []:
                                if not isinstance(src, dict): continue
                                src_label = str(src.get("label") or src.get("id") or "hub")[:28]
                                for a in src.get("accounts") or []:
                                    if not isinstance(a, dict): continue
                                    drv = str(a.get("driver") or "")[:32]
                                    email = str(a.get("email") or "").strip().lower()
                                    email_hash = hashlib.sha256(email.encode("utf-8")).hexdigest()[:12] if email else ""
                                    ul = a.get("usageLimits") if isinstance(a.get("usageLimits"), dict) else {}
                                    wins = []
                                    for w in ul.get("windows") or []:
                                        if isinstance(w, dict) and isinstance(w.get("usedPercent"), (int, float)):
                                            wins.append({
                                                "id": str(w.get("id") or "")[:32],
                                                "label": str(w.get("label") or w.get("kind") or "Quota")[:36],
                                                "usedPercent": max(0, min(100, int(round(w["usedPercent"])))),
                                                "resetsAt": str(w.get("resetsAt") or "")[:40],
                                            })
                                    accounts.append({
                                        "id": drv or str(a.get("id") or "")[:40],
                                        "label": drv,
                                        "authLabel": str(a.get("plan") or src_label)[:36],
                                        "emailHash": email_hash,
                                        "machine": src_label,
                                        "windows": wins,
                                    })
                                for qa in src.get("quotaAccounts") or []:
                                    if not isinstance(qa, dict): continue
                                    pid = str(qa.get("providerInstanceId") or qa.get("id") or "")[:40]
                                    wins = []
                                    for w in qa.get("windows") or []:
                                        if isinstance(w, dict) and isinstance(w.get("usedPercent"), (int, float)):
                                            wins.append({
                                                "id": str(w.get("id") or "")[:32],
                                                "label": str(w.get("label") or w.get("kind") or "Quota")[:36],
                                                "usedPercent": max(0, min(100, int(round(w["usedPercent"])))),
                                                "resetsAt": str(w.get("resetsAt") or "")[:40],
                                            })
                                    accounts.append({
                                        "id": pid,
                                        "label": str(qa.get("label") or pid)[:24],
                                        "authLabel": src_label,
                                        "emailHash": "",
                                        "machine": src_label,
                                        "windows": wins,
                                    })
                            done = True
                            break
                elif tag == "Exit":
                    done = True
                    break
            if done: break
            msg_b = b""
    except Exception:
        pass
    finally:
        try: sock.close()
        except OSError: pass
finally:
    if sid:
        kw = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
        if os.name != "nt":
            kw["start_new_session"] = True
        subprocess.Popen(t3_prefix + ["auth", "session", "revoke", sid], **kw)
print(json.dumps(accounts))
"""

# Self-contained remote RPC dispatcher executed via base64 over `ssh <host> python3 -c ...`
REMOTE_RPC_SCRIPT = r"""
import base64, json, os, shutil, socket, subprocess, sys, urllib.request, uuid
from pathlib import Path
from urllib.parse import quote, urlsplit

cmd = json.loads(sys.stdin.read())
home = Path.home()
t3_home = Path(os.environ.get("T3CODE_HOME") or (home / ".t3")).expanduser()
rt = json.loads((t3_home / "userdata/server-runtime.json").read_text(encoding="utf-8"))
origin = rt.get("origin") or f"http://{rt.get('host', '127.0.0.1')}:{rt.get('port', 3773)}"
t3 = ""
for name in (("t3.cmd", "t3.exe", "t3") if os.name == "nt" else ("t3",)):
    found = shutil.which(name)
    if found:
        t3 = found
        break
if not t3:
    cands = (
        (t3_home / "bin" / "t3.cmd", t3_home / "bin" / "t3.exe", home / ".local" / "bin" / "t3.cmd", home / ".local" / "bin" / "t3.exe")
        if os.name == "nt"
        else (home / ".local" / "bin" / "t3", t3_home / "bin" / "t3")
    )
    for cand in cands:
        if cand.is_file() and (os.name == "nt" or os.access(str(cand), os.X_OK)):
            t3 = str(cand)
            break
t3 = t3 or "t3"
t3_prefix = ["cmd", "/c", t3] if (os.name == "nt" and t3.lower().endswith((".cmd", ".bat"))) else [t3]

out = subprocess.run(
    t3_prefix + ["auth", "session", "issue", "--scope", "orchestration:read", "--scope", "orchestration:operate",
     "--ttl", "2m", "--label", "omarchy-t3-widget", "--json"],
    capture_output=True, text=True, timeout=22, check=False,
)
if out.returncode != 0:
    raise SystemExit((out.stderr or out.stdout or "t3 auth failed").strip()[:160])
sess = json.loads(out.stdout)
sid = sess.get("sessionId", "")
try:
    req = urllib.request.Request(
        f"{origin.rstrip('/')}/api/auth/websocket-ticket/rpc",
        method="POST", data=b"", headers={"Authorization": f"Bearer {sess['token']}"},
    )
    with urllib.request.urlopen(req, timeout=6) as resp:
        ticket = json.loads(resp.read().decode("utf-8"))["ticket"]
    u = urlsplit(origin)
    host, port = u.hostname or "127.0.0.1", u.port or 3773
    sock = socket.create_connection((host, port), timeout=10)
    try:
        key = base64.b64encode(os.urandom(16)).decode()
        path = f"/ws?orchestrationProtocol=2&wsTicket={quote(ticket, safe='')}"
        sock.sendall((
            f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
        ).encode())
        head = b""
        while b"\r\n\r\n" not in head:
            c = sock.recv(4096)
            if not c: raise SystemExit("T3 Code closed connection")
            head += c
        if b" 101 " not in head.split(b"\r\n", 1)[0] + b" ":
            raise SystemExit("ws upgrade failed")
        buf = [head.split(b"\r\n\r\n", 1)[1]]
        def send(txt, op=1):
            d = txt.encode(); m = os.urandom(4); n = len(d)
            h = bytes([0x80 | op]) + (bytes([0x80 | n]) if n < 126 else (bytes([0x80 | 126]) + n.to_bytes(2, "big") if n < 65536 else bytes([0x80 | 127]) + n.to_bytes(8, "big")))
            sock.sendall(h + m + bytes(b ^ m[i % 4] for i, b in enumerate(d)))
        def need(n):
            while len(buf[0]) < n:
                c = sock.recv(65536)
                if not c: raise SystemExit("T3 Code closed connection")
                buf[0] += c
            res, buf[0] = buf[0][:n], buf[0][n:]
            return res
        payload = {"commandId": str(uuid.uuid4()), **cmd}
        send(json.dumps({"_tag": "Request", "id": "1", "tag": "orchestration.dispatchCommand", "payload": payload, "headers": []}))
        msg_b = b""
        while True:
            b0, b1 = need(2); op, n = b0 & 0x0F, b1 & 0x7F
            if n == 126: n = int.from_bytes(need(2), "big")
            elif n == 127: n = int.from_bytes(need(8), "big")
            d = need(n)
            if op == 8: raise SystemExit("T3 Code closed connection")
            if op == 9: send(d.decode("utf-8", "replace"), 10); continue
            if op not in (0, 1): continue
            msg_b += d
            if not (b0 & 0x80): continue
            for line in msg_b.decode("utf-8", "replace").splitlines():
                if not line.strip(): continue
                m = json.loads(line)
                if m.get("_tag") == "Ping": send(json.dumps({"_tag": "Pong"}))
                elif m.get("_tag") == "Exit" and m.get("requestId") == "1":
                    ex = m.get("exit") or {}
                    if ex.get("_tag") != "Success":
                        err_msg = ""
                        for c_item in (ex.get("cause") or []):
                            if isinstance(c_item, dict):
                                e_obj = c_item.get("error")
                                if isinstance(e_obj, dict) and e_obj.get("message"):
                                    err_msg = str(e_obj["message"])
                                    break
                        raise SystemExit((err_msg or json.dumps(ex))[:160])
                    print(json.dumps({"ok": True}))
                    sys.exit(0)
            msg_b = b""
    finally:
        try: sock.close()
        except OSError: pass
finally:
    if sid:
        kw = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
        if os.name != "nt":
            kw["start_new_session"] = True
        subprocess.Popen(t3_prefix + ["auth", "session", "revoke", sid], **kw)
"""


def t3_bin() -> str:
    # Respect explicit override or PATH first (portable across AUR, ~/.local/bin, and test shims)
    override = os.environ.get("T3CODE_BIN", "").strip()
    if override and os.access(override, os.X_OK):
        return override
    for candidate in (
        shutil.which("t3") or "",
        str(HOME / ".local" / "bin" / "t3"),
        str(T3_HOME / "bin" / "t3"),
    ):
        if candidate and os.access(candidate, os.X_OK):
            return candidate
    return "t3"


def bound_str(value, limit: int = 120) -> str:
    if value is None:
        return ""
    s = re.sub(r"[\x00-\x1f\x7f]+", " ", str(value)).strip()
    if len(s) > limit:
        return s[: limit - 1] + "…"
    return s


def read_local_env_id() -> str:
    try:
        if ENV_ID_FILE.is_file():
            raw = ENV_ID_FILE.read_text(encoding="utf-8", errors="replace").strip()
            if SAFE_ENV_ID_RE.match(raw):
                return raw
    except Exception:
        pass
    return ""


def parse_iso_ts(iso_str: str) -> float:
    if not iso_str:
        return 0.0
    try:
        return datetime.fromisoformat(str(iso_str).replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


def parse_env_file(path: Path) -> dict:
    out = {}
    try:
        if not path.is_file():
            return out
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    except Exception:
        pass
    return out


def read_proc_env(pid: int) -> dict:
    out = {}
    if pid <= 0:
        return out
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes()
        for entry in raw.split(b"\x00"):
            if b"=" in entry:
                k, v = entry.split(b"=", 1)
                ks = k.decode("utf-8", "ignore")
                if ks in ("T3CODE_TELEMETRY_ENABLED", "DO_NOT_TRACK"):
                    out[ks] = v.decode("utf-8", "ignore")
    except Exception:
        pass
    return out


def telemetry_disabled_in_map(env_map: dict) -> bool:
    tel = str(env_map.get("T3CODE_TELEMETRY_ENABLED", "")).strip().lower()
    dnt = str(env_map.get("DO_NOT_TRACK", "")).strip().lower()
    if tel in ("0", "false", "no", "off"):
        return True
    if dnt in ("1", "true", "yes", "on"):
        return True
    return False


def read_telemetry_status(server_pid: int) -> dict:
    svc_env = parse_env_file(SERVICE_ENV_FILE)
    env_d = parse_env_file(ENV_D_FILE)
    configured_off = telemetry_disabled_in_map(svc_env) or telemetry_disabled_in_map(env_d)
    live_off = configured_off
    needs_restart = False
    if server_pid > 0:
        proc_env = read_proc_env(server_pid)
        live_off = telemetry_disabled_in_map(proc_env)
        needs_restart = (configured_off != live_off)
    return {
        "enabled": not configured_off,
        "liveEnabled": not live_off,
        "needsRestart": needs_restart,
    }


def write_env_kv(path: Path, updates: dict, remove_keys: tuple = ()):
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = []
    if path.is_file():
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    managed = set(updates.keys()) | set(remove_keys)
    kept = []
    for line in lines:
        s = line.strip()
        if s and not s.startswith("#") and "=" in s:
            key = s.split("=", 1)[0].strip()
            if key in managed:
                continue
        kept.append(line)
    for k, v in updates.items():
        kept.append(f"{k}={v}")
    content = "\n".join(kept).rstrip("\n") + ("\n" if kept else "")
    path.write_text(content, encoding="utf-8")


def cmd_set_telemetry(mode: str):
    turn_off = mode.strip().lower() in ("off", "false", "0", "disable")
    systemctl = shutil.which("systemctl")
    if turn_off:
        write_env_kv(SERVICE_ENV_FILE, {"T3CODE_TELEMETRY_ENABLED": "false", "DO_NOT_TRACK": "1"})
        write_env_kv(ENV_D_FILE, {"T3CODE_TELEMETRY_ENABLED": "false", "DO_NOT_TRACK": "1"})
        if systemctl:
            subprocess.run(
                [systemctl, "--user", "set-environment", "T3CODE_TELEMETRY_ENABLED=false", "DO_NOT_TRACK=1"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3.0, check=False,
            )
    else:
        write_env_kv(SERVICE_ENV_FILE, {}, remove_keys=("T3CODE_TELEMETRY_ENABLED", "DO_NOT_TRACK"))
        try:
            if ENV_D_FILE.is_file():
                ENV_D_FILE.unlink()
        except OSError:
            pass
        if systemctl:
            subprocess.run(
                [systemctl, "--user", "unset-environment", "T3CODE_TELEMETRY_ENABLED", "DO_NOT_TRACK"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3.0, check=False,
            )
    srv = read_server_runtime()
    tel = read_telemetry_status(srv["pid"])
    print(json.dumps({
        "ok": True,
        "action": "set-telemetry",
        "telemetry": tel,
    }))


def launch_env() -> dict:
    env = dict(os.environ)
    svc_env = parse_env_file(SERVICE_ENV_FILE)
    env_d = parse_env_file(ENV_D_FILE)
    if telemetry_disabled_in_map(svc_env) or telemetry_disabled_in_map(env_d):
        env["T3CODE_TELEMETRY_ENABLED"] = "false"
        env["DO_NOT_TRACK"] = "1"
    else:
        env.pop("T3CODE_TELEMETRY_ENABLED", None)
        env.pop("DO_NOT_TRACK", None)
    return env


def safe_http_url(raw) -> str:
    s = bound_str(raw or "", 512)
    if not s:
        return ""
    try:
        u = urlsplit(s)
        if u.scheme in ("https", "http") and u.netloc:
            return s
    except Exception:
        pass
    return ""


def format_countdown(iso_str: str) -> str:
    ts = parse_iso_ts(iso_str)
    if ts <= 0:
        return ""
    sec = max(0, int(ts - time.time()))
    if sec < 60:
        return "<1m"
    mins = sec // 60
    if mins < 60:
        return f"{mins}m"
    hrs = mins // 60
    if hrs < 24:
        return f"{hrs}h {mins % 60}m"
    days = hrs // 24
    return f"{days}d {hrs % 24}h"


def provider_family_key(pid: str, label: str) -> tuple:
    low = (pid or label or "").lower()
    if low.startswith("claude"):
        return ("claude", "Claude", 0)
    if low.startswith("codex") or low.startswith("openai"):
        return ("codex", "Codex", 1)
    if low.startswith("grok") or low.startswith("xai"):
        return ("grok", "Grok", 2)
    if low.startswith("antigravity") or low.startswith("gemini"):
        return ("antigravity", "Antigravity", 3)
    if low.startswith("cursor"):
        return ("cursor", "Cursor", 4)
    if low.startswith("opencode"):
        return ("opencode", "OpenCode", 5)
    if low.startswith("pi"):
        return ("pi", "Pi", 6)
    base = re.split(r"[-_:@]", low, maxsplit=1)[0] or "other"
    return (base, bound_str(label or base.title(), 24), 50)


def extract_peak_window(windows: list) -> tuple:
    """Return (peak_used_pct, avail_pct, window_label, resets_in, resets_fp), ignoring expired windows."""
    now_ts = time.time()
    peak_used = -1
    win_label = ""
    resets_in = ""
    resets_parts = []
    saw_any_window = False
    for w in windows or []:
        if not isinstance(w, dict):
            continue
        pct = w.get("usedPercent")
        if not isinstance(pct, (int, float)):
            continue
        saw_any_window = True
        r_at = str(w.get("resetsAt") or "")
        r_ts = parse_iso_ts(r_at) if r_at else 0.0
        # If a window's reset timestamp is already in the past, its quota has reset (0% used)
        if r_ts > 0 and r_ts <= now_ts:
            p_int = 0
            r_at_eff = ""
        else:
            p_int = max(0, min(100, int(round(pct))))
            r_at_eff = r_at
        if r_at_eff:
            # Minute-bucketed reset timestamp identifies distinct subscription windows across hosts
            resets_parts.append(f"{w.get('id') or w.get('label') or ''}:{r_at_eff[:16]}")
        if p_int >= peak_used:
            peak_used = p_int
            win_label = bound_str(w.get("label") or w.get("kind") or "Quota", 36)
            resets_in = format_countdown(r_at_eff) if r_at_eff else ""
    if not saw_any_window:
        return -1, -1, "", "", ""
    avail = 100 - max(0, peak_used)
    resets_fp = "|".join(sorted(set(resets_parts)))[:120]
    return max(0, peak_used), avail, win_label, resets_in, resets_fp


def build_provider_groups(local_entries: list, remote_entries: list) -> list:
    """Deduplicate accounts across local multi-instance + linked fleet VMs and compute availability."""
    # Group raw entries by (family_id, account_dedup_key)
    fam_meta = {}
    fam_accounts = {}
    for entry in (local_entries or []) + (remote_entries or []):
        if not isinstance(entry, dict):
            continue
        pid = bound_str(entry.get("id") or "", 40)
        label = bound_str(entry.get("label") or pid, 24)
        machine = bound_str(entry.get("machine") or "local", 32)
        auth_label = bound_str(entry.get("authLabel") or "", 36)
        email_hash = bound_str(entry.get("emailHash") or "", 24)
        windows = entry.get("windows") if isinstance(entry.get("windows"), list) else []
        peak_used, avail, win_label, resets_in, resets_fp = extract_peak_window(windows)
        if avail < 0:
            # Skip providers without usage limits in the quota/availability strip
            continue

        fam_id, fam_label, fam_order = provider_family_key(pid, label)
        fam_meta[fam_id] = (fam_label, fam_order)

        # Dedup key: same emailHash = same account; otherwise same reset-window fingerprint across hosts,
        # or distinct instance id when local multi-instance has no email/reset overlap.
        if email_hash:
            acct_key = f"email:{email_hash}"
        elif resets_fp:
            acct_key = f"reset:{resets_fp}"
        else:
            acct_key = f"inst:{machine}:{pid}"

        bucket = fam_accounts.setdefault(fam_id, {})
        existing = bucket.get(acct_key)
        if existing is None:
            acct_tag = auth_label or (label if label.lower() != fam_label.lower() else pid)
            bucket[acct_key] = {
                "key": acct_key,
                "label": bound_str(acct_tag, 28),
                "usedPercent": peak_used,
                "availPercent": avail,
                "windowLabel": win_label,
                "resetsIn": resets_in,
                "machines": [machine],
            }
        else:
            if machine not in existing["machines"]:
                existing["machines"].append(machine)
            # Keep fresher/more conservative reading if same account appears on multiple hosts
            if peak_used > existing["usedPercent"]:
                existing["usedPercent"] = peak_used
                existing["availPercent"] = avail
                existing["windowLabel"] = win_label
                existing["resetsIn"] = resets_in

    groups = []
    for fam_id, bucket in fam_accounts.items():
        fam_label, fam_order = fam_meta[fam_id]
        accts = sorted(bucket.values(), key=lambda a: (-a["availPercent"], a["machines"][0]))
        clean_accts = []
        for idx, a in enumerate(accts, 1):
            machines_sorted = sorted(a["machines"], key=lambda m: (0 if m == "local" else 1, m))
            short_lbl = f"#{idx}" if len(accts) > 1 else (a["label"] or fam_label)
            clean_accts.append({
                "label": bound_str(short_lbl, 28),
                "availPercent": a["availPercent"],
                "usedPercent": a["usedPercent"],
                "windowLabel": a["windowLabel"],
                "resetsIn": a["resetsIn"],
                "machines": machines_sorted[:8],
                "machineCount": len(machines_sorted),
            })
        best_avail = max(a["availPercent"] for a in clean_accts)
        min_avail = min(a["availPercent"] for a in clean_accts)
        groups.append({
            "family": fam_id,
            "label": fam_label,
            "accountCount": len(clean_accts),
            "bestAvailPercent": best_avail,
            "minAvailPercent": min_avail,
            "accounts": clean_accts[:6],
            "_order": fam_order,
        })
    groups.sort(key=lambda g: (g["_order"], g["label"].lower()))
    for g in groups:
        g.pop("_order", None)
    return groups[:8]


def read_provider_caches() -> tuple:
    """Return (ready_providers_for_composer, raw_local_account_entries)."""
    if not T3_CACHES.is_dir():
        return [], []
    preferred_order = {
        "claudeAgent": 0,
        "codex": 1,
        "grok": 2,
        "antigravity": 3,
        "cursor": 4,
        "opencode": 5,
        "pi": 6,
    }
    providers = []
    raw_accounts = []
    try:
        for path in sorted(T3_CACHES.glob("*.json")):
            try:
                raw = json.loads(path.read_bytes()[:262144].decode("utf-8", errors="replace"))
            except Exception:
                continue
            if not isinstance(raw, dict):
                continue
            if not raw.get("enabled") or str(raw.get("status") or "").lower() != "ready":
                continue
            pid = bound_str(raw.get("instanceId") or path.stem, 40)
            if not SAFE_ID_RE.match(pid):
                continue
            label = bound_str(raw.get("displayName") or pid, 24)
            models = []
            for m in raw.get("models") or []:
                if isinstance(m, dict):
                    slug = bound_str(m.get("slug") or m.get("id") or "", 64)
                    if slug and slug != "default" and SAFE_ID_RE.match(slug) and slug not in models:
                        models.append(slug)
                if len(models) >= 4:
                    break
            default_model = models[0] if models else ""

            auth = raw.get("auth") if isinstance(raw.get("auth"), dict) else {}
            email = str(auth.get("email") or "").strip().lower()
            email_hash = hashlib.sha256(email.encode("utf-8")).hexdigest()[:12] if email else ""
            auth_label = bound_str(auth.get("label") or auth.get("type") or "", 36)

            limits = raw.get("usageLimits") if isinstance(raw.get("usageLimits"), dict) else {}
            windows = limits.get("windows") if isinstance(limits.get("windows"), list) else []
            quota_pct, avail_pct, quota_label, resets_in, _ = extract_peak_window(windows)

            raw_accounts.append({
                "id": pid,
                "label": label,
                "machine": "local",
                "authLabel": auth_label,
                "emailHash": email_hash,
                "windows": windows,
            })
            providers.append({
                "id": pid,
                "label": label,
                "defaultModel": default_model,
                "models": models,
                "quotaPercent": quota_pct,
                "availPercent": avail_pct,
                "quotaLabel": quota_label,
                "resetsIn": resets_in,
                "_order": preferred_order.get(pid, 50),
            })
    except Exception:
        pass
    providers.sort(key=lambda p: (p["_order"], p["label"].lower()))
    for p in providers:
        p.pop("_order", None)
    return providers[:8], raw_accounts


def classify_thread(row: dict, env_id: str, machine: str, is_local: bool, now_ts: float) -> dict:
    tid = bound_str(row.get("id"), 160)
    approvals = int(row.get("pendingApprovalCount") or 0)
    inputs = int(row.get("pendingInputCount") or 0)
    active_runs = int(row.get("activeRunCount") or 0)
    subagents = max(0, int(row.get("activeSubagentCount") or 0))
    latest_st = str(row.get("latestRunStatus") or "").lower()
    settled_at = bound_str(row.get("settledAt") or "", 40)
    snoozed_until = bound_str(row.get("snoozedUntil") or "", 40)
    pinned = bool(row.get("pinnedAt"))
    updated_at = bound_str(row.get("updatedAt") or "", 40)

    is_snoozed = bool(snoozed_until and parse_iso_ts(snoozed_until) > now_ts)
    is_settled = bool(settled_at)

    if approvals > 0:
        phase = "approval"
    elif inputs > 0:
        phase = "input"
    elif latest_st in ("failed", "error") and not is_settled:
        phase = "failed"
    elif active_runs > 0 or subagents > 0 or latest_st in ACTIVE_RUN_STATUSES:
        phase = "working"
    elif is_snoozed:
        phase = "snoozed"
    elif is_settled:
        phase = "settled"
    else:
        phase = "ready"

    pr_raw = row.get("prNumber")
    pr_num = int(pr_raw) if isinstance(pr_raw, (int, float)) and int(pr_raw) > 0 else 0
    pr_url = safe_http_url(row.get("prUrl"))
    pr_state = bound_str(row.get("prState") or "", 20).lower()
    pr_checks = bound_str(row.get("prChecks") or "", 20).lower()
    pr_draft = bool(row.get("prDraft"))

    approval_id = bound_str(row.get("pendingApprovalId") or "", 128)
    if approval_id and not SAFE_ID_RE.match(approval_id):
        approval_id = ""
    approval_detail = bound_str(row.get("pendingApprovalDetail") or "", 96)
    input_prompt = bound_str(row.get("pendingInputPrompt") or "", 110)

    return {
        "id": tid,
        "environmentId": env_id,
        "machine": bound_str(machine, 32),
        "isLocal": is_local,
        "projectId": bound_str(row.get("projectId"), 128),
        "projectTitle": bound_str(row.get("projectTitle"), 40),
        "title": bound_str(row.get("title") or "Untitled thread", 96),
        "provider": bound_str(row.get("provider"), 24),
        "model": bound_str(row.get("model"), 36),
        "branch": bound_str(row.get("branch"), 48),
        "prNumber": pr_num,
        "prUrl": pr_url,
        "prState": pr_state,
        "prChecks": pr_checks,
        "prDraft": pr_draft,
        "phase": phase,
        "pinned": pinned,
        "approvals": approvals,
        "inputs": inputs,
        "subagentCount": subagents,
        "pendingApprovalId": approval_id,
        "pendingApprovalDetail": approval_detail,
        "pendingInputPrompt": input_prompt,
        "snoozedUntil": snoozed_until if is_snoozed else "",
        "updatedAt": updated_at,
        "updatedTs": parse_iso_ts(updated_at),
    }


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def port_open(host: str, port: int, timeout: float = 0.25) -> bool:
    if not host or port <= 0 or port > 65535:
        return False
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def format_uptime(iso_str: str) -> str:
    if not iso_str:
        return ""
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        sec = max(0, int((datetime.now(timezone.utc) - dt).total_seconds()))
        if sec < 60:
            return f"{sec}s"
        mins = sec // 60
        if mins < 60:
            return f"{mins}m"
        hrs = mins // 60
        if hrs < 24:
            return f"{hrs}h {mins % 60}m"
        days = hrs // 24
        return f"{days}d {hrs % 24}h"
    except Exception:
        return ""


def read_server_runtime() -> dict:
    info = {
        "running": False,
        "pid": 0,
        "host": "127.0.0.1",
        "port": 3773,
        "origin": "http://127.0.0.1:3773",
        "version": "",
        "uptime": "",
        "environmentId": read_local_env_id(),
    }
    try:
        if not RUNTIME_JSON.is_file():
            return info
        data = json.loads(RUNTIME_JSON.read_bytes()[:16384].decode("utf-8", errors="replace"))
        if not isinstance(data, dict):
            return info
        pid = int(data.get("pid") or 0)
        host = bound_str(data.get("host") or "127.0.0.1", 64)
        port = int(data.get("port") or 3773)
        started_at = bound_str(data.get("startedAt") or "", 40)
        version = bound_str(data.get("serverVersion") or "", 48)
        short_ver = version.split("-nightly.")[0] + "-nightly" if "-nightly." in version else version
        probe_host = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
        running = pid_alive(pid) and port_open(probe_host, port)
        origin = f"http://{probe_host}:{port}" if probe_host in ("127.0.0.1", "localhost") and 1 <= port <= 65535 else "http://127.0.0.1:3773"
        info.update({
            "running": running,
            "pid": pid if running else 0,
            "host": host,
            "port": port,
            "origin": origin,
            "version": bound_str(short_ver, 32),
            "uptime": format_uptime(started_at) if running else "",
        })
    except Exception:
        pass
    return info


def read_hyprland_window() -> dict:
    info = {"open": False, "focused": False, "address": "", "title": "", "workspace": "", "workspaceId": 0}
    hyprctl = shutil.which("hyprctl")
    if not hyprctl:
        return info
    try:
        proc = subprocess.run([hyprctl, "clients", "-j"], capture_output=True, text=True, timeout=1.2, check=False)
        if proc.returncode != 0 or not proc.stdout:
            return info
        clients = json.loads(proc.stdout)
        if not isinstance(clients, list):
            return info
        for c in clients:
            if not isinstance(c, dict):
                continue
            cls = str(c.get("class") or c.get("initialClass") or "")
            if cls == "com.t3tools.T3Code" or "t3code" in cls.lower():
                ws = c.get("workspace") if isinstance(c.get("workspace"), dict) else {}
                ws_id = int(ws.get("id") or 0)
                info = {
                    "open": True,
                    "focused": False,
                    "address": bound_str(c.get("address") or "", 32),
                    "title": bound_str(c.get("title") or "T3 Code", 100),
                    "workspace": bound_str(ws.get("name") or (str(ws_id) if ws_id > 0 else ""), 16),
                    "workspaceId": ws_id,
                }
                break
        if info["open"] and info["address"]:
            act = subprocess.run([hyprctl, "activewindow", "-j"], capture_output=True, text=True, timeout=0.8, check=False)
            if act.returncode == 0 and act.stdout.strip():
                aw = json.loads(act.stdout)
                if isinstance(aw, dict) and str(aw.get("address") or "") == info["address"]:
                    info["focused"] = True
    except Exception:
        pass
    return info


def focus_desktop_window() -> bool:
    hyprctl = shutil.which("hyprctl")
    if not hyprctl:
        return False
    win = read_hyprland_window()
    if win["open"] and re.match(r"^0x[0-9a-fA-F]+$", win["address"]):
        # Hyprland 0.57+ Lua dispatcher first
        lua_expr = f'hl.dsp.focus({{ window = "address:{win["address"]}" }})'
        proc = subprocess.run(
            [hyprctl, "dispatch", lua_expr],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=2.0,
            check=False,
        )
        if proc.returncode == 0:
            return True
        # Classic Hyprland (< 0.57) fallback
        classic = subprocess.run(
            [hyprctl, "dispatch", "focuswindow", f"address:{win['address']}"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=2.0,
            check=False,
        )
        return classic.returncode == 0
    return False


def find_desktop_launch_argv() -> list:
    # 1. Standard desktop entry (works for AUR t3code-nightly-bin, AppImage, Flatpak, etc.)
    gtk_launch = shutil.which("gtk-launch")
    if gtk_launch:
        app_dirs = [
            HOME / ".local/share/applications",
            Path("/usr/local/share/applications"),
            Path("/usr/share/applications"),
        ]
        for desktop_id in ("t3code.desktop", "com.t3tools.T3Code.desktop"):
            for d in app_dirs:
                if (d / desktop_id).is_file():
                    return [gtk_launch, desktop_id]
    # 2. Direct binary on PATH
    for name in ("t3code", "t3-code"):
        exe = shutil.which(name)
        if exe:
            return [exe]
    # 3. Local AppImage default location
    if APPIMAGE_PATH.is_file() and os.access(APPIMAGE_PATH, os.X_OK):
        return [str(APPIMAGE_PATH)]
    return []


def dispatch_t3_uri(uri: str) -> bool:
    if not uri.startswith("t3code://") or len(uri) > 4096:
        return False
    gio = shutil.which("gio")
    xdg = shutil.which("xdg-open")
    if gio:
        argv = [gio, "open", uri]
    elif xdg:
        argv = [xdg, uri]
    elif APPIMAGE_PATH.is_file() and os.access(APPIMAGE_PATH, os.X_OK):
        argv = [str(APPIMAGE_PATH), uri]
    else:
        return False
    subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=launch_env(),
        start_new_session=True,
    )
    focus_desktop_window()
    return True


def open_readonly_db():
    if not STATE_DB.is_file():
        return None
    for uri in (f"file:{STATE_DB}?mode=ro", f"file:{STATE_DB}?mode=ro&immutable=1"):
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=0.8)
            conn.row_factory = sqlite3.Row
            return conn
        except sqlite3.Error:
            continue
    return None


def read_local_db():
    projects = []
    threads = []
    db_envs = []
    local_env_id = read_local_env_id()
    now_ts = time.time()

    conn = None
    try:
        conn = open_readonly_db()
        if conn is None:
            return projects, threads, db_envs
        cur = conn.cursor()

        try:
            for row in cur.execute(
                """
                SELECT project_id, title, workspace_root, updated_at
                FROM projection_projects
                WHERE deleted_at IS NULL AND archived_at IS NULL
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (MAX_PROJECTS,),
            ):
                projects.append({
                    "id": bound_str(row["project_id"], 128),
                    "title": bound_str(row["title"] or Path(str(row["workspace_root"] or "")).name, 48),
                    "workspaceRoot": bound_str(row["workspace_root"], 160),
                })
        except sqlite3.Error:
            pass

        try:
            for row in cur.execute(THREAD_QUERY_SQL):
                raw_json = row[0]
                if not raw_json:
                    continue
                parsed = json.loads(raw_json)
                if isinstance(parsed, dict) and parsed.get("id"):
                    threads.append(classify_thread(parsed, local_env_id, "local", True, now_ts))
        except (sqlite3.Error, ValueError):
            pass

        try:
            for row in cur.execute(
                """
                SELECT environment_id, label, urls_json, access, last_error, fenced
                FROM peer_environment_links
                ORDER BY label ASC
                LIMIT ?
                """,
                (MAX_ENVS,),
            ):
                last_err = bound_str(row["last_error"] or "", 80)
                fenced = "fenced" in last_err.lower()
                status = "fenced" if fenced else ("unreachable" if last_err else "unknown")
                ssh_host = bound_str(row["label"], 64)
                if not SAFE_HOST_RE.match(ssh_host):
                    try:
                        urls = json.loads(row["urls_json"] or "[]")
                        if isinstance(urls, list) and urls:
                            hn = urlsplit(str(urls[0])).hostname or ""
                            if SAFE_HOST_RE.match(hn):
                                ssh_host = hn
                    except Exception:
                        pass
                db_envs.append({
                    "id": bound_str(row["environment_id"], 64),
                    "label": bound_str(row["label"], 40),
                    "sshHost": ssh_host if SAFE_HOST_RE.match(ssh_host) else "",
                    "access": bound_str(row["access"], 24),
                    "status": status,
                    "reachable": False,
                    "fenced": fenced,
                    "lastError": last_err,
                    "activeCount": 0,
                    "attentionCount": 0,
                })
        except sqlite3.Error:
            pass
    except Exception:
        pass
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    return projects, threads[:MAX_THREADS_PER_HOST], db_envs


def lookup_linked_env(env_id: str):
    if not SAFE_ENV_ID_RE.match(env_id):
        return None
    _, _, db_envs = read_local_db()
    for e in db_envs:
        if e["id"] == env_id:
            return e
    return None


def probe_environments_live() -> list:
    try:
        proc = subprocess.run(
            [t3_bin(), "environment", "list", "--json"],
            capture_output=True,
            text=True,
            timeout=6.0,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return []
        raw = json.loads(proc.stdout[:65536])
        if not isinstance(raw, list):
            return []
        out = []
        for item in raw[:MAX_ENVS]:
            if not isinstance(item, dict):
                continue
            eid = bound_str(item.get("environmentId"), 64)
            label = bound_str(item.get("label") or eid[:12], 40)
            ssh_host = label if SAFE_HOST_RE.match(label) else ""
            if not ssh_host and isinstance(item.get("urls"), list) and item["urls"]:
                hn = urlsplit(str(item["urls"][0])).hostname or ""
                if SAFE_HOST_RE.match(hn):
                    ssh_host = hn
            st = bound_str(item.get("status") or "unknown", 24).lower()
            out.append({
                "id": eid,
                "label": label,
                "sshHost": ssh_host,
                "access": bound_str(item.get("access") or "", 24),
                "status": st,
                "reachable": st == "reachable",
                "fenced": st == "fenced",
                "lastError": bound_str(item.get("lastError") or "", 80),
                "activeCount": 0,
                "attentionCount": 0,
            })
        out.sort(key=lambda e: e["label"])
        return out
    except Exception:
        return []


def read_local_usage_source_urls() -> list:
    sp = T3_USERDATA / "settings.json"
    if not sp.is_file():
        return []
    urls = []
    try:
        st = json.loads(sp.read_bytes()[:262144].decode("utf-8", errors="replace"))
        uls = st.get("usageLimitSources") if isinstance(st, dict) else None
        if isinstance(uls, dict):
            for _, cfg in uls.items():
                if isinstance(cfg, dict) and cfg.get("enabled", True) and cfg.get("url"):
                    urls.append(bound_str(cfg["url"], 160))
    except Exception:
        pass
    return urls[:8]


def fetch_usage_limit_sources_local() -> list:
    if not read_local_usage_source_urls():
        return []
    srv = read_server_runtime()
    if not srv["running"]:
        return []
    try:
        proc = subprocess.run(
            [sys.executable, "-c", REMOTE_ULS_SCRIPT],
            capture_output=True, text=True, timeout=6.0, check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip().startswith("["):
            parsed = json.loads(proc.stdout[:262144])
            return parsed if isinstance(parsed, list) else []
    except Exception:
        pass
    return []


def fetch_usage_limit_sources_remote(host: str) -> list:
    if not SAFE_HOST_RE.match(host) or not shutil.which("ssh"):
        return []
    try:
        script_b64 = base64.b64encode(REMOTE_ULS_SCRIPT.encode("utf-8")).decode("ascii")
        remote_cmd = f"python3 -c \"import base64;exec(base64.b64decode('{script_b64}'))\""
        proc = subprocess.run(
            ssh_base_args(2) + ["--", host, remote_cmd],
            capture_output=True, text=True, timeout=7.0, check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip().startswith("["):
            parsed = json.loads(proc.stdout[:262144])
            return parsed if isinstance(parsed, list) else []
    except Exception:
        pass
    return []


def fetch_remote_env_and_threads(env: dict) -> tuple:
    e_out = dict(env)
    host = e_out.get("sshHost") or e_out.get("label") or ""
    label = e_out.get("label") or host
    env_id = e_out.get("id") or ""
    if e_out.get("fenced"):
        e_out["status"] = "fenced"
        e_out["reachable"] = False
        return e_out, [], [], []
    if not SAFE_HOST_RE.match(host) or not SAFE_ENV_ID_RE.match(env_id) or not shutil.which("ssh"):
        e_out["status"] = "unreachable"
        e_out["reachable"] = False
        return e_out, [], [], []
    try:
        script_b64 = base64.b64encode(REMOTE_SYNC_SCRIPT.encode("utf-8")).decode("ascii")
        remote_cmd = f"python3 -c \"import base64;exec(base64.b64decode('{script_b64}'))\""
        proc = subprocess.run(
            ssh_base_args(2) + ["--", host, remote_cmd],
            input=THREAD_QUERY_SQL,
            capture_output=True,
            text=True,
            timeout=3.5,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            e_out["status"] = "unreachable"
            e_out["reachable"] = False
            return e_out, [], [], []
        payload = json.loads(proc.stdout[:262144])
        if not isinstance(payload, dict):
            e_out["status"] = "unreachable"
            e_out["reachable"] = False
            return e_out, [], [], []
        e_out["status"] = "reachable"
        e_out["reachable"] = True
        e_out["lastError"] = ""
        now_ts = time.time()
        out_threads = []
        for parsed in (payload.get("threads") or [])[:MAX_THREADS_PER_HOST]:
            if isinstance(parsed, dict) and parsed.get("id"):
                out_threads.append(classify_thread(parsed, env_id, label, False, now_ts))
        out_accounts = []
        for acct in (payload.get("accounts") or [])[:12]:
            if isinstance(acct, dict) and acct.get("id"):
                acct_copy = dict(acct)
                acct_copy["machine"] = label
                out_accounts.append(acct_copy)
        src_urls = [bound_str(u, 160) for u in (payload.get("sourceUrls") or [])[:8] if u]
        return e_out, out_threads, out_accounts, src_urls
    except Exception:
        e_out["status"] = "unreachable"
        e_out["reachable"] = False
        return e_out, [], [], []


def fetch_remote_threads(env: dict) -> list:
    if not env.get("reachable") or env.get("fenced"):
        return []
    _, threads, _, _ = fetch_remote_env_and_threads(env)
    return threads


def read_fleet_cache() -> dict:
    uid = os.geteuid()
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    dfd = open_verified_private_dir(FLEET_CACHE_PATH.parent, create=False)
    if dfd is None:
        return {}
    fd = -1
    try:
        fd = os.open(FLEET_CACHE_PATH.name, os.O_RDONLY | o_nofollow, dir_fd=dfd)
        st = os.fstat(fd)
        if (
            not stat.S_ISREG(st.st_mode)
            or st.st_uid != uid
            or (st.st_mode & 0o077) != 0
            or st.st_size <= 0
            or st.st_size > 524288
        ):
            return {}
        chunks = []
        total = 0
        while total < 524288:
            buf = os.read(fd, min(65536, 524288 - total))
            if not buf:
                break
            chunks.append(buf)
            total += len(buf)
        data = json.loads(b"".join(chunks).decode("utf-8", errors="replace"))
        if not isinstance(data, dict):
            return {}
        if time.time() - float(data.get("ts") or 0) > 900:
            return {}
        return data
    except Exception:
        return {}
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.close(dfd)
        except OSError:
            pass


def write_fleet_cache(
    envs: list,
    remote_threads: list,
    remote_accounts: list = None,
    source_accounts: list = None,
    source_accounts_ts: float = 0.0,
):
    uid = os.geteuid()
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    dfd = open_verified_private_dir(FLEET_CACHE_PATH.parent, create=True)
    if dfd is None:
        return
    name = FLEET_CACHE_PATH.name
    tmp_name = f".{name}.{os.getpid()}.{secrets.token_hex(8)}.tmp"
    fd = -1
    created_tmp = False
    try:
        # Refuse to replace symlinks, directories, or entries not owned by this user
        try:
            existing = os.lstat(name, dir_fd=dfd)
            if not stat.S_ISREG(existing.st_mode) or existing.st_uid != uid:
                return
        except FileNotFoundError:
            pass

        payload = {
            "ts": time.time(),
            "environments": envs,
            "remoteThreads": remote_threads,
            "remoteAccounts": remote_accounts or [],
            "sourceAccounts": source_accounts or [],
            "sourceAccountsTs": source_accounts_ts,
        }
        raw = json.dumps(payload).encode("utf-8")

        fd = os.open(
            tmp_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | o_nofollow,
            0o600,
            dir_fd=dfd,
        )
        created_tmp = True
        os.fchmod(fd, 0o600)
        view = memoryview(raw)
        written = 0
        while written < len(raw):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError("short write")
            written += n
        os.close(fd)
        fd = -1
        os.replace(tmp_name, name, src_dir_fd=dfd, dst_dir_fd=dfd)
        created_tmp = False
    except Exception:
        pass
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if created_tmp:
            try:
                os.unlink(tmp_name, dir_fd=dfd)
            except OSError:
                pass
        try:
            os.close(dfd)
        except OSError:
            pass


def build_counts(threads: list) -> dict:
    counts = {
        "approval": 0,
        "input": 0,
        "failed": 0,
        "working": 0,
        "ready": 0,
        "snoozed": 0,
        "settled": 0,
    }
    for t in threads:
        ph = t.get("phase") or "settled"
        if ph in counts:
            counts[ph] += 1
    counts["needsYou"] = counts["approval"] + counts["input"] + counts["failed"]
    counts["inbox"] = counts["needsYou"] + counts["working"] + counts["ready"]
    return counts


def sort_threads_inbox(threads: list) -> list:
    def key(t):
        ph = t.get("phase") or "settled"
        rank = PHASE_RANK.get(ph, 9)
        pinned = 0 if (t.get("pinned") and rank <= 4) else 1
        return (rank, pinned, -float(t.get("updatedTs") or 0.0))

    ordered = sorted(threads, key=key)
    clean = []
    for t in ordered[:MAX_TOTAL_THREADS]:
        item = dict(t)
        item.pop("updatedTs", None)
        clean.append(item)
    return clean


def cmd_status(sync_fleet: bool):
    server = read_server_runtime()
    window = read_hyprland_window()
    telemetry = read_telemetry_status(server["pid"])
    projects, local_threads, db_envs = read_local_db()

    cache = read_fleet_cache()
    cached_src_accounts = cache.get("sourceAccounts") if isinstance(cache.get("sourceAccounts"), list) else []
    cached_src_ts = float(cache.get("sourceAccountsTs") or 0.0)
    now_ts = time.time()

    if sync_fleet:
        # Read peers directly from local statev2.sqlite (0.5ms vs 1400ms AppImage CLI boot)
        # and probe reachability + threads + provider usage caches in one parallel multiplexed SSH pass.
        seed_envs = db_envs if db_envs else probe_environments_live()
        environments = []
        remote_threads = []
        remote_accounts = []
        source_url_to_host = {}
        if seed_envs:
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(seed_envs))) as pool:
                for updated_env, batch, acct_batch, src_urls in pool.map(fetch_remote_env_and_threads, seed_envs):
                    environments.append(updated_env)
                    remote_threads.extend(batch)
                    remote_accounts.extend(acct_batch)
                    if updated_env.get("reachable"):
                        h = updated_env.get("sshHost") or updated_env.get("label") or ""
                        for u in src_urls:
                            if u and u not in source_url_to_host and h:
                                source_url_to_host[u] = h
            environments.sort(key=lambda e: e["label"])

        # Refresh pooled usageLimitSources (e.g. CLIProxy / HTTP quota hubs) at most once per 90s
        # and only once per unique hub URL (never 8x redundantly across the fleet).
        source_accounts = cached_src_accounts
        source_accounts_ts = cached_src_ts
        if (now_ts - cached_src_ts) > 90 or not cached_src_accounts:
            fetched_src = fetch_usage_limit_sources_local()
            local_urls = set(read_local_usage_source_urls())
            remote_hosts = sorted(set(
                h for u, h in source_url_to_host.items() if u not in local_urls
            ))[:3]
            if remote_hosts:
                with concurrent.futures.ThreadPoolExecutor(max_workers=len(remote_hosts)) as pool:
                    for batch in pool.map(fetch_usage_limit_sources_remote, remote_hosts):
                        fetched_src.extend(batch)
            if fetched_src:
                source_accounts = fetched_src
                source_accounts_ts = now_ts
        write_fleet_cache(environments, remote_threads, remote_accounts, source_accounts, source_accounts_ts)
        fleet_synced = True
    else:
        cached_envs = cache.get("environments") if isinstance(cache.get("environments"), list) else []
        environments = cached_envs if cached_envs else db_envs
        remote_threads = cache.get("remoteThreads") if isinstance(cache.get("remoteThreads"), list) else []
        remote_accounts = cache.get("remoteAccounts") if isinstance(cache.get("remoteAccounts"), list) else []
        source_accounts = cached_src_accounts
        if not source_accounts and read_local_usage_source_urls():
            source_accounts = fetch_usage_limit_sources_local()
        fleet_synced = bool(cache)

    all_threads = sort_threads_inbox(local_threads + remote_threads)

    env_active = {}
    env_attention = {}
    for t in all_threads:
        if t.get("isLocal"):
            continue
        eid = t.get("environmentId") or ""
        ph = t.get("phase") or ""
        if ph in ("approval", "input", "failed"):
            env_attention[eid] = env_attention.get(eid, 0) + 1
        elif ph in ("working", "ready"):
            env_active[eid] = env_active.get(eid, 0) + 1

    annotated_envs = []
    for e in environments[:MAX_ENVS]:
        e_copy = dict(e)
        eid = e_copy.get("id") or ""
        e_copy["attentionCount"] = env_attention.get(eid, 0)
        e_copy["activeCount"] = env_active.get(eid, 0)
        annotated_envs.append(e_copy)

    counts = build_counts(all_threads)
    reachable_envs = sum(1 for e in annotated_envs if e.get("reachable"))
    providers, local_accounts = read_provider_caches()
    provider_groups = build_provider_groups(local_accounts, remote_accounts + source_accounts)

    print(json.dumps({
        "server": server,
        "window": window,
        "telemetry": telemetry,
        "counts": counts,
        "projects": projects,
        "providers": providers,
        "providerGroups": provider_groups,
        "threads": all_threads,
        "environments": annotated_envs,
        "reachableEnvs": reachable_envs,
        "totalEnvs": len(annotated_envs),
        "fleetSynced": fleet_synced,
    }))


# ------------------------------------------------ local & remote RPC dispatch


def dispatch_local_rpc(command: dict) -> None:
    srv = read_server_runtime()
    if not srv["running"]:
        raise RuntimeError("T3 Code server is not running")
    cli = t3_bin()
    out = subprocess.run(
        [cli, "auth", "session", "issue", "--scope", "orchestration:read", "--scope", "orchestration:operate",
         "--ttl", "2m", "--label", "omarchy-t3-widget", "--json"],
        capture_output=True, text=True, timeout=15, check=False,
    )
    if out.returncode != 0:
        raise RuntimeError(bound_str(out.stderr or out.stdout or "t3 auth failed", 140))
    sess = json.loads(out.stdout)
    sid = sess.get("sessionId", "")
    try:
        origin = srv["origin"]
        req = urllib.request.Request(
            f"{origin.rstrip('/')}/api/auth/websocket-ticket/rpc",
            method="POST", data=b"", headers={"Authorization": f"Bearer {sess['token']}"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            ticket = json.loads(resp.read().decode("utf-8"))["ticket"]
        u = urlsplit(origin)
        host, port = u.hostname or "127.0.0.1", u.port or 3773
        sock = socket.create_connection((host, port), timeout=10)
        try:
            key = base64.b64encode(os.urandom(16)).decode()
            path = f"/ws?orchestrationProtocol=2&wsTicket={quote(ticket, safe='')}"
            sock.sendall((
                f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
            ).encode())
            head = b""
            while b"\r\n\r\n" not in head:
                chunk = sock.recv(4096)
                if not chunk:
                    raise RuntimeError("T3 Code closed connection")
                head += chunk
            if b" 101 " not in head.split(b"\r\n", 1)[0] + b" ":
                raise RuntimeError("WebSocket upgrade failed")
            buf = [head.split(b"\r\n\r\n", 1)[1]]

            def ws_send(text: str, opcode: int = 1):
                data = text.encode()
                mask = os.urandom(4)
                n = len(data)
                hdr = bytes([0x80 | opcode])
                if n < 126:
                    hdr += bytes([0x80 | n])
                elif n < 65536:
                    hdr += bytes([0x80 | 126]) + n.to_bytes(2, "big")
                else:
                    hdr += bytes([0x80 | 127]) + n.to_bytes(8, "big")
                sock.sendall(hdr + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

            def ws_need(n: int) -> bytes:
                while len(buf[0]) < n:
                    chunk = sock.recv(65536)
                    if not chunk:
                        raise RuntimeError("T3 Code closed connection")
                    buf[0] += chunk
                res, buf[0] = buf[0][:n], buf[0][n:]
                return res

            payload = {"commandId": str(uuid.uuid4()), **command}
            ws_send(json.dumps({
                "_tag": "Request", "id": "1",
                "tag": "orchestration.dispatchCommand",
                "payload": payload, "headers": [],
            }))
            msg_b = b""
            while True:
                b0, b1 = ws_need(2)
                op, n = b0 & 0x0F, b1 & 0x7F
                if n == 126:
                    n = int.from_bytes(ws_need(2), "big")
                elif n == 127:
                    n = int.from_bytes(ws_need(8), "big")
                data = ws_need(n)
                if op == 8:
                    raise RuntimeError("T3 Code closed connection")
                if op == 9:
                    ws_send(data.decode("utf-8", "replace"), 10)
                    continue
                if op not in (0, 1):
                    continue
                msg_b += data
                if not (b0 & 0x80):
                    continue
                for line in msg_b.decode("utf-8", "replace").splitlines():
                    if not line.strip():
                        continue
                    msg = json.loads(line)
                    if msg.get("_tag") == "Ping":
                        ws_send(json.dumps({"_tag": "Pong"}))
                    elif msg.get("_tag") == "Exit" and msg.get("requestId") == "1":
                        ex = msg.get("exit") or {}
                        if ex.get("_tag") != "Success":
                            raise RuntimeError(bound_str(json.dumps(ex), 160))
                        return
                msg_b = b""
        finally:
            try:
                sock.close()
            except OSError:
                pass
    finally:
        if sid:
            subprocess.Popen(
                [cli, "auth", "session", "revoke", sid],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
            )


def dispatch_remote_rpc(env_id: str, command: dict) -> None:
    env = lookup_linked_env(env_id)
    host = (env or {}).get("sshHost") or (env or {}).get("label") or ""
    if not env or not SAFE_HOST_RE.match(host):
        raise RuntimeError("Unknown linked environment")
    script_b64 = base64.b64encode(REMOTE_RPC_SCRIPT.encode("utf-8")).decode("ascii")
    remote_cmd = f"python3 -c \"import base64;exec(base64.b64decode('{script_b64}'))\""
    proc = subprocess.run(
        ssh_base_args(2) + ["--", host, remote_cmd],
        input=json.dumps(command),
        capture_output=True,
        text=True,
        timeout=26.0,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(bound_str(proc.stderr or proc.stdout or "Remote T3 command failed", 140))


def patch_fleet_cache_thread(thread_id: str, env_id: str, action: str) -> None:
    """Update the cached remote thread immediately after a successful remote RPC
    so non-sync status polls never revert the UI back to stale fleet cache state.
    """
    cache = read_fleet_cache()
    if not cache:
        return
    remote_threads = cache.get("remoteThreads")
    if not isinstance(remote_threads, list):
        return
    changed = False
    updated = []
    for t in remote_threads:
        if isinstance(t, dict) and str(t.get("id") or "") == thread_id and str(t.get("environmentId") or "") == env_id:
            copy = dict(t)
            if action == "settle":
                copy["phase"] = "settled"
                copy["pinned"] = False
            elif action == "unsettle":
                copy["phase"] = "ready"
            elif action == "snooze":
                copy["phase"] = "snoozed"
            elif action in ("wake", "unsnooze"):
                copy["phase"] = "ready"
            elif action == "stop":
                copy["phase"] = "ready"
                copy["subagentCount"] = 0
            elif action == "pin":
                copy["pinned"] = True
            elif action == "unpin":
                copy["pinned"] = False
            elif action in ("approve", "decline"):
                copy["phase"] = "working"
                copy["pendingApprovalId"] = ""
            updated.append(copy)
            changed = True
        else:
            updated.append(t)
    if changed:
        write_fleet_cache(
            cache.get("environments") or [],
            updated,
            cache.get("remoteAccounts") or [],
            cache.get("sourceAccounts") or [],
            float(cache.get("sourceAccountsTs") or 0.0),
        )


def compute_snooze_until(preset: str) -> str:
    now_local = datetime.now().astimezone()
    p = preset.strip().lower()
    if p == "1h":
        target = now_local + timedelta(hours=1)
    elif p == "3h":
        target = now_local + timedelta(hours=3)
    elif p == "evening":
        target = now_local.replace(hour=18, minute=0, second=0, microsecond=0)
        if target <= now_local + timedelta(minutes=10):
            target += timedelta(days=1)
    elif p == "tomorrow":
        target = (now_local + timedelta(days=1)).replace(hour=9, minute=0, second=0, microsecond=0)
    elif p == "monday":
        days_ahead = (7 - now_local.weekday()) % 7
        if days_ahead == 0:
            days_ahead = 7
        target = (now_local + timedelta(days=days_ahead)).replace(hour=9, minute=0, second=0, microsecond=0)
    else:
        ts = parse_iso_ts(preset)
        if ts <= time.time():
            raise ValueError("Invalid snooze preset")
        target = datetime.fromtimestamp(ts, tz=timezone.utc)
    return target.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def cmd_thread_act(action: str, thread_id: str, env_id: str = "", extra: str = ""):
    if not SAFE_ID_RE.match(thread_id):
        print(json.dumps({"ok": False, "action": action, "error": "Invalid thread id"}))
        return
    try:
        if action == "settle":
            command = {"type": "thread.settle", "threadId": thread_id}
        elif action == "unsettle":
            command = {"type": "thread.unsettle", "threadId": thread_id, "reason": "user"}
        elif action == "snooze":
            until_iso = compute_snooze_until(extra or "1h")
            command = {"type": "thread.snooze", "threadId": thread_id, "snoozedUntil": until_iso}
        elif action in ("wake", "unsnooze"):
            command = {"type": "thread.unsnooze", "threadId": thread_id, "reason": "user"}
        elif action == "stop":
            command = {"type": "thread.stop", "threadId": thread_id, "reason": "user"}
        elif action == "pin":
            command = {"type": "thread.pin", "threadId": thread_id}
        elif action == "unpin":
            command = {"type": "thread.unpin", "threadId": thread_id}
        elif action in ("approve", "decline"):
            req_id = extra.strip()
            if not SAFE_ID_RE.match(req_id):
                print(json.dumps({"ok": False, "action": action, "error": "Invalid request id"}))
                return
            decision = "accept" if action == "approve" else "decline"
            command = {
                "type": "runtime-request.respond",
                "threadId": thread_id,
                "requestId": req_id,
                "decision": decision,
            }
        else:
            print(json.dumps({"ok": False, "action": action, "error": "Unknown thread action"}))
            return

        local_env = read_local_env_id()
        is_local = (not env_id) or (env_id == local_env)
        if is_local:
            dispatch_local_rpc(command)
        else:
            dispatch_remote_rpc(env_id, command)
            patch_fleet_cache_thread(thread_id, env_id, action)
        print(json.dumps({"ok": True, "action": action, "threadId": thread_id, "environmentId": env_id}))
    except Exception as exc:
        print(json.dumps({"ok": False, "action": action, "error": bound_str(str(exc), 140)}))


# ------------------------------------------------ thread show / send / start


def parse_show_messages(raw_stdout: str) -> list:
    data = json.loads(raw_stdout[:65536])
    msgs_raw = data.get("messages") if isinstance(data, dict) else []
    msgs = []
    if isinstance(msgs_raw, list):
        for m in msgs_raw[-MAX_MESSAGES:]:
            if not isinstance(m, dict):
                continue
            msgs.append({
                "role": bound_str(m.get("role") or "assistant", 16),
                "text": bound_str(m.get("text") or "", 280),
            })
    return msgs


def cmd_show(thread_id: str, env_id: str = ""):
    if not SAFE_ID_RE.match(thread_id):
        print(json.dumps({"ok": False, "error": "Invalid thread id", "messages": []}))
        return
    local_env = read_local_env_id()
    is_local = (not env_id) or (env_id == local_env)

    try:
        if is_local:
            proc = subprocess.run(
                [t3_bin(), "thread", "show", "--messages", str(MAX_MESSAGES), "--json", thread_id],
                capture_output=True, text=True, timeout=6.0, check=False,
            )
        else:
            env = lookup_linked_env(env_id)
            host = (env or {}).get("sshHost") or (env or {}).get("label") or ""
            if not env or not SAFE_HOST_RE.match(host):
                print(json.dumps({"ok": False, "error": "Unknown linked environment", "messages": []}))
                return
            remote_cmd = (
                "read -r tid && T3=$(command -v t3 || echo \"$HOME/.local/bin/t3\") && "
                "\"$T3\" thread show --messages 3 --json \"$tid\""
            )
            proc = subprocess.run(
                ssh_base_args(2) + ["--", host, remote_cmd],
                input=thread_id + "\n", capture_output=True, text=True, timeout=8.0, check=False,
            )
        if proc.returncode != 0:
            err = bound_str(proc.stderr or proc.stdout or "Could not load thread", 140)
            print(json.dumps({"ok": False, "error": err, "messages": []}))
            return
        msgs = parse_show_messages(proc.stdout)
        print(json.dumps({"ok": True, "threadId": thread_id, "messages": msgs}))
    except Exception as exc:
        print(json.dumps({"ok": False, "error": bound_str(str(exc), 140), "messages": []}))


def send_message_to_thread(thread_id: str, message: str, env_id: str, action_name: str):
    if not SAFE_ID_RE.match(thread_id):
        print(json.dumps({"ok": False, "action": action_name, "error": "Invalid thread id"}))
        return
    clean_msg = message.strip()[:2000]
    if not clean_msg:
        print(json.dumps({"ok": False, "action": action_name, "error": "Empty message"}))
        return

    local_env = read_local_env_id()
    is_local = (not env_id) or (env_id == local_env)

    try:
        if is_local:
            proc = subprocess.run(
                [t3_bin(), "thread", "send", "--json", thread_id, "-"],
                input=clean_msg, capture_output=True, text=True, timeout=12.0, check=False,
            )
        else:
            env = lookup_linked_env(env_id)
            host = (env or {}).get("sshHost") or (env or {}).get("label") or ""
            if not env or not SAFE_HOST_RE.match(host):
                print(json.dumps({"ok": False, "action": action_name, "error": "Unknown linked environment"}))
                return
            remote_cmd = (
                "IFS= read -r tid && T3=$(command -v t3 || echo \"$HOME/.local/bin/t3\") && "
                "\"$T3\" thread send --json \"$tid\" -"
            )
            proc = subprocess.run(
                ssh_base_args(2) + ["--", host, remote_cmd],
                input=thread_id + "\n" + clean_msg, capture_output=True, text=True, timeout=12.0, check=False,
            )
        if proc.returncode != 0:
            err = bound_str(proc.stderr or proc.stdout or "Send failed", 140)
            print(json.dumps({"ok": False, "action": action_name, "error": err}))
            return
        print(json.dumps({"ok": True, "action": action_name, "threadId": thread_id, "environmentId": env_id}))
    except Exception as exc:
        print(json.dumps({"ok": False, "action": action_name, "error": bound_str(str(exc), 140)}))


def cmd_send(thread_id: str, message: str, env_id: str = ""):
    send_message_to_thread(thread_id, message, env_id, "send")


def cmd_resume(thread_id: str, env_id: str = ""):
    send_message_to_thread(thread_id, "Continue where you left off.", env_id, "resume")


def cmd_start(
    project_id: str,
    message: str,
    open_in_app: bool = True,
    provider: str = "",
    model: str = "",
    worktree_base: str = "",
):
    if not SAFE_ID_RE.match(project_id):
        print(json.dumps({"ok": False, "action": "start", "error": "Invalid project"}))
        return
    clean_msg = message.strip()[:2000]
    if not clean_msg:
        print(json.dumps({"ok": False, "action": "start", "error": "Empty prompt"}))
        return
    argv = [t3_bin(), "thread", "start", "--json", "--generate-title"]
    if provider:
        if not SAFE_ID_RE.match(provider):
            print(json.dumps({"ok": False, "action": "start", "error": "Invalid provider"}))
            return
        if model:
            if not SAFE_ID_RE.match(model):
                print(json.dumps({"ok": False, "action": "start", "error": "Invalid model"}))
                return
            argv += ["--provider", provider, "--model", model]
    if worktree_base:
        if not SAFE_ID_RE.match(worktree_base):
            print(json.dumps({"ok": False, "action": "start", "error": "Invalid worktree base"}))
            return
        argv += ["--worktree", worktree_base]
    argv += [project_id, "-"]
    try:
        proc = subprocess.run(
            argv,
            input=clean_msg, capture_output=True, text=True, timeout=15.0, check=False,
        )
        if proc.returncode != 0:
            err = bound_str(proc.stderr or proc.stdout or "Could not start thread", 140)
            print(json.dumps({"ok": False, "action": "start", "error": err}))
            return
        tid = ""
        try:
            d = json.loads(proc.stdout[:16384])
            if isinstance(d, dict):
                tid = bound_str(d.get("threadId") or d.get("id") or "", 160)
        except Exception:
            pass
        if open_in_app and tid:
            env_id = read_local_env_id()
            if env_id and SAFE_ID_RE.match(tid):
                dispatch_t3_uri(f"t3code://threads/{quote(env_id, safe='')}/{quote(tid, safe='')}")
        print(json.dumps({"ok": True, "action": "start", "threadId": tid}))
    except Exception as exc:
        print(json.dumps({"ok": False, "action": "start", "error": bound_str(str(exc), 140)}))


def cmd_open_url(raw_url: str):
    clean_url = safe_http_url(raw_url)
    if not clean_url:
        print(json.dumps({"ok": False, "action": "open-url", "error": "Invalid URL"}))
        return
    opener = shutil.which("gio") or shutil.which("xdg-open")
    if not opener:
        print(json.dumps({"ok": False, "action": "open-url", "error": "No URL opener available"}))
        return
    argv = [opener, "open", clean_url] if Path(opener).name == "gio" else [opener, clean_url]
    subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    print(json.dumps({"ok": True, "action": "open-url", "url": clean_url}))


def cmd_focus():
    if focus_desktop_window():
        print(json.dumps({"ok": True, "action": "focus", "focused": True}))
        return
    launch_argv = find_desktop_launch_argv()
    if launch_argv:
        subprocess.Popen(
            launch_argv,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env=launch_env(), start_new_session=True,
        )
        print(json.dumps({"ok": True, "action": "focus", "launched": True}))
        return
    print(json.dumps({"ok": False, "action": "focus", "error": "T3 Code desktop app not found"}))


def cmd_open_thread(thread_id: str, env_id: str = ""):
    target_env = env_id.strip() or read_local_env_id()
    if not SAFE_ENV_ID_RE.match(target_env) or not SAFE_ID_RE.match(thread_id):
        print(json.dumps({"ok": False, "action": "open-thread", "error": "Invalid thread target"}))
        return
    uri = f"t3code://threads/{quote(target_env, safe='')}/{quote(thread_id, safe='')}"
    if dispatch_t3_uri(uri):
        print(json.dumps({"ok": True, "action": "open-thread", "threadId": thread_id, "environmentId": target_env}))
    else:
        print(json.dumps({"ok": False, "action": "open-thread", "error": "Could not open T3 Code app"}))


def cmd_open_draft(prompt: str):
    clean_prompt = prompt.strip()[:2000]
    if not clean_prompt:
        cmd_focus()
        return
    uri = f"t3code://new?{urlencode({'prompt': clean_prompt})}"
    if dispatch_t3_uri(uri):
        print(json.dumps({"ok": True, "action": "open-draft"}))
    else:
        print(json.dumps({"ok": False, "action": "open-draft", "error": "Could not open T3 Code app"}))


def cmd_open_project(project_id: str):
    if not SAFE_ID_RE.match(project_id):
        print(json.dumps({"ok": False, "action": "open-project", "error": "Invalid project id"}))
        return
    projects, _, _ = read_local_db()
    workspace = ""
    for p in projects:
        if p["id"] == project_id:
            workspace = p["workspaceRoot"]
            break
    if not workspace or not Path(workspace).is_dir():
        print(json.dumps({"ok": False, "action": "open-project", "error": "Project folder not found"}))
        return
    subprocess.Popen(
        [t3_bin(), "app", workspace],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        env=launch_env(), start_new_session=True,
    )
    focus_desktop_window()
    print(json.dumps({"ok": True, "action": "open-project", "projectId": project_id}))


def cmd_open_env(env_id: str):
    if not SAFE_ENV_ID_RE.match(env_id):
        print(json.dumps({"ok": False, "action": "open-env", "error": "Invalid environment id"}))
        return
    env = lookup_linked_env(env_id)
    if not env:
        print(json.dumps({"ok": False, "action": "open-env", "error": "Unknown environment"}))
        return
    cache = read_fleet_cache()
    cached_threads = cache.get("remoteThreads") if isinstance(cache.get("remoteThreads"), list) else []
    env_threads = [t for t in cached_threads if t.get("environmentId") == env_id]
    if not env_threads:
        env_threads = fetch_remote_threads({
            "id": env_id,
            "label": env["label"],
            "sshHost": env.get("sshHost") or env["label"],
            "reachable": True,
            "fenced": env["fenced"],
        })
    if env_threads:
        top = sort_threads_inbox(env_threads)[0]
        tid = top.get("id") or ""
        if SAFE_ID_RE.match(tid):
            uri = f"t3code://threads/{quote(env_id, safe='')}/{quote(tid, safe='')}"
            if dispatch_t3_uri(uri):
                print(json.dumps({"ok": True, "action": "open-env", "environmentId": env_id, "threadId": tid}))
                return
    focus_desktop_window()
    print(json.dumps({"ok": True, "action": "open-env", "environmentId": env_id, "fallback": True}))


def cmd_notify(title: str, body: str, urgency: str = "normal"):
    # Escape HTML/Pango markup so untrusted thread titles/questions never inject formatting into notification daemons
    clean_title = html.escape(bound_str(title, 90), quote=False)
    clean_body = html.escape(bound_str(body, 180), quote=False)
    if not clean_title:
        print(json.dumps({"ok": False, "action": "notify", "error": "Empty title"}))
        return
    win = read_hyprland_window()
    if win.get("focused"):
        print(json.dumps({"ok": True, "action": "notify", "suppressed": "focused"}))
        return
    urg = urgency.strip().lower()
    if urg not in ("low", "normal", "critical"):
        urg = "normal"
    ns = shutil.which("notify-send")
    if not ns:
        print(json.dumps({"ok": False, "action": "notify", "error": "notify-send not found"}))
        return
    subprocess.Popen(
        [ns, "-a", "T3 Code", "-u", urg, "--", clean_title, clean_body],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    print(json.dumps({"ok": True, "action": "notify", "sent": True}))


def cmd_pair():
    launcher = shutil.which("omarchy-launch-floating-terminal-with-presentation")
    if launcher:
        argv = [launcher, f"{t3_bin()} pair; echo; read -n 1 -s -r -p 'Press any key to close...'"]
    else:
        term = shutil.which("xdg-terminal-exec") or shutil.which("ghostty") or shutil.which("alacritty") or "xterm"
        argv = [term, "-e", t3_bin(), "pair"]
    subprocess.Popen(
        argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        env=launch_env(), start_new_session=True,
    )
    print(json.dumps({"ok": True, "action": "pair"}))


def main():
    args = sys.argv[1:]
    try:
        if not args or args[0] == "status":
            sync_fleet = "--sync-fleet" in args[1:] or "--probe-envs" in args[1:]
            cmd_status(sync_fleet)
        elif args[0] == "show" and len(args) >= 2:
            cmd_show(args[1], args[2] if len(args) >= 3 else "")
        elif args[0] == "send" and len(args) >= 3:
            cmd_send(args[1], args[2], args[3] if len(args) >= 4 else "")
        elif args[0] == "resume" and len(args) >= 2:
            cmd_resume(args[1], args[2] if len(args) >= 3 else "")
        elif args[0] in ("settle", "unsettle", "wake", "unsnooze", "stop", "pin", "unpin") and len(args) >= 2:
            cmd_thread_act(args[0], args[1], args[2] if len(args) >= 3 else "")
        elif args[0] == "notify" and len(args) >= 3:
            cmd_notify(args[1], args[2], args[3] if len(args) >= 4 else "normal")
        elif args[0] in ("approve", "decline") and len(args) >= 3:
            cmd_thread_act(args[0], args[1], args[3] if len(args) >= 4 else "", args[2])
        elif args[0] == "snooze" and len(args) >= 2:
            preset = args[2] if len(args) >= 3 else "1h"
            env_id = args[3] if len(args) >= 4 else ""
            cmd_thread_act("snooze", args[1], env_id, preset)
        elif args[0] == "telemetry" and len(args) >= 2:
            cmd_set_telemetry(args[1])
        elif args[0] == "start" and len(args) >= 3:
            extra_flags = args[3:]
            provider = ""
            model = ""
            worktree_base = ""
            i = 0
            while i < len(extra_flags):
                fl = extra_flags[i]
                if fl == "--provider" and i + 1 < len(extra_flags):
                    provider = extra_flags[i + 1]
                    i += 2
                elif fl == "--model" and i + 1 < len(extra_flags):
                    model = extra_flags[i + 1]
                    i += 2
                elif fl == "--worktree" and i + 1 < len(extra_flags):
                    worktree_base = extra_flags[i + 1]
                    i += 2
                else:
                    i += 1
            cmd_start(
                args[1],
                args[2],
                open_in_app=("--no-open" not in extra_flags),
                provider=provider,
                model=model,
                worktree_base=worktree_base,
            )
        elif args[0] == "open-url" and len(args) >= 2:
            cmd_open_url(args[1])
        elif args[0] == "focus":
            cmd_focus()
        elif args[0] == "open-thread" and len(args) >= 2:
            cmd_open_thread(args[1], args[2] if len(args) >= 3 else "")
        elif args[0] == "open-draft":
            cmd_open_draft(args[1] if len(args) >= 2 else "")
        elif args[0] == "open-project" and len(args) >= 2:
            cmd_open_project(args[1])
        elif args[0] == "open-env" and len(args) >= 2:
            cmd_open_env(args[1])
        elif args[0] == "pair":
            cmd_pair()
        else:
            print(json.dumps({"ok": False, "error": "Unknown command"}))
            sys.exit(2)
    except Exception as exc:
        print(json.dumps({"ok": False, "error": bound_str(str(exc), 140)}))


if __name__ == "__main__":
    main()
