"""离线回归：响应捕获、长字幕完整性、限流停止及标签页归属。"""
import json
import shutil
import subprocess
import unittest
from unittest.mock import patch

from browser_transcript import BrowserSession, _INSTALL_CAPTURE_JS, _sanitize_mcp_error
from fetch import Blocked, fetch_transcript


@unittest.skipUnless(shutil.which("node"), "Node.js required")
class CaptureTests(unittest.TestCase):
    def capture(self, status, body):
        script = r"""
const input = JSON.parse(require('fs').readFileSync(0, 'utf8'));
let paused = 0;
global.window = global;
global.location = {href:'https://www.youtube.com/watch?v=nYA0yASgaZI'};
global.document = {querySelector:()=>({pauseVideo:()=>paused++}),
  querySelectorAll:()=>[],addEventListener:()=>{},documentElement:{}};
global.MutationObserver = class {observe(){}};
global.XMLHttpRequest = class {open(){}};
global.fetch = async () => ({url:'https://www.youtube.com/api/timedtext?v=nYA0yASgaZI&lang=en',
  status:input.status,clone:()=>({text:async()=>input.body})});
""" + "(" + _INSTALL_CAPTURE_JS + ")('nYA0yASgaZI');" + r"""
fetch('unused').then(()=>setImmediate(()=>console.log(JSON.stringify({
  ...window.__theoCaptions,paused
}))));
"""
        result = subprocess.run(["node", "-e", script],
                                input=json.dumps({"status": status, "body": body}),
                                text=True, encoding="utf-8", capture_output=True, check=True)
        return json.loads(result.stdout)

    def test_full_large_unicode_capture_and_chunk_transfer(self):
        data = {"events": [{"tStartMs": i * 1000, "segs": [{"utf8": "字幕😀\\\"\n" * 30}]}
                           for i in range(1874)]}
        capture = self.capture(200, json.dumps(data))
        self.assertIsNone(capture["error"])
        self.assertGreater(len(capture["serialized"]), 75000)
        self.assertTrue(capture["serialized"].isascii())
        self.assertEqual(capture["paused"], 1)
        b = BrowserSession()
        b._eval = lambda _fn, args: capture["serialized"][args[0]:args[0]+args[1]]
        status = {**capture, "length": len(capture["serialized"])}
        self.assertEqual(b._read_capture(status), data)
        status["eventCount"] += 1
        with self.assertRaisesRegex(RuntimeError, "integrity"):
            b._read_capture(status)

    def test_rate_limit_and_empty_response_pause_without_retry(self):
        for status, body, error in [(429, "rate limited", "429"), (200, "", "EMPTY_CAPTIONS")]:
            with self.subTest(status=status):
                capture = self.capture(status, body)
                self.assertIn(error, capture["error"])
                self.assertEqual(capture["paused"], 1)
                b = BrowserSession()
                b._open = lambda _id: {"status": "OK", "tracks": [{"lang": "en", "kind": "asr"}]}
                b._eval = lambda *_: capture
                with patch.object(b, "_close_page") as close, patch.object(b, "_open", wraps=b._open) as opened:
                    with self.assertRaises(Blocked):
                        fetch_transcript("nYA0yASgaZI", b)
                    self.assertEqual(opened.call_count, 1)
                    close.assert_called_once()


