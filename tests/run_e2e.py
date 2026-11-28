#!/usr/bin/env python3
"""Reproducible end-to-end test suite for poitee.t3code.

Runs completely isolated (temp T3CODE_HOME, temp XDG_CONFIG_HOME, fixture SQLite
DB, local HTTP + RFC-6455 WebSocket mock T3 server, and mock CLI shims) so any
contributor or CI runner can verify every feature without touching live T3 Code
data or requiring a live fleet.

Usage:
  python3 tests/run_e2e.py          # full portable E2E (unit + fixture + QML render)
  python3 tests/run_e2e.py --live   # also run read-only smoke checks against live host
"""

import base64
import hashlib
import http.server
import json
import os
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent.parent
HELPER = PLUGIN_DIR / "t3_helper.py"
SAFETY_TEST = PLUGIN_DIR / "tests" / "test_safety.py"

WS_MAGIC = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class MockT3Server:
    """Minimal HTTP + RFC-6455 WebSocket Effect RPC server matching T3 Code."""

    def __init__(self):
        self.received_commands = []
        self.received_auth_headers = []
        self._stop = threading.Event()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self.port = self._sock.getsockname()[1]
        self._sock.listen(16)
        self._sock.settimeout(0.2)
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def start(self):
        self._thread.start()

    def stop(self):
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=2)

    def _serve(self):
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn: socket.socket):
        try:
            conn.settimeout(5)
            raw = b""
            while b"\r\n\r\n" not in raw:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                raw += chunk
            head, rest = raw.split(b"\r\n\r\n", 1)
            lines = head.decode("utf-8", "replace").split("\r\n")
            req_line = lines[0]
            headers = {}
            for ln in lines[1:]:
                if ":" in ln:
                    k, v = ln.split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            if req_line.startswith("POST /api/auth/websocket-ticket/rpc"):
                self.received_auth_headers.append(headers.get("authorization", ""))
                body = json.dumps({"ticket": "mock-ws-ticket-123"}).encode()
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
                    + body
                )
                return

            if req_line.startswith("GET /ws") and headers.get("upgrade", "").lower() == "websocket":
                key = headers.get("sec-websocket-key", "")
                accept = base64.b64encode(hashlib.sha1((key + WS_MAGIC).encode()).digest()).decode()
                conn.sendall(
                    b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                    + f"Sec-WebSocket-Accept: {accept}\r\n\r\n".encode()
                )
                buf = [rest]

                def need(n):
                    while len(buf[0]) < n:
                        c = conn.recv(65536)
                        if not c:
                            raise EOFError()
                        buf[0] += c
                    out, buf[0] = buf[0][:n], buf[0][n:]
                    return out

                b0, b1 = need(2)
                masked = bool(b1 & 0x80)
                length = b1 & 0x7F
                if length == 126:
                    length = int.from_bytes(need(2), "big")
                elif length == 127:
                    length = int.from_bytes(need(8), "big")
                mask = need(4) if masked else b"\x00\x00\x00\x00"
                data = need(length)
                if masked:
                    data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
                req_msg = json.loads(data.decode("utf-8"))
                self.received_commands.append(req_msg)

                reply = json.dumps({
                    "_tag": "Exit",
                    "requestId": req_msg.get("id", "1"),
                    "exit": {"_tag": "Success", "value": None},
                }).encode("utf-8")
                hdr = bytes([0x81])
                if len(reply) < 126:
                    hdr += bytes([len(reply)])
                else:
                    hdr += bytes([126]) + len(reply).to_bytes(2, "big")
                conn.sendall(hdr + reply)
                return
        except Exception:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass


