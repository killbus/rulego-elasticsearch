import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from plugin_contract import read_release, runtime_ref, verify_runtime, verify_sidecar
from e2e_elasticsearch import (
    borrower_chain, capture_diagnostics, delete_borrower, invocation_summary, invoke,
    read_borrower, request,
    wait_container_address,
)


class PluginContractTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.plugin = self.root / 'candidate.so'
        self.plugin.write_bytes(b'candidate plugin fixture')
        self.legacy = {
            'abi_id': 'abi-' + '0' * 64, 'lock_digest': 'sha256:' + '4' * 64,
            'packaging_revision': '5' * 40,
            'sdk': 'ghcr.io/killbus/rulego-plugin-sdk@sha256:' + '6' * 64,
            'runtime': 'ghcr.io/killbus/rulego-server@sha256:' + '7' * 64,
        }
        self.current = copy.deepcopy(self.legacy)
        self.current['runtime'] = {
            host: 'ghcr.io/killbus/rulego-server@sha256:' + value * 64
            for host, value in [('plugin', '1'), ('ai-plugin', '2'), ('all-plugin', '3')]
        }
        self.current['recipe_id'] = 'recipe-' + 'a' * 64
        self.manifest = json.dumps({
            'abi_id': self.current['abi_id'],
            'abi': {'rulego_server': {'release_version': 'v1.1.0'},
                    'go': {'targets': [{'platform': 'linux/amd64', 'goarch': 'amd64'}]}},
        }).encode()
        self.current['abi_manifest_digest'] = 'sha256:' + hashlib.sha256(self.manifest).hexdigest()

    def load(self, release):
        path = self.root / 'host.json'
        path.write_text(json.dumps(release))
        return read_release(path)

    def sidecar(self, current):
        field = 'abi_manifest_digest' if current else 'lock_digest'
        release = self.current if current else self.legacy
        return {
            'abi_id': release['abi_id'], field: release[field],
            'platform': 'linux/amd64',
            'plugin_sha256': hashlib.sha256(self.plugin.read_bytes()).hexdigest(),
        }

    def write_sidecar(self, sidecar):
        Path(str(self.plugin) + '.abi.json').write_text(json.dumps(sidecar))

    def test_legacy_remains_usable(self):
        release = self.load(self.legacy)
        self.assertEqual(runtime_ref(release), release['runtime'])
        self.write_sidecar(self.sidecar(False))
        verify_sidecar(self.plugin, release, 'linux/amd64')

    def test_current_selects_plugin_and_verifies_manifest_without_lock_sidecar(self):
        release = self.load(self.current)
        self.assertEqual(runtime_ref(release), release['runtime']['plugin'])
        self.assertNotEqual(runtime_ref(release), release['runtime']['all-plugin'])
        sidecar = self.sidecar(True)
        self.assertNotIn('lock_digest', sidecar)
        self.write_sidecar(sidecar)
        verify_sidecar(self.plugin, release, 'linux/amd64')

    def test_current_cannot_fall_back_to_legacy_sidecar(self):
        self.write_sidecar(self.sidecar(False))
        with self.assertRaisesRegex(ValueError, 'abi_manifest_digest'):
            verify_sidecar(self.plugin, self.current)

    def test_incomplete_or_mixed_host_records_are_rejected(self):
        for key in ('abi_manifest_digest', 'recipe_id', 'packaging_revision', 'lock_digest'):
            with self.subTest(key=key):
                release = copy.deepcopy(self.current)
                del release[key]
                with self.assertRaises(ValueError):
                    self.load(release)
        for host in ('plugin', 'ai-plugin', 'all-plugin'):
            with self.subTest(host=host):
                release = copy.deepcopy(self.current)
                release['runtime'][host] = 'ghcr.io/killbus/rulego-server:latest'
                with self.assertRaises(ValueError):
                    self.load(release)
        release = copy.deepcopy(self.current)
        release['runtime'] = self.legacy['runtime']
        with self.assertRaisesRegex(ValueError, 'select runtime by host'):
            self.load(release)

    def test_wrong_bytes_identity_and_architecture_are_rejected(self):
        for field, bad in [('plugin_sha256', '0' * 64), ('abi_id', 'abi-' + 'f' * 64),
                           ('abi_manifest_digest', self.current['lock_digest']),
                           ('platform', 'linux/arm64')]:
            with self.subTest(field=field):
                sidecar = self.sidecar(True)
                sidecar[field] = bad
                self.write_sidecar(sidecar)
                with self.assertRaises(ValueError):
                    verify_sidecar(self.plugin, self.current, 'linux/amd64')

    def inspection(self):
        return {'Os': 'linux', 'Architecture': 'amd64', 'Config': {'Labels': {
            'io.rulego.server.release': 'v1.1.0', 'io.rulego.image.variant': 'plugin-runtime',
            'io.rulego.host': 'plugin', 'io.rulego.host.tags': '',
            'io.rulego.abi.id': self.current['abi_id'],
            'io.rulego.abi.manifest.digest': self.current['abi_manifest_digest'],
            'io.rulego.recipe.id': self.current['recipe_id'],
            'io.rulego.abi.platform': 'linux/amd64',
        }}}

    def test_actual_runtime_manifest_and_host_are_required(self):
        verify_runtime(self.current, self.inspection(), 'linux/amd64', 'v1.1.0', self.manifest)
        for manifest in (None, self.manifest + b'\n'):
            with self.subTest(manifest=manifest), self.assertRaises(ValueError):
                verify_runtime(self.current, self.inspection(), 'linux/amd64', 'v1.1.0', manifest)
        inspection = self.inspection()
        inspection['Config']['Labels']['io.rulego.host'] = 'all-plugin'
        with self.assertRaisesRegex(ValueError, 'io.rulego.host'):
            verify_runtime(self.current, inspection, 'linux/amd64', 'v1.1.0', self.manifest)


