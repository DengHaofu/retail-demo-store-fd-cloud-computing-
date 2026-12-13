"""Docker/kind image transport shared by the cluster bootstrap and deployment CLI.

Runners return stdout and raise on nonzero exit; callers retain command evidence.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import tarfile
import tempfile
from pathlib import Path


def require_containerd(driver_status: object) -> None:
    """Check Docker Desktop's image store, not the runtime inside kind nodes."""
    if not isinstance(driver_status, list) or ['driver-type', 'io.containerd.snapshotter.v1'] not in driver_status:
        raise RuntimeError(
            'Docker Desktop containerd image store required. Enable it in Docker Desktop '
            'and verify docker info DriverStatus contains driver-type=io.containerd.snapshotter.v1.'
        )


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


def archive_config_digests(archive: Path) -> dict[str, str]:
    """Hash platform configs directly. CRI image IDs identify these bytes, not the registry index."""
    result = {}
    try:
        with tarfile.open(archive, 'r:') as bundle:
            for image in json.load(bundle.extractfile('manifest.json')):
                config = bundle.extractfile(image['Config']).read()
                digest = 'sha256:' + hashlib.sha256(config).hexdigest()
                for tag in image.get('RepoTags') or []:
                    if result.setdefault(tag, digest) != digest:
                        raise RuntimeError(f'Ambiguous platform config for {tag}')
    except (KeyError, ValueError, OSError, tarfile.TarError) as error:
        raise RuntimeError(f'Cannot read image archive configs: {error}') from error
    return result


def load_archive(docker, kind, images: list[str], cluster: str, nodes: list[str],
                 *, timeout: float, record) -> dict[str, str]:
    platform = node_platform(docker, nodes)
    facts = capabilities(docker, kind, platform)
    record(facts)
    require_containerd(facts['driverStatus'])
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
        configs = archive_config_digests(archive)
        kind('load', 'image-archive', str(archive), '--name', cluster,
             '--nodes', ','.join(nodes), timeout=timeout)
        return configs