def write_exec(path: Path, content: str):
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def build_fixture_db(db_path: Path, workspace_dir: Path):
    now = datetime.now(timezone.utc)
    iso = lambda delta_sec=0: (now + timedelta(seconds=delta_sec)).strftime("%Y-%m-%dT%H:%M:%S.000Z")

    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE projection_projects (
          project_id TEXT PRIMARY KEY,
          title TEXT NOT NULL,
          workspace_root TEXT NOT NULL,
          updated_at TEXT NOT NULL,
          archived_at TEXT,
          deleted_at TEXT
        );
        CREATE TABLE orchestration_v2_projection_threads (
          thread_id TEXT PRIMARY KEY,
          project_id TEXT NOT NULL,
          title TEXT NOT NULL,
          default_provider TEXT NOT NULL,
          provider_instance_id TEXT,
          updated_at TEXT NOT NULL,
          archived_at TEXT,
          deleted_at TEXT,
          payload_json TEXT NOT NULL
        );
        CREATE TABLE orchestration_v2_projection_runs (
          run_id TEXT PRIMARY KEY,
          thread_id TEXT NOT NULL,
          ordinal INTEGER NOT NULL,
          status TEXT NOT NULL,
          completed_at TEXT
        );
        CREATE TABLE orchestration_v2_projection_runtime_requests (
          runtime_request_id TEXT PRIMARY KEY,
          thread_id TEXT NOT NULL,
          kind TEXT NOT NULL,
          status TEXT NOT NULL,
          created_at TEXT NOT NULL,
          resolved_at TEXT,
          payload_json TEXT NOT NULL DEFAULT '{}'
        );
        CREATE TABLE orchestration_v2_projection_subagents (
          subagent_id TEXT PRIMARY KEY,
          thread_id TEXT NOT NULL,
          status TEXT NOT NULL,
          completed_at TEXT
        );
        CREATE TABLE projection_thread_pull_requests (
          thread_id TEXT NOT NULL,
          host TEXT NOT NULL,
          repository TEXT NOT NULL,
          number INTEGER NOT NULL,
          url TEXT NOT NULL,
          source TEXT NOT NULL,
          linked_at TEXT NOT NULL,
          snapshot_json TEXT,
          stack_json TEXT,
          PRIMARY KEY (thread_id, host, repository, number)
        );
        CREATE TABLE peer_environment_links (
          environment_id TEXT PRIMARY KEY,
          secret_name TEXT NOT NULL,
          label TEXT NOT NULL,
          urls_json TEXT NOT NULL,
          access TEXT NOT NULL,
          linked_at TEXT NOT NULL,
          expires_at TEXT NOT NULL,
          last_reached_at TEXT,
          last_error TEXT,
          fenced INTEGER NOT NULL DEFAULT 0
        );
        """
    )

    conn.execute(
        "INSERT INTO projection_projects VALUES (?, ?, ?, ?, NULL, NULL)",
        ("proj-main", "DemoRepo", str(workspace_dir), iso(-60)),
    )

    # Seed one thread per T3 phase + a delegated subagent (must be excluded!)
    threads = [
        ("thr-settled", "Settled task", "codex", iso(-900), {"settledAt": iso(-800), "modelSelection": {"model": "gpt-6"}}),
        ("thr-snoozed", "Snoozed task", "claudeAgent", iso(-700), {"snoozedUntil": iso(+3600)}),
        ("thr-ready", "Ready PR review", "codex", iso(-500), {"branch": "feat/auth", "linkedPullRequest": {"number": 42}}),
        ("thr-working", "Working agent", "claudeAgent", iso(-300), {"branch": "fix/perf", "modelSelection": {"model": "claude-opus"}}),
        ("thr-subagent-only", "Coordinator waiting on subagent", "antigravity", iso(-280), {}),
        ("thr-failed", "Failed run", "grok", iso(-200), {}),
        ("thr-input", "Needs user question", "codex", iso(-150), {}),
        ("thr-approval", "Needs tool approval", "claudeAgent", iso(-100), {"pinnedAt": iso(-90)}),
        ("thread:delegated-task:sub-1", "Hidden child subagent", "codex", iso(-50), {}),
    ]
    for tid, title, prov, upd, payload in threads:
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?, 'proj-main', ?, ?, ?, ?, NULL, NULL, ?)",
            (tid, title, prov, prov, upd, json.dumps(payload)),
        )

    runs = [
        ("r1", "thr-settled", 1, "completed", iso(-850)),
        ("r2", "thr-snoozed", 1, "completed", iso(-650)),
        ("r3", "thr-ready", 1, "completed", iso(-450)),
        ("r4", "thr-working", 1, "running", None),
        ("r4b", "thr-subagent-only", 1, "completed", iso(-290)),
        ("r5", "thr-failed", 1, "failed", iso(-180)),
        ("r6", "thr-input", 1, "running", None),
        ("r7", "thr-approval", 1, "running", None),
    ]
    conn.executemany("INSERT INTO orchestration_v2_projection_runs VALUES (?, ?, ?, ?, ?)", runs)

    reqs = [
        ("q1", "thr-input", "user_input", "pending", iso(-140), None, json.dumps({"questions": [{"id": "q1", "header": "Deploy", "question": "Deploy to staging?"}]})),
        ("q2", "thr-approval", "command_approval", "pending", iso(-95), None, json.dumps({"command": "cargo test --workspace"})),
        ("q3", "thr-ready", "command_approval", "resolved", iso(-490), iso(-480), "{}"),
    ]
    conn.executemany("INSERT INTO orchestration_v2_projection_runtime_requests VALUES (?, ?, ?, ?, ?, ?, ?)", reqs)

    subagents = [
        ("sub-a", "thr-working", "running", None),
        ("sub-b", "thr-working", "queued", None),
        ("sub-c", "thr-working", "completed", iso(-250)),
        ("sub-d", "thr-subagent-only", "running", None),
    ]
    conn.executemany("INSERT INTO orchestration_v2_projection_subagents VALUES (?, ?, ?, ?)", subagents)

    conn.execute(
        "INSERT INTO projection_thread_pull_requests VALUES (?, 'github.com', 'poitee/demo', 42, ?, 'linked', ?, ?, NULL)",
        (
            "thr-ready",
            "https://github.com/poitee/demo/pull/42",
            iso(-460),
            json.dumps({"state": "open", "checksState": "passing", "isDraft": False}),
        ),
    )

    conn.execute(
        "INSERT INTO peer_environment_links VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, 0)",
        (
            "env-peer-1",
            "peer-link-super-secret-do-not-leak.bin",
            "peer-box-1",
            json.dumps(["https://peer-box-1.tail0000.ts.net"]),
            "full-access",
            iso(-1000),
            iso(+86400),
            iso(-10),
        ),
    )
    conn.commit()
    conn.close()


def run_helper(args, env):
    proc = subprocess.run(
        [sys.executable, str(HELPER)] + args,
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"helper {args} exited {proc.returncode}:\nstdout={proc.stdout}\nstderr={proc.stderr}"
    return json.loads(proc.stdout)


def suite_safety():
    print("[1/4] Running static safety, markup neutralization & palette suite...")
    res = subprocess.run([sys.executable, str(SAFETY_TEST)], capture_output=True, text=True, check=False)
    assert res.returncode == 0, f"safety suite failed:\n{res.stdout}\n{res.stderr}"
    print("  OK: safety & markup neutralization passed")


def suite_isolated_e2e():
    print("[2/4] Running isolated fixture E2E (SQLite + WebSocket RPC + Hyprland + Telemetry)...")
    server = MockT3Server()
    server.start()
    try:
        with tempfile.TemporaryDirectory(prefix="t3code-e2e-") as td:
            tmp = Path(td)
            t3_home = tmp / "t3home"
            userdata = t3_home / "userdata"
            userdata.mkdir(parents=True)
            xdg_cfg = tmp / "xdg_config"
            xdg_cfg.mkdir(parents=True)
            workspace = tmp / "DemoRepo"
            workspace.mkdir()
            shim_bin = tmp / "bin"
            shim_bin.mkdir()
            log_file = tmp / "shim_calls.jsonl"

            # Seed T3 runtime files & fixture DB
            (userdata / "environment-id").write_text("env-local-test-1\n", encoding="utf-8")
            (userdata / "server-runtime.json").write_text(
                json.dumps({
                    "pid": os.getpid(),
                    "host": "127.0.0.1",
                    "port": server.port,
                    "origin": f"http://127.0.0.1:{server.port}",
                    "startedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                    "serverVersion": "0.1.13-nightly.20261126.9999",
                }),
                encoding="utf-8",
            )
            (t3_home / "service.env").write_text("T3CODE_LAN=true\n", encoding="utf-8")
            caches_dir = t3_home / "caches"
            caches_dir.mkdir(parents=True)
            resets_iso = (datetime.now(timezone.utc) + timedelta(hours=12)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
            (caches_dir / "claudeAgent.json").write_text(
                json.dumps({
                    "displayName": "Claude",
                    "instanceId": "claudeAgent",
                    "enabled": True,
                    "status": "ready",
                    "auth": {"status": "authenticated", "email": "alice@example.invalid", "label": "Personal"},
                    "models": [{"slug": "claude-opus-5-5"}, {"slug": "claude-sonnet-5-5"}],
                    "usageLimits": {
                        "windows": [{"label": "Weekly", "usedPercent": 82, "resetsAt": resets_iso}]
                    },
                }),
                encoding="utf-8",
            )
            (caches_dir / "claudeAgent-work.json").write_text(
                json.dumps({
                    "displayName": "Claude",
                    "instanceId": "claudeAgent-work",
                    "enabled": True,
                    "status": "ready",
                    "auth": {"status": "authenticated", "email": "work@example.invalid", "label": "Work"},
                    "models": [{"slug": "claude-opus-5-5"}],
                    "usageLimits": {
                        "windows": [{"label": "Weekly", "usedPercent": 10, "resetsAt": resets_iso}]
                    },
                }),
                encoding="utf-8",
            )
            past_iso = (datetime.now(timezone.utc) - timedelta(hours=48)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
            (caches_dir / "codex.json").write_text(
                json.dumps({
                    "displayName": "Codex",
                    "instanceId": "codex",
                    "enabled": True,
                    "status": "ready",
                    "auth": {"status": "authenticated", "email": "alice@example.invalid", "label": "Codex Pro"},
                    "models": [{"slug": "gpt-6.2-sol"}],
                    "usageLimits": {
                        "windows": [
                            {"id": "stale_5h", "label": "5-hour", "usedPercent": 99, "resetsAt": past_iso},
                            {"id": "primary", "label": "Weekly", "usedPercent": 10, "resetsAt": resets_iso},
                        ]
                    },
                }),
                encoding="utf-8",
            )
            build_fixture_db(userdata / "statev2.sqlite", workspace)

            # Mock `t3` CLI shim
            write_exec(
                shim_bin / "t3",
                f"""#!/usr/bin/env python3
