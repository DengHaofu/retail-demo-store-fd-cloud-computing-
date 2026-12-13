#!/usr/bin/env python3
"""Build a reproducible kind cluster with capacity checks and kubelet budget correction.

Commands:
  check    Environment and capacity checks only; changes nothing except evidence.
  build    Preflight, create cluster, apply per-node limits, correct kubelet Allocatable,
           run DNS/Service smoke tests and scheduling probes, collect evidence, clean up.
  correct  Recompute kubelet budget correction on an existing retained cluster after the
           Docker Desktop VM capacity changes (for example after a Desktop restart).
  cleanup  Remove only the cluster and network this tool created.

The tool refuses to touch pre-existing objects: every created container/network carries
the configured ownership label, and cleanup verifies it before deleting.
"""
import argparse
import ctypes
import hashlib
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import traceback
from pathlib import Path

# course/skills/kind-cluster/scripts/ -> ROOT = course/；evidenceDir 与 stateDir 均相对它
ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / 'src'))
from lib.kubernetes.images import capabilities, require_archive_support, require_containerd, pull, load_archive
DEFAULT_CONFIG = Path(__file__).resolve().parents[1] / 'assets' / 'cluster.json'
DOCKER = shutil.which('docker.exe') or shutil.which('docker')
KIND_LABEL = 'io.x-k8s.kind.cluster'


# --------------------------------------------------------------------------- config


class Context:
    def __init__(self, config_path):
        self.config_path = Path(config_path).resolve()
        self.cfg = json.loads(self.config_path.read_text(encoding='utf-8-sig'))
        self.root = ROOT
        self.evidence = self.path(self.cfg['workspace']['evidenceDir'])
        self.state = self.path(self.cfg['workspace']['stateDir'])
        self.kind = self.path(self.cfg['kind']['binary'])
        self.kubeconfig = self.state / 'private' / 'kubeconfig'
        self.docker_context = self.cfg.get('docker', {}).get('context') or ''
        network = self.cfg['cluster']['dockerNetwork']['name']
        self.env = dict(os.environ, DOCKER_CONTEXT=self.docker_context,
                        KIND_EXPERIMENTAL_PROVIDER='docker',
                        KIND_EXPERIMENTAL_DOCKER_NETWORK=network)
        self.nodes = self.cfg['nodes']
        self.cluster = self.cfg['cluster']['name']
        self.validate()

    def path(self, rel):
        p = Path(rel)
        return p if p.is_absolute() else (self.root / p).resolve()

    def validate(self):
        name = self.cluster
        if not re.fullmatch(r'[a-z0-9]([-a-z0-9]*[a-z0-9])?', name) or len(name) > 40:
            raise ValueError(f'cluster.name is not a usable DNS label: {name}')
        if not self.nodes or self.nodes[0]['role'] != 'control-plane':
            raise ValueError('nodes[0] must be the control-plane')
        if sum(1 for n in self.nodes if n['role'] == 'control-plane') != 1:
            raise ValueError('exactly one control-plane node is supported')
        for index, node in enumerate(self.nodes):
            expected = f'{name}-control-plane' if index == 0 else (f'{name}-worker' if index == 1 else f'{name}-worker{index}')
            if node['name'] != expected:
                raise ValueError(f'node {index} must be named {expected} (kind naming)')
            if node['cpus'] < 1 or node['memoryMiB'] < 512:
                raise ValueError(f'node {node["name"]}: cpus/memoryMiB too small')
        for key in ('podSubnet', 'serviceSubnet'):
            ipaddress.ip_network(self.cfg['cluster'][key], strict=False)
        ipaddress.ip_network(self.cfg['cluster']['dockerNetwork']['subnet'], strict=False)
        if self.cfg['budget'].get('enabled'):
            parse_cpu(self.cfg['budget']['systemReserved']['cpu'])
            parse_memory(self.cfg['budget']['systemReserved']['memory'])
            parse_cpu(self.cfg['budget']['kubeReserved']['cpu'])
            parse_memory(self.cfg['budget']['kubeReserved']['memory'])
            parse_memory(self.cfg['budget']['evictionHard']['memory.available'])


# --------------------------------------------------------------------------- helpers


def run(ctx, args, stdin=None, timeout=90, check=True):
    try:
        p = subprocess.run([str(x) for x in args], input=stdin, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, encoding='utf-8', errors='replace',
                           timeout=timeout, env=ctx.env)
    except subprocess.TimeoutExpired as error:
        log(ctx, f'{args}: timeout after {timeout}s; stdout={error.stdout!r}; stderr={error.stderr!r}')
        raise
    with (ctx.evidence / 'run.log').open('a', encoding='utf-8') as evidence:
        evidence.write(f'{args}: exit={p.returncode}\n{p.stdout}\n{p.stderr}\n')

    if check and p.returncode:
        raise RuntimeError(f'{args[:4]} exited {p.returncode}: {p.stderr[-2000:]} {p.stdout[-1000:]}')
    return p


def docker(ctx, *args, **kw):
    cmd = [DOCKER]
    if ctx.docker_context:
        cmd += ['--context', ctx.docker_context]
    cmd += [str(a) for a in args]
    return run(ctx, cmd, **kw)