class SessionTests(unittest.TestCase):
    def test_cleanup_closes_only_owned_tabs(self):
        b = BrowserSession()
        b._tabs = {"101", "102"}
        b._page = "101"
        commands = []
        b._command = commands.append
        from unittest.mock import Mock
        b._mcp = Mock()
        client = b._mcp
        b.close()
        self.assertEqual(set(commands), {"tab close 101", "tab close 102"})
        client.close.assert_called_once()

    def test_truncated_output_is_rejected(self):
        b = BrowserSession()
        b._page = "101"
        b._command = lambda _: '✓ tab select 101\n{"theoResult":"unfinished'
        with self.assertRaisesRegex(RuntimeError, "truncated"):
            b._eval("() => 'anything'")

    def test_selects_edge_even_when_chrome_is_default(self):
        b = BrowserSession()
        commands = []
        b._list_browsers = lambda: (
            False,
            '✓ browser list\n* b1 "Chrome" — 4 tabs\n  b2 "Edge" — 2 tabs',
        )

        def fake_command(cmd):
            commands.append(cmd)
            if cmd.startswith("tab new "):
                return "✓ tab new — tab 205 in Edge"
            return "✓ browser use b2"

        b._command = fake_command
        with patch("browser_transcript._launch_edge") as launch:
            tab = b._new_tab("https://www.youtube.com/@theo/videos")
        self.assertEqual(tab, "205")
        launch.assert_not_called()
        self.assertEqual(
            commands,
            ["browser use b2", "tab new --browser b2 https://www.youtube.com/@theo/videos"],
        )

    def test_launches_edge_when_only_chrome_or_none_connected(self):
        b = BrowserSession()
        responses = iter([
            (True, "No browser is connected. Install the Browser MCP extension"),
            (False, '✓ browser list\n* b1 "Chrome" — 3 tabs'),
            (False, '✓ browser list\n* b1 "Chrome" — 3 tabs\n  b2 "Edge" — 1 tab'),
        ])
        b._list_browsers = lambda: next(responses)
        commands = []

        def fake_command(cmd):
            commands.append(cmd)
            return "✓ tab new — tab 301 in Edge" if cmd.startswith("tab new ") else "✓ browser use b2"

        b._command = fake_command
        with patch("browser_transcript._launch_edge") as launch, patch("browser_transcript.time.sleep"):
            tab = b._new_tab("https://www.youtube.com/@theo/videos")
        self.assertEqual(tab, "301")
        launch.assert_called_once()
        self.assertEqual(
            commands,
            ["browser use b2", "tab new --browser b2 https://www.youtube.com/@theo/videos"],
        )

    def test_edge_waiting_for_pairing_does_not_relaunch(self):
        b = BrowserSession()
        b._list_browsers = lambda: (
            False,
            '✓ browser list\n* b1 "Chrome" — 2 tabs\n  b2 "Edge" — waiting for Allow in its popup',
        )
        with patch("browser_transcript._launch_edge") as launch:
            with self.assertRaisesRegex(RuntimeError, "pairing"):
                b._ensure_edge()
        launch.assert_not_called()

    def test_single_browser_pairing_launches_edge_if_edge_not_running(self):
        b = BrowserSession()
        responses = iter([
            (True, "Click Allow in the Browser MCP extension's popup. The code is 1234"),
            (False, '✓ browser list\n  b1 "Chrome" — waiting for Allow in its popup\n* b2 "Edge" — 1 tab'),
        ])
        b._list_browsers = lambda: next(responses)
        b._command = lambda _: "✓ browser use b2"
        with (
            patch("browser_transcript._edge_process_running", return_value=False),
            patch("browser_transcript._launch_edge") as launch,
            patch("browser_transcript.time.sleep"),
        ):
            self.assertEqual(b._ensure_edge(), "b2")
        launch.assert_called_once()

    def test_edge_launch_timeout_raises(self):
        b = BrowserSession()
        b._list_browsers = lambda: (True, "No browser is connected.")
        with (
            patch("browser_transcript._launch_edge") as launch,
            patch("browser_transcript.EDGE_LAUNCH_TIMEOUT", 0),
            patch("browser_transcript.time.sleep"),
        ):
            with self.assertRaisesRegex(RuntimeError, "Timed out waiting for Microsoft Edge"):
                b._ensure_edge()
        launch.assert_called_once()

    def test_sanitize_mcp_error_extracts_reason_and_redacts_urls(self):
        raw = (
            "✗ step 1: tab new --browser b1 https://www.youtube.com/watch?v=abc&sig=secret — "
            "page.goto: Timeout 30000ms exceeded. at https://example.com/api?token=123\n"
            "Page: https://www.youtube.com/ — \"YouTube\""
        )
        cleaned = _sanitize_mcp_error(raw)
        self.assertIn("page.goto: Timeout 30000ms exceeded.", cleaned)
        self.assertIn("<url>", cleaned)
        self.assertNotIn("secret", cleaned)
        self.assertNotIn("token=123", cleaned)

    def test_wait_timeout_includes_stage_label(self):
        b = BrowserSession()
        b._eval = lambda *_: None
        with patch("browser_transcript.time.sleep"):
            with self.assertRaisesRegex(RuntimeError, "Timed out waiting for player state for abc \\(0s\\)"):
                b._wait("() => null", timeout=0, label="player state for abc")

    def test_new_tab_retries_once_on_timeout(self):
        b = BrowserSession()
        b._browser_id = "b1"
        calls = []

        def fake_command(cmd):
            calls.append(cmd)
            if len(calls) == 1:
                raise RuntimeError("Browser MCP command failed: tab (page.goto: Timeout 30000ms exceeded.)")
            if cmd == "tab close":
                return "✓ tab close"
            return "✓ tab new — tab 404 in Edge"

        b._command = fake_command
        with patch("browser_transcript.time.sleep"):
            tab = b._new_tab("https://www.youtube.com/@theo/videos")
        self.assertEqual(tab, "404")
        self.assertEqual(
            calls,
            [
                "tab new --browser b1 https://www.youtube.com/@theo/videos",
                "tab close",
                "tab new --browser b1 https://www.youtube.com/@theo/videos",
            ],
        )


if __name__ == "__main__":
    unittest.main()