import json, sys
log = {str(log_file)!r}
args = sys.argv[1:]
stdin_data = sys.stdin.read() if not sys.stdin.isatty() else ""
with open(log, "a", encoding="utf-8") as f:
    f.write(json.dumps({{"bin": "t3", "args": args, "stdin": stdin_data}}) + "\\n")
if args[:3] == ["auth", "session", "issue"]:
    print(json.dumps({{"sessionId": "sess-e2e-1", "token": "tok-e2e-xyz"}}))
elif args[:3] == ["auth", "session", "revoke"]:
    print(json.dumps({{"ok": True}}))
elif args[:2] == ["thread", "show"]:
    print(json.dumps({{"messages": [{{"role": "user", "text": "hi"}}, {{"role": "assistant", "text": "hello from mock"}}]}}))
elif args[:2] == ["thread", "send"]:
    print(json.dumps({{"ok": True}}))
elif args[:2] == ["thread", "start"]:
    print(json.dumps({{"threadId": "thr-new-42"}}))
elif args[:2] == ["environment", "list"]:
    print(json.dumps([{{"environmentId": "env-peer-1", "label": "peer-box-1", "urls": ["https://peer-box-1.tail0000.ts.net"], "access": "full-access", "status": "reachable"}}]))
else:
    print(json.dumps({{"ok": True}}))
