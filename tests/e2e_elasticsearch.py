#!/usr/bin/env python3
"""Invoke the candidate plugin through RuleGo against a disposable Elasticsearch."""

import argparse
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid

from plugin_contract import (
    ROOT, inspect_runtime, matches, read_release, require, runtime_ref, verify_sidecar,
)


def docker(*args, timeout=120):
    return subprocess.check_output(['docker', *args], stderr=subprocess.STDOUT, timeout=timeout)


def request(address, method, path, body=None):
    connection = http.client.HTTPConnection(*address, timeout=15)
    try:
        headers = {}
        if body is not None:
            body = json.dumps(body).encode()
            headers['Content-Type'] = 'application/json'
        connection.request(method, path, body, headers)
        response = connection.getresponse()
        payload = response.read()
        try:
            decoded = json.loads(payload) if payload else None
        except ValueError:
            # RuleGo uses plain text for some error responses, including a
            # missing rule. Keep the status without exposing the response body.
            if response.status < 400:
                raise ValueError(f'{method} {path}: HTTP {response.status} did not return JSON') from None
            decoded = None
        return response.status, decoded
    finally:
        connection.close()


def diagnostic_codes(text):
    """Classify bounded fixture errors without publishing log lines or Docker paths."""
    text = text.lower()
    patterns = {
        'bootstrap_checks_failed': 'bootstrap checks failed',
        'vm_max_map_count': 'vm.max_map_count',
        'jvm_out_of_memory': 'outofmemoryerror',
        'unknown_setting': 'unknown setting',
        'permission_denied': 'permission denied',
        'allocation_failed': 'cannot allocate memory',
        'address_in_use': 'address already in use',
        'jvm_option_invalid': 'unrecognized vm option',
        'fatal_exception': 'fatal exception',
    }
    return sorted(code for code, pattern in patterns.items() if pattern in text)


def safe_ip(value):
    if not value:
        return ''
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        return '<invalid>'


def safe_bindings(bindings):
    result = {}
    for port, entries in (bindings or {}).items():
        if not re.fullmatch(r'[0-9]{1,5}/(?:tcp|udp|sctp)', port):
            continue
        result[port] = None if entries is None else [{
            'HostIp': safe_ip(entry.get('HostIp')),
            'HostPort': str(entry.get('HostPort', ''))
            if re.fullmatch(r'[0-9]{0,5}', str(entry.get('HostPort', ''))) else '<invalid>',
        } for entry in entries]
    return result


def container_summary(inspection, network, network_info):
    state = inspection.get('State') or {}
    networks = inspection.get('NetworkSettings', {}).get('Networks') or {}
    selected = networks.get(network) or {}
    status = state.get('Status')
    return {
        'state': {
            'status': status if status in ('created', 'running', 'paused', 'restarting',
                                           'removing', 'exited', 'dead') else 'unknown',
            'running': state.get('Running') is True,
            'exitCode': state.get('ExitCode'), 'oomKilled': state.get('OOMKilled') is True,
            'errorPresent': bool(state.get('Error')),
            'errorCodes': diagnostic_codes(str(state.get('Error', ''))[:16384]),
        },
        'hostPortBindings': safe_bindings(inspection.get('HostConfig', {}).get('PortBindings')),
        'publishedPorts': safe_bindings(inspection.get('NetworkSettings', {}).get('Ports')),
        'network': {
            'driver': network_info.get('Driver'), 'internal': network_info.get('Internal'),
            'attachedNetworkCount': len(networks), 'selectedNetworkPresent': network in networks,
            'networkIdMatches': bool(selected) and selected.get('NetworkID') == network_info.get('Id'),
            'ipv4': safe_ip(selected.get('IPAddress')), 'gateway': safe_ip(selected.get('Gateway')),
        },
    }