def kind(ctx, *args, **kw):
    return run(ctx, [ctx.kind, *args], **kw)


def k(ctx, *args, **kw):
    return docker(ctx, 'exec', '-i', ctx.nodes[0]['name'], 'kubectl',
                  '--kubeconfig', '/etc/kubernetes/admin.conf', *args, **kw)


def save(ctx, name, value):
    (ctx.evidence / name).write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n',
                                     encoding='utf-8')


def log(ctx, message):
    line = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()) + ' ' + message
    print(line, flush=True)
    with (ctx.evidence / 'run.log').open('a', encoding='utf-8') as f:
        f.write(line + '\n')


def jsonlines(value):
    return [json.loads(line) for line in value.splitlines() if line.strip()]


def free_memory_mib():
    if os.name == 'nt':
        class MemoryStatus(ctypes.Structure):
            _fields_ = [('length', ctypes.c_ulong), ('load', ctypes.c_ulong),
                        *[(name, ctypes.c_ulonglong) for name in
                          ('total', 'free', 'pageTotal', 'pageFree', 'virtualTotal', 'virtualFree', 'extended')]]
        status = MemoryStatus()
        status.length = ctypes.sizeof(status)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return status.free / 1024**2
    try:
        for line in Path('/proc/meminfo').read_text().splitlines():
            if line.startswith('MemAvailable:'):
                return int(line.split()[1]) / 1024
    except OSError:
        pass
    return float('inf')


def parse_cpu(value):
    text = str(value).strip()
    if text.endswith('m'):
        return int(float(text[:-1]))
    return int(float(text) * 1000)


def parse_memory(value):
    text = str(value).strip()
    match = re.fullmatch(r'([0-9.]+)(Ki|Mi|Gi|Ti)?', text)
    if not match:
        raise ValueError(f'unsupported memory quantity: {value}')
    scale = {None: 1, 'Ki': 1024, 'Mi': 1024**2, 'Gi': 1024**3, 'Ti': 1024**4}[match.group(2)]
    return int(float(match.group(1)) * scale)