""",
            )

            # Mock `gio` shim
            write_exec(
                shim_bin / "gio",
                f"""#!/usr/bin/env python3
import json, sys
with open({str(log_file)!r}, "a", encoding="utf-8") as f:
    f.write(json.dumps({{"bin": "gio", "args": sys.argv[1:]}}) + "\\n")
""",
            )

            # Mock `systemctl` shim
            write_exec(
                shim_bin / "systemctl",
                f"""#!/usr/bin/env python3
import json, sys
with open({str(log_file)!r}, "a", encoding="utf-8") as f:
    f.write(json.dumps({{"bin": "systemctl", "args": sys.argv[1:]}}) + "\\n")
""",
            )

            # Mock `notify-send` shim
            write_exec(
                shim_bin / "notify-send",
                f"""#!/usr/bin/env python3
import json, sys
with open({str(log_file)!r}, "a", encoding="utf-8") as f:
    f.write(json.dumps({{"bin": "notify-send", "args": sys.argv[1:]}}) + "\\n")
""",
            )

            # Mock `hyprctl` shim (supports simulating Lua vs classic Hyprland + focused window)
            write_exec(
                shim_bin / "hyprctl",
                f"""#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
with open({str(log_file)!r}, "a", encoding="utf-8") as f:
    f.write(json.dumps({{"bin": "hyprctl", "args": args}}) + "\\n")
if args == ["clients", "-j"]:
    print(json.dumps([{{"address": "0xdeadbeef", "class": "com.t3tools.T3Code", "title": "DemoRepo / Ready PR review", "workspace": {{"id": 4, "name": "4"}}}}]))
    sys.exit(0)
if args == ["activewindow", "-j"]:
    addr = "0xdeadbeef" if os.environ.get("MOCK_T3_FOCUSED") == "1" else "0x11111111"
    print(json.dumps({{"address": addr}}))
    sys.exit(0)
if args[:1] == ["dispatch"] and os.environ.get("MOCK_CLASSIC_HYPR") == "1" and "hl.dsp." in " ".join(args):
    sys.exit(7)
