"""Dashboard opening stays optional and never blocks sandbox work on failure."""

from contextlib import ExitStack, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch
from zipfile import ZipFile
import xml.etree.ElementTree as ET

from browser.vscode import install as vscode_install
from sandbox import Sandbox
import viewer

URL = "http://127.0.0.1:49152"
BRIDGE = json.dumps({"port": 41000, "token": "a" * 48})


class ViewerTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.dict(os.environ, {"HARNESS_BROWSER_BRIDGE": BRIDGE}))
        self.connection = self.stack.enter_context(patch("viewer.http.client.HTTPConnection"))
        self.connection.return_value.getresponse.return_value.status = 204
        self.browser = self.stack.enter_context(patch("viewer.webbrowser.open_new_tab", return_value=True))

    def test_bridge_opens_tab_without_default_browser_or_proxy(self):
        viewer.open_dashboard(URL)
        self.connection.assert_called_once_with("127.0.0.1", 41000, timeout=5)
        request = self.connection.return_value.request.call_args
        self.assertEqual(request.args[:2], ("POST", "/"))
        self.assertEqual(json.loads(request.args[2]), {"url": URL})
        self.assertEqual(request.args[3]["Authorization"], "Bearer " + "a" * 48)
        self.connection.return_value.close.assert_called_once()
        self.browser.assert_not_called()

    def test_missing_or_malformed_bridge_uses_default_browser(self):
        for value in ("", "{}", "[]", "null", "not JSON", '{"port":true,"token":"x"}',
                      json.dumps({"port": 41000, "token": "bad\\r\\nheader"}),
                      json.dumps({"port": 65536, "token": "a" * 48})):
            with self.subTest(value=value), patch.dict(os.environ, {"HARNESS_BROWSER_BRIDGE": value}):
                viewer.open_dashboard(URL)
        self.connection.assert_not_called()
        self.assertEqual(self.browser.call_count, 8)

    def test_stale_bridge_or_unsupported_editor_falls_back(self):
        self.connection.side_effect = OSError("Connection refused")
        viewer.open_dashboard(URL)
        self.connection.side_effect = None
        self.connection.return_value.getresponse.return_value.status = 503
        viewer.open_dashboard(URL)
        self.assertEqual(self.browser.call_count, 2)

    def test_browser_failure_keeps_chat_available(self):
        self.connection.side_effect = TimeoutError()
        self.browser.side_effect = viewer.webbrowser.Error("No browser")
        with redirect_stderr(io.StringIO()) as output:
            viewer.open_dashboard(URL)
        self.assertIn("dashboard URL", output.getvalue())

    def test_bridge_credentials_stay_on_host(self):
        self.assertNotIn("HARNESS_BROWSER_BRIDGE", Sandbox(".").env)

    def test_opening_waits_until_workspace_is_loaded(self):
        box = Sandbox(".")
        box.dashboard_url = URL
        def opened(url):
            self.assertEqual(url, URL)
            self.assertTrue(box.ready)
            load.assert_called_once_with("load", {"files": {}})
        with ExitStack() as stack:
            stack.enter_context(patch("sandbox.project_snapshot", return_value={}))
            for method in ("_browser_image", "_cli", "_verify", "_configure_tavily",
                           "_configure_network", "_verify_private_network", "_start_browser"):
                stack.enter_context(patch.object(box, method))
            load = stack.enter_context(patch.object(box, "_request"))
            launch = stack.enter_context(patch("sandbox.open_dashboard", side_effect=opened))
            self.assertIs(box.__enter__(), box)
            launch.assert_called_once_with(URL)


class InstallTests(unittest.TestCase):
    def test_installer_builds_valid_vsix_and_removes_temporary_file(self):
        archives = []
        def install(command, **kwargs):
            self.assertEqual(command[:2], ["/bin/code", "--install-extension"])
            self.assertEqual(command[-1], "--force")
            archives.append(Path(command[2]))
            with ZipFile(command[2]) as bundle:
                ET.fromstring(bundle.read("extension.vsixmanifest"))
                ET.fromstring(bundle.read("[Content_Types].xml"))
                package = json.loads(bundle.read("extension/package.json"))
                self.assertEqual(f"{package['publisher']}.{package['name']}", "agent-harness.browser")
                self.assertIn("HARNESS_BROWSER_BRIDGE", bundle.read("extension/extension.js").decode())
        with patch("browser.vscode.install.shutil.which", return_value="/bin/code"), patch("browser.vscode.install.subprocess.run", side_effect=install), redirect_stdout(io.StringIO()):
            vscode_install.main()
        self.assertFalse(archives[0].exists())

    def test_missing_cli_has_actionable_message(self):
        with patch("browser.vscode.install.shutil.which", return_value=None):
            with self.assertRaisesRegex(SystemExit, "PATH"):
                vscode_install.main()
