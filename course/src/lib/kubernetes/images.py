"""Docker/kind image transport shared by the cluster bootstrap and deployment CLI.

Runners return stdout and raise on nonzero exit; callers retain command evidence.
"""
from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path


def capabilities(docker, kind, platform: str) -> dict:
    version = json.loads(docker('version', '--format', '{{json .}}'))
    info = json.loads(docker('info', '--format', '{{json .}}'))
    return {
        'context': docker('context', 'show').strip(),
        'version': version,
        'storageDriver': info.get('Driver'),
        'driverStatus': info.get('DriverStatus'),
        'kind': kind('version').strip(),
        'platform': platform,
        'savePlatformSupported': '--platform' in docker('image', 'save', '--help'),
    }


def require_archive_support(facts: dict) -> None:
    for side in ('Client', 'Server'):
        value = (facts['version'].get(side) or {}).get('ApiVersion', '')
        try:
            supported = tuple(int(part) for part in value.split('.')) >= (1, 48)
        except ValueError:
            supported = False
        if not supported:
            raise RuntimeError(f'Docker {side} API {value or "unknown"}: image save --platform requires API 1.48+')
    if not facts['savePlatformSupported']:
        raise RuntimeError('Docker CLI lacks image save --platform; upgrade the Docker CLI')


def pull(docker, ref: str, platform: str, *, timeout: float, log) -> None:
    """Bounded retries of the exact approved reference, including its digest."""
    for attempt in range(1, 4):
        try:
            docker('pull', '--platform', platform, ref, timeout=timeout)
            return
        except (RuntimeError, TimeoutError, subprocess.TimeoutExpired) as error:
            log(f'Pull attempt {attempt}/3 failed for {ref}: {error}')
            if attempt == 3:
                raise RuntimeError(f'Image pull blocked for {ref}; original error: {error}. '
                                   'Source and digest unchanged; no registry fallback.') from error


def node_platform(docker, nodes: list[str]) -> str:
    if not nodes:
        raise RuntimeError('Image import needs at least one target node')
    platforms = set()
    for node in nodes:
        arch = docker('exec', node, 'uname', '-m').strip()
        arch = {'x86_64': 'amd64', 'aarch64': 'arm64'}.get(arch, arch)
        platforms.add('linux/' + arch)
    if len(platforms) != 1:
        raise RuntimeError(f'Mixed target node platforms are unsupported: {sorted(platforms)}')
    return platforms.pop()


def load_archive(docker, kind, images: list[str], cluster: str, nodes: list[str],
                 *, timeout: float, record) -> None:
    platform = node_platform(docker, nodes)
    facts = capabilities(docker, kind, platform)
    record(facts)
    require_archive_support(facts)
    # Docker save validates that all content for this platform exists locally.
    # A normal save can retain an index with absent platform/attestation blobs.
    with tempfile.TemporaryDirectory(prefix='retail-kind-images-') as directory:
        archive = Path(directory) / 'images.tar'
        try:
            docker('image', 'save', '--platform', platform, '-o', str(archive),
                   *images, timeout=timeout)
        except (RuntimeError, TimeoutError, subprocess.TimeoutExpired) as error:
            raise RuntimeError(f'Cannot export local image content for {platform}: {error}') from error
        kind('load', 'image-archive', str(archive), '--name', cluster,
             '--nodes', ','.join(nodes), timeout=timeout)
