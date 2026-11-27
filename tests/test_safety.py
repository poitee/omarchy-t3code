#!/usr/bin/env python3
"""Regression tests for poitee.t3code: markup neutralization, phase colors, RPC & telemetry safety."""

import json
import re
import subprocess
import sys
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent.parent
HELPER = PLUGIN_DIR / "t3_helper.py"
SANITIZE_JS = PLUGIN_DIR / "Sanitize.js"
COLORS_JS = PLUGIN_DIR / "T3Colors.js"
PANEL_QML = PLUGIN_DIR / "Panel.qml"


def test_sanitize_js():
    js_src = SANITIZE_JS.read_text(encoding="utf-8")
    js_clean = re.sub(r"^\s*\.pragma\s+\w+\s*$", "", js_src, flags=re.MULTILINE)
    driver = (
        js_clean
        + """
const assert = (cond, msg) => { if (!cond) { console.error("FAIL:", msg); process.exit(1); } };

const tracker = '<img src="https://example.invalid/tracker"> <b>alert</b> & \\x00\\nline';
const cleaned = plain(tracker, 180);
assert(!cleaned.includes("<img"), "raw <img tag must be neutralized: " + cleaned);
assert(!cleaned.includes("<b"), "raw <b> tag must be neutralized: " + cleaned);
assert(cleaned.includes("&lt;img"), "angle bracket must be entity-escaped");
assert(cleaned.includes("&amp;"), "ampersand must be entity-escaped");
assert(!/[\\x00-\\x1F]/.test(cleaned), "control chars must be stripped");

assert(plain("a".repeat(300), 40).length === 40, "plain() must bound length");
assert(isSafeId("import:pi:01a219ac-0590-7441"), "valid thread id");
assert(!isSafeId("bad; rm -rf /"), "shell metacharacters rejected");
assert(!isSafeId(""), "empty id rejected");

console.log("Sanitize.js assertions passed");
"""
    )
    res = subprocess.run(["node", "-e", driver], capture_output=True, text=True, check=False)
    assert res.returncode == 0, f"Sanitize.js test failed:\n{res.stdout}\n{res.stderr}"


def test_t3_colors_js():
    js_src = COLORS_JS.read_text(encoding="utf-8")
    js_clean = re.sub(r"^\s*\.pragma\s+\w+\s*$", "", js_src, flags=re.MULTILINE)
    driver = (
        js_clean
        + """
const assert = (cond, msg) => { if (!cond) { console.error("FAIL:", msg); process.exit(1); } };
assert(phaseHex("approval", false, "T3", "#111", "#222", "#333") === "#FBBF24", "dark approval amber");
assert(phaseHex("input", false, "T3", "#111", "#222", "#333") === "#C084FC", "dark input violet");
assert(phaseHex("working", false, "T3", "#111", "#222", "#333") === "#38BDF8", "dark working sky");
assert(phaseHex("ready", false, "T3", "#111", "#222", "#333") === "#4ADE80", "dark ready emerald");
assert(phaseHex("approval", false, "Theme", "#111", "#222", "#333") === "#222", "Theme mode uses urgent");
assert(phaseHex("working", false, "Theme", "#111", "#222", "#333") === "#111", "Theme mode uses accent");
assert(isLightColor({r: 0.95, g: 0.95, b: 0.95}) === true, "light detection");
assert(isLightColor({r: 0.08, g: 0.08, b: 0.1}) === false, "dark detection");
console.log("T3Colors.js assertions passed");
"""
    )
    res = subprocess.run(["node", "-e", driver], capture_output=True, text=True, check=False)
    assert res.returncode == 0, f"T3Colors.js test failed:\n{res.stdout}\n{res.stderr}"


def test_panel_qml_sinks_neutralized():
    qml = PANEL_QML.read_text(encoding="utf-8")
    raw_text_matches = re.findall(r"(?<![A-Za-z])Text\s*\{", qml)
    assert not raw_text_matches, f"Found raw Text elements in Panel.qml: {raw_text_matches}"
    for line_no, line in enumerate(qml.splitlines(), 1):
        if "tooltipText:" in line:
            assert ("barTooltip" in line) or ("Sanitize.plain(" in line), (
                f"Unneutralized tooltipText at Panel.qml:{line_no}: {line.strip()}"
            )
    assert "PanelToolTip {" in qml
    assert "Sanitize.plain(" in qml
    for asset_name in ("t3-hog-fed.png", "t3-hog-fullstop.png"):
        asset_path = PLUGIN_DIR / "assets" / asset_name
        assert asset_path.is_file(), f"Missing T3 Hog asset: {asset_path}"
        header = asset_path.read_bytes()[:8]
        assert header == b"\x89PNG\r\n\x1a\n", f"Invalid PNG header for {asset_path}"
        assert asset_name in qml, f"Asset {asset_name} not referenced in Panel.qml"


def test_helper_status_and_validation():
    res = subprocess.run([sys.executable, str(HELPER), "status"], capture_output=True, text=True, check=False)
    assert res.returncode == 0, f"helper status failed: {res.stderr}"
    data = json.loads(res.stdout)
    assert isinstance(data.get("server"), dict)
    assert isinstance(data.get("telemetry"), dict)
    assert "enabled" in data["telemetry"]
    assert isinstance(data.get("counts"), dict)
    for k in ("approval", "input", "failed", "working", "ready", "snoozed", "settled", "needsYou", "inbox"):
        assert k in data["counts"], f"Missing count key: {k}"
    assert "secret_name" not in res.stdout
    assert "peer-link-" not in res.stdout

    # Reject injection attempts across every action command
    for bad_args in [
        ["show", "bad;id"],
        ["open-thread", "bad;id", "bad env"],
        ["open-env", "nonexistent-host"],
        ["open-project", "nonexistent-project"],
        ["resume", "bad;id", "nonexistent-env"],
        ["settle", "bad;id"],
        ["snooze", "bad;id", "1h"],
        ["snooze", "import:pi:01a219ac-0590-7441", "not-a-preset"],
        ["wake", "bad;id"],
        ["stop", "bad;id"],
        ["pin", "bad;id"],
        ["unpin", "bad;id"],
        ["approve", "bad;id", "req-1"],
        ["approve", "thr-1", "bad;req"],
        ["decline", "thr-1", "bad;req"],
        ["open-url", "javascript:alert(1)"],
        ["open-url", "file:///etc/passwd"],
    ]:
        bad = subprocess.run([sys.executable, str(HELPER)] + bad_args, capture_output=True, text=True, check=False)
        assert bad.returncode == 0
        assert json.loads(bad.stdout).get("ok") is False, f"Expected rejection for {bad_args}"


if __name__ == "__main__":
    test_sanitize_js()
    test_t3_colors_js()
    test_panel_qml_sinks_neutralized()
    test_helper_status_and_validation()
    print("All poitee.t3code v2 tests passed.")