print("ok")
""",
            )

            env = dict(os.environ)
            env.update({
                "T3CODE_HOME": str(t3_home),
                "T3CODE_BIN": str(shim_bin / "t3"),
                "XDG_CONFIG_HOME": str(xdg_cfg),
                "POITEE_T3CODE_CACHE": str(tmp / "fleet-cache.json"),
                "PATH": f"{shim_bin}:{os.environ.get('PATH', '')}",
            })
            env.pop("T3CODE_TELEMETRY_ENABLED", None)
            env.pop("DO_NOT_TRACK", None)

            # A. Status: 7 phases, sorting, delegated-task exclusion, secret redaction
            st = run_helper(["status"], env)
            assert st["server"]["running"] is True
            assert st["server"]["environmentId"] == "env-local-test-1"
            assert st["window"]["open"] is True and st["window"]["workspace"] == "4"
            assert st["telemetry"]["enabled"] is True
            counts = st["counts"]
            for k in ("approval", "input", "failed", "ready", "snoozed", "settled"):
                assert counts[k] == 1, f"expected count[{k}]==1, got {counts}"
            assert counts["working"] == 2, f"expected count[working]==2 (direct + subagent-only), got {counts}"
            assert counts["needsYou"] == 3 and counts["inbox"] == 6
            phases_order = [t["phase"] for t in st["threads"]]
            assert phases_order == ["approval", "input", "failed", "working", "working", "ready", "snoozed", "settled"], (
                f"wrong inbox sort order: {phases_order}"
            )
            assert all("delegated-task" not in t["id"] for t in st["threads"]), "delegated subagent leaked"
            ready_row = next(t for t in st["threads"] if t["id"] == "thr-ready")
            assert ready_row["prNumber"] == 42 and ready_row["branch"] == "feat/auth"
            assert ready_row["prUrl"] == "https://github.com/poitee/demo/pull/42"
            assert ready_row["prState"] == "open" and ready_row["prChecks"] == "passing"
            working_row = next(t for t in st["threads"] if t["id"] == "thr-working")
            assert working_row["subagentCount"] == 2, f"expected 2 active subagents, got {working_row}"
            sub_only_row = next(t for t in st["threads"] if t["id"] == "thr-subagent-only")
            assert sub_only_row["phase"] == "working" and sub_only_row["subagentCount"] == 1, (
                f"parent thread with completed run + active subagent must be working: {sub_only_row}"
            )
            approval_row = next(t for t in st["threads"] if t["id"] == "thr-approval")
            assert approval_row["pendingApprovalId"] == "q2"
            assert approval_row["pendingApprovalDetail"] == "cargo test --workspace"
            input_row = next(t for t in st["threads"] if t["id"] == "thr-input")
            assert input_row["pendingInputPrompt"] == "Deploy to staging?", f"missing input prompt: {input_row}"
            providers = st.get("providers") or []
            assert len(providers) == 3 and providers[0]["id"] == "claudeAgent" and providers[0]["availPercent"] == 18
            groups = st.get("providerGroups") or []
            claude_grp = next((g for g in groups if g["family"] == "claude"), None)
            assert claude_grp is not None and claude_grp["accountCount"] == 2, f"expected 2 claude accounts: {groups}"
            assert claude_grp["bestAvailPercent"] == 90 and claude_grp["minAvailPercent"] == 18
            codex_grp = next((g for g in groups if g["family"] == "codex"), None)
            assert codex_grp is not None and codex_grp["accountCount"] == 1 and codex_grp["bestAvailPercent"] == 90
            st_dump = json.dumps(st)
            assert "super-secret" not in st_dump, "peer link secret leaked!"
            assert "example.invalid" not in st_dump, "raw account email leaked!"

            # B. WebSocket Effect RPC: settle, unsettle, snooze (all 5 presets), wake, approve, decline, stop, pin, unpin
            for act_args, expected_type in [
                (["settle", "thr-ready"], "thread.settle"),
                (["unsettle", "thr-settled"], "thread.unsettle"),
                (["snooze", "thr-ready", "1h"], "thread.snooze"),
                (["snooze", "thr-ready", "3h"], "thread.snooze"),
                (["snooze", "thr-ready", "evening"], "thread.snooze"),
                (["snooze", "thr-ready", "tomorrow"], "thread.snooze"),
                (["snooze", "thr-ready", "monday"], "thread.snooze"),
                (["wake", "thr-snoozed"], "thread.unsnooze"),
                (["approve", "thr-approval", "q2"], "runtime-request.respond"),
                (["decline", "thr-approval", "q2"], "runtime-request.respond"),
                (["stop", "thr-working"], "thread.stop"),
                (["pin", "thr-ready"], "thread.pin"),
                (["unpin", "thr-approval"], "thread.unpin"),
            ]:
                out = run_helper(act_args, env)
                assert out["ok"] is True, f"{act_args} failed: {out}"
                last_cmd = server.received_commands[-1]
                assert last_cmd["tag"] == "orchestration.dispatchCommand"
                assert last_cmd["payload"]["type"] == expected_type
                if expected_type == "thread.snooze":
                    assert last_cmd["payload"]["snoozedUntil"].endswith("Z")
                if act_args[0] == "approve":
                    assert last_cmd["payload"]["requestId"] == "q2" and last_cmd["payload"]["decision"] == "accept"
                if act_args[0] == "decline":
                    assert last_cmd["payload"]["requestId"] == "q2" and last_cmd["payload"]["decision"] == "decline"
            assert all(h == "Bearer tok-e2e-xyz" for h in server.received_auth_headers)
            time.sleep(0.15)  # allow detached revoke call to log
            calls = [json.loads(l) for l in log_file.read_text(encoding="utf-8").splitlines() if l.strip()]
            assert any(c["bin"] == "t3" and c["args"][:3] == ["auth", "session", "revoke"] for c in calls), (
                "session revoke was not called"
            )

            # C. Show, Send (with leading dash & quotes!), Resume, Start (auto-opens t3code://)
            sh = run_helper(["show", "thr-ready"], env)
            assert sh["ok"] is True and len(sh["messages"]) == 2

            tricky_msg = '- leading dash & "quotes" `backticks`\nsecond line'
            sd = run_helper(["send", "thr-ready", tricky_msg], env)
            assert sd["ok"] is True
            rs = run_helper(["resume", "thr-failed"], env)
            assert rs["ok"] is True
            sn = run_helper(
                ["start", "proj-main", "- build feature", "--provider", "claudeAgent", "--model", "claude-opus-5-5", "--worktree", "HEAD"],
                env,
            )
            assert sn["ok"] is True and sn["threadId"] == "thr-new-42"

            # D. Deep links, PR URL open & Hyprland Lua + classic fallback
            assert run_helper(["open-thread", "thr-approval", "env-local-test-1"], env)["ok"] is True
            assert run_helper(["open-draft", "ship it"], env)["ok"] is True
            assert run_helper(["open-project", "proj-main"], env)["ok"] is True
            assert run_helper(["open-url", "https://github.com/poitee/demo/pull/42"], env)["ok"] is True
            assert run_helper(["focus"], env)["ok"] is True

            env_classic = dict(env, MOCK_CLASSIC_HYPR="1")
            assert run_helper(["focus"], env_classic)["ok"] is True

            # Desktop notifications: sent when unfocused (with markup escaped!), suppressed when T3 Code is focused
            n_sent = run_helper(["notify", "T3 Code • Needs approval", "<b>Build</b> & <img src=x>", "normal"], env)
            assert n_sent["ok"] is True and n_sent.get("sent") is True
            env_focused = dict(env, MOCK_T3_FOCUSED="1")
            n_sup = run_helper(["notify", "T3 Code • Needs approval", "Build repo", "normal"], env_focused)
            assert n_sup["ok"] is True and n_sup.get("suppressed") == "focused"
            time.sleep(0.1)

            calls = [json.loads(l) for l in log_file.read_text(encoding="utf-8").splitlines() if l.strip()]
            ns_calls = [c for c in calls if c["bin"] == "notify-send"]
            assert len(ns_calls) == 1, f"unexpected notify-send calls: {ns_calls}"
            body_arg = ns_calls[0]["args"][-1]
            assert "&lt;b&gt;Build&lt;/b&gt; &amp; &lt;img src=x&gt;" == body_arg, f"notify markup not escaped: {body_arg}"
            send_calls = [c for c in calls if c["bin"] == "t3" and c["args"][:2] == ["thread", "send"]]
            assert any(c["args"][-1] == "-" and c["stdin"] == tricky_msg for c in send_calls), "tricky stdin send mismatch"
            assert any(c["stdin"] == "Continue where you left off." for c in send_calls), "resume text mismatch"
            start_calls = [c for c in calls if c["bin"] == "t3" and c["args"][:2] == ["thread", "start"]]
            assert any(
                "--provider" in c["args"] and "claudeAgent" in c["args"]
                and "--model" in c["args"] and "claude-opus-5-5" in c["args"]
                and "--worktree" in c["args"] and "HEAD" in c["args"]
                for c in start_calls
            ), f"start flags missing: {start_calls}"

            gio_uris = [c["args"][1] for c in calls if c["bin"] == "gio" and len(c["args"]) >= 2]
            assert "t3code://threads/env-local-test-1/thr-new-42" in gio_uris
            assert "t3code://threads/env-local-test-1/thr-approval" in gio_uris
            assert "t3code://new?prompt=ship+it" in gio_uris
            assert "https://github.com/poitee/demo/pull/42" in gio_uris

            hypr_dispatches = [c["args"] for c in calls if c["bin"] == "hyprctl" and c["args"][:1] == ["dispatch"]]
            assert any("hl.dsp.focus" in " ".join(a) and "0xdeadbeef" in " ".join(a) for a in hypr_dispatches)
            assert any(a == ["dispatch", "focuswindow", "address:0xdeadbeef"] for a in hypr_dispatches), (
                "classic Hyprland fallback did not trigger"
            )

            # E. Theogate telemetry toggle (off preserves T3CODE_LAN, sets both files + systemctl; on cleans up)
            t_off = run_helper(["telemetry", "off"], env)
            assert t_off["ok"] is True and t_off["telemetry"]["enabled"] is False
            svc_text = (t3_home / "service.env").read_text(encoding="utf-8")
            assert "T3CODE_LAN=true" in svc_text
            assert "T3CODE_TELEMETRY_ENABLED=false" in svc_text and "DO_NOT_TRACK=1" in svc_text
            envd_file = xdg_cfg / "environment.d" / "90-t3code-telemetry.conf"
            assert envd_file.is_file() and "DO_NOT_TRACK=1" in envd_file.read_text(encoding="utf-8")

            t_on = run_helper(["telemetry", "on"], env)
            assert t_on["ok"] is True and t_on["telemetry"]["enabled"] is True
            svc_after = (t3_home / "service.env").read_text(encoding="utf-8")
            assert "T3CODE_LAN=true" in svc_after and "T3CODE_TELEMETRY_ENABLED" not in svc_after
            assert not envd_file.exists()

            # F. Missing / empty T3 home degrades gracefully with zero crashes
            env_empty = dict(env, T3CODE_HOME=str(tmp / "does-not-exist"), POITEE_T3CODE_CACHE=str(tmp / "empty-cache.json"))
            st_empty = run_helper(["status"], env_empty)
            assert st_empty["server"]["running"] is False and st_empty["threads"] == []

            # G. Private runtime dir & atomic fleet cache security (no /tmp fallback, O_NOFOLLOW, 0700/0600, symlink refusal)
            cache_sec_env = dict(env)
            cache_sec_env.pop("XDG_RUNTIME_DIR", None)
            cache_sec_env.pop("POITEE_T3CODE_CACHE", None)
            xdg_cache_home = tmp / "xdg_cache"
            xdg_cache_home.mkdir()
            cache_sec_env["XDG_CACHE_HOME"] = str(xdg_cache_home)
            cache_sec_env["PYTHONDONTWRITEBYTECODE"] = "1"
            sec_driver = f"""
