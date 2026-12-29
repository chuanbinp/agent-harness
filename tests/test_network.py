import json
import unittest
from unittest.mock import patch

from sandbox import Sandbox, SandboxError
from sandbox_worker import PRIVATE_HTTP_TARGETS, PRIVATE_TCP_TARGETS, probe_private_network


def successful_probes():
    return {**{f'http:{target}': True for target in PRIVATE_HTTP_TARGETS},
            **{f'tcp:{target}': True for target in PRIVATE_TCP_TARGETS}}


def deny_logs():
    targets = [(target, 'forward') for target in PRIVATE_HTTP_TARGETS]
    targets += [(target, 'transparent') for target in PRIVATE_TCP_TARGETS]
    return {'blocked': [{'host': target, 'proxy_type': kind, 'reason': 'Denied by local rule'}
                        for target, kind in targets]}


class PrivateNetworkTests(unittest.TestCase):
    def test_worker_requires_explicit_http_denial(self):
        with (
            patch('sandbox_worker.urllib.request.getproxies', return_value={'http': 'http://proxy:3128'}),
            patch('sandbox_worker.http.client.HTTPConnection') as connection,
            patch('sandbox_worker.socket.create_connection', side_effect=OSError),
        ):
            connection.return_value.getresponse.return_value.status = 403
            self.assertTrue(all(probe_private_network().values()))
            connection.return_value.getresponse.side_effect = OSError('timeout')
            checks = probe_private_network()
        self.assertFalse(checks[f'http:{PRIVATE_HTTP_TARGETS[0]}'])

    def test_worker_rejects_successful_connections_and_missing_proxy(self):
        with (
            patch('sandbox_worker.urllib.request.getproxies', return_value={'http': 'http://proxy:3128'}),
            patch('sandbox_worker.http.client.HTTPConnection') as connection,
            patch('sandbox_worker.socket.create_connection') as connect,
        ):
            connect.return_value.__enter__.return_value.recv.return_value = b'HTTP/1.1 200 OK\r\n'
            connection.return_value.getresponse.return_value.status = 200
            self.assertFalse(any(probe_private_network().values()))
        with patch('sandbox_worker.urllib.request.getproxies', return_value={}):
            with self.assertRaisesRegex(ValueError, 'proxy is missing'):
                probe_private_network()

    def test_transparent_proxy_must_reject_request_and_log_denial(self):
        with (
            patch('sandbox_worker.urllib.request.getproxies', return_value={'http': 'http://proxy:3128'}),
            patch('sandbox_worker.http.client.HTTPConnection') as connection,
            patch('sandbox_worker.socket.create_connection') as connect,
        ):
            connection.return_value.getresponse.return_value.status = 403
            connect.return_value.__enter__.return_value.recv.return_value = b''
            self.assertTrue(all(probe_private_network().values()))
            connect.side_effect = TimeoutError
            self.assertFalse(probe_private_network()[f'tcp:{PRIVATE_TCP_TARGETS[0]}'])
        logs = deny_logs()
        logs['blocked'] = [row for row in logs['blocked'] if row['proxy_type'] == 'forward']
        box = Sandbox('.')
        with (
            patch.object(box, '_request', return_value=successful_probes()),
            patch.object(box, '_cli', side_effect=['{"allowed":false}'] * 3 + [json.dumps(logs)]),
        ):
            with self.assertRaisesRegex(SandboxError, 'matching deny logs'):
                box._verify_private_network()

    def test_host_requires_complete_results_and_matching_deny_logs(self):
        box = Sandbox('.')
        with (
            patch.object(box, '_request', return_value=successful_probes()),
            patch.object(box, '_cli', side_effect=['{"allowed":false}'] * 3 + [json.dumps(deny_logs())]),
        ):
            box._verify_private_network()
        for result in ({}, {**successful_probes(), f'tcp:{PRIVATE_TCP_TARGETS[0]}': False}):
            with patch.object(box, '_request', return_value=result), patch.object(box, '_cli', return_value='{"allowed":false}'):
                with self.assertRaisesRegex(SandboxError, 'probes failed'):
                    box._verify_private_network()
        with (
            patch.object(box, '_request', return_value=successful_probes()),
            patch.object(box, '_cli', side_effect=['{"allowed":false}'] * 3 + ['{"blocked":[]}']),
        ):
            with self.assertRaisesRegex(SandboxError, 'matching deny logs'):
                box._verify_private_network()

    def test_probe_failure_stops_startup_before_project_load(self):
        box = Sandbox('.')
        with (
            patch('sandbox.IMAGE_FILE') as image,
            patch('sandbox.project_snapshot', return_value={}),
            patch.object(box, '_cli', return_value='{"allowed":false}'),
            patch.object(box, '_verify'),
            patch.object(box, '_verify_private_network', side_effect=SandboxError('Probe failed')),
            patch.object(box, '_request') as request,
            patch.object(box, 'close') as close,
        ):
            image.read_text.return_value = 'sha256:' + 'a' * 64
            with self.assertRaisesRegex(SandboxError, 'Probe failed'):
                box.__enter__()
        request.assert_not_called()
        close.assert_called_once()
        self.assertFalse(box.ready)
