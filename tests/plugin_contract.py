#!/usr/bin/env python3
"""Read the host publication record and verify the SDK's binary sidecar."""

import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile


ROOT = Path(__file__).resolve().parents[1]


def require(condition, message):
    if not condition:
        raise ValueError(message)


def matches(value, pattern):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def read_release(path=ROOT / 'plugin-abi-release.json'):
    release = json.loads(path.read_text(encoding='utf-8'))
    for key, pattern in {
        'abi_id': r'abi-[0-9a-f]{64}',
        'lock_digest': r'sha256:[0-9a-f]{64}',
        'packaging_revision': r'[0-9a-f]{40}',
        'sdk': r'ghcr\.io/killbus/rulego-plugin-sdk@sha256:[0-9a-f]{64}',
    }.items():
        require(matches(release.get(key), pattern), f'invalid host record {key}')
    runtime_pattern = r'ghcr\.io/killbus/rulego-server@sha256:[0-9a-f]{64}'
    runtimes = release.get('runtime')
    if isinstance(runtimes, dict):
        require(matches(release.get('recipe_id'), r'recipe-[0-9a-f]{64}'),
                'current host record needs recipe_id')
        require(matches(release.get('abi_manifest_digest'), r'sha256:[0-9a-f]{64}'),
                'current host record needs abi_manifest_digest')
        for host in ('plugin', 'ai-plugin', 'all-plugin'):
            require(matches(runtimes.get(host), runtime_pattern), f'invalid runtime.{host}')
    else:
        require(matches(runtimes, runtime_pattern), 'invalid legacy runtime')
        require('abi_manifest_digest' not in release and 'recipe_id' not in release,
                'current host record must select runtime by host')
    return release


def runtime_ref(release):
    runtimes = release['runtime']
    return runtimes['plugin'] if isinstance(runtimes, dict) else runtimes


def verify_sidecar(plugin, release, expected_platform=None):
    sidecar = json.loads(Path(str(plugin) + '.abi.json').read_text(encoding='utf-8'))
    digest = hashlib.sha256(plugin.read_bytes()).hexdigest()
    platform = sidecar.get('platform')
    require(platform in ('linux/amd64', 'linux/arm64'), 'invalid plugin platform')
    if expected_platform is not None:
        require(platform == expected_platform, 'plugin platform mismatch')
    identity = 'abi_manifest_digest' if isinstance(release['runtime'], dict) else 'lock_digest'
    for key, expected in {
        'plugin_sha256': digest, 'abi_id': release['abi_id'], identity: release[identity],
    }.items():
        require(sidecar.get(key) == expected, f'plugin sidecar {key} mismatch')
    return sidecar


def verify_runtime(release, inspection, platform, server_release, manifest_bytes=None):
    require(inspection['Os'] + '/' + inspection['Architecture'] == platform,
            'runtime platform mismatch')
    labels = inspection['Config']['Labels']
    expected = {'io.rulego.server.release': server_release}
    if isinstance(release['runtime'], dict):
        expected.update({
            'io.rulego.image.variant': 'plugin-runtime',
            'io.rulego.host': 'plugin', 'io.rulego.host.tags': '',
            'io.rulego.abi.id': release['abi_id'],
            'io.rulego.abi.manifest.digest': release['abi_manifest_digest'],
            'io.rulego.recipe.id': release['recipe_id'],
            'io.rulego.abi.platform': platform,
        })
        require(manifest_bytes is not None, 'runtime ABI manifest missing')
        require('sha256:' + hashlib.sha256(manifest_bytes).hexdigest() ==
                release['abi_manifest_digest'], 'runtime ABI manifest digest mismatch')
        manifest = json.loads(manifest_bytes)
        require(manifest['abi_id'] == release['abi_id'], 'runtime manifest ABI mismatch')
        require(manifest['abi']['rulego_server']['release_version'] == server_release,
                'runtime manifest server release mismatch')
        arch = platform.split('/')[1]
        require(sum(target.get('platform') == platform and target.get('goarch') == arch
                    for target in manifest['abi']['go']['targets']) == 1,
                'runtime manifest target mismatch')
    for key, value in expected.items():
        require(labels.get(key) == value, f'runtime label {key} mismatch')


def inspect_runtime(release, platform):
    def docker(*args):
        return subprocess.check_output(['docker', *args], timeout=120)

    runtime = runtime_ref(release)
    inspection = json.loads(docker('image', 'inspect', runtime))[0]
    server_release = json.loads((ROOT / 'compatibility.json').read_text())['rulegoRelease']
    manifest_bytes = None
    if isinstance(release['runtime'], dict):
        container = docker('create', '--platform', platform, runtime).decode().strip()
        try:
            with tempfile.TemporaryDirectory(prefix='es-runtime-abi-') as directory:
                path = Path(directory) / 'plugin-abi.json'
                docker('cp', container + ':/usr/share/rulego/plugin-abi.json', str(path))
                manifest_bytes = path.read_bytes()
        finally:
            docker('rm', container)
    verify_runtime(release, inspection, platform, server_release, manifest_bytes)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('metadata', 'env', 'sidecar', 'runtime'))
    parser.add_argument('--plugin', type=Path)
    parser.add_argument('--platform', choices=('linux/amd64', 'linux/arm64'))
    args = parser.parse_args()
    release = read_release()
    if args.command == 'metadata':
        compatibility = json.loads((ROOT / 'compatibility.json').read_text())
        version = (ROOT / 'VERSION').read_text().strip()
        require(compatibility['pluginVersion'] == version, 'plugin version mismatch')
        require(compatibility['pluginAbiRelease'] == 'plugin-abi-release.json',
                'host record path mismatch')
        require(re.search(r'componentVersion\s*=\s*"' + re.escape(version) + '"',
                          (ROOT / 'node.go').read_text()), 'node version mismatch')
        for path in (ROOT / 'testdata').glob('*.json'):
            json.loads(path.read_text())
    elif args.command == 'env':
        print('SDK_REF=' + release['sdk'])
        print('RUNTIME_REF=' + runtime_ref(release))
    elif args.command == 'runtime':
        require(args.platform is not None, 'runtime verification needs --platform')
        inspect_runtime(release, args.platform)
    else:
        require(args.plugin is not None and args.platform is not None,
                'sidecar verification needs --plugin and --platform')
        verify_sidecar(args.plugin, release, args.platform)


if __name__ == '__main__':
    main()