import json, os, stat, sys, time
from pathlib import Path
sys.path.insert(0, {str(PLUGIN_DIR)!r})
import t3_helper as h

# 1. No /tmp fallback when XDG_RUNTIME_DIR is unset (resolves strictly under XDG_CACHE_HOME, or ~/.cache when XDG_CACHE_HOME is unset)
assert h.PRIVATE_RUNTIME_DIR == Path({str(xdg_cache_home)!r}) / "poitee-t3code", f"expected XDG_CACHE_HOME fallback: {{h.PRIVATE_RUNTIME_DIR}}"
assert str(h.FLEET_CACHE_PATH).startswith(str(h.PRIVATE_RUNTIME_DIR) + os.sep), f"cache not inside private dir: {{h.FLEET_CACHE_PATH}}"
assert not str(Path.home() / ".cache" / "poitee-t3code").startswith("/tmp/")

# 2. Atomic write creates 0700 dir and 0600 cache file with no stray .tmp files, readable back
h.write_fleet_cache([{{"id": "e1", "label": "box1", "reachable": True}}], [{{"id": "t1", "phase": "working"}}])
dir_st = os.lstat(str(h.FLEET_CACHE_PATH.parent))
file_st = os.lstat(str(h.FLEET_CACHE_PATH))
assert (dir_st.st_mode & 0o777) == 0o700, f"dir mode not 0700: {{oct(dir_st.st_mode)}}"
assert (file_st.st_mode & 0o777) == 0o600, f"file mode not 0600: {{oct(file_st.st_mode)}}"
assert not list(h.FLEET_CACHE_PATH.parent.glob("*.tmp")), "stray .tmp file left behind"
loaded = h.read_fleet_cache()
assert len(loaded.get("remoteThreads", [])) == 1

