"""GET-only four-site snapshot for shared Coverage and Race admission.

An incomplete or ambiguous site is never extrapolated into a placement. All
unbound ARC desired replicas are charged before new shared claims are booked.
"""
from concurrent.futures import ThreadPoolExecutor
import json
import os
import tempfile
import time
import urllib.request

import coverage_cs_capacity as cap

SITES = ('jed', 'mty', 'mnl2', 'ruh')
RACE_CPU_M = 7000
RACE_MEMORY_GIB = 14
RACE_WORK_GIB = 60


def _active_pods(pods, host):
    return [p for p in pods if p.get('spec', {}).get('nodeName') == host and
            p.get('status', {}).get('phase') not in ('Succeeded', 'Failed') and
            not p.get('metadata', {}).get('deletionTimestamp')]


def _unbound_demand(pools, sets, pods, host):
    cpu = mem = count = 0
    for pool in pools:
        template = pool['spec']['template']['spec']
        if template.get('nodeSelector', {}).get('kubernetes.io/hostname') != host:
            continue
        active = cap.runner_set(pool, sets)
        if active is None:
            raise ValueError('unverifiable ARC runner set')
        desired = active['spec'].get('replicas', 0)
        if type(desired) is not int or desired < 0:
            raise ValueError('invalid desired runner count')
        prefix = active['metadata']['name'] + '-runner-'
        bound = sum(p['metadata']['name'].startswith(prefix) and
                    p['metadata'].get('namespace') == cap.ARC_NAMESPACE for p in pods)
        waiting = max(0, desired - bound)
        cpu += cap.pod_request(template, 'cpu') * waiting
        mem += cap.pod_request(template, 'memory') * waiting
        count += waiting
    return cpu, mem, count


def _race_slots(pool, sets, pods, node):
    if pool is None:
        return 0
    meta, spec, status = pool['metadata'], pool['spec'], pool.get('status', {})
    template = spec['template']['spec']
    active = cap.runner_set(pool, sets)
    if (active is None or meta.get('deletionTimestamp') or status.get('phase') != 'Running'
            or status.get('observedGeneration', meta.get('generation')) != meta.get('generation')
            or spec.get('runnerScaleSetName') != meta['name']
            or template.get('nodeSelector', {}).get('kubernetes.io/hostname') != node['metadata']['name']
            or cap.node_availability(node, template)[0] is not True):
        return 0
    containers = [c for c in template['containers'] if c.get('name') == 'runner']
    if len(containers) != 1:
        return 0
    limits = containers[0].get('resources', {}).get('limits', {})
    if (cap.pod_request(template, 'cpu') > RACE_CPU_M or
            cap.pod_request(template, 'memory') > RACE_MEMORY_GIB * cap.GIB or
            cap.amount(limits.get('cpu', '0')) != 7 or
            cap.amount(limits.get('memory', '0')) != RACE_MEMORY_GIB * cap.GIB):
        return 0
    maximum = spec.get('maxRunners')
    current = status.get('currentRunners', 0)
    pending = status.get('pendingEphemeralRunners', 0)
    replicas = active['spec'].get('replicas', 0)
    if any(type(v) is not int or v < 0 for v in (maximum, current, pending, replicas)):
        return 0
    prefix = active['metadata']['name'] + '-runner-'
    bound = sum(p['metadata']['name'].startswith(prefix) and
                p['metadata'].get('namespace') == cap.ARC_NAMESPACE for p in pods)
    return max(0, maximum - max(current + pending, replicas, bound))


def _nodefs_gib(config, directory):
    base, ctx, token = cap.kubeconfig_connection(config, directory)
    headers = {'Accept': 'application/json'}
    if token:
        headers['Authorization'] = 'Bearer ' + token
    request = urllib.request.Request(base + '/api/v1/nodes/mo-standard-0/proxy/stats/summary', headers=headers)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                         urllib.request.HTTPSHandler(context=ctx), cap.NoRedirect())
    with opener.open(request, timeout=8) as response:
        raw = response.read(2 * 1024 * 1024 + 1)
    if len(raw) > 2 * 1024 * 1024:
        raise ValueError('node filesystem response too large')
    value = json.loads(raw)['node']['fs']['availableBytes']
    if type(value) is not int or value < 0:
        raise ValueError('invalid node filesystem availability')
    return value / cap.GIB


