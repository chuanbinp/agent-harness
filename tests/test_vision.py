"""Opt-in check that a real model reads an image returned by a sandbox tool."""

import json
import os
from pathlib import Path
import secrets
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from openai import OpenAI

from display import print_usage
from sandbox import Sandbox
from tools import TOOLS, bind_tools, execute_tool, tool_definitions


@unittest.skipUnless(
    os.getenv("HARNESS_TEST_VISION") == "1",
    "Set HARNESS_TEST_VISION=1 for a paid OpenRouter screenshot check",
)
class LiveVisionTest(unittest.TestCase):
    def test_model_reads_random_label_from_sandbox_screenshot(self):
        label = str(secrets.randbelow(900000) + 100000)
        page = (
            "data:text/html,<body style='margin:40px;background:white;"
            f"color:black;font:96px monospace'>{label}</body>"
        )
        arguments = json.dumps({"args": ["screenshot"], "timeout_seconds": 30})
        with TemporaryDirectory() as directory:
            subprocess.run(["git", "init", "-q", directory], check=True)
            box = Sandbox(directory)
            box.output = Path(directory) / ".agent-harness"
            with box, patch.dict(TOOLS, {name: tool.copy() for name, tool in TOOLS.items()}):
                bind_tools(box)
                box.call("browser_execute", args=["set", "viewport", "800", "300"], timeout_seconds=30)
                opened = box.call("browser_execute", args=["open", page], timeout_seconds=30)
                self.assertEqual(opened["exit_code"], 0, opened)
                image_result = execute_tool("browser_execute", arguments)
                self.assertIsInstance(image_result, list)
                # The random label reaches the model only through screenshot pixels.
                with OpenAI(
                    api_key=os.environ["OPENROUTER_API_KEY"],
                    base_url="https://openrouter.ai/api/v1", timeout=60, max_retries=0,
                ) as client:
                    response = client.responses.create(
                        model=os.environ["OPENROUTER_MODEL"],
                        input=[
                            {"role": "user", "content": "Read the six-digit number in the screenshot. Reply with only those six digits."},
                            {"type": "function_call", "call_id": "vision_check", "name": "browser_execute", "arguments": arguments},
                            {"type": "function_call_output", "call_id": "vision_check", "output": image_result},
                        ],
                        tools=tool_definitions(), tool_choice="none",
                        max_output_tokens=2000, store=False,
                    )
                print_usage(response)
                self.assertEqual(response.status, "completed")
                self.assertEqual(response.output_text.strip(), label)