class BorrowerLifecycleTests(unittest.TestCase):
    def test_plain_text_errors_preserve_status_without_body(self):
        connection = MagicMock()
        response = connection.getresponse.return_value
        response.status = 404
        response.read.return_value = b'rule not found: private response detail'
        with patch('e2e_elasticsearch.http.client.HTTPConnection', return_value=connection):
            self.assertEqual(request(('172.20.0.2', 9090), 'GET', '/api/v1/rules/missing'), (404, None))
        connection.close.assert_called_once()

        response.status = 200
        with patch('e2e_elasticsearch.http.client.HTTPConnection', return_value=connection):
            with self.assertRaisesRegex(ValueError, 'did not return JSON'):
                request(('172.20.0.2', 9090), 'GET', '/api/v1/rules/present')

    def test_delete_requires_missing_rule_read_back(self):
        with patch('e2e_elasticsearch.request', side_effect=[(204, None), (404, None)]):
            delete_borrower(9090, 'borrower')
        for status in (200, 403, 500):
            with self.subTest(status=status):
                with patch('e2e_elasticsearch.request',
                           side_effect=[(204, None), (status, {})]):
                    with self.assertRaisesRegex(ValueError, 'still present'):
                        delete_borrower(9090, 'borrower')

    def test_read_back_rejects_duplicate_node_ids(self):
        saved = borrower_chain('borrower')
        saved['metadata']['nodes'].append(copy.deepcopy(saved['metadata']['nodes'][0]))
        with patch('e2e_elasticsearch.request', return_value=(200, saved)):
            with self.assertRaisesRegex(ValueError, 'ambiguous'):
                read_borrower(9090, 'borrower')