def sha256_file(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def host_routes():
    try:
        if os.name == 'nt':
            p = subprocess.run(['powershell.exe', '-NoProfile', '-Command',
                                'Get-NetRoute -AddressFamily IPv4 | Select-Object -ExpandProperty DestinationPrefix'],
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               encoding='utf-8', errors='replace', timeout=30)
            values = p.stdout.split()
        else:
            p = subprocess.run(['ip', '-4', 'route'], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               encoding='utf-8', errors='replace', timeout=30)
            values = [line.split()[0] for line in p.stdout.splitlines() if line.split()]
        routes = []
        for value in values:
            if '/' in value and not value.startswith('0.0.0.0/0'):
                routes.append(ipaddress.ip_network(value, strict=False))
        return routes
    except Exception:
        return []


def docker_subnets(ctx):
    subnets = []
    ids = docker(ctx, 'network', 'ls', '-q', check=False)
    if ids.returncode:
        return subnets
    for network in json.loads(docker(ctx, 'network', 'inspect', *ids.stdout.split()).stdout or '[]'):
        for config in network.get('IPAM', {}).get('Config') or []:
            subnet = config.get('Subnet')
            if subnet and ':' not in subnet:
                subnets.append(ipaddress.ip_network(subnet, strict=False))
    return subnets


def port_free(port):
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(('127.0.0.1', port))
        return True
    except OSError:
        return False


# --------------------------------------------------------------------------- preflight


def preflight(ctx):
    checks = []

    def add(name, ok, detail, fatal=True):
        checks.append({'check': name, 'ok': bool(ok), 'detail': detail, 'fatal': fatal})

    if not DOCKER:
        add('docker-cli', False, 'docker executable not found on PATH')
        return checks, None

    info_p = docker(ctx, 'info', '--format', '{{json .}}', check=False)
    if info_p.returncode:
        add('docker-engine', False, info_p.stderr[-400:])
        return checks, None
    info = json.loads(info_p.stdout)
    save(ctx, 'engine.json', {key: info.get(key) for key in
                              ('ServerVersion', 'OperatingSystem', 'KernelVersion', 'CgroupVersion', 'NCPU', 'MemTotal', 'Driver', 'DriverStatus')})
    add('docker-engine', info.get('OSType') == 'linux', f"{info.get('OperatingSystem')} / {info.get('ServerVersion')}")
    try:
        require_containerd(info.get('DriverStatus'))
        add('docker-image-store', True, 'containerd')
    except RuntimeError as error:
        add('docker-image-store', False, str(error))
    if ctx.cfg['docker'].get('requireDockerDesktop'):
        add('docker-desktop', 'Docker Desktop' in (info.get('OperatingSystem') or ''),
            info.get('OperatingSystem') or 'unknown')
    if ctx.cfg['budget'].get('enabled'):
        add('cgroup-v2', str(info.get('CgroupVersion')) == '2',
            f"CgroupVersion={info.get('CgroupVersion')} (budget correction reads memory.max)")

    limits_mib = sum(n['memoryMiB'] for n in ctx.nodes)
    reserve_mib = ctx.cfg['checks']['vmReserveMiB']
    vm_mib = (info.get('MemTotal') or 0) / 1024**2
    add('docker-vm-capacity', vm_mib >= limits_mib + reserve_mib,
        f'node limits {limits_mib}MiB + reserve {reserve_mib}MiB <= VM {vm_mib:.0f}MiB')
    add('docker-vm-cpu', (info.get('NCPU') or 0) >= max(n['cpus'] for n in ctx.nodes),
        f"VM {info.get('NCPU')} vCPU >= largest node {max(n['cpus'] for n in ctx.nodes)}")

    free_mib = free_memory_mib()
    add('host-memory-free', free_mib >= ctx.cfg['checks']['minHostFreeMiB'],
        f'{free_mib:.0f}MiB free >= {ctx.cfg["checks"]["minHostFreeMiB"]}MiB')

    disk_gib = shutil.disk_usage(str(ctx.root)).free / 1024**3
    add('disk-free', disk_gib >= ctx.cfg['checks']['minDiskGiB'],
        f'{disk_gib:.1f}GiB free >= {ctx.cfg["checks"]["minDiskGiB"]}GiB')

    port = int(ctx.cfg['cluster']['apiServerPort'])
    add('api-port-free', port_free(port), f'127.0.0.1:{port}')

    container_ids = docker(ctx, 'ps', '-aq', '--filter', f'label={KIND_LABEL}={ctx.cluster}', check=False)
    add('no-leftover-containers', not container_ids.stdout.strip(), 'no containers with the cluster label')
    network = docker(ctx, 'network', 'inspect', ctx.cfg['cluster']['dockerNetwork']['name'], check=False)
    add('no-leftover-network', network.returncode != 0,
        'network name already exists' if network.returncode == 0 else 'network name is free')
    add('no-ownership-marker', not (ctx.state / 'private' / 'owned').exists(),
        'state marker exists; run cleanup first' if (ctx.state / 'private' / 'owned').exists() else 'state marker absent')

    if not ctx.kind.exists():
        add('kind-binary', False, f'missing {ctx.kind}; download {ctx.cfg["kind"]["download"]}')
    else:
        digest = sha256_file(ctx.kind)
        add('kind-binary-sha256', digest == ctx.cfg['kind']['sha256'],
            f"{digest[:12]} == {ctx.cfg['kind']['sha256'][:12]}")
        version = kind(ctx, 'version', check=False)
        add('kind-version', version.returncode == 0 and ctx.cfg['kind']['version'] in version.stdout,
            version.stdout.strip() or version.stderr[-200:])

    if ctx.kind.exists():
        try:
            facts = capabilities(lambda *args, **kw: docker(ctx, *args, **kw).stdout,
                                 lambda *args, **kw: kind(ctx, *args, **kw).stdout,
                                 ctx.cfg['docker']['platform'])
            save(ctx, 'image-transport.json', facts)
            require_archive_support(facts)
            add('image-archive-platform', True, facts['platform'])
        except (RuntimeError, subprocess.TimeoutExpired) as error:
            add('image-archive-platform', False, str(error))

    candidates = [ipaddress.ip_network(ctx.cfg['cluster'][key], strict=False)
                  for key in ('podSubnet', 'serviceSubnet')]
    candidates.append(ipaddress.ip_network(ctx.cfg['cluster']['dockerNetwork']['subnet'], strict=False))
    existing = host_routes() + docker_subnets(ctx)
    overlaps = [f'{candidate} / {other}' for candidate in candidates for other in existing
                if candidate.overlaps(other)]
    add('network-cidr-overlap', not overlaps, '; '.join(overlaps) if overlaps else 'no overlap with host routes or Docker networks')

    for role in ('node', 'helper'):
        ref = ctx.cfg['images'][role]
        present = docker(ctx, 'image', 'inspect', ref, check=False).returncode == 0
        add(f'image-{role}', present, 'present' if present else 'missing; build will pull it', fatal=False)

    return checks, info


def check_command(ctx):
    (ctx.evidence / 'run.log').write_text('', encoding='utf-8')
    checks, _ = preflight(ctx)
    save(ctx, 'preflight.json', checks)
    log(ctx, 'preflight checks:')
    for item in checks:
        log(ctx, f"  {'OK  ' if item['ok'] else ('FAIL' if item['fatal'] else 'WARN')} {item['check']}: {item['detail']}")
    failed = [c for c in checks if c['fatal'] and not c['ok']]
    log(ctx, f'preflight {"PASSED" if not failed else "FAILED"} ({len(failed)} fatal failures)')
    return 0 if not failed else 1


# --------------------------------------------------------------------------- snapshot / isolation


def snapshot(ctx):
    default_kubeconfig = Path.home() / '.kube' / 'config'
    watched = {}
    for rel in ctx.cfg['checks'].get('watchPaths') or []:
        path = ctx.path(rel)
        watched[rel] = sha256_file(path) if path.exists() else None
    containers = [{'name': c.get('Names'), 'image': c.get('Image'), 'status': c.get('Status')}
                  for c in jsonlines(docker(ctx, 'ps', '-a', '--format', '{{json .}}', check=False).stdout)]
    networks = jsonlines(docker(ctx, 'network', 'ls', '--format', '{{json .}}', check=False).stdout)
    return {
        'checkedAtUtc': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
        'hostFreeMiB': free_memory_mib(),
        'defaultKubeconfigHash': sha256_file(default_kubeconfig) if default_kubeconfig.exists() else None,
        'watchedPaths': watched,
        'containers': containers,
        'networks': sorted(row['Name'] for row in networks),
    }


def save_isolation(ctx, before, after):
    save(ctx, 'isolation.json', {
        'defaultKubeconfigUnchanged': before['defaultKubeconfigHash'] == after['defaultKubeconfigHash'],
        'watchedPathsChanged': [key for key, digest in before['watchedPaths'].items()
                                if after['watchedPaths'].get(key) != digest],
        'containersBefore': before['containers'],
        'containersAfter': after['containers'],
        'networkNamesBefore': before['networks'],
        'networkNamesAfter': after['networks'],
        'hostFreeMiBBefore': round(before['hostFreeMiB'], 1),
        'hostFreeMiBAfter': round(after['hostFreeMiB'], 1),
    })


# --------------------------------------------------------------------------- build


def ensure_images(ctx):
    pulled = []
    for role in ('node', 'helper'):
        ref = ctx.cfg['images'][role]
        if docker(ctx, 'image', 'inspect', ref, check=False).returncode:
            log(ctx, f'pulling {role} image {ref}')
            pull(lambda *args, **kw: docker(ctx, *args, **kw).stdout, ref,
                 ctx.cfg['docker']['platform'], timeout=ctx.cfg['timeouts']['imagePullSeconds'],
                 log=lambda message: log(ctx, message))
            pulled.append(ref)
        image = json.loads(docker(ctx, 'image', 'inspect', ref).stdout)[0]
        actual_platform = image['Os'] + '/' + image['Architecture']
        if actual_platform != ctx.cfg['docker']['platform']:
            raise RuntimeError(f'Image {ref} has platform {actual_platform}, expected {ctx.cfg["docker"]["platform"]}')
    save(ctx, 'images.json', [{'image': ref,
                               'repoDigests': json.loads(docker(ctx, 'image', 'inspect', ref).stdout)[0]['RepoDigests']}
                              for ref in (ctx.cfg['images']['node'], ctx.cfg['images']['helper'])])
    save(ctx, 'versions.json', {
        'kind': kind(ctx, 'version').stdout.strip(),
        'kindSHA256': sha256_file(ctx.kind),
        'nodeImage': ctx.cfg['images']['node'],
        'helperImage': ctx.cfg['images']['helper'],
        'dockerContext': ctx.docker_context,
        'pulledThisRun': pulled,
    })


def create_cluster(ctx):
    cluster = ctx.cfg['cluster']
    network = cluster['dockerNetwork']
    config = {'kind': 'Cluster', 'apiVersion': 'kind.x-k8s.io/v1alpha4', 'name': ctx.cluster,
              'networking': {'apiServerAddress': cluster['apiServerAddress'],
                             'apiServerPort': cluster['apiServerPort'],
                             'podSubnet': cluster['podSubnet'],
                             'serviceSubnet': cluster['serviceSubnet']},
              'nodes': [{'role': n['role']} for n in ctx.nodes]}
    config_path = ctx.state / 'kind.json'
    config_path.write_text(json.dumps(config), encoding='utf-8')

    docker(ctx, 'network', 'create', '--subnet', network['subnet'],
           '--label', f"{network['labelKey']}={network['labelValue']}", network['name'])
    (ctx.state / 'private' / 'owned').write_text(ctx.cluster, encoding='utf-8')

    args = [ctx.kind, 'create', 'cluster', '--name', ctx.cluster, '--config', str(config_path),
            '--image', ctx.cfg['images']['node'], '--kubeconfig', str(ctx.kubeconfig),
            '--wait', f"{ctx.cfg['timeouts']['kindWaitSeconds']}s", '--retain']
    limited = set()
    with (ctx.evidence / 'create.log').open('w', encoding='utf-8') as logfile:
        process = subprocess.Popen([str(a) for a in args], stdout=logfile, stderr=logfile, env=ctx.env)
        started = time.monotonic()
        try:
            while process.poll() is None:
                if time.monotonic() - started > ctx.cfg['timeouts']['createSeconds']:
                    raise RuntimeError('kind create exceeded the configured time limit')
                if free_memory_mib() < 2048:
                    raise RuntimeError('host free memory fell below the safety guard during creation')
                for node in ctx.nodes:
                    if node['name'] not in limited and docker(ctx, 'inspect', node['name'], check=False).returncode == 0:
                        docker(ctx, 'update', '--cpus', node['cpus'],
                               '--memory', f"{node['memoryMiB']}m",
                               '--memory-swap', f"{node['memoryMiB']}m", node['name'])
                        limited.add(node['name'])
                time.sleep(0.5)
            if process.returncode:
                raise RuntimeError('kind create failed; inspect evidence/create.log')
        finally:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=15)
    for node in ctx.nodes:
        if node['name'] not in limited and docker(ctx, 'inspect', node['name'], check=False).returncode == 0:
            docker(ctx, 'update', '--cpus', node['cpus'], '--memory', f"{node['memoryMiB']}m",
                   '--memory-swap', f"{node['memoryMiB']}m", node['name'])
            limited.add(node['name'])
    if limited != {n['name'] for n in ctx.nodes}:
        raise RuntimeError('not every node received its container limit')

    k(ctx, 'wait', '--for=condition=Ready', 'node', '--all',
      '--timeout', f"{ctx.cfg['timeouts']['readySeconds']}s", timeout=ctx.cfg['timeouts']['readySeconds'] + 10)
    k(ctx, 'rollout', 'status', 'deployment/coredns', '-n', 'kube-system', '--timeout=60s')


