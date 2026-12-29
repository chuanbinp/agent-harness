import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from sandbox_worker import COMMAND_OUTPUT_LIMIT, _run_command, browser_execute, browser_help
from tools import TOOLS, bind_tools, execute_tool


class BrowserTests(unittest.TestCase):
    def test_help_lists_commands_and_explains_one_command(self):
        with patch('sandbox_worker._run_command', return_value={}) as run:
            browser_help('')
            self.assertEqual(run.call_args.args, (['/usr/local/bin/agent-browser', '--help'], 15))
            browser_help('click')
            self.assertEqual(run.call_args.args, (['/usr/local/bin/agent-browser', 'click', '--help'], 15))

    def test_browser_arguments_reach_runner_without_shell_parsing(self):
        args = ['fill', '@e1', 'hello; $(echo injected)']
        with patch('sandbox_worker._run_command', return_value={'exit_code': 0}) as run:
            browser_execute(args, 20)
        run.assert_called_once_with(['/usr/local/bin/agent-browser', *args], 20)

    def test_runner_preserves_shell_metacharacters(self):
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / 'injected'
            literal = f'$(touch {marker}); echo injected'
            result = _run_command([sys.executable, '-c', 'import sys; print(sys.argv[1])', literal], 5)
            self.assertEqual(result['stdout'].strip(), literal)
            self.assertFalse(marker.exists())

    def test_runner_bounds_output_and_stops_on_timeout(self):
        result = _run_command([sys.executable, '-c', 'print("x" * 20000)'], 5)
        self.assertEqual(len(result['stdout']), COMMAND_OUTPUT_LIMIT)
        self.assertTrue(result['stdout_truncated'])
        result = _run_command([sys.executable, '-c', 'import time; time.sleep(10)'], 1)
        self.assertTrue(result['timed_out'])

    def test_registry_validates_before_sandbox_execution(self):
        with patch.dict(TOOLS, {name: tool.copy() for name, tool in TOOLS.items()}):
            with patch('sandbox.Sandbox') as box:
                bind_tools(box)
                for arguments in (
                    {'args': 'open example.com', 'timeout_seconds': 5},
                    {'args': [], 'timeout_seconds': 5},
                    {'args': ['open'], 'timeout_seconds': 61},
                    {'args': [3], 'timeout_seconds': 5},
                ):
                    self.assertIn('error', json.loads(execute_tool('browser_execute', json.dumps(arguments))))
                box.call.assert_not_called()
                box.call.return_value = {'stdout': 'help'}
                self.assertEqual(json.loads(execute_tool('browser_help', '{"command":""}')), {'stdout': 'help'})
                box.call.assert_called_once_with('browser_help', command='')