def wait_container_address(container, network, port, timeout=20):
    """Resolve an unpublished address on the sole internal bridge of a local daemon."""
    network_info = json.loads(docker('network', 'inspect', network, timeout=10))[0]
    require(network_info.get('Driver') == 'bridge' and network_info.get('Internal') is True,
            'fixture network must be an internal bridge')
    options = network_info.get('Options') or {}
    require(options.get('com.docker.network.bridge.gateway_mode_ipv4', 'nat') == 'nat',
            'fixture internal bridge must retain its host-accessible default gateway mode')
    deadline = time.monotonic() + timeout
    while True:
        inspection = json.loads(docker('inspect', container, timeout=10))[0]
        snapshot = container_summary(inspection, network, network_info)
        require(snapshot['state']['status'] not in ('exited', 'dead', 'removing'),
                'container exited before network readiness: ' + json.dumps(snapshot))
        bindings = inspection.get('HostConfig', {}).get('PortBindings') or {}
        published = inspection.get('NetworkSettings', {}).get('Ports') or {}
        require(not bindings and not any(published.values()), 'fixture must not publish host ports')
        networks = inspection.get('NetworkSettings', {}).get('Networks') or {}
        require(not (set(networks) - {network}), 'fixture attached to an unexpected network')
        selected = networks.get(network) or {}
        raw_address = selected.get('IPAddress')
        if snapshot['state']['running'] and raw_address:
            address = ipaddress.ip_address(raw_address)
            require(address.version == 4 and not address.is_loopback and not address.is_unspecified,
                    'fixture needs an assigned bridge IPv4 address')
            require(selected.get('NetworkID') == network_info.get('Id'), 'fixture network ID mismatch')
            subnets = [ipaddress.ip_network(item['Subnet'])
                       for item in network_info.get('IPAM', {}).get('Config', []) if item.get('Subnet')]
            require(any(address in subnet for subnet in subnets), 'container IP is outside fixture subnet')
            return str(address), port
        if time.monotonic() >= deadline:
            raise RuntimeError('container network readiness timed out: ' + json.dumps(snapshot))
        time.sleep(0.25)


def capture_diagnostics(work, containers, network, stage):
    """Always collect before cleanup; only allowlisted state and error codes leave memory."""
    receipt = {'stage': stage, 'containers': {}}
    try:
        network_info = json.loads(docker('network', 'inspect', network, timeout=10))[0]
    except (subprocess.SubprocessError, OSError, ValueError, IndexError):
        network_info = {}
    for container in containers:
        role = 'backend' if container.endswith('-backend') else 'rulego'
        try:
            inspected = json.loads(docker('inspect', container, timeout=10))[0]
            summary = container_summary(inspected, network, network_info)
            if not summary['state']['running']:
                # No raw logs are written or printed, including unclassified lines.
                try:
                    tail = docker('logs', '--tail', '80', container, timeout=10)[-16384:]
                    summary['startupLogCodes'] = diagnostic_codes(tail.decode(errors='replace'))
                except (subprocess.SubprocessError, OSError) as error:
                    summary['startupLogFailure'] = type(error).__name__
            receipt['containers'][role] = summary
        except (subprocess.SubprocessError, OSError, ValueError, IndexError) as error:
            receipt['containers'][role] = {'diagnosticFailure': type(error).__name__}
    (work / 'diagnostics.json').write_text(json.dumps(receipt, indent=2) + '\n')
    print(json.dumps(receipt, indent=2), flush=True)