def node_evidence(ctx, stage):
    nodes = json.loads(k(ctx, 'get', 'nodes', '-o', 'json').stdout)
    save(ctx, stage + '-nodes.json', nodes)
    inspect = json.loads(docker(ctx, 'inspect', *[n['name'] for n in ctx.nodes]).stdout)
    save(ctx, stage + '-limits.json', [{
        'name': n['Name'], 'id': n['Id'], 'memory': n['HostConfig']['Memory'],
        'memorySwap': n['HostConfig']['MemorySwap'], 'nanoCPUs': n['HostConfig']['NanoCpus'],
        'privileged': n['HostConfig']['Privileged'], 'oomKilled': n['State']['OOMKilled'],
    } for n in inspect])
    cgroups = {}
    for node in ctx.nodes:
        p = docker(ctx, 'exec', node['name'], 'sh', '-c',
                   'cat /sys/fs/cgroup/memory.max /sys/fs/cgroup/memory.swap.max /sys/fs/cgroup/cpu.max',
                   check=False)
        cgroups[node['name']] = p.stdout.splitlines()
    save(ctx, stage + '-cgroups.json', cgroups)
    (ctx.evidence / (stage + '-pods.txt')).write_text(k(ctx, 'get', 'pods', '-A', '-o', 'wide').stdout,
                                                      encoding='utf-8')
    return nodes