def read_site(site, config):
    if not isinstance(config, str) or not config:
        raise ValueError('missing read-only kubeconfig for ' + site)
    with tempfile.TemporaryDirectory(prefix='shared-pr-capacity-') as directory:
        get = cap.kube_reader({'kubeconfig': config, 'directory': directory})
        pools = get(cap.ARS_PATH, {})
        sets = get(cap.ERS_PATH, {})
        nodes = {n['metadata']['name']: n for n in get(cap.NODES_PATH, {})}
        drives = cap.eligible_work_drives(get)
        rows = []
        for number in range(3):
            host = 'mo-standard-' + str(number)
            node = nodes.get(host)
            if node is None:
                continue
            pods = _active_pods(get(cap.PODS_PATH, {'fieldSelector':
                f'spec.nodeName={host},status.phase!=Succeeded,status.phase!=Failed'}), host)
            cov_name = f'cs-{site}-nc-n{number}-pr-v1'
            cov = next((p for p in pools if p['metadata']['name'] == cov_name), None)
            active = cap.active_coverage_set(cov, sets) if cov else None
            offer = cap.pool_offer(cov, node, drives, pods, active) if active else None
            if offer is None:
                continue
            offer_row, _, _ = offer
            template = cov['spec']['template']['spec']
            if cap.node_availability(node, template)[0] is not True:
                continue
            alloc = node['status']['allocatable']
            wait_cpu, wait_mem, wait_pods = _unbound_demand(pools, sets, pods, host)
            cpu = int(cap.amount(alloc['cpu']) * 1000) - sum(cap.pod_request(p['spec'], 'cpu') for p in pods) - wait_cpu
            memory_bytes = int(cap.amount(alloc['memory'])) - sum(cap.pod_request(p['spec'], 'memory') for p in pods) - wait_mem
            free_pods = int(alloc['pods']) - len(pods) - wait_pods
            # A full work-PVC offer is a stricter bound than aggregate free CPU.
            coverage_slots = max(0, offer_row['slots'] - offer_row['pending'])
            race_slots = disk = 0
            if number == 0:
                race_name = f'cs-{site}-nc-n0-v1'
                race_pool = next((p for p in pools if p['metadata']['name'] == race_name), None)
                try:
                    disk = _nodefs_gib(config, directory)
                    race_slots = min(_race_slots(race_pool, sets, pods, node), int(disk // RACE_WORK_GIB))
                except Exception as error:
                    # Disk uncertainty removes Race eligibility on this node,
                    # not independently verified Coverage PVC capacity.
                    print('SHARED_PR_RACE_DISK_UNAVAILABLE site=' + site +
                          ' error=' + type(error).__name__, flush=True)
            rows.append(dict(site=site, node=host, verified=True, cpu_m=max(0, cpu),
                             memory_gib=max(0, memory_bytes / cap.GIB), pods=max(0, free_pods),
                             race_pool_free=race_slots, coverage_pool_free=coverage_slots,
                             coverage_disk_slots=coverage_slots, race_disk_free_gib=disk,
                             coverage_cpu_m=cap.pod_request(template, 'cpu'),
                             coverage_memory_gib=cap.pod_request(template, 'memory') / cap.GIB))
        if not rows:
            raise ValueError('no verified Coverage node at ' + site)
        return rows


def snapshot(configs):
    if set(configs) != set(SITES):
        raise ValueError('all four sites are required')
    def read_or_unavailable(site):
        try:
            return read_site(site, configs[site])
        except Exception as error:
            # A failed site is not a reason to use stale capacity from it.
            # The other sites may still serve this PR; disclose no kubeconfig.
            print('SHARED_PR_SITE_UNAVAILABLE site=' + site + ' error=' + type(error).__name__, flush=True)
            return []
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(read_or_unavailable, SITES))
    rows = [row for result in results for row in result]
    if not rows:
        raise ValueError('no verified CS site capacity available')
    return {'complete': True, 'captured_at': time.time(), 'nodes': rows,
            'site_status': {site: 'verified' if result else 'unavailable'
                            for site, result in zip(SITES, results)}}
