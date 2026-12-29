import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
import urllib.error
from unittest.mock import patch

from sandbox import Sandbox
from sandbox_worker import FILE_LIMIT, TAVILY_PLACEHOLDER, web_search
from tools import TOOLS, bind_tools, execute_tool


class SearchTests(unittest.TestCase):
    def test_placeholder_auth_returns_ten_bounded_results(self):
        rows = [{'title': str(i), 'url': f'https://example.com/{i}', 'content': 'x' * 2000, 'score': 1}
                for i in range(12)]
        with patch('sandbox_worker.urllib.request.urlopen') as fetch:
            fetch.return_value.__enter__.return_value.read.return_value = json.dumps({'results': rows}).encode()
            result = web_search('Python documentation')
        request = fetch.call_args.args[0]
        self.assertEqual(request.full_url, 'https://api.tavily.com/search')
        self.assertEqual(json.loads(request.data), {'query': 'Python documentation', 'max_results': 10, 'search_depth': 'basic'})
        self.assertIsNone(request.get_header('X-tavily-access-mode'))
        self.assertEqual(request.get_header('Authorization'), f'Bearer {TAVILY_PLACEHOLDER}')
        self.assertEqual(fetch.call_args.kwargs['timeout'], 15)
        self.assertEqual(len(result['results']), 10)
        self.assertTrue(all(len(row['content']) == 1000 for row in result['results']))
        self.assertEqual(set(result['results'][0]), {'title', 'url', 'content'})

    def test_key_is_only_sent_to_host_proxy_via_stdin(self):
        box = Sandbox('.')
        with patch.dict(os.environ, {'TAVILY_API_KEY': 'test-host-only-key'}), patch.object(box, '_cli') as cli:
            box._configure_tavily()
        args = cli.call_args.args
        self.assertEqual(cli.call_args.kwargs['stdin'], 'test-host-only-key')
        self.assertNotIn('test-host-only-key', args)
        self.assertNotIn('TAVILY_API_KEY', box.env)
        self.assertNotIn('test-host-only-key', box.worker)
        self.assertIn('--value-stdin', args)
        self.assertIn('--sandbox', args)
        self.assertIn(box.name, args)
        self.assertIn('api.tavily.com', args)
        self.assertIn(TAVILY_PLACEHOLDER, args)

    def test_missing_key_returns_error_without_network_request(self):
        box = Sandbox('.')
        box.ready = True
        with patch.dict(os.environ, {'TAVILY_API_KEY': ''}), patch.object(box, '_request') as request:
            self.assertIn('TAVILY_API_KEY', box.call('web_search', query='Python')['error'])
        request.assert_not_called()

    def test_empty_results_are_valid(self):
        with patch('sandbox_worker.urllib.request.urlopen') as fetch:
            fetch.return_value.__enter__.return_value.read.return_value = b'{"results":[]}'
            self.assertEqual(web_search('no results'), {'results': []})

    def test_rejects_oversized_or_malformed_responses(self):
        bodies = (b'x' * (FILE_LIMIT + 1), b'not json', b'[]', b'{}', b'{"results":"bad"}',
                  b'{"results":[{"title":1,"url":"https://example.com","content":"text"}]}')
        for body in bodies:
            with self.subTest(body_size=len(body)), patch('sandbox_worker.urllib.request.urlopen') as fetch:
                fetch.return_value.__enter__.return_value.read.return_value = body
                with self.assertRaises(ValueError):
                    web_search('query')
                fetch.return_value.__enter__.return_value.read.assert_called_once_with(FILE_LIMIT + 1)

    def test_http_errors_are_clear_and_not_retried(self):
        for code, message in ((429, 'rate limit reached'), (401, 'authentication failed'), (503, 'HTTP 503')):
            error = urllib.error.HTTPError('https://api.tavily.com/search', code, 'error', {}, io.BytesIO())
            with self.subTest(code=code), patch('sandbox_worker.urllib.request.urlopen', side_effect=error) as fetch:
                with self.assertRaisesRegex(ValueError, message):
                    web_search('query')
                fetch.assert_called_once()

    def test_query_validation_and_sandbox_dispatch(self):
        with patch.dict(TOOLS, {name: tool.copy() for name, tool in TOOLS.items()}), patch('sandbox.Sandbox') as box:
            bind_tools(box)
            for query in ('', '   ', 123):
                self.assertIn('error', json.loads(execute_tool('web_search', json.dumps({'query': query}))))
            box.call.assert_not_called()
            box.call.return_value = {'results': []}
            self.assertEqual(json.loads(execute_tool('web_search', '{"query":" Python "}')), {'results': []})
            box.call.assert_called_once_with('web_search', query='Python')

    def test_network_failures_become_tool_errors(self):
        with patch.dict(TOOLS['web_search'], {'handler': web_search}):
            for error in (TimeoutError('search timed out'), urllib.error.URLError('unavailable')):
                with patch('sandbox_worker.urllib.request.urlopen', side_effect=error) as fetch:
                    result = json.loads(execute_tool('web_search', '{"query":"Python"}'))
                    self.assertIn('error', result)
                    fetch.assert_called_once()


@unittest.skipUnless(
    os.getenv('HARNESS_TEST_SEARCH') == '1' and os.getenv('TAVILY_API_KEY'),
    'Set HARNESS_TEST_SEARCH=1 and TAVILY_API_KEY for a live Tavily search',
)
class LiveSearchTest(unittest.TestCase):
    def test_search_inside_sandbox(self):
        with tempfile.TemporaryDirectory() as directory:
            subprocess.run(['git', 'init', '-q', directory], check=True)
            box = Sandbox(directory)
            box.output = Path(directory) / '.agent-harness'
            with box, patch.dict(TOOLS, {name: tool.copy() for name, tool in TOOLS.items()}):
                bind_tools(box)
                result = json.loads(execute_tool('web_search', '{"query":"Python pathlib official documentation"}'))
                self.assertNotIn('error', result, result)
                self.assertGreater(len(result['results']), 0)
                self.assertLessEqual(len(result['results']), 10)
                self.assertTrue(all(len(row['content']) <= 1000 for row in result['results']))