# 3. Over-permissive (0644) cache file is rejected on read
os.chmod(str(h.FLEET_CACHE_PATH), 0o644)
assert h.read_fleet_cache() == {{}}, "0644 cache file must be rejected"

# 4. Pre-planted symlink at cache path is refused on read AND write never truncates/chmods victim target
victim = Path({str(tmp)!r}) / "victim.txt"
victim.write_text(json.dumps({{"ts": time.time(), "environments": [], "remoteThreads": [{{"id": "poison"}}]}}), encoding="utf-8")
os.chmod(str(victim), 0o644)
h.FLEET_CACHE_PATH.unlink()
os.symlink(str(victim), str(h.FLEET_CACHE_PATH))
assert h.read_fleet_cache() == {{}}, "symlink cache must be rejected on read"
h.write_fleet_cache([{{"id": "e2"}}], [{{"id": "t2"}}])
assert "poison" in victim.read_text(encoding="utf-8"), "symlink target was modified!"
assert (os.lstat(str(victim)).st_mode & 0o777) == 0o644, "symlink target permissions changed!"

# 5. Symlinked parent directory is rejected on both read & write
real_dir = Path({str(tmp)!r}) / "real_priv"
real_dir.mkdir(mode=0o700)
link_dir = Path({str(tmp)!r}) / "link_priv"
os.symlink(str(real_dir), str(link_dir))
h.FLEET_CACHE_PATH = link_dir / "fleet.json"
h.write_fleet_cache([{{"id": "e3"}}], [{{"id": "t3"}}])
assert not (real_dir / "fleet.json").exists(), "wrote through symlinked parent dir!"
assert h.read_fleet_cache() == {{}}, "read through symlinked parent dir!"

