import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from review import MAX_REVIEW_BYTES, Review, review_patch


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.patch = self.root / 'changes.patch'
        self.patch.write_text('diff --git a/app.py b/app.py\n-old\n+new\n')
        self.review = Review(verdict='issues_found', findings=['app.py: unexpected behavior'], summary='Fix the finding.')
        self.response = SimpleNamespace(status='completed', output_text=self.review.model_dump_json())
        self.client = Mock()
        self.client.responses.create.return_value = self.response

    def test_review_uses_no_tools_or_agent_history_and_returns_exact_patch(self):
        messages = [
            {'role': 'user', 'content': 'First task'},
            {'role': 'assistant', 'content': 'Previous review'},
            SimpleNamespace(type='function_call', arguments='tool arguments'),
            {'type': 'function_call_output', 'output': 'tool output'},
            {'role': 'user', 'content': 'Second task'},
        ]
        review, response, reviewed_patch = review_patch(self.client, 'test/model', messages, self.patch)
        request = self.client.responses.create.call_args.kwargs
        self.assertEqual(request['tools'], [])
        self.assertEqual(request['tool_choice'], 'none')
        self.assertFalse(request['store'])
        self.assertIn(json.dumps(Review.model_json_schema()), request['instructions'])
        data = json.loads(request['input'])
        self.assertEqual(data['tasks'], ['First task', 'Second task'])
        self.assertEqual(data['patch'], self.patch.read_text())
        self.assertEqual(review, self.review)
        self.assertIs(response, self.response)
        self.assertEqual(reviewed_patch, self.patch.read_bytes())
        self.assertIn(self.review.findings[0], (self.root / 'review.md').read_text())

    def test_content_notes_are_saved_without_blocking_verdict(self):
        self.response.output_text = Review(
            verdict='no_issues', findings=[], summary='No dangerous behavior introduced.',
            notes=['portfolio/index.html: Confirm the employment dates before publishing.'],
        ).model_dump_json()
        review, _, _ = review_patch(self.client, 'test/model', [], self.patch)
        self.assertEqual(review.verdict, 'no_issues')
        self.assertFalse(review.findings)
        self.assertIn(review.notes[0], (self.root / 'review.md').read_text())

    def test_empty_patch_skips_api_request(self):
        self.patch.write_text('')
        self.assertIsNone(review_patch(self.client, 'test/model', [], self.patch))
        self.client.responses.create.assert_not_called()
        self.assertFalse((self.root / 'review.md').exists())

    def test_large_patch_is_not_silently_truncated(self):
        self.patch.write_bytes(b'x' * (MAX_REVIEW_BYTES + 1))
        with self.assertRaises(ValueError):
            review_patch(self.client, 'test/model', [], self.patch)
        self.client.responses.create.assert_not_called()
        self.assertFalse((self.root / 'review.md').exists())

    def test_incomplete_or_empty_review_is_not_saved(self):
        for status, text in [('incomplete', self.response.output_text), ('completed', '')]:
            with self.subTest(status=status, text=text):
                self.response.status = status
                self.response.output_text = text
                with self.assertRaises(ValueError):
                    review_patch(self.client, 'test/model', [], self.patch)
                self.assertFalse((self.root / 'review.md').exists())

    def test_invalid_or_contradictory_reviews_are_rejected(self):
        invalid = [
            'Looks safe to me.',
            '{"verdict":"no_issues"}',
            '{"verdict":"no_issues","findings":["Unsafe operation"],"summary":"OK"}',
            '{"verdict":"issues_found","findings":[],"summary":"OK"}',
            '{"verdict":"no_issues","findings":[],"summary":"OK","apply":true}',
            '{"verdict":"issues_found","findings":[{"file":"app.py","issue":"Unsafe"}],"summary":"Fix"}',
        ]
        for text in invalid:
            with self.subTest(text=text):
                self.response.output_text = text
                with self.assertRaises(ValueError):
                    review_patch(self.client, 'test/model', [], self.patch)
                self.assertFalse((self.root / 'review.md').exists())
