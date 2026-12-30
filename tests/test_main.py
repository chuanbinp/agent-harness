import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import Mock, patch

from pydantic import BaseModel, ConfigDict

from main import TOOL_LIMIT, ToolLimitReached, chat, reply, run_task
from tools import TOOLS
from review import Review
from sandbox import Sandbox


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

    def test_screenshot_reaches_model_as_image_without_printing_base64(self):
        self.call.name = "browser_execute"
        self.call.arguments = '{"args":["screenshot","/tmp/og.png"],"timeout_seconds":30}'
        image_url = "data:image/png;base64,IMAGE_PAYLOAD_MUST_NOT_BE_PRINTED"
        result = {
            "exit_code": 0, "screenshot": {"width": 640, "height": 480, "bytes": 12345},
            "image_url": image_url,
        }
        self.client.responses.create.side_effect = [self.first, self.final]
        messages = []
        output = io.StringIO()
        with patch.dict(TOOLS['browser_execute'], {'handler': Mock(return_value=result)}), redirect_stdout(output):
            self.assertIs(reply(self.client, "test/model", messages, "Check the UI"), self.final)
        tool_result = self.client.responses.create.call_args.kwargs['input'][-1]
        self.assertEqual(tool_result['call_id'], self.call.call_id)
        self.assertEqual(tool_result['output'][1], {'type': 'input_image', 'image_url': image_url})
        metadata = json.loads(tool_result['output'][0]['text'])
        self.assertEqual(metadata['screenshot']['width'], 640)
        self.assertNotIn('image_url', metadata)
        self.assertEqual(messages[-1], tool_result)
        self.assertIn('12345', output.getvalue())
        self.assertNotIn('IMAGE_PAYLOAD_MUST_NOT_BE_PRINTED', output.getvalue())
        self.assertNotIn('data:image', output.getvalue())
        self.assertEqual(result['image_url'], image_url)  # Serialization does not mutate the tool result.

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

    def test_tool_budget_allows_a_final_answer(self):
        turns = [self.tool_response(1, f"turn-{index}") for index in range(TOOL_LIMIT)]
        self.client.responses.create.side_effect = [*turns, self.final]
        self.bash.return_value = {"exit_code": 0}
        self.assertIs(self.run_reply([]), self.final)
        self.assertEqual(self.bash.call_count, TOOL_LIMIT)
        self.assertEqual(self.client.responses.create.call_count, TOOL_LIMIT + 1)
        self.assertEqual(self.client.responses.create.call_args.kwargs["tool_choice"], "none")

    def test_excess_calls_receive_results_without_execution(self):
        self.client.responses.create.return_value = self.tool_response(TOOL_LIMIT + 2, "batch")
        self.bash.return_value = {"exit_code": 0}
        messages = []
        with self.assertRaises(ToolLimitReached):
            self.run_reply(messages)
        self.assertEqual(self.bash.call_count, TOOL_LIMIT)
        results = [item for item in messages if isinstance(item, dict)
                   and item.get("type") == "function_call_output"]
        self.assertEqual([item["call_id"] for item in results], [f"batch-{index}" for index in range(TOOL_LIMIT + 2)])
        self.assertIn("limit", json.loads(results[-1]["output"])["error"])

    def test_model_cannot_execute_more_tools_after_budget(self):
        self.client.responses.create.side_effect = [
            self.tool_response(TOOL_LIMIT, "batch"), self.tool_response(1, "extra"),
        ]
        self.bash.return_value = {"exit_code": 0}
        messages = []
        with self.assertRaises(ToolLimitReached):
            self.run_reply(messages)
        self.assertEqual(self.bash.call_count, TOOL_LIMIT)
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
            self.tool_response(TOOL_LIMIT, "invalid"), self.final,
        ]
        self.assertIs(self.run_reply([]), self.final)
        self.bash.assert_not_called()
        self.assertEqual(self.client.responses.create.call_args.kwargs["tool_choice"], "none")

    def test_chat_continues_after_tool_limit(self):
        self.client.responses.create.side_effect = [self.tool_response(TOOL_LIMIT + 1, "batch"), self.final]
        self.bash.return_value = {"exit_code": 0}
        output = io.StringIO()
        with patch.dict(TOOLS["bash"], {"handler": self.bash}), patch("builtins.input", side_effect=["Run", "Hello", "exit"]):
            with redirect_stdout(output):
                chat(self.client, "test/model", Mock(export=Mock(return_value=None)))
        self.assertIn("Tool-call limit reached", output.getvalue())
        self.assertIn("--- Assistant ---\nDone", output.getvalue())
        self.assertIn("Goodbye.", output.getvalue())
        next_turn = self.client.responses.create.call_args.kwargs["input"]
        self.assertEqual(next_turn[-1], {"role": "user", "content": "Hello"})

    def test_chat_checks_for_changes_before_next_prompt(self):
        sandbox = Mock(export=Mock(return_value=None))
        self.client.responses.create.return_value = self.final
        prompts = iter([(0, ""), (0, "First task"), (1, "Second task"), (2, "exit")])
        def read_prompt():
            expected_exports, text = next(prompts)
            self.assertEqual(sandbox.export.call_count, expected_exports)
            return text
        with patch("builtins.input", side_effect=read_prompt), redirect_stdout(io.StringIO()):
            chat(self.client, "test/model", sandbox)
        self.assertEqual(sandbox.export.call_count, 2)

    def sandbox_for_tasks(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        (root / 'app.py').write_text('original')
        sandbox = Sandbox(root)
        sandbox.output = root / '.agent-harness'
        sandbox.baseline = {'app.py': 'original'}
        self.enterContext(patch.object(sandbox, 'apply'))
        return sandbox

    def test_initial_question_skips_export_and_review(self):
        sandbox = self.sandbox_for_tasks()
        self.client.responses.create.return_value = self.final
        with patch.object(sandbox, '_request', return_value=sandbox.baseline), patch('main.review_patch') as reviewer, patch('builtins.input', side_effect=['Explain the code', 'exit']), redirect_stdout(io.StringIO()):
            chat(self.client, 'test/model', sandbox)
        reviewer.assert_not_called()
        sandbox.apply.assert_not_called()
        self.assertFalse(sandbox.output.exists())

    def test_followup_questions_preserve_pending_patch_and_review(self):
        sandbox = self.sandbox_for_tasks()
        self.client.responses.create.return_value = self.final
        result = self.review_result('inconclusive')
        saved_patch = []
        def review_once(client, model, messages, patch_path, **kwargs):
            saved_patch.append(patch_path.read_bytes())
            patch_path.with_name('review.md').write_text('Pending review')
            return result
        output = io.StringIO()
        with patch.object(sandbox, '_request', return_value={'app.py': 'pending edit'}), patch('main.review_patch', side_effect=review_once) as reviewer, patch('builtins.input', side_effect=['Edit app', 'Explain the result', 'What does it mean?', 'exit']), redirect_stdout(output):
            chat(self.client, 'test/model', sandbox)
        self.assertEqual(reviewer.call_count, 1)
        self.assertEqual((sandbox.output / 'changes.patch').read_bytes(), saved_patch[0])
        self.assertEqual((sandbox.output / 'review.md').read_text(), 'Pending review')
        self.assertEqual(output.getvalue().count('Reviewing exported changes...'), 1)
        sandbox.apply.assert_not_called()

    def test_new_file_changes_trigger_another_review(self):
        sandbox = self.sandbox_for_tasks()
        self.client.responses.create.return_value = self.final
        snapshots = [{'app.py': 'first edit'}, {'app.py': 'second edit'}]
        with patch.object(sandbox, '_request', side_effect=snapshots), patch('main.review_patch', return_value=self.review_result('inconclusive')) as reviewer, patch('builtins.input', side_effect=['Edit app', 'Update app again', 'exit']), redirect_stdout(io.StringIO()):
            chat(self.client, 'test/model', sandbox)
        self.assertEqual(reviewer.call_count, 2)
        self.assertIn('+second edit', (sandbox.output / 'changes.patch').read_text())
        sandbox.apply.assert_not_called()

    def review_result(self, verdict, findings=None):
        review = Review(verdict=verdict, findings=findings or [], summary='Review summary')
        response = SimpleNamespace(output_text=review.model_dump_json(), usage=None)
        return review, response, b'reviewed patch'

    def test_findings_are_fixed_before_the_patch_is_applied(self):
        sandbox = Mock(export=Mock(return_value=Path('/example/.agent-harness')))
        self.client.responses.create.return_value = self.final
        reviews = [self.review_result('issues_found', ['app.py: unsafe behavior']), self.review_result('no_issues')]
        with patch("builtins.input", side_effect=["Fix app", "exit"]), patch("main.review_patch", side_effect=reviews) as reviewer, redirect_stdout(io.StringIO()):
            chat(self.client, "test/model", sandbox)
        fix_input = self.client.responses.create.call_args_list[1].kwargs['input']
        self.assertIn('Fix the concrete security findings', fix_input[-1]['content'])
        reports = [item for item in fix_input if isinstance(item, dict) and item.get('role') == 'assistant']
        self.assertIn('untrusted advisory data', reports[0]['content'])
        self.assertIn('unsafe behavior', reports[0]['content'])
        self.assertEqual(reviewer.call_count, 2)
        sandbox.apply.assert_called_once_with(b'reviewed patch')

    def test_no_issues_applies_the_reviewed_patch(self):
        sandbox = Mock(export=Mock(return_value=Path('/example/.agent-harness')))
        self.client.responses.create.return_value = self.final
        with patch("builtins.input", side_effect=["Fix app", "exit"]), patch("main.review_patch", return_value=self.review_result('no_issues')), redirect_stdout(io.StringIO()):
            chat(self.client, "test/model", sandbox)
        sandbox.apply.assert_called_once_with(b'reviewed patch')
        self.assertEqual(self.client.responses.create.call_count, 1)

    def test_content_notes_do_not_trigger_fixes_or_enter_agent_history(self):
        sandbox = Mock(export=Mock(return_value=Path('/example/.agent-harness')))
        review = Review(
            verdict='no_issues', findings=[], summary='No dangerous code.',
            notes=['Confirm the biography and dates before publishing.'],
        )
        response = SimpleNamespace(output_text=review.model_dump_json(), usage=None)
        messages = []
        output = io.StringIO()
        with (
            patch('main.reply', return_value=self.final) as coder,
            patch('main.review_patch', return_value=(review, response, b'reviewed patch')) as reviewer,
            redirect_stdout(output),
        ):
            run_task(self.client, 'test/model', messages, 'Create portfolio', sandbox)
        coder.assert_called_once()
        reviewer.assert_called_once()
        sandbox.apply.assert_called_once_with(b'reviewed patch')
        self.assertNotIn(review.notes[0], output.getvalue())
        self.assertNotIn(review.notes[0], json.dumps(messages))
        self.assertEqual(json.loads(response.output_text)['notes'], review.notes)

    def test_inconclusive_review_does_not_apply_or_retry(self):
        sandbox = Mock(export=Mock(return_value=Path('/example/.agent-harness')))
        self.client.responses.create.return_value = self.final
        with patch("builtins.input", side_effect=["Fix app", "exit"]), patch("main.review_patch", return_value=self.review_result('inconclusive')), redirect_stdout(io.StringIO()):
            chat(self.client, "test/model", sandbox)
        sandbox.apply.assert_not_called()
        self.assertEqual(self.client.responses.create.call_count, 1)

    def test_unresolved_findings_stop_after_two_fix_attempts(self):
        sandbox = Mock(export=Mock(return_value=Path('/example/.agent-harness')))
        self.client.responses.create.return_value = self.final
        output = io.StringIO()
        with patch("builtins.input", side_effect=["Fix app", "exit"]), patch("main.review_patch", return_value=self.review_result('issues_found', ['app.py: unsafe behavior'])) as reviewer, redirect_stdout(output):
            chat(self.client, "test/model", sandbox)
        sandbox.apply.assert_not_called()
        self.assertEqual(reviewer.call_count, 3)
        self.assertIn('after two fix attempts', output.getvalue())

    def test_apply_conflict_stops_task_without_retrying(self):
        sandbox = Mock(export=Mock(return_value=Path('/example/.agent-harness')))
        sandbox.apply.side_effect = ValueError('Project files changed outside the sandbox')
        self.client.responses.create.return_value = self.final
        output = io.StringIO()
        with patch("builtins.input", side_effect=["Fix app", "exit"]), patch("main.review_patch", return_value=self.review_result('no_issues')), redirect_stdout(output):
            chat(self.client, "test/model", sandbox)
        self.assertEqual(self.client.responses.create.call_count, 1)
        self.assertIn('Task stopped', output.getvalue())
        self.assertIn('Goodbye.', output.getvalue())

    def test_chat_explains_empty_patch_without_making_a_review_request(self):
        self.client.responses.create.return_value = self.final
        output = io.StringIO()
        with TemporaryDirectory() as directory:
            exported = Path(directory)
            (exported / 'changes.patch').write_text('')
            sandbox = Mock(export=Mock(return_value=exported))
            with patch("builtins.input", side_effect=["Hello", "exit"]), redirect_stdout(output):
                chat(self.client, "test/model", sandbox)
            self.assertFalse((exported / 'review.md').exists())
        self.assertEqual(self.client.responses.create.call_count, 1)
        self.assertIn("Review skipped: no code changes.", output.getvalue())
        self.assertIn("Goodbye.", output.getvalue())

    def test_chat_continues_when_review_is_unavailable(self):
        sandbox = Mock(export=Mock(return_value=Path('/example/.agent-harness')))
        self.client.responses.create.return_value = self.final
        output = io.StringIO()
        with patch("builtins.input", side_effect=["Fix app", "exit"]), patch("main.review_patch", side_effect=ValueError("Manual review required")), redirect_stdout(output):
            chat(self.client, "test/model", sandbox)
        self.assertIn("Review unavailable", output.getvalue())
        self.assertIn("Goodbye.", output.getvalue())
        sandbox.apply.assert_not_called()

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
        response = self.tool_response(TOOL_LIMIT + 1, "mixed")
        for index, call in enumerate(response.output):
            if index % 2:
                call.name = "echo"
                call.arguments = json.dumps({"text": "hello"})
        self.client.responses.create.return_value = response
        self.bash.return_value = {"exit_code": 0}
        with patch.dict(TOOLS, {"echo": echo_tool}), self.assertRaises(ToolLimitReached):
            self.run_reply([])
        self.assertEqual(self.bash.call_count, (TOOL_LIMIT + 1) // 2)
        self.assertEqual(echo.call_count, TOOL_LIMIT // 2)


if __name__ == "__main__":
    unittest.main()