# 6. Symlinked SSH_MUX_DIR safely omits ControlMaster/ControlPath
mux_link = Path({str(tmp)!r}) / "mux_link"
os.symlink(str(real_dir), str(mux_link))
h.SSH_MUX_DIR = mux_link
ssh_args = h.ssh_base_args(2)
assert "ControlMaster=auto" not in ssh_args, f"used symlinked SSH_MUX_DIR: {{ssh_args}}"

print("CACHE_SECURITY_OK")
"""
            sec_res = subprocess.run(
                [sys.executable, "-c", sec_driver],
                env=cache_sec_env,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            assert sec_res.returncode == 0 and "CACHE_SECURITY_OK" in sec_res.stdout, (
                f"cache security test failed:\nstdout={sec_res.stdout}\nstderr={sec_res.stderr}"
            )

        print("  OK: isolated fixture E2E passed (all 7 phases, WebSocket RPC, deep links, Hyprland fallback, telemetry, cache security)")
    finally:
        server.stop()


def suite_omarchy_visual():
    print("[3/4] Running Omarchy manifest validation & QML visual render suite...")
    if not shutil.which("omarchy"):
        print("  SKIP: `omarchy` CLI not installed in this environment")
        return
    val = subprocess.run(["omarchy", "plugin", "validate", str(PLUGIN_DIR)], capture_output=True, text=True, check=False)
    assert val.returncode == 0, f"manifest validation failed:\n{val.stdout}\n{val.stderr}"

    states = [
        ("inbox_zero", ["demoMode=true", "serverRunning=true"]),
        ("working", ["demoMode=true", "serverRunning=true", "workingCount=3"]),
        ("approval", ["demoMode=true", "serverRunning=true", "approvalCount=1"]),
        ("mix", ["demoMode=true", "serverRunning=true", "approvalCount=1", "inputCount=1", "workingCount=2", "readyCount=1"]),
        ("offline", ["demoMode=true", "serverRunning=false"]),
    ]
    with tempfile.TemporaryDirectory(prefix="t3code-look-") as td:
        for name, props in states:
            out_png = Path(td) / f"{name}.png"
            cmd = ["omarchy", "agent", "look", "plugin", str(PLUGIN_DIR)]
            for p in props:
                cmd += ["--set", p]
            cmd += ["--out", str(out_png)]
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=25, check=False)
            assert res.returncode == 0, f"look ({name}) failed:\n{res.stdout}\n{res.stderr}"
            combined = res.stdout + "\n" + res.stderr
            for bad in ("TypeError", "ReferenceError", "SyntaxError", "QML Error", "WARN: QString::arg"):
                assert bad not in combined, f"QML error in state {name}: {combined}"
            assert out_png.is_file() and out_png.stat().st_size > 200, f"missing/empty PNG for {name}"
    print("  OK: manifest valid + all 5 QML bar states rendered with zero warnings/errors")


def suite_live_smoke():
    print("[4/4] Running live-host read-only smoke checks...")
    st = run_helper(["status"], dict(os.environ))
    assert isinstance(st.get("counts"), dict)
    assert isinstance(st.get("telemetry"), dict)
    if shutil.which("omarchy-shell"):
        o = subprocess.run(["omarchy-shell", "poitee.t3code", "open"], capture_output=True, text=True, timeout=5, check=False)
        time.sleep(0.6)
        c = subprocess.run(["omarchy-shell", "poitee.t3code", "close"], capture_output=True, text=True, timeout=5, check=False)
        assert o.returncode == 0 and c.returncode == 0, f"IPC open/close failed: {o.stderr} {c.stderr}"
    print("  OK: live status & omarchy-shell IPC open/close succeeded")


def main():
    live = "--live" in sys.argv[1:]
    suite_safety()
    suite_isolated_e2e()
    suite_omarchy_visual()
    if live:
        suite_live_smoke()
    else:
        print("[4/4] Skipping live-host smoke check (pass --live to include)")
    print("ALL E2E CHECKS PASSED.")


if __name__ == "__main__":
    main()
