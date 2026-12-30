"""Open the sandbox dashboard in VS Code or the default browser."""

from contextlib import closing
import http.client
import json
import os
import re
import sys
import webbrowser


def open_dashboard(url):
    try:
        bridge = json.loads(os.environ.get("HARNESS_BROWSER_BRIDGE", "{}"))
        port, token = bridge["port"], bridge["token"]
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("Invalid bridge port")
        if not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{48}", token):
            raise ValueError("Invalid bridge token")
        with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=5)) as connection:
            connection.request("POST", "/", json.dumps({"url": url}), {
                "Authorization": f"Bearer {token}", "Content-Type": "application/json",
            })
            if connection.getresponse().status == 204:
                return
    except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException):
        pass

    try:
        if webbrowser.open_new_tab(url):
            return
    except (OSError, webbrowser.Error):
        pass
    print("Could not open a browser; use the dashboard URL above.", file=sys.stderr)