def wait_ready(container, port, path, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        require(json.loads(docker('inspect', container))[0]['State']['Running'],
                f'{container} stopped before readiness')
        try:
            status, payload = request(port, 'GET', path)
            if status == 200:
                return payload
        except (OSError, http.client.HTTPException, ValueError):
            pass
        time.sleep(0.5)
    raise RuntimeError(f'{container} readiness timed out')


def borrower_chain(chain_id):
    # Each branch has its own wrapper, so the response proves the node's actual
    # relation as well as its structured output. Handling Failure with a normal
    # transform avoids the management execute API reducing it to an error string.
    nodes = [{'id': 'write', 'type': 'elasticsearchWrite',
              'configuration': {'server': 'ref://es'}}]
    connections = []
    for relation in ('Success', 'Failure'):
        nodes.append({
            'id': relation, 'type': 'jsTransform',
            'configuration': {'jsScript':
                "return {msg: {relation: '" + relation + "', output: msg}, "
                "metadata: metadata, msgType: msgType};"},
        })
        connections.extend([
            {'fromId': 'write', 'toId': relation, 'type': relation},
            {'fromId': relation, 'toId': 'end', 'type': 'Success'},
        ])
    nodes.append({'id': 'end', 'type': 'end', 'configuration': {}})
    return {
        'ruleChain': {'id': chain_id, 'name': 'Disposable ES borrower', 'root': True},
        'metadata': {'firstNodeIndex': 0, 'nodes': nodes, 'connections': connections},
    }


def save_borrower(port, chain_id):
    chain = borrower_chain(chain_id)
    status, _ = request(port, 'POST', f'/api/v1/rules/{chain_id}', chain)
    require(status in (200, 201), f'borrower save HTTP {status}')
    read_borrower(port, chain_id)


def read_borrower(port, chain_id):
    status, saved = request(port, 'GET', f'/api/v1/rules/{chain_id}')
    require(status == 200, f'borrower read-back HTTP {status}')
    expected = borrower_chain(chain_id)['metadata']
    require(saved['ruleChain']['id'] == chain_id, 'borrower ID changed')
    nodes = {node['id']: node for node in saved['metadata']['nodes']}
    require(len(nodes) == len(saved['metadata']['nodes']), 'borrower node IDs are ambiguous')
    require(len(nodes) == len(expected['nodes']), 'borrower node count changed')
    for node in expected['nodes']:
        actual = nodes[node['id']]
        require(actual['type'] == node['type'], 'borrower node type changed')
        require(actual.get('configuration', {}) == node.get('configuration', {}),
                'borrower node configuration changed')
    require(saved['metadata']['connections'] == expected['connections'],
            'borrower connections changed')
    entry = saved['metadata']['nodes'][saved['metadata']['firstNodeIndex']]['id']
    require(entry == 'write', 'borrower entry node changed')


def delete_borrower(port, chain_id):
    status, _ = request(port, 'DELETE', f'/api/v1/rules/{chain_id}')
    require(status in (200, 204), 'borrower deletion failed')
    status, _ = request(port, 'GET', f'/api/v1/rules/{chain_id}')
    require(status == 404, 'deleted borrower is still present')


def invocation_summary(status, response):
    """Expose enums and numeric outcomes, never documents or free-form reasons."""
    envelope = response if isinstance(response, dict) else {}
    output = envelope.get('output')
    output = output if isinstance(output, dict) else {}
    classes = ('ok', 'duplicate', 'retryable', 'terminal', 'auth')
    error_types = (
        'document_parsing_exception', 'mapper_parsing_exception',
        'version_conflict_engine_exception', 'es_rejected_execution_exception',
        'index_not_found_exception', 'security_exception', 'illegal_argument_exception',
        'parse_exception', 'parsing_exception', 'cluster_block_exception',
        'unavailable_shards_exception', 'action_request_validation_exception',
    )
    reason = output.get('reason')
    codes = []
    if isinstance(reason, str):
        prefixes = {
            'invalid_request': 'invalid request:',
            'owner_unavailable': 'owner unavailable:',
            'deadline_or_cancelled': 'request deadline exceeded or cancelled',
            'network_error': 'network error:',
            'transport_error': 'transport error:',
            'malformed_bulk_response': 'malformed bulk response',
            'bulk_item_failure': 'bulk item status ',
        }
        codes = [code for code, prefix in prefixes.items() if reason.startswith(prefix)]
        if reason.startswith('invalid request:') and reason.endswith('expected a JSON string'):
            codes.append('expected_json_string')
        codes.extend(error for error in error_types
                     if reason == error or reason.startswith(error + ':'))
    results = output.get('results')
    return {
        'httpStatus': status,
        'relation': envelope.get('relation') if envelope.get('relation') in ('Success', 'Failure')
        else 'unknown',
        'classification': output.get('classification')
        if output.get('classification') in classes else 'unknown',
        'reasonPresent': bool(reason), 'reasonCodes': sorted(codes),
        'resultsCount': len(results) if isinstance(results, list) else None,
        'results': [{
            'status': item.get('status')
            if type(item.get('status')) is int and 0 <= item['status'] <= 599 else None,
            'op': item.get('op') if item.get('op') in ('create', 'index') else 'unknown',
            'class': item.get('class') if item.get('class') in classes else 'unknown',
            'errorType': item.get('errorType')
            if item.get('errorType') in error_types else 'unknown',
        } for item in results[:16] if isinstance(item, dict)]
        if isinstance(results, list) else [],
    }


def invoke(port, chain_id, operations, relation, statuses, classes):
    status, response = request(port, 'POST', f'/api/v1/rules/{chain_id}/execute/TEST', {
        'index': 'rulego-contract', 'operations': operations,
    })
    detail = json.dumps(invocation_summary(status, response), sort_keys=True)
    require(status == 200, 'rule invocation failed: ' + detail)
    require(isinstance(response, dict) and isinstance(response.get('output'), dict),
            'invalid invocation envelope: ' + detail)
    require(response.get('relation') == relation, 'wrong node relation: ' + detail)
    output = response['output']
    require(isinstance(output.get('results'), list), 'invalid item results: ' + detail)
    require([item['status'] for item in output['results']] == statuses,
            'unexpected Elasticsearch item statuses: ' + detail)
    require([item['class'] for item in output['results']] == classes,
            'unexpected Elasticsearch item classifications: ' + detail)
    require([item['op'] for item in output['results']] == [item['op'] for item in operations],
            'unexpected Elasticsearch item operations: ' + detail)
    if relation == 'Success':
        require(output['accepted'] == classes.count('ok') and
                output['duplicates'] == classes.count('duplicate') and
                output['total'] == len(operations), 'incorrect write summary: ' + detail)
    return output


def operation(op, doc_id, count):
    return {'op': op, 'id': doc_id, 'doc': {'count': count}}


def read_document(port, doc_id, count):
    status, document = request(port, 'GET', f'/rulego-contract/_doc/{doc_id}')
    require(status == 200 and document['found'], 'document was not persisted')
    require(document['_source'] == {'count': count}, 'persisted document differs')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--plugin', type=Path, required=True)
    args = parser.parse_args()
    plugin = args.plugin.resolve(strict=True)
    release = read_release()
    sidecar = verify_sidecar(plugin, release)
    platform = sidecar['platform']
    require(sys.platform == 'linux', 'integration needs a native Linux Docker host')
    # Process-local selection only: no Docker context or global configuration changes.
    os.environ['DOCKER_HOST'] = 'unix:///var/run/docker.sock'
    os.environ.pop('DOCKER_CONTEXT', None)
    daemon = json.loads(docker('info', '--format', '{{json .}}'))
    require(daemon.get('OSType') == 'linux' and
            'docker desktop' not in daemon.get('OperatingSystem', '').lower() and
            not any('rootless' in option for option in (daemon.get('SecurityOptions') or [])),
            'integration requires the local rootful native Linux Docker daemon')
    fixture = json.loads((ROOT / 'testdata/elasticsearch-backend.json').read_text())
    require(fixture['platform'] == platform, 'backend fixture platform differs from plugin')
    require(matches(fixture['image'],
                    r'docker\.elastic\.co/elasticsearch/elasticsearch@sha256:[0-9a-f]{64}'),
            'backend fixture must be digest-pinned')
    inspect_runtime(release, platform)
    for attempt in range(4):
        try:
            docker('pull', '--platform', platform, fixture['image'], timeout=300)
            break
        except subprocess.CalledProcessError:
            if attempt == 3:
                raise
            time.sleep(2 ** (attempt + 1))

    (ROOT / 'tmp').mkdir(exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix='es-e2e-', dir=ROOT / 'tmp'))
    work.chmod(0o755)
    data = work / 'data'
    (data / 'plugins').mkdir(parents=True)
    data.chmod(0o777)
    shutil.copyfile(plugin, data / 'plugins/elasticsearch.so')
    config = work / 'config.conf'
    config.write_text('data_dir = ./data\nserver = :9090\ndefault_username = admin\n'
                      'require_auth = false\nnode_pool_file = ./node_pool.json\n'
                      'read_timeout = 30\nwrite_timeout = 30\n', encoding='utf-8')
    pool = json.loads((ROOT / 'testdata/smoke-node-pool.json').read_text())
    pool['metadata']['nodes'][0]['configuration']['server'] = 'http://elasticsearch:9200'
    pool_path = work / 'node_pool.json'
    pool_path.write_text(json.dumps(pool), encoding='utf-8')
    prefix = 'es-e2e-' + uuid.uuid4().hex[:12]
    network, backend, runtime = prefix, prefix + '-backend', prefix + '-rulego'
    containers = []
    network_created = False
    stage = 'create-network'
    try:
        docker('network', 'create', '--internal', network)
        network_created = True
        stage = 'start-backend'
        docker('create', '--name', backend, '--platform', platform, '--network', network,
               '--network-alias', 'elasticsearch',
               '--memory', '2g', '-e', 'ES_JAVA_OPTS=-Xms512m -Xmx512m',
               '-e', 'discovery.type=single-node', '-e', 'xpack.security.enabled=false',
               '-e', 'node.store.allow_mmap=false',
               '-e', 'ingest.geoip.downloader.enabled=false',
               fixture['image'])
        containers.append(backend)
        docker('start', backend)
        stage = 'backend-network-ready'
        es_port = wait_container_address(backend, network, 9200)
        stage = 'backend-http-ready'
        info = wait_ready(backend, es_port, '/', 120)
        require(info['version']['number'] == fixture['version'], 'wrong Elasticsearch version')
        health = wait_ready(backend, es_port,
                            '/_cluster/health?wait_for_status=yellow&timeout=5s', 120)
        require(not health.get('timed_out') and health['status'] in ('yellow', 'green'),
                'Elasticsearch cluster is not ready')
        status, _ = request(es_port, 'PUT', '/rulego-contract', {
            'settings': {'number_of_shards': 1, 'number_of_replicas': 0},
            'mappings': {'properties': {'count': {'type': 'integer', 'coerce': False}}},
        })
        require(status == 200, 'cannot create controlled test index')
        print('Pinned Elasticsearch backend and controlled mapping ready', flush=True)

        stage = 'start-rulego'
        docker('create', '--name', runtime, '--platform', platform, '--network', network,
               '-v', str(data) + ':/app/data',
               '-v', str(config) + ':/app/config.conf:ro',
               '-v', str(pool_path) + ':/app/node_pool.json:ro', runtime_ref(release))
        containers.append(runtime)
        docker('start', runtime)
        stage = 'rulego-network-ready'
        api_port = wait_container_address(runtime, network, 9090)

        def runtime_ready():
            components = wait_ready(runtime, api_port, '/api/v1/components', 45)
            require(len([n for n in components['nodes'] if n['type'] == 'elasticsearchWrite']) == 1,
                    'elasticsearchWrite registration is missing or ambiguous')
            owners = components['builtins']['nodePool']['elasticsearchWrite']
            require(len([n for n in owners if n['id'] == 'es']) == 1,
                    'shared Elasticsearch owner is missing or ambiguous')

        stage = 'rulego-http-ready'
        runtime_ready()
        stage = 'bulk-outcomes'
        chain_id = 'elasticsearch-integration'
        save_borrower(api_port, chain_id)
        print('RuleGo owner and borrower ready; testing real bulk outcomes', flush=True)
        invoke(api_port, chain_id, [operation('create', 'one', 1)], 'Success', [201], ['ok'])
        read_document(es_port, 'one', 1)
        invoke(api_port, chain_id, [operation('create', 'one', 99)],
               'Success', [409], ['duplicate'])
        read_document(es_port, 'one', 1)
        invoke(api_port, chain_id, [operation('index', 'one', 2)], 'Success', [200], ['ok'])
        read_document(es_port, 'one', 2)
        sentinel = 'fixture-document-must-not-be-echoed'
        failure = invoke(api_port, chain_id,
                         [operation('index', 'valid', 3), operation('index', 'invalid', sentinel)],
                         'Failure', [201, 400], ['ok', 'terminal'])
        require(failure['classification'] == 'terminal', 'mapping failure was not terminal')
        require(failure['results'][1]['errorType'] == 'document_parsing_exception',
                'expected real Elasticsearch mapping failure')
        require(sentinel not in json.dumps(failure), 'failure leaked input document')
        read_document(es_port, 'valid', 3)
        require(request(es_port, 'GET', '/rulego-contract/_doc/invalid')[0] == 404,
                'invalid document was unexpectedly persisted')
        print('Create, duplicate, overwrite and mixed mapping failure passed', flush=True)

        # Validation and replacement may construct/destroy temporary borrowers.
        # Re-saving must not close the shared owner used by another chain.
        other = 'elasticsearch-survivor'
        stage = 'borrower-lifecycle'
        save_borrower(api_port, other)
        save_borrower(api_port, chain_id)
        invoke(api_port, other, [operation('create', 'after-save', 4)],
               'Success', [201], ['ok'])
        delete_borrower(api_port, chain_id)
        invoke(api_port, other, [operation('create', 'after-delete', 5)],
               'Success', [201], ['ok'])
        save_borrower(api_port, chain_id)
        invoke(api_port, chain_id, [operation('create', 'after-reload', 6)],
               'Success', [201], ['ok'])
        print('Borrower save/delete/reload passed; restarting RuleGo', flush=True)
        stage = 'restart-rulego'
        docker('restart', runtime)
        api_port = wait_container_address(runtime, network, 9090)
        runtime_ready()
        read_borrower(api_port, chain_id)
        read_borrower(api_port, other)
        invoke(api_port, chain_id, [operation('index', 'one', 7)], 'Success', [200], ['ok'])
        invoke(api_port, other, [operation('create', 'after-restart', 8)],
               'Success', [201], ['ok'])
        for doc_id, count in [('one', 7), ('valid', 3), ('after-save', 4),
                              ('after-delete', 5), ('after-reload', 6), ('after-restart', 8)]:
            read_document(es_port, doc_id, count)
        receipt = {
            'backend': fixture, 'runtime': runtime_ref(release), 'platform': platform,
            'pluginSha256': sidecar['plugin_sha256'], 'abiId': release['abi_id'],
            'checks': ['create/read', 'duplicate create routes Success', 'index overwrite',
                       'mixed item mapping failure routes Failure without document echo',
                       'borrower save/delete/reload preserves shared owner',
                       'persisted borrowers and writes survive RuleGo restart'],
        }
        (work / 'receipt.json').write_text(json.dumps(receipt, indent=2) + '\n')
        print(json.dumps(receipt, indent=2))
        stage = 'complete'
    finally:
        try:
            capture_diagnostics(work, containers, network, stage)
        except (OSError, ValueError, TypeError) as error:
            print('Diagnostic capture failed:', type(error).__name__, flush=True)
        for name in reversed(containers):
            try:
                docker('rm', '-fv', name)
            except (subprocess.SubprocessError, OSError) as error:
                print(f'Cleanup failed for {name}: {type(error).__name__}')
        if network_created:
            docker('network', 'rm', network)
        print('Integration evidence:', work)


if __name__ == '__main__':
    main()