class InvocationDiagnosticsTests(unittest.TestCase):
    def test_request_parser_failure_reports_codes_without_response_content(self):
        response = {'relation': 'Failure', 'output': {
            'classification': 'terminal',
            'reason': 'invalid request: index: expected a JSON string', 'results': [],
            'document': {'private': 'must-not-appear'},
        }}
        with patch('e2e_elasticsearch.request', return_value=(200, response)):
            with self.assertRaisesRegex(ValueError, 'wrong node relation') as raised:
                invoke(('172.20.0.3', 9090), 'fixture', [], 'Success', [201], ['ok'])
        message = str(raised.exception)
        for expected in ('terminal', 'invalid_request', 'expected_json_string', '200'):
            self.assertIn(expected, message)
        for private in ('must-not-appear', 'document', response['output']['reason']):
            self.assertNotIn(private, message)

    def test_item_diagnostics_allow_only_known_enums_and_numeric_status(self):
        response = {'relation': 'Failure', 'output': {
            'classification': 'terminal', 'reason': 'bulk item status 400 on private-index op #1',
            'results': [
                {'status': 400, 'op': 'index', 'class': 'terminal',
                 'errorType': 'document_parsing_exception', 'doc': 'private-document'},
                {'status': 'secret', 'op': 'secret', 'class': 'secret', 'errorType': 'secret'},
            ],
        }}
        summary = invocation_summary(200, response)
        self.assertEqual(summary['results'][0], {
            'status': 400, 'op': 'index', 'class': 'terminal',
            'errorType': 'document_parsing_exception',
        })
        self.assertEqual(summary['reasonCodes'], ['bulk_item_failure'])
        for private in ('private-index', 'private-document', 'secret'):
            self.assertNotIn(private, json.dumps(summary))
        for malformed in (None, 'private body', ['private body']):
            self.assertNotIn('private body', json.dumps(invocation_summary(500, malformed)))

    def test_success_still_validates_and_returns_actual_node_output(self):
        output = {'accepted': 1, 'duplicates': 0, 'total': 1,
                  'results': [{'status': 201, 'op': 'create', 'class': 'ok'}]}
        with patch('e2e_elasticsearch.request', return_value=(200, {
                'relation': 'Success', 'output': output})):
            self.assertEqual(invoke(('172.20.0.3', 9090), 'fixture', [{'op': 'create'}],
                                    'Success', [201], ['ok']), output)