def apply(ctx, objects):
    k(ctx, 'apply', '-f', '-', stdin=json.dumps({'apiVersion': 'v1', 'kind': 'List', 'items': objects}))


def pod(ctx, name, command, cpu, memory, limit_memory, node):
    return {
        'apiVersion': 'v1', 'kind': 'Pod',
        'metadata': {'name': name, 'namespace': ctx.cfg['smoke']['namespace']},
        'spec': {
            'serviceAccountName': ctx.cfg['smoke']['serviceAccount'],
            'automountServiceAccountToken': False,
            'restartPolicy': 'Never',
            'containers': [{
                'name': name, 'image': ctx.cfg['images']['helper'], 'imagePullPolicy': 'Never',
                'command': command,
                'resources': {'requests': {'cpu': cpu, 'memory': memory},
                              'limits': {'cpu': cpu, 'memory': limit_memory}},
            }],
            'nodeSelector': {'kubernetes.io/hostname': node},
        },
    }


def load_helper_image(ctx):
    load_archive(lambda *args, **kw: docker(ctx, *args, **kw).stdout,
                 lambda *args, **kw: kind(ctx, *args, **kw).stdout,
                 [ctx.cfg['images']['helper']], ctx.cluster,
                 [node['name'] for node in ctx.nodes],
                 timeout=ctx.cfg['timeouts']['imageLoadSeconds'],
                 record=lambda facts: save(ctx, 'image-transport.json', facts))


def network_test(ctx):
    smoke = ctx.cfg['smoke']
    apply(ctx, [
        {'apiVersion': 'v1', 'kind': 'Namespace', 'metadata': {'name': smoke['namespace']}},
        {'apiVersion': 'v1', 'kind': 'ServiceAccount',
         'metadata': {'name': smoke['serviceAccount'], 'namespace': smoke['namespace']}},
    ])
    payload = smoke['payload']
    server = pod(ctx, 'server',
                 ['sh', '-c', f'mkdir -p /tmp/www; echo {payload} > /tmp/www/index.html; '
                              f'exec httpd -f -p {smoke["port"]} -h /tmp/www'],
                 '10m', '16Mi', '32Mi', smoke['serverNode'])
    server['metadata']['labels'] = {'app': smoke['service']}
    client = pod(ctx, 'client', ['sleep', '600'], '10m', '16Mi', '32Mi', smoke['clientNode'])
    apply(ctx, [server, client, {
        'apiVersion': 'v1', 'kind': 'Service',
        'metadata': {'name': smoke['service'], 'namespace': smoke['namespace']},
        'spec': {'selector': {'app': smoke['service']},
                 'ports': [{'port': smoke['port'], 'targetPort': smoke['port']}]},
    }])
    k(ctx, 'wait', '-n', smoke['namespace'], '--for=condition=Ready', 'pod/server', 'pod/client',
      '--timeout=60s')
    results = {}
    for name in (smoke['service'],
                 f"{smoke['service']}.{smoke['namespace']}.svc.cluster.local",
                 f"{smoke['service']}.{smoke['namespace']}.svc.cluster.local."):
        response = k(ctx, 'exec', '-n', smoke['namespace'], 'client', '--', 'wget', '-Y', 'off',
                     '-T', '4', '-qO-', f'http://{name}:{smoke["port"]}', check=False)
        results[name] = {'passed': response.returncode == 0 and payload in response.stdout,
                         'stdout': response.stdout, 'stderr': response.stderr}
    save(ctx, 'network.json', results)
    return results


