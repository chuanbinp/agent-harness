import io
import json
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import Mock, patch

from pydantic import BaseModel, ConfigDict

from main import ToolLimitReached, chat, reply
from tools import TOOLS


class EchoArgs(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    text: str


class ToolCallingTests(unittest.TestCase):
    def setUp(self):
        self.client = Mock()
        self.bash = Mock()
        self.final = SimpleNamespace(output=[], output_text="Done", usage=None)
        self.call = SimpleNamespace(
            type="function_call", name="bash", call_id="call_1",
            arguments=json.dumps({"command": "printf hello", "timeout_seconds": 5}),
        )
        self.first = SimpleNamespace(output=[self.call], usage=None)

    def run_reply(self, messages):
        with patch.dict(TOOLS["bash"], {"handler": self.bash}), redirect_stdout(io.StringIO()):
            return reply(self.client, "test/model", messages, "Print hello")

    def tool_response(self, count, prefix):
        calls = [SimpleNamespace(
            type="function_call", name="bash", call_id=f"{prefix}-{index}",
            arguments=self.call.arguments,
        ) for index in range(count)]
        return SimpleNamespace(output=calls, usage=None)

    def test_result_returns_to_model_with_matching_call_id(self):
        self.client.responses.create.side_effect = [self.first, self.final]
        self.bash.return_value = {"exit_code": 0, "stdout": "hello"}
        messages = []
        self.assertIs(self.run_reply(messages), self.final)
        self.bash.assert_called_once_with(command="printf hello", timeout_seconds=5)
        requests = self.client.responses.create.call_args_list
        self.assertEqual(len(requests[0].kwargs["input"]), 1)
        result = requests[1].kwargs["input"][-1]
        self.assertEqual(result["call_id"], "call_1")
        self.assertEqual(json.loads(result["output"])["stdout"], "hello")
        self.assertTrue(all(request.kwargs["tools"][0]["name"] == "bash" for request in requests))

    def test_bad_arguments_never_execute(self):
        self.call.arguments = "{"
        self.client.responses.create.side_effect = [self.first, self.final]
        self.run_reply([])
        self.bash.assert_not_called()
        result = self.client.responses.create.call_args.kwargs["input"][-1]
        self.assertIn("error", json.loads(result["output"]))

    def test_failed_command_is_returned_without_replaying_it(self):
        self.client.responses.create.side_effect = [self.first, self.final]
        self.bash.return_value = {"exit_code": 1, "stderr": "Command failed"}
        self.run_reply([])
        self.bash.assert_called_once()
        result = self.client.responses.create.call_args.kwargs["input"][-1]
        self.assertEqual(json.loads(result["output"])["exit_code"], 1)

    def test_twenty_calls_allow_a_final_answer(self):
        turns = [self.tool_response(1, f"turn-{index}") for index in range(20)]
        self.client.responses.create.side_effect = [*turns, self.final]
        self.bash.return_value = {"exit_code": 0}
        self.assertIs(self.run_reply([]), self.final)
        self.assertEqual(self.bash.call_count, 20)
        self.assertEqual(self.client.responses.create.call_count, 21)
        self.assertEqual(self.client.responses.create.call_args.kwargs["tool_choice"], "none")

    def test_excess_calls_receive_results_without_execution(self):
        self.client.responses.create.return_value = self.tool_response(22, "batch")
        self.bash.return_value = {"exit_code": 0}
        messages = []
        with self.assertRaises(ToolLimitReached):
            self.run_reply(messages)
        self.assertEqual(self.bash.call_count, 20)
        results = [item for item in messages if isinstance(item, dict)
                   and item.get("type") == "function_call_output"]
        self.assertEqual([item["call_id"] for item in results], [f"batch-{index}" for index in range(22)])
        self.assertIn("limit", json.loads(results[-1]["output"])["error"])

    def test_model_cannot_execute_more_tools_after_budget(self):
        self.client.responses.create.side_effect = [
            self.tool_response(20, "batch"), self.tool_response(1, "extra"),
        ]
        self.bash.return_value = {"exit_code": 0}
        messages = []
        with self.assertRaises(ToolLimitReached):
            self.run_reply(messages)
        self.assertEqual(self.bash.call_count, 20)
        self.assertEqual(messages[-1]["call_id"], "extra-0")
        self.assertIn("limit", json.loads(messages[-1]["output"])["error"])

    def test_pydantic_rejects_invalid_args_before_execution(self):
        invalid_args = [
            {"command": "echo hello", "timeout_seconds": "5"},
            {"command": "echo hello", "timeout_seconds": True},
            {"command": "echo hello", "timeout_seconds": 61},
            {"command": "", "timeout_seconds": 5},
            {"command": "echo hello", "timeout_seconds": 5, "extra": True},
        ]
        for arguments in invalid_args:
            with self.subTest(arguments=arguments):
                self.call.arguments = json.dumps(arguments)
                self.client.responses.create.side_effect = [self.first, self.final]
                self.run_reply([])
                self.bash.assert_not_called()

    def test_invalid_requests_also_consume_budget(self):
        self.call.arguments = "{"
        self.client.responses.create.side_effect = [
            self.tool_response(20, "invalid"), self.final,
        ]
        self.assertIs(self.run_reply([]), self.final)
        self.bash.assert_not_called()
        self.assertEqual(self.client.responses.create.call_args.kwargs["tool_choice"], "none")

    def test_chat_continues_after_tool_limit(self):
        self.client.responses.create.side_effect = [self.tool_response(21, "batch"), self.final]
        self.bash.return_value = {"exit_code": 0}
        output = io.StringIO()
        with patch.dict(TOOLS["bash"], {"handler": self.bash}), patch("builtins.input", side_effect=["Run", "Hello", "exit"]):
            with redirect_stdout(output):
                chat(self.client, "test/model")
        self.assertIn("Tool-call limit reached", output.getvalue())
        self.assertIn("--- Assistant ---\nDone", output.getvalue())
        self.assertIn("Goodbye.", output.getvalue())
        next_turn = self.client.responses.create.call_args.kwargs["input"]
        self.assertEqual(next_turn[-1], {"role": "user", "content": "Hello"})

    def test_new_tool_is_advertised_validated_and_dispatched(self):
        echo = Mock(return_value={"echo": "hello"})
        echo_tool = {"description": "Echo text.", "args_model": EchoArgs, "handler": echo}
        expected_tools = set(TOOLS) | {"echo"}
        echo_call = SimpleNamespace(
            type="function_call", name="echo", call_id="echo_1",
            arguments=json.dumps({"text": "hello"}),
        )
        self.first.output.append(echo_call)
        self.client.responses.create.side_effect = [self.first, self.final]
        self.bash.return_value = {"exit_code": 0}
        with patch.dict(TOOLS, {"echo": echo_tool}):
            self.run_reply([])
        echo.assert_called_once_with(text="hello")
        self.bash.assert_called_once()
        request = self.client.responses.create.call_args.kwargs
        self.assertEqual({tool["name"] for tool in request["tools"]}, expected_tools)
        result = request["input"][-1]
        self.assertEqual(result["call_id"], "echo_1")
        self.assertEqual(json.loads(result["output"]), {"echo": "hello"})

    def test_unknown_tool_returns_an_error(self):
        self.call.name = "missing"
        self.client.responses.create.side_effect = [self.first, self.final]
        self.run_reply([])
        self.bash.assert_not_called()
        result = self.client.responses.create.call_args.kwargs["input"][-1]
        self.assertIn("Unknown tool", json.loads(result["output"])["error"])

    def test_tool_execution_errors_return_to_model(self):
        self.bash.side_effect = OSError("Could not start command")
        self.client.responses.create.side_effect = [self.first, self.final]
        self.assertIs(self.run_reply([]), self.final)
        result = self.client.responses.create.call_args.kwargs["input"][-1]
        self.assertEqual(json.loads(result["output"])["error"], "Could not start command")

    def test_budget_is_shared_across_tools(self):
        echo = Mock(return_value={"echo": "hello"})
        echo_tool = {"description": "Echo text.", "args_model": EchoArgs, "handler": echo}
        response = self.tool_response(21, "mixed")
        for index, call in enumerate(response.output):
            if index % 2:
                call.name = "echo"
                call.arguments = json.dumps({"text": "hello"})
        self.client.responses.create.return_value = response
        self.bash.return_value = {"exit_code": 0}
        with patch.dict(TOOLS, {"echo": echo_tool}), self.assertRaises(ToolLimitReached):
            self.run_reply([])
        self.assertEqual(self.bash.call_count, 10)
        self.assertEqual(echo.call_count, 10)


if __name__ == "__main__":
    unittest.main()