class ContainerReadinessTests(unittest.TestCase):
    def network(self):
        return {'Id': 'fixture-id', 'Driver': 'bridge', 'Internal': True,
                'Options': {}, 'IPAM': {'Config': [{'Subnet': '172.20.0.0/16'}]}}

    def inspection(self, address='172.20.0.2', status='running'):
        return {
            'State': {'Status': status, 'Running': status == 'running',
                      'ExitCode': 0, 'OOMKilled': False, 'Error': ''},
            'Config': {'Env': ['SECRET=must-not-appear']},
            'HostConfig': {'PortBindings': {}},
            'NetworkSettings': {'Ports': {'9200/tcp': None}, 'Networks': {'fixture': {
                'NetworkID': 'fixture-id', 'IPAddress': address, 'Gateway': '',
            }}},
        }

    @staticmethod
    def encoded(value):
        return json.dumps([value]).encode()

    def test_present_address_uses_service_port_without_publication(self):
        with patch('e2e_elasticsearch.docker', side_effect=[
                self.encoded(self.network()), self.encoded(self.inspection())]):
            self.assertEqual(wait_container_address('backend', 'fixture', 9200),
                             ('172.20.0.2', 9200))

    def test_delayed_address_is_polled_with_a_deadline(self):
        with patch('e2e_elasticsearch.docker', side_effect=[
                self.encoded(self.network()), self.encoded(self.inspection('')),
                self.encoded(self.inspection())]), \
                patch('e2e_elasticsearch.time.monotonic', side_effect=[0, 0.1]), \
                patch('e2e_elasticsearch.time.sleep') as sleep:
            self.assertEqual(wait_container_address('backend', 'fixture', 9200, timeout=1),
                             ('172.20.0.2', 9200))
            sleep.assert_called_once_with(0.25)

    def test_exited_container_fails_without_waiting_for_missing_address(self):
        exited = self.inspection('', 'exited')
        exited['State'].update(ExitCode=137, OOMKilled=True, Error='private error detail')
        with patch('e2e_elasticsearch.docker', side_effect=[
                self.encoded(self.network()), self.encoded(exited)]), \
                patch('e2e_elasticsearch.time.sleep') as sleep:
            with self.assertRaisesRegex(ValueError, 'exited before network readiness') as raised:
                wait_container_address('backend', 'fixture', 9200)
            self.assertIn('137', str(raised.exception))
            self.assertIn('"oomKilled": true', str(raised.exception))
            self.assertNotIn('private error detail', str(raised.exception))
            sleep.assert_not_called()

    def test_missing_address_times_out_with_selected_diagnostics(self):
        missing = self.inspection('')
        missing['NetworkSettings']['Networks'] = {}
        with patch('e2e_elasticsearch.docker', side_effect=[
                self.encoded(self.network()), self.encoded(missing)]), \
                patch('e2e_elasticsearch.time.monotonic', side_effect=[0, 2]):
            with self.assertRaisesRegex(RuntimeError, 'network readiness timed out') as raised:
                wait_container_address('backend', 'fixture', 9200, timeout=1)
            self.assertIn('"selectedNetworkPresent": false', str(raised.exception))
            self.assertNotIn('SECRET', str(raised.exception))

    def test_exposure_other_network_and_wrong_subnet_are_rejected(self):
        published = self.inspection()
        published['HostConfig']['PortBindings'] = {'9200/tcp': [{'HostIp': '127.0.0.1', 'HostPort': ''}]}
        active_binding = self.inspection()
        active_binding['NetworkSettings']['Ports']['9200/tcp'] = [{'HostIp': '0.0.0.0', 'HostPort': '49200'}]
        extra_network = self.inspection()
        extra_network['NetworkSettings']['Networks']['external'] = {}
        wrong_subnet = self.inspection('192.168.42.2')
        for inspection in (published, active_binding, extra_network, wrong_subnet):
            with self.subTest(inspection=inspection), patch('e2e_elasticsearch.docker', side_effect=[
                    self.encoded(self.network()), self.encoded(inspection)]):
                with self.assertRaises(ValueError):
                    wait_container_address('backend', 'fixture', 9200)
        network = self.network()
        network['Internal'] = False
        with patch('e2e_elasticsearch.docker', return_value=self.encoded(network)):
            with self.assertRaisesRegex(ValueError, 'internal bridge'):
                wait_container_address('backend', 'fixture', 9200)
        isolated = self.network()
        isolated['Options']['com.docker.network.bridge.gateway_mode_ipv4'] = 'isolated'
        with patch('e2e_elasticsearch.docker', return_value=self.encoded(isolated)):
            with self.assertRaisesRegex(ValueError, 'host-accessible'):
                wait_container_address('backend', 'fixture', 9200)

    def test_cleanup_diagnostics_classify_exited_backend_without_raw_logs(self):
        exited = self.inspection('', 'exited')
        exited['State'].update(ExitCode=137, OOMKilled=True, Error='permission denied: secret-token')
        with tempfile.TemporaryDirectory() as directory, \
                patch('e2e_elasticsearch.docker', side_effect=[
                    self.encoded(self.network()), self.encoded(exited),
                    b'java.lang.OutOfMemoryError: secret-token and private document']), \
                patch('builtins.print'):
            work = Path(directory)
            capture_diagnostics(work, ['fixture-backend'], 'fixture', 'backend-network-ready')
            text = (work / 'diagnostics.json').read_text()
            diagnostic = json.loads(text)['containers']['backend']
            self.assertEqual(diagnostic['state']['exitCode'], 137)
            self.assertEqual(diagnostic['state']['errorCodes'], ['permission_denied'])
            self.assertEqual(diagnostic['startupLogCodes'], ['jvm_out_of_memory'])
            for private in ('secret-token', 'private document', 'SECRET='):
                self.assertNotIn(private, text)


if __name__ == '__main__':
    unittest.main()