def probes(ctx, stage):
    target = ctx.cfg['probes'].get('targetNode') or next(n['name'] for n in ctx.nodes if n['role'] == 'worker')
    apply(ctx, [
        pod(ctx, 'cpu-probe', ['sleep', '300'], ctx.cfg['probes']['cpuOver'], '16Mi', '32Mi', target),
        pod(ctx, 'memory-probe', ['sleep', '300'], '10m', ctx.cfg['probes']['memoryOver'],
            ctx.cfg['probes']['memoryOver'], target),
        pod(ctx, 'within-budget', ['sleep', '300'], ctx.cfg['probes']['withinCpu'],
            ctx.cfg['probes']['withinMemory'], ctx.cfg['probes']['withinMemory'], target),
    ])
    time.sleep(12)
    data = json.loads(k(ctx, 'get', 'pods', '-n', ctx.cfg['smoke']['namespace'], '-o', 'json').stdout)
    save(ctx, stage + '-probes.json', data)
    (ctx.evidence / (stage + '-events.txt')).write_text(
        k(ctx, 'get', 'events', '-n', ctx.cfg['smoke']['namespace'], '--sort-by=.metadata.creationTimestamp').stdout,
        encoding='utf-8')
    result = {}
    for item in data['items']:
        name = item['metadata']['name']
        if name.endswith('probe') or name == 'within-budget':
            result[name] = {'phase': item['status']['phase'], 'node': item['spec'].get('nodeName'),
                            'conditions': item['status'].get('conditions', [])}
    k(ctx, 'delete', 'pod', '-n', ctx.cfg['smoke']['namespace'], 'cpu-probe', 'memory-probe', 'within-budget',
      '--grace-period=1', '--wait=true', '--timeout=120s', timeout=150)
    save(ctx, stage + '-probe-result.json', result)
    return result


def probe_ok(result):
    for name in ('cpu-probe', 'memory-probe'):
        item = result[name]
        if item['phase'] != 'Pending':
            return False
        if not any(c['type'] == 'PodScheduled' and c['status'] == 'False' and
                   c.get('reason') == 'Unschedulable' and 'Insufficient' in c.get('message', '')
                   for c in item['conditions']):
            return False
    return result['within-budget']['phase'] == 'Running'


def correct_budget(ctx, baseline_nodes):
    capacities = {n['metadata']['name']: n['status']['capacity'] for n in baseline_nodes['items']}
    budget = ctx.cfg['budget']
    sys_cpu = parse_cpu(budget['systemReserved']['cpu'])
    sys_mem = parse_memory(budget['systemReserved']['memory'])
    kube_cpu = parse_cpu(budget['kubeReserved']['cpu'])
    kube_mem = parse_memory(budget['kubeReserved']['memory'])
    evict_mem = parse_memory(budget['evictionHard']['memory.available'])
    order = [n for n in ctx.nodes if n['role'] == 'worker'] + [n for n in ctx.nodes if n['role'] == 'control-plane']

    patches = {}
    expected = {}
    for node in order:
        name = node['name']
        config = json.loads(k(ctx, 'get', '--raw', f'/api/v1/nodes/{name}/proxy/configz').stdout)['kubeletconfig']
        (ctx.state / 'private' / (name + '-config-before.json')).write_text(json.dumps(config), encoding='utf-8')
        capacity = capacities[name]
        cpu_milli = parse_cpu(capacity['cpu'])
        mem_bytes = parse_memory(capacity['memory'])
        mask_cpu = cpu_milli - node['cpus'] * 1000
        mask_mem = mem_bytes - node['memoryMiB'] * 1024**2
        if mask_cpu < 0 or mask_mem < 0:
            raise RuntimeError(f'{name}: container limit exceeds reported capacity; refusing correction')
        config.update({
            'apiVersion': 'kubelet.config.k8s.io/v1beta1',
            'kind': 'KubeletConfiguration',
            'systemReserved': {'cpu': f'{mask_cpu + sys_cpu}m', 'memory': str(mask_mem + sys_mem)},
            'kubeReserved': dict(budget['kubeReserved']),
            'evictionHard': dict(budget['evictionHard']),
            'enforceNodeAllocatable': ['pods'],
        })
        docker(ctx, 'exec', '-i', name, 'sh', '-c', 'cat > /var/lib/kubelet/config.yaml',
               stdin=json.dumps(config))
        docker(ctx, 'exec', name, 'systemctl', 'restart', 'kubelet')
        expected_milli = node['cpus'] * 1000 - sys_cpu - kube_cpu
        expected_bytes = node['memoryMiB'] * 1024**2 - sys_mem - kube_mem - evict_mem
        patches[name] = {
            'capacityMaskCPU': mask_cpu, 'capacityMaskMemoryBytes': mask_mem,
            'actualSystemReserved': budget['systemReserved'], 'actualKubeReserved': budget['kubeReserved'],
            'effectiveSystemReserved': config['systemReserved'],
            'expectedAllocatableCPU': f'{expected_milli}m',
            'expectedAllocatableMemoryMiB': expected_bytes // 1024**2,
        }
        expected[name] = {'cpuMilli': expected_milli, 'memoryBytes': expected_bytes}
    save(ctx, 'budget-correction.json', patches)

    deadline = time.monotonic() + ctx.cfg['timeouts']['allocatableSeconds']
    while time.monotonic() < deadline:
        p = k(ctx, 'get', 'nodes', '-o', 'json', check=False)
        if p.returncode == 0:
            latest = json.loads(p.stdout)['items']
            ready = all(any(c['type'] == 'Ready' and c['status'] == 'True' for c in n['status']['conditions'])
                        for n in latest)
            exact = all(parse_cpu(n['status']['allocatable']['cpu']) == expected[n['metadata']['name']]['cpuMilli'] and
                        parse_memory(n['status']['allocatable']['memory']) == expected[n['metadata']['name']]['memoryBytes']
                        for n in latest)
            if exact and ready:
                return expected
        time.sleep(3)
    raise RuntimeError('corrected Allocatable did not converge; inspect configz and kubelet logs')


def samples(ctx):
    data = []
    for _ in range(3):
        data.append({
            'checkedAtUtc': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
            'hostFreeMiB': free_memory_mib(),
            'containers': jsonlines(docker(ctx, 'stats', '--no-stream', '--format', '{{json .}}',
                                           *[n['name'] for n in ctx.nodes]).stdout),
        })
        time.sleep(4)
    save(ctx, 'memory-samples.json', data)


def build(ctx, keep=False):
    ctx.state.mkdir(parents=True, exist_ok=True)
    (ctx.state / 'private').mkdir(parents=True, exist_ok=True)
    (ctx.evidence / 'run.log').write_text('', encoding='utf-8')
    checks, _ = preflight(ctx)
    save(ctx, 'preflight.json', checks)
    for item in checks:
        log(ctx, f"  {'OK  ' if item['ok'] else ('FAIL' if item['fatal'] else 'WARN')} {item['check']}: {item['detail']}")
    if any(c['fatal'] and not c['ok'] for c in checks):
        log(ctx, 'preflight failed; nothing was created')
        return 1

    before = snapshot(ctx)
    save(ctx, 'before.json', before)
    marker = ctx.state / 'private' / 'owned'
    passed = False
    try:
        ensure_images(ctx)
        log(ctx, 'creating cluster and applying container limits during startup')
        create_cluster(ctx)
        baseline = node_evidence(ctx, 'baseline')
        load_helper_image(ctx)
        log(ctx, 'checking cross-node DNS/Service and default scheduling budget')
        network = network_test(ctx)
        baseline_probes = probes(ctx, 'baseline') if ctx.cfg['budget'].get('enabled') else None
        expected = None
        if ctx.cfg['budget'].get('enabled'):
            log(ctx, 'applying kubelet budget correction')
            expected = correct_budget(ctx, baseline)
        corrected = node_evidence(ctx, 'corrected')
        final_probes = probes(ctx, 'corrected' if ctx.cfg['budget'].get('enabled') else 'final')
        samples(ctx)

        allocatable = {n['metadata']['name']: n['status']['allocatable'] for n in corrected['items']}
        allocatable_ok = True
        if expected:
            allocatable_ok = all(parse_cpu(v['cpu']) == expected[name]['cpuMilli'] and
                                 parse_memory(v['memory']) == expected[name]['memoryBytes']
                                 for name, v in allocatable.items())
        passed = allocatable_ok and probe_ok(final_probes) and all(v['passed'] for v in network.values())
        save(ctx, 'result.json', {
            'cluster': ctx.cluster, 'runtime': 'kind + Docker Desktop',
            'nodes': len(ctx.nodes), 'allocatable': allocatable,
            'expectedAllocatable': expected, 'budgetCorrection': ctx.cfg['budget'].get('enabled'),
            'network': network, 'baselineBudgetProbes': baseline_probes,
            'finalBudgetProbes': final_probes, 'passed': passed,
            'configSha256': sha256_file(ctx.config_path),
            'scriptSha256': sha256_file(Path(__file__).resolve()),
            'scope': 'capacity checks, scheduling probes and light smoke only; '
                     'no workload, PVC, metrics-server, restart or sustained-pressure validation',
        })
        log(ctx, f'result passed={passed}')
        return 0 if passed else 2
    finally:
        if not keep:
            cleanup(ctx)
            after = snapshot(ctx)
            save(ctx, 'after.json', after)
            save_isolation(ctx, before, after)
        else:
            log(ctx, f'cluster kept (marker present); kubeconfig: {ctx.kubeconfig}')


def correct_existing(ctx):
    """在已保留的集群上按当前 Capacity 重新校正 kubelet 预算，不重建集群。"""
    marker = ctx.state / 'private' / 'owned'
    if not marker.exists():
        raise RuntimeError('ownership marker missing; refusing to correct a cluster this tool did not create')
    require_containerd(json.loads(docker(ctx, 'info', '--format', '{{json .DriverStatus}}').stdout))
    containers = json.loads(docker(ctx, 'inspect', *[n['name'] for n in ctx.nodes]).stdout)
    for container in containers:
        labels = (container.get('Config') or {}).get('Labels') or {}
        if labels.get(KIND_LABEL) != ctx.cluster:
            raise RuntimeError(f"ownership mismatch; preserving container {container.get('Name')}")

    stamp = time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())
    ctx.evidence = ctx.evidence / f'{stamp}-budget-correction'
    ctx.evidence.mkdir(parents=True, exist_ok=True)
    log(ctx, 're-correcting kubelet budget on the retained cluster')
    current = json.loads(k(ctx, 'get', 'nodes', '-o', 'json').stdout)
    names = {n['metadata']['name'] for n in current['items']}
    expected_names = {n['name'] for n in ctx.nodes}
    if names != expected_names:
        raise RuntimeError(f'cluster node identity changed: {sorted(names)} != {sorted(expected_names)}')
    save(ctx, 'before-nodes.json', current)
    expected = correct_budget(ctx, current)
    corrected = json.loads(k(ctx, 'get', 'nodes', '-o', 'json').stdout)
    save(ctx, 'corrected-nodes.json', corrected)
    allocatable = {n['metadata']['name']: n['status']['allocatable'] for n in corrected['items']}
    passed = all(parse_cpu(v['cpu']) == expected[name]['cpuMilli'] and
                 parse_memory(v['memory']) == expected[name]['memoryBytes']
                 for name, v in allocatable.items())
    save(ctx, 'result.json', {
        'cluster': ctx.cluster, 'mode': 'correct-existing', 'nodes': len(ctx.nodes),
        'allocatable': allocatable, 'expectedAllocatable': expected,
        'configSha256': sha256_file(ctx.config_path), 'scriptSha256': sha256_file(Path(__file__).resolve()),
        'passed': passed,
        'scope': 'kubelet budget re-correction only; does not rebuild the cluster or touch workloads/PVC',
    })
    log(ctx, f'budget re-correction passed={passed}; evidence {ctx.evidence}')
    return 0 if passed else 2


# --------------------------------------------------------------------------- cleanup


def cleanup(ctx):
    marker = ctx.state / 'private' / 'owned'
    if not marker.exists():
        return
    for node in ctx.nodes:
        p = docker(ctx, 'inspect', node['name'], check=False)
        if p.returncode == 0:
            labels = json.loads(p.stdout)[0]['Config']['Labels'] or {}
            if labels.get(KIND_LABEL) != ctx.cluster:
                raise RuntimeError(f'ownership mismatch; preserving container {node["name"]}')
    network = ctx.cfg['cluster']['dockerNetwork']
    p = docker(ctx, 'network', 'inspect', network['name'], check=False)
    if p.returncode == 0:
        labels = json.loads(p.stdout)[0].get('Labels') or {}
        if labels.get(network['labelKey']) != network['labelValue']:
            raise RuntimeError('network ownership mismatch; preserving network')
    response = kind(ctx, 'delete', 'cluster', '--name', ctx.cluster, '--kubeconfig', str(ctx.kubeconfig),
                    timeout=180)
    (ctx.evidence / 'cleanup.log').write_text(response.stdout + response.stderr, encoding='utf-8')
    if docker(ctx, 'network', 'inspect', network['name'], check=False).returncode == 0:
        docker(ctx, 'network', 'rm', network['name'])
    marker.unlink()


# --------------------------------------------------------------------------- main


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('command', choices=['check', 'build', 'correct', 'cleanup'])
    parser.add_argument('--config', default=str(DEFAULT_CONFIG), help='cluster.json path')
    parser.add_argument('--keep', action='store_true', help='keep the cluster after a successful build')
    args = parser.parse_args(argv)

    try:
        ctx = Context(args.config)
    except Exception as exc:
        print(f'configuration error: {exc}', file=sys.stderr)
        return 1
    ctx.evidence.mkdir(parents=True, exist_ok=True)

    try:
        if args.command == 'check':
            return check_command(ctx)
        if args.command == 'cleanup':
            cleanup(ctx)
            return 0
        if args.command == 'correct':
            return correct_existing(ctx)
        return build(ctx, keep=args.keep)
    except Exception as exc:
        traceback.print_exc()
        save(ctx, 'error.json', {'error': str(exc), 'traceback': traceback.format_exc()})
        return 1


if __name__ == '__main__':
    sys.exit(main())
