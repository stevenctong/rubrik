#!/usr/bin/env python3
"""
Title: delete_fileset_host.py
Description: Lists the Windows and Linux hosts and filesets in Rubrik Security Cloud (RSC), and deletes filesets and then hosts from a
CSV. Filesets are deleted through RSC (bulkDeleteFileset), with their snapshots expired immediately by default. Hosts are
then deleted through RSC (bulkDeleteHost) by default, or through the CDM REST API of one cluster (POST /v1/host/bulk-delete)
with --cdm-api. Each deletion step can also be run on its own.

Author: Steven Tong
GitHub: stevenctong
Date: 11/30/26
Updated: 12/14/26 (RSC default for hosts, --cdm-api, Windows and Linux, timestamps and elapsed times, 504 handling, --monitor-status, calls split by cluster, docs)

Requires Python 3.9+ and the 'requests' package.

The flow has three kinds of run:
  1. No --csv-path, no --sla: writes a CSV of every Windows and Linux host and fileset in RSC (all clusters), with each
     fileset's effective SLA and the host's osType, and stops. Nothing is changed. --windows-only or --linux-only lists just
     one of the two.
       python3 delete_fileset_host.py --rsc-service-account-json ./rsc-sa.json
       python3 delete_fileset_host.py --rsc-service-account-json ./rsc-sa.json --linux-only
  2. --sla <name>: the same CSV, limited to the filesets whose effective SLA name is <name> (exact, case-insensitive; an
     inherited SLA counts) and to the hosts that own them. Nothing is changed.
       python3 delete_fileset_host.py --rsc-service-account-json ./rsc-sa.json --sla 'Bronze'
  3. --csv-path <file>: deletes what is in the CSV. Review the CSV first (delete the rows you want to keep), then run with
     --dry-run, then without it. Hosts are deleted through RSC by default, on any cluster:
       python3 delete_fileset_host.py --rsc-service-account-json ./rsc-sa.json \\
         --csv-path ./rubrik_host_fileset_inventory_sla_Bronze-2026-12-14_120000.csv --dry-run
     Limit the deletion to the hosts on one cluster (a host on another cluster is skipped):
       python3 delete_fileset_host.py --rsc-service-account-json ./rsc-sa.json --cluster-name cluster01 \\
         --csv-path ./rubrik_host_fileset_inventory-2026-12-14_120000.csv --dry-run
     Or delete the hosts through the CDM REST API of one cluster instead (--cluster-name required):
       python3 delete_fileset_host.py --rsc-service-account-json ./rsc-sa.json --cdm-api --cluster-name cluster01 \\
         --csv-path ./rubrik_host_fileset_inventory-2026-12-14_120000.csv --dry-run
     Filesets only, or hosts only:
       python3 delete_fileset_host.py --rsc-service-account-json ./rsc-sa.json --csv-path ./hosts.csv --do-only-delete-fileset
       python3 delete_fileset_host.py --rsc-service-account-json ./rsc-sa.json --csv-path ./hosts.csv --do-only-delete-host
     Keep the snapshots of the deleted filesets as relics instead of expiring them:
       python3 delete_fileset_host.py --rsc-service-account-json ./rsc-sa.json --csv-path ./hosts.csv --relic-snapshots

How a deletion run (3) works
1. The CSV is read. It needs a hostId column, and a filesetId column for the filesets (the CSVs from runs 1 and 2 and the status
   CSV of a deletion run all have them, so a status CSV can be fed back in to retry what is left). Other columns are labels: an
   older inventory CSV without osType works, and the host, cluster and SLA columns are not used to find anything.
   Each hostId and filesetId is looked up in RSC by its id, never by name. An id is unique in RSC, so a row names exactly one fileset
   and one host, and the cluster each is on comes from RSC (not from the cluster columns of the CSV).
2. The Windows and Linux host and fileset inventory is read fresh from RSC (always both, so every host in the CSV is found,
   --windows-only and --linux-only are not allowed here), and the script prints how many hosts and filesets are in the
   CSV, how many are still in RSC and how many are already gone.
3. Shows the plan and asks you to confirm with y or yes (--dry-run shows the plan only, --skip-confirm skips the prompt).
4. Deletes the filesets in the CSV through RSC, --batch-size per call, one call at a time. A call never holds objects of more than
   one cluster: RSC rejects such a call ("cannot apply this operation to objects from more than one cluster in a single request"),
   so the filesets are grouped by cluster first and each cluster gets its own calls (the hosts in step 6 are grouped the same way).
   Each call waits for RSC to answer (or time out), then the script waits --batch-delay-sec before the next call. By default the
   snapshots are expired immediately (preserveSnapshots=false). --relic-snapshots keeps them instead, as relics in Unmanaged Objects.
5. Reads the inventory again (a snapshot, or a wait with --wait-for-filesets-sec) to see which filesets RSC has removed.
6. Deletes the hosts, --batch-size per call, one of two ways:
     - default: through RSC (bulkDeleteHost, by RSC host id). --cluster-name is optional, and limits the HOST deletion to that
       cluster when given (it does not limit the filesets: every fileset of the CSV is deleted, on whatever cluster it is),
     - with --cdm-api: from the CDM cluster named by --cluster-name (required), through its REST API (POST /v1/host/bulk-delete,
       by CDM host id, found from the host name).
   A host is deleted only when it has NO filesets left in RSC. A host is skipped, with the reason in the status CSV, when:
     - it still has a fileset that is not in the CSV (only the filesets in the CSV are ever deleted),
     - a fileset from the CSV is still in RSC (deletion not finished or failed),
     - it is registered to a different cluster than --cluster-name (when --cluster-name is given),
     - (--cdm-api only) it is not found, or found more than once, on the CDM cluster.
   Afterward the host list is read again (the RSC inventory, or the CDM host list with --cdm-api) to confirm each host is gone.
   The reply of the delete call is not trusted.
7. Writes the status CSV and prints a summary. The exit code is 1 when anything was skipped, failed, or is still present.
   Without --monitor-status the inventory is read only at two points: once after the fileset step (step 5, or a wait with
   --wait-for-filesets-sec) and once after the host step (step 6). Each is a snapshot right after the calls, so a delete that RSC is
   still working on shows as Still present, and a host that was left out because its filesets had not gone is not retried in the run.

Output files (both CSVs are written every run, also with --dry-run for the status CSV):
  <prefix>host_fileset_inventory[_sla_<name>]-<time>.csv   run 1 and 2: one row per fileset (a host with none gets one row), with osType,
                                                           the effective SLA, and the ids a deletion run needs (hostId, filesetId, clusterId)
                                                           (windows_ or linux_ instead of host_ with --windows-only or --linux-only)
  <prefix>delete_fileset_host_status-<time>.csv            run 3: every CSV row with filesetStatus, finalFileset, filesetDetail,
                                                           hostStatus, finalHost, hostDetail and the ids. Written before anything is sent
                                                           and rewritten after every call and every monitor poll.
The CSV you pass in is never modified.

Every console line starts with the time it was printed ([HH:MM:SS]; the run start line has the date), each delete call prints how
long it took, each step and read prints its elapsed time, and the run ends with the total run time.

A gateway timeout from RSC or the cluster (HTTP 502, 503 or 504, or a GraphQL error with one of those codes, which RSC sends after
about 300 seconds) is not a failure: the request was sent and may still finish. Those fileset or host deletes are marked
"Delete not confirmed", and the fresh read afterward shows what really happened. Rerun the same command to retry what is left.

--monitor-status: many deletes time out (RSC answers with its own gateway timeout after about 300 seconds) while RSC goes on deleting in
the background, so right after the calls most filesets and hosts still look present. With --monitor-status the run does not stop at those
two snapshots. After the delete steps it:
  1. Reads the inventory (and the CDM host list with --cdm-api) and fills finalFileset and finalHost for every row. A fileset or host that
     is gone moves from Delete submitted / Delete not confirmed to Deleted. It prints how many filesets and hosts are still in RSC and
     how many went away since the last poll.
  2. Deletes a host that was left out only because its filesets were not gone yet, as soon as a poll shows they are (the usual batches).
     A host with a fileset that is not in the CSV, on another cluster and so on is still never deleted.
  3. Never sends a delete again for a fileset or host that was already sent. That call may still be running, so the monitor only watches.
  4. If something is still present it prints "Next poll in 5 minutes" (--monitor-interval-sec) and reads the inventory again. It stops when
     nothing of the CSV is left, or when nothing more was removed for 3 polls in a row (--monitor-retries, 15 minutes of checking at the
     5 minute interval). Any removal starts the count again, and so does a poll right after the monitor sent host deletes.
  5. Saves the status CSV after every poll and prints what is still in RSC when it stops. If it stalls out, rerun the same command: what is
     already gone is reported as Already gone, and the rest is picked up again.
There is no time limit. Press Ctrl+C at any time to stop. Exit code: 0 when everything is gone and nothing was skipped, 1 if anything is
still present or was skipped, 130 on Ctrl+C. It is ignored with --dry-run and needs --csv-path.

Only the filesets and hosts in the CSV are changed. A fileset or host that is no longer in RSC is reported as already gone.
Fileset deletion is asynchronous in RSC. Right after the call the filesets may still be listed, so their hosts are skipped. Wait
and rerun the same command with --do-only-delete-host, or use --wait-for-filesets-sec so the run waits for RSC itself, or use
--monitor-status to have the run follow it through and delete the hosts as their filesets go.

One step only:
  --do-only-delete-fileset   delete the filesets in the CSV, no host deletion, --cluster-name not needed
  --do-only-delete-host      delete the hosts in the CSV that have no filesets left, no fileset deletion

CDM host deletion (--cdm-api) goes through the REST API of one cluster node. The node address is read from RSC for
--cluster-name (or give one with --cdm-cluster-address), and the same service account JSON logs in to it (client_id and
client_secret). The CDM reply of POST /v1/host/bulk-delete was not captured, so any 2xx answer counts as accepted and the
re-read of the host list decides whether the host is gone. Without --cdm-api none of this is used.

Authentication uses an RSC Service Account JSON (client_id, client_secret, access_token_uri):
  RSC Settings -> Users -> Service Account -> create one with an appropriate role, download the JSON.
"""

import argparse
import csv
import json
import os
import re
import sys
import time
import urllib.parse
from collections import Counter
from datetime import datetime, timedelta

import requests

### CONSTANTS ###

PAGE_SIZE = 100
CDM_PAGE_SIZE = 100
COLORS = {'red': '31', 'green': '32', 'yellow': '33', 'cyan': '36'}
PLAN_LIST_LIMIT = 20
DEFAULT_BATCH_DELAY = 60      # seconds to pause between the batches of one step
DEFAULT_CALL_TIMEOUT = 900    # seconds to wait for each bulk call
WAIT_POLL_SEC = 30            # seconds between inventory checks with --wait-for-filesets-sec
DEFAULT_MONITOR_INTERVAL = 300    # seconds between the inventory polls of --monitor-status
DEFAULT_MONITOR_RETRIES = 3       # polls in a row with nothing newly removed before --monitor-status stops
INVENTORY_COLUMNS = ['host', 'osType', 'cluster', 'connectivity', 'filesetName', 'filesetId', 'filesetTemplate', 'effectiveSla',
                     'hostId', 'clusterId']
STATUS_COLUMNS = ['host', 'osType', 'cluster', 'filesetName', 'filesetId', 'effectiveSla', 'filesetStatus', 'finalFileset',
                  'filesetDetail', 'hostStatus', 'finalHost', 'hostDetail', 'hostId', 'cdmHostId', 'clusterId']

### GRAPHQL ###

Q_CLUSTER_BY_NAME = '''query ClusterByNameQuery($filter: ClusterFilterInput) {
    allClusterConnection(filter: $filter, sortBy: ClusterName, sortOrder: ASC) {
      nodes {
        id
        name
      }
    }
  }'''

Q_CLUSTER_NODES = '''query ClusterNodesListQuery($uuid: UUID!) {
    cluster(clusterUuid: $uuid) {
      id
      clusterNodeConnection {
        nodes {
          id
          status
          ipAddress
        }
      }
    }
  }'''

Q_HOST_INVENTORY = '''query HostFilesetInventoryQuery($hostRoot: HostRoot!, $first: Int!, $after: String, $filter: [Filter!]!, $childFilter: [Filter!]) {
    physicalHosts(hostRoot: $hostRoot, filter: $filter, first: $first, after: $after, sortBy: NAME, sortOrder: ASC) {
      edges {
        node {
          id
          name
          osType
          cluster {
            id
            name
          }
          connectionStatus {
            connectivity
            timestampMillis
          }
          physicalChildConnection(typeFilter: [LinuxFileset, WindowsFileset], filter: $childFilter) {
            edges {
              node {
                id
                name
                objectType
                effectiveSlaDomain {
                  id
                  name
                }
                ... on WindowsFileset {
                  filesetTemplate {
                    id
                    name
                  }
                }
                ... on LinuxFileset {
                  filesetTemplate {
                    id
                    name
                  }
                }
              }
            }
          }
        }
      }
      pageInfo {
        endCursor
        hasNextPage
      }
    }
  }'''

M_DELETE_FILESETS = '''mutation DeleteFilesetsMutation($ids: [String!]!, $preserveSnapshots: Boolean) {
    bulkDeleteFileset(input: {ids: $ids, preserveSnapshots: $preserveSnapshots}) {
      success
    }
  }'''

M_DELETE_HOSTS = '''mutation DeleteHostsMutation($ids: [String!]!) {
    bulkDeleteHost(input: {ids: $ids}) {
      success
    }
  }'''

### HELPERS ###


class Stop(Exception):
    """A run-stopping error with a message meant for the user."""


class Unconfirmed(RuntimeError):
    """The call may or may not have been done: no answer in time, or a gateway timeout (HTTP 502, 503 or 504, or a GraphQL error
    whose code is one of them). The request was sent, so the work may still be running or may have finished: the result is not
    known, which is not a failure."""


GATEWAY_CODES = (502, 503, 504)


class Ctx(object):
    def __init__(self, args):
        self.args = args
        self.session = requests.Session()
        self.verify = False
        self.sa = None              # the parsed service account JSON
        self.rsc_endpoint = None
        self.rsc_headers = None
        self.cdm_base = None        # https://<cluster node>/api
        self.cdm_headers = None
        self.cdm_session = None     # CDM session id, deleted when the run ends
        self.cdm_address = None
        self.timeout = args.timeout_sec if args.timeout_sec is not None else DEFAULT_CALL_TIMEOUT
        self.out_time = datetime.now().strftime('%Y-%m-%d_%H%M%S')
        self.status_path = None
        self.start = time.monotonic()   # for the total run time


def say(text='', color=None):
    """Print a line that starts with the time of day, so the log shows when everything happened and how long it took. A blank
    line stays blank."""
    if text != '':
        text = '[%s] %s' % (datetime.now().strftime('%H:%M:%S'), text)
    if color and sys.stdout.isatty():
        print('\033[%sm%s\033[0m' % (COLORS[color], text))
    else:
        print(text)
    sys.stdout.flush()


def die(text):
    print(text, file=sys.stderr)
    sys.exit(1)


def ieq(a, b):
    return ('' if a is None else str(a)).casefold() == ('' if b is None else str(b)).casefold()


def ikey(value):
    return ('' if value is None else str(value)).strip().lower()


def dig(obj, *keys):
    for key in keys:
        if isinstance(obj, dict):
            obj = obj.get(key)
        else:
            return None
    return obj


def fmt_cell(value):
    return '' if value is None else str(value)


def write_csv(path, rows, columns):
    with open(path, 'w', newline='', encoding='utf-8') as handle:
        writer = csv.writer(handle, quoting=csv.QUOTE_ALL, lineterminator='\n')
        writer.writerow(columns)
        for row in rows:
            writer.writerow([fmt_cell(row.get(col)) for col in columns])


def chunks(items, size):
    return [items[i:i + size] for i in range(0, len(items), size)]


def batches_by_cluster(items, size):
    """Split items into calls of up to size, never mixing clusters: RSC rejects a bulk call that holds objects of more than one cluster
    ("cannot apply this operation to objects from more than one cluster in a single request"). Each item is a dict with a clusterId
    (a status row, or a host plan entry). The clusters keep the order of their first item, and so do the items within a cluster, so a
    cluster's calls go out together before the next cluster's."""
    out = []
    for _, group in group_by(items, lambda x: ikey(x.get('clusterId'))):
        out.extend(chunks(group, size))
    return out


def group_by(items, key_func):
    groups = {}
    order = []
    for item in items:
        key = key_func(item)
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(item)
    return [(key, groups[key]) for key in order]


def format_duration(seconds):
    """1800 -> '30 minutes', 90 -> '1 minute 30 seconds'."""
    minutes, secs = divmod(int(seconds), 60)
    parts = []
    if minutes:
        parts.append('%d minute%s' % (minutes, '' if minutes == 1 else 's'))
    if secs or not parts:
        parts.append('%d second%s' % (secs, '' if secs == 1 else 's'))
    return ' '.join(parts)


def took(start):
    """' (took 12s)' for the time since start, with minutes and seconds added from one minute on: ' (took 300s, 5m 0s)'."""
    secs = round(time.monotonic() - start)
    if secs >= 60:
        return ' (took %ds, %dm %ds)' % (secs, secs // 60, secs % 60)
    return ' (took %ds)' % secs


def pause_before_batch(ctx, number, total, label):
    """Wait --batch-delay-sec before every batch after the first of a step. Returns the time the batch started."""
    delay = ctx.args.batch_delay_sec
    if number > 1 and delay > 0:
        say('  Waiting %ds before %s call %d/%d (--batch-delay-sec)' % (delay, label, number, total))
        time.sleep(delay)
    return time.monotonic()


def announce_batch(ctx, label, number, total, batch, total_items, done=0, cluster=''):
    """One line before each call. done is how many items the earlier calls held (the calls are not all the same size once they are split by
    cluster), cluster is the name of the cluster this call is for."""
    first = done + 1
    last = done + len(batch)
    say('  Submitting %s batch %d/%d: %d-%d of %d (%d%s). Waiting up to %ds (%s) for the API reply.' % (
        label, number, total, first, last, total_items, len(batch), (' on %s' % cluster) if cluster else '', ctx.timeout, format_duration(ctx.timeout)))
    if number < total:
        say('  After the reply or timeout, the next batch waits %ds (--batch-delay-sec). Status is not polled between batches.'
            % ctx.args.batch_delay_sec)
    else:
        say('  Last batch. Status is checked in a fresh read afterward, not between batches.')


def unique_clusters(items):
    return unique_ordered(ikey(x.get('clusterId')) for x in items)


def unique_ordered(values):
    seen = set()
    out = []
    for value in values:
        if value not in seen:
            seen.add(value)
            out.append(value)
    return out


def slug(text):
    return re.sub(r'[^A-Za-z0-9]+', '_', str(text)).strip('_') or 'sla'


### RSC ACCESS ###


def configure_tls(ctx):
    """TLS certificate verification is off unless --verify-ssl is given."""
    if ctx.args.verify_ssl:
        ctx.verify = True
    else:
        ctx.verify = False
        requests.packages.urllib3.disable_warnings(requests.packages.urllib3.exceptions.InsecureRequestWarning)
        say('Note: TLS certificate verification is off (add --verify-ssl to turn it on).', 'yellow')


def authenticate(ctx):
    path = ctx.args.rsc_service_account_json
    say('Reading Service Account file: %s' % path)
    try:
        with open(path, encoding='utf-8-sig') as handle:
            sa = json.load(handle)
        if not isinstance(sa, dict):
            raise ValueError('the JSON is not an object')
    except Exception as exc:
        raise Stop("Failed to read Service Account JSON at '%s': %s" % (path, exc))
    missing = [k for k in ('client_id', 'client_secret', 'access_token_uri') if sa.get(k) is None]
    if missing:
        raise Stop('Service Account JSON is missing required fields: %s' % ', '.join(missing))
    ctx.sa = sa
    payload = {'grant_type': 'client_credentials', 'client_id': sa['client_id'], 'client_secret': sa['client_secret']}
    try:
        resp = ctx.session.post(sa['access_token_uri'], json=payload, timeout=(15, 60), verify=ctx.verify)
        resp.raise_for_status()
        token = resp.json().get('access_token')
    except Exception as exc:
        raise Stop('RSC authentication failed: %s' % exc)
    if token is None:
        raise Stop('RSC returned a response but no access token was included.')
    rubrik_url = sa['access_token_uri'].replace('/api/client_token', '')
    ctx.rsc_endpoint = rubrik_url + '/api/graphql'
    ctx.rsc_headers = {'Content-Type': 'application/json', 'Accept': 'application/json', 'Authorization': 'Bearer %s' % token}
    say('Connected to RSC: %s' % rubrik_url, 'green')


def invoke_rsc(ctx, query, variables=None, read_timeout=300):
    """Send a GraphQL request and return the data. Raises Unconfirmed when RSC does not answer in time or answers with a gateway
    timeout, and RuntimeError on any other HTTP or GraphQL error."""
    payload = {'query': query, 'variables': variables or {}}
    try:
        resp = ctx.session.post(ctx.rsc_endpoint, json=payload, headers=ctx.rsc_headers, timeout=(15, read_timeout), verify=ctx.verify)
    except requests.exceptions.Timeout:
        raise Unconfirmed('no answer from RSC within %ds' % read_timeout)
    except requests.exceptions.RequestException as exc:
        raise RuntimeError('RSC request failed: %s' % exc)
    if resp.status_code in GATEWAY_CODES:
        raise Unconfirmed('RSC returned HTTP %d: %s' % (resp.status_code, resp.text[:300]))
    if resp.status_code >= 400:
        raise RuntimeError('RSC returned HTTP %d: %s' % (resp.status_code, resp.text[:500]))
    body = resp.json()
    if body.get('errors'):
        # RSC can answer HTTP 200 with its own gateway timeout inside the errors (for example after 300 seconds). The work may
        # still be running on RSC, so that is not a failure either.
        gateway = [c for c in (dig(e, 'extensions', 'code') for e in body['errors'] if isinstance(e, dict)) if c in GATEWAY_CODES]
        if gateway:
            raise Unconfirmed('RSC answered with a gateway timeout (code %s): %s' % (gateway[0], json.dumps(body['errors'], separators=(',', ':'))))
        raise RuntimeError(json.dumps(body['errors'], separators=(',', ':')))
    return body.get('data') or {}


def paginate(ctx, query, base_variables, root_key):
    nodes = []
    after = None
    while True:
        variables = dict(base_variables)
        if after:
            variables['after'] = after
        result = invoke_rsc(ctx, query, variables).get(root_key) or {}
        for edge in result.get('edges') or []:
            nodes.append(edge.get('node'))
        page = result.get('pageInfo') or {}
        after = page.get('endCursor')
        if not page.get('hasNextPage') or not after:
            break
    return nodes


def get_cluster(ctx, name):
    data = invoke_rsc(ctx, Q_CLUSTER_BY_NAME, {'filter': {'name': [name]}})
    nodes = [n for n in (dig(data, 'allClusterConnection', 'nodes') or []) if ieq(n.get('name'), name)]
    if not nodes:
        raise Stop('No cluster found with the exact name: %s' % name)
    if len(nodes) >= 2:
        raise Stop('More than one cluster has the name: %s' % name)
    return nodes[0]['id'], nodes[0]['name']


def host_roots(args):
    """The (host root, OS label) pairs to read: both by default, one with --windows-only or --linux-only. A deletion run
    (--csv-path) never has either flag, so it always reads both and every host in the CSV can be found."""
    roots = []
    if not args.linux_only:
        roots.append(('WINDOWS_HOST_ROOT', 'Windows'))
    if not args.windows_only:
        roots.append(('LINUX_HOST_ROOT', 'Linux'))
    return roots


def os_scope(args):
    """'Windows', 'Linux' or 'Windows and Linux', for messages."""
    return ' and '.join(label for _, label in host_roots(args))


def file_label(args):
    """'windows', 'linux' or 'host', for the name of the inventory CSV."""
    roots = host_roots(args)
    return roots[0][1].lower() if len(roots) == 1 else 'host'


def read_inventory(ctx):
    """Every Windows and Linux host (or one of them with --windows-only or --linux-only) on every cluster, with its live filesets
    and each fileset's effective SLA (relic, replicated and KUPR hosts and ghost or relic filesets excluded). One query per host
    root. Returns a list of dicts: hostId, host, os (Windows or Linux), cluster, clusterId, connectivity and filesets (id, name,
    template, sla, slaId)."""
    hosts = []
    for root, label in host_roots(ctx.args):
        variables = {
            'hostRoot': root,
            'first': PAGE_SIZE,
            'filter': [
                {'field': 'IS_RELIC', 'texts': ['false']},
                {'field': 'IS_REPLICATED', 'texts': ['false']},
                {'field': 'IS_KUPR_HOST', 'texts': ['false']},
            ],
            'childFilter': [
                {'field': 'IS_GHOST', 'texts': ['false']},
                {'field': 'IS_RELIC', 'texts': ['false']},
            ],
        }
        for node in paginate(ctx, Q_HOST_INVENTORY, variables, 'physicalHosts'):
            if not node or not node.get('id'):
                continue
            filesets = []
            for edge in dig(node, 'physicalChildConnection', 'edges') or []:
                fs = (edge or {}).get('node') or {}
                if not fs.get('id'):
                    continue
                filesets.append({
                    'id': fs['id'], 'name': fs.get('name') or '', 'template': dig(fs, 'filesetTemplate', 'name') or '',
                    'sla': dig(fs, 'effectiveSlaDomain', 'name') or '', 'slaId': dig(fs, 'effectiveSlaDomain', 'id') or '',
                })
            hosts.append({
                'hostId': node['id'], 'host': node.get('name') or '', 'os': label, 'cluster': dig(node, 'cluster', 'name') or '',
                'clusterId': dig(node, 'cluster', 'id') or '', 'connectivity': dig(node, 'connectionStatus', 'connectivity') or '',
                'filesets': filesets,
            })
    return hosts


### CDM ACCESS ###


def cdm_url(ctx, path):
    return '%s%s' % (ctx.cdm_base, path)


def cdm_find_node_addresses(ctx, cluster_id, cluster_name):
    """The IP addresses of the nodes of the cluster, read from RSC (any node of a CDM cluster can answer the REST API), the nodes
    whose status is OK first."""
    say("Cluster '%s' (%s): reading its nodes from RSC" % (cluster_name, cluster_id))
    data = invoke_rsc(ctx, Q_CLUSTER_NODES, {'uuid': cluster_id})
    nodes = dig(data, 'cluster', 'clusterNodeConnection', 'nodes') or []
    usable = [n for n in nodes if n.get('ipAddress')]
    if not usable:
        raise Stop("RSC returned no node IP addresses for cluster '%s'. Give a node with --cdm-cluster-address." % cluster_name)
    usable.sort(key=lambda n: 0 if ieq(n.get('status'), 'OK') else 1)
    say('  Nodes: %s' % ', '.join('%s (%s)' % (n['ipAddress'], n.get('status')) for n in usable))
    return [n['ipAddress'] for n in usable]


def cdm_authenticate(ctx, cluster_id, cluster_name):
    """Log in to a CDM cluster node with the service account: POST /api/v1/service_account/session with the client_id and
    client_secret. Sets the bearer token and the session id."""
    sa = ctx.sa
    missing = [k for k in ('client_id', 'client_secret') if sa.get(k) is None]
    if missing:
        raise Stop('Service Account JSON is missing required fields: %s' % ', '.join(missing))
    if ctx.args.cdm_cluster_address:
        addresses = [ctx.args.cdm_cluster_address.strip()]
        say('Using the CDM node given with --cdm-cluster-address: %s' % addresses[0])
    else:
        addresses = cdm_find_node_addresses(ctx, cluster_id, cluster_name)
    errors = []
    body = None
    address = None
    for candidate in addresses:
        ctx.cdm_base = 'https://%s/api' % candidate
        try:
            resp = ctx.session.post(cdm_url(ctx, '/v1/service_account/session'),
                                    json={'serviceAccountId': sa['client_id'], 'secret': sa['client_secret']},
                                    timeout=(15, 60), verify=ctx.verify)
            resp.raise_for_status()
            body = resp.json()
            if not body.get('token'):
                raise RuntimeError('the cluster answered but returned no bearer token')
            address = candidate
            break
        except Exception as exc:
            errors.append('%s: %s' % (candidate, exc))
            say('  CDM login failed on %s: %s' % (candidate, exc), 'yellow')
            body = None
    if body is None:
        raise Stop('CDM authentication failed on every node tried (%s).' % '; '.join(errors))
    ctx.cdm_address = address
    ctx.cdm_session = body.get('sessionId')
    ctx.cdm_headers = {'Content-Type': 'application/json', 'Accept': 'application/json', 'Authorization': 'Bearer %s' % body['token']}
    say('Connected to the CDM cluster through node %s' % address, 'green')


def cdm_logout(ctx):
    """Delete the CDM session. Never raises: a failed logout must not change the result of the run."""
    if not ctx.cdm_session or not ctx.cdm_base:
        return
    try:
        ctx.session.delete(cdm_url(ctx, '/v1/session/%s' % urllib.parse.quote(str(ctx.cdm_session), safe='')),
                           headers=ctx.cdm_headers, timeout=(15, 60), verify=ctx.verify)
        say('CDM session deleted.')
    except Exception as exc:
        say('Could not delete the CDM session: %s' % exc, 'yellow')
    ctx.cdm_session = None


def cdm_call(ctx, method, path, params=None, body=None, read_timeout=300):
    """One CDM REST call. Raises Unconfirmed on a read timeout or a gateway timeout and RuntimeError on any other error. Returns
    the parsed JSON (or None for an empty reply)."""
    try:
        resp = ctx.session.request(method, cdm_url(ctx, path), params=params, json=body, headers=ctx.cdm_headers,
                                   timeout=(15, read_timeout), verify=ctx.verify)
    except requests.exceptions.Timeout:
        raise Unconfirmed('no answer from the CDM cluster within %ds' % read_timeout)
    except requests.exceptions.RequestException as exc:
        raise RuntimeError('CDM request failed: %s' % exc)
    if resp.status_code in GATEWAY_CODES:
        raise Unconfirmed('CDM returned HTTP %d: %s' % (resp.status_code, resp.text[:300]))
    if resp.status_code >= 400:
        raise RuntimeError('CDM returned HTTP %d: %s' % (resp.status_code, resp.text[:500]))
    if not resp.content:
        return None
    try:
        return resp.json()
    except ValueError:
        return None


def cdm_paged(ctx, path, params):
    """Every entry of a CDM list call that returns {hasMore, data, total}, using limit and offset."""
    out = []
    offset = 0
    while True:
        query = dict(params)
        query['limit'] = CDM_PAGE_SIZE
        query['offset'] = offset
        reply = cdm_call(ctx, 'GET', path, params=query) or {}
        data = reply.get('data') or []
        out.extend(data)
        if not reply.get('hasMore') or not data:
            break
        offset += len(data)
    return out


def read_cdm_hosts(ctx):
    """The hosts of the CDM cluster (this cluster only, primary_cluster_id=local), Windows and Linux. No operating system filter
    is sent: the hosts are matched by name, and the CDM value for the Linux type was not captured. The cost is a longer host
    list to read and to match against, and a Windows and a Linux host with the same name on one cluster counts as ambiguous."""
    return cdm_paged(ctx, '/v1/host', {'primary_cluster_id': 'local', 'sort_by': 'hostname', 'sort_order': 'asc'})


def index_cdm_hosts(cdm_hosts):
    """Lower-case host name -> the CDM hosts with that name (a host is reachable by its hostname and by its name)."""
    by_name = {}
    for host in cdm_hosts:
        for name in set(ikey(host.get(k)) for k in ('hostname', 'name') if host.get(k)):
            by_name.setdefault(name, []).append(host)
    return by_name


### INVENTORY RUNS (no CSV) ###


def inventory_rows(hosts):
    """One row per fileset, and one row for a host that has no filesets."""
    rows = []
    for h in hosts:
        base = {'host': h['host'], 'osType': h['os'], 'cluster': h['cluster'], 'connectivity': h['connectivity'],
                'hostId': h['hostId'], 'clusterId': h['clusterId']}
        if not h['filesets']:
            rows.append(dict(base))
        for f in h['filesets']:
            rows.append(dict(base, filesetName=f['name'], filesetId=f['id'], filesetTemplate=f['template'], effectiveSla=f['sla']))
    return rows


def run_inventory(ctx):
    args = ctx.args
    if args.cluster_name:
        say('--cluster-name is only used when deleting. The inventory covers every cluster.', 'yellow')
    scope = os_scope(args)
    say('Reading the %s host and fileset inventory from RSC (all clusters)...' % scope)
    read_start = time.monotonic()
    hosts = read_inventory(ctx)
    say('Inventory read%s' % took(read_start))
    total_filesets = sum(len(h['filesets']) for h in hosts)
    for _, label in host_roots(args):
        say('  %s: %d host(s), %d fileset(s)' % (label, sum(1 for h in hosts if h['os'] == label),
                                                 sum(len(h['filesets']) for h in hosts if h['os'] == label)))
    say('RSC has %d %s host(s) with %d fileset(s).' % (len(hosts), scope, total_filesets))
    if args.sla:
        matched = []
        for h in hosts:
            keep = [f for f in h['filesets'] if ieq(f['sla'], args.sla)]
            if keep:
                matched.append(dict(h, filesets=keep))
        if not matched:
            say("No fileset has the effective SLA '%s'. SLAs on the filesets in RSC:" % args.sla, 'red')
            counts = Counter(f['sla'] or '(none)' for h in hosts for f in h['filesets'])
            for name, count in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0].lower()))[:PLAN_LIST_LIMIT]:
                say('  %-40s %d fileset(s)' % (name, count))
            return 1
        hosts = matched
        say("Filtered to the effective SLA '%s': %d host(s), %d fileset(s)." % (
            args.sla, len(hosts), sum(len(h['filesets']) for h in hosts)))
        name = '%s_fileset_inventory_sla_%s' % (file_label(args), slug(args.sla))
    else:
        name = '%s_fileset_inventory' % file_label(args)
    path = '%s%s-%s.csv' % (args.csv_output_prefix, name, ctx.out_time)
    rows = inventory_rows(hosts)
    write_csv(path, rows, INVENTORY_COLUMNS)
    say('')
    counts = Counter(f['sla'] or '(none)' for h in hosts for f in h['filesets'])
    if counts:
        say('Filesets by effective SLA:')
        for sla_name, count in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0].lower()))[:PLAN_LIST_LIMIT]:
            say('  %-40s %d' % (sla_name, count))
        say('')
    say('Inventory CSV: %s' % path, 'green')
    say('To delete from it, remove the rows you want to keep, then run with --csv-path and --dry-run first:')
    say('  python3 delete_fileset_host.py --rsc-service-account-json %s --cluster-name <cluster> --csv-path %s --dry-run' % (
        args.rsc_service_account_json, path))
    return 0


### DELETION RUN (CSV) ###


def read_csv_rows(path):
    """The rows of the CSV: hostId (required), filesetId (blank for a host with no fileset) and the display columns."""
    if not os.path.isfile(path):
        die('CSV file not found: %s' % path)
    with open(path, newline='', encoding='utf-8-sig') as handle:
        reader = csv.DictReader(handle, restval='')
        fields = list(reader.fieldnames or [])
        rows = list(reader)
    cols = {f.strip().casefold(): f for f in fields}
    if 'hostid' not in cols:
        die('CSV needs a hostId column (and a filesetId column for filesets), as written by this script. Columns found: %s' % ', '.join(fields))

    def cell(row, *names):
        for n in names:
            if n in cols:
                return (row.get(cols[n]) or '').strip()
        return ''

    out = []
    seen = set()
    for r in rows:
        host_id = cell(r, 'hostid')
        if not host_id:
            continue
        fileset_id = cell(r, 'filesetid')
        key = (ikey(host_id), ikey(fileset_id))
        if key in seen:
            continue
        seen.add(key)
        out.append({'hostId': host_id, 'filesetId': fileset_id, 'host': cell(r, 'host', 'hostname', 'name'),
                    'cluster': cell(r, 'cluster'), 'filesetName': cell(r, 'filesetname'), 'effectiveSla': cell(r, 'effectivesla'),
                    'clusterId': cell(r, 'clusterid'), 'osType': cell(r, 'ostype')})
    if not out:
        die('CSV has no rows with a hostId: %s' % path)
    return out


def build_rows(csv_rows, inv_by_id, fs_index, do_fileset):
    """The status rows, one per CSV row, with the fileset status from the current inventory."""
    rows = []
    for r in csv_rows:
        host = inv_by_id.get(ikey(r['hostId']))
        row = {
            'host': r['host'] or (host or {}).get('host', ''), 'osType': (host or {}).get('os', '') or r.get('osType', ''),
            'cluster': r['cluster'] or (host or {}).get('cluster', ''),
            'filesetName': r['filesetName'], 'filesetId': r['filesetId'], 'effectiveSla': r['effectiveSla'],
            'filesetStatus': '', 'finalFileset': '', 'filesetDetail': '', 'hostStatus': '', 'finalHost': '', 'hostDetail': '',
            'hostId': r['hostId'], 'cdmHostId': '', 'clusterId': r['clusterId'] or (host or {}).get('clusterId', ''),
        }
        if r['filesetId']:
            current = fs_index.get(ikey(r['filesetId']))
            if current is None:
                row['filesetStatus'] = 'Already gone'
                row['filesetDetail'] = 'The fileset is not in the RSC inventory'
            else:
                fs = next(f for f in current['filesets'] if ikey(f['id']) == ikey(r['filesetId']))
                row['filesetName'] = fs['name']
                row['effectiveSla'] = fs['sla']
                row['filesetStatus'] = 'To be deleted' if do_fileset else 'Not run (--do-only-delete-host)'
        rows.append(row)
    return rows


def plan_hosts(ctx, rows, inv_by_id, csv_fs_ids, cdm_by_name, cluster_id, pending_ok):
    """Decide, for each host in the CSV, whether it can be deleted now. pending_ok is True before the fileset step: the filesets in
    the CSV that RSC still lists are about to be deleted, so they do not block the host yet. cluster_id is None when no
    --cluster-name was given (RSC path only), so the cluster check is not made. cdm_by_name is the CDM host index with --cdm-api,
    or None on the default RSC path, where the RSC host id is used and no CDM host is looked up. Returns lower-case hostId ->
    dict(status, detail, cdmId (the CDM host id, CDM path only), deleteId (the id sent to the delete call), name, finalHost)."""
    plan = {}
    for r in rows:
        key = ikey(r['hostId'])
        if key in plan:
            continue
        host = inv_by_id.get(key)
        entry = {'status': '', 'detail': '', 'cdmId': '', 'deleteId': '', 'name': r['host'], 'finalHost': '', 'hostId': r['hostId'],
                 'clusterId': r.get('clusterId') or '', 'cluster': r.get('cluster') or ''}
        plan[key] = entry
        if host is None:
            entry['status'] = 'Already gone'
            entry['detail'] = 'The host is not in the RSC inventory'
            continue
        entry['name'] = host['host']
        entry['clusterId'] = host['clusterId']      # from RSC now, since a CSV row may carry no cluster id
        entry['cluster'] = host['cluster']
        if cluster_id and ikey(host['clusterId']) != ikey(cluster_id):
            entry['status'] = 'Skipped'
            entry['detail'] = "The host is on cluster '%s', not --cluster-name" % host['cluster']
            continue
        others = [f for f in host['filesets'] if ikey(f['id']) not in csv_fs_ids]
        if others:
            names = ', '.join(f['name'] for f in others[:5]) + (', ...' if len(others) > 5 else '')
            entry['status'] = 'Skipped'
            entry['detail'] = 'The host has %d fileset(s) that are not in the CSV: %s' % (len(others), names)
            continue
        if host['filesets'] and not pending_ok:
            entry['status'] = 'Skipped'
            entry['detail'] = '%d fileset(s) from the CSV are still in RSC (deletion not finished or failed)' % len(host['filesets'])
            entry['blockedByFilesets'] = True        # only waiting: --monitor-status deletes the host once these filesets are gone
            continue
        if cdm_by_name is None:
            # the default RSC path: RSC deletes by its own host id, so there is no CDM host to find
            entry['status'] = 'To be deleted'
            entry['deleteId'] = host['hostId']
            continue
        matches = cdm_by_name.get(ikey(host['host'])) or []
        if not matches:
            entry['status'] = 'Skipped'
            entry['detail'] = 'The host was not found on the CDM cluster'
        elif len(matches) >= 2:
            entry['status'] = 'Skipped'
            entry['detail'] = 'More than one host on the CDM cluster has this name'
        else:
            entry['status'] = 'To be deleted'
            entry['cdmId'] = matches[0].get('id') or ''
            entry['deleteId'] = entry['cdmId']
    return plan


def apply_host_plan(rows, plan, do_host):
    """Copy each host's plan entry (status, reason, CDM id, final state) onto its status CSV rows. Every row of a host gets the
    same host status, since the host is deleted once however many filesets it had."""
    for r in rows:
        if not do_host:
            r['hostStatus'] = 'Not run (--do-only-delete-fileset)'
            continue
        entry = plan.get(ikey(r['hostId']))
        if entry:
            r['hostStatus'] = entry['status']
            r['hostDetail'] = entry['detail']
            r['cdmHostId'] = entry['cdmId']
            r['finalHost'] = entry['finalHost']


def write_status(ctx, rows):
    write_csv(ctx.status_path, rows, STATUS_COLUMNS)


def print_plan(ctx, csv_rows, rows, inv_by_id, fs_index, plan, do_fileset, do_host, cluster_name):
    args = ctx.args
    csv_hosts = set(ikey(r['hostId']) for r in csv_rows)
    csv_filesets = set(ikey(r['filesetId']) for r in csv_rows if r['filesetId'])
    hosts_in_rsc = [k for k in csv_hosts if k in inv_by_id]
    filesets_in_rsc = [k for k in csv_filesets if k in fs_index]
    say('')
    say('CSV compared with RSC', 'cyan')
    say('  In the CSV:              %d host(s), %d fileset(s)' % (len(csv_hosts), len(csv_filesets)))
    say('  Still in RSC:            %d host(s), %d fileset(s)' % (len(hosts_in_rsc), len(filesets_in_rsc)))
    say('  Already gone from RSC:   %d host(s), %d fileset(s)' % (len(csv_hosts) - len(hosts_in_rsc), len(csv_filesets) - len(filesets_in_rsc)))
    say('')
    say('Plan', 'cyan')
    if do_fileset:
        n = len(filesets_in_rsc)
        todo_fs = [r for r in rows if r['filesetStatus'] == 'To be deleted']
        calls = len(batches_by_cluster(todo_fs, args.batch_size))
        snap = 'snapshots KEPT as relics (--relic-snapshots)' if args.relic_snapshots else 'snapshots EXPIRED IMMEDIATELY'
        say('  Filesets to delete:      %d on %d cluster(s), %s, in %d call(s) of up to %d (a call never mixes clusters)' % (
            n, len(unique_clusters(todo_fs)), snap, calls, args.batch_size))
    else:
        say('  Filesets to delete:      none (--do-only-delete-host)')
    if do_host:
        to_delete = [p for p in plan.values() if p['status'] == 'To be deleted']
        skipped = [p for p in plan.values() if p['status'] == 'Skipped']
        gone = [p for p in plan.values() if p['status'] == 'Already gone']
        calls = len(batches_by_cluster(to_delete, args.batch_size))
        after = ' once their filesets are gone from RSC' if do_fileset else ''
        if args.cdm_api:
            target = "the CDM REST API of cluster '%s'" % cluster_name
        else:
            target = "RSC bulkDeleteHost (cluster '%s' only)" % cluster_name if cluster_name else 'RSC bulkDeleteHost (any cluster)'
        say('  Hosts to delete:         %d through %s%s, in %d call(s) of up to %d' % (
            len(to_delete), target, after, calls, args.batch_size))
        say('  Hosts skipped:           %d' % len(skipped))
        say('  Hosts already gone:      %d' % len(gone))
        if skipped:
            say('')
            say('Hosts that will be skipped:', 'yellow')
            for p in skipped[:PLAN_LIST_LIMIT]:
                say('  %s: %s' % (p['name'], p['detail']), 'yellow')
            if len(skipped) > PLAN_LIST_LIMIT:
                say('  ... and %d more (see the status CSV)' % (len(skipped) - PLAN_LIST_LIMIT), 'yellow')
        if do_fileset and to_delete:
            say('  A host is only deleted if it has no filesets left in RSC after the fileset step.')
    else:
        say('  Hosts to delete:         none (--do-only-delete-fileset)')
    say('')


def delete_filesets(ctx, rows):
    """bulkDeleteFileset, one call per batch. RSC accepts the request and removes the filesets in the background."""
    targets = [r for r in rows if r['filesetStatus'] == 'To be deleted']
    if not targets:
        say('No filesets to delete.')
        return
    calls = batches_by_cluster(targets, ctx.args.batch_size)
    preserve = bool(ctx.args.relic_snapshots)
    clusters = unique_clusters(targets)
    say('Deleting %d fileset(s) on %d cluster(s) (a call never mixes clusters), snapshots %s.' % (
        len(targets), len(clusters), 'kept as relics' if preserve else 'expired immediately'))
    done = 0
    for number, batch in enumerate(calls, 1):
        pause_before_batch(ctx, number, len(calls), 'fileset delete')
        announce_batch(ctx, 'fileset delete', number, len(calls), batch, len(targets), done, batch[0].get('cluster') or '')
        done += len(batch)
        started = time.monotonic()
        try:
            data = invoke_rsc(ctx, M_DELETE_FILESETS, {'ids': [r['filesetId'] for r in batch], 'preserveSnapshots': preserve},
                              read_timeout=ctx.timeout)
            if dig(data, 'bulkDeleteFileset', 'success'):
                status, detail, color = 'Delete submitted', 'RSC accepted the request and removes the fileset in the background', 'green'
            else:
                status, detail, color = 'Delete failed', 'bulkDeleteFileset did not return success', 'red'
        except Unconfirmed as exc:
            status, detail, color = 'Delete not confirmed', ('The request was sent but the result is not known: %s. RSC may still delete them, '
                                                             'check the final state (finalFileset) and rerun to retry what is left.' % exc), 'yellow'
        except RuntimeError as exc:
            status, detail, color = 'Delete failed', str(exc), 'red'
        for r in batch:
            r['filesetStatus'] = status
            r['filesetDetail'] = detail
        say('  Fileset delete call %d/%d: %d fileset(s), %s%s' % (number, len(calls), len(batch), status.lower(), took(started)), color)
        if color != 'green':
            say('    %s' % detail, color)
        write_status(ctx, rows)


def reread_after_filesets(ctx, rows):
    """A fresh inventory after the fileset step. With --wait-for-filesets-sec it checks every WAIT_POLL_SEC seconds until RSC has
    removed the submitted filesets or the wait is over."""
    submitted = set(ikey(r['filesetId']) for r in rows if r['filesetStatus'] in ('Delete submitted', 'Delete not confirmed'))
    limit = ctx.args.wait_for_filesets_sec
    start = time.monotonic()
    while True:
        say('Reading the inventory again from RSC...')
        read_start = time.monotonic()
        hosts = read_inventory(ctx)
        say('Inventory read%s' % took(read_start))
        present = submitted & set(ikey(f['id']) for h in hosts for f in h['filesets'])
        if not present:
            if submitted:
                say('RSC has removed all %d submitted fileset(s).' % len(submitted), 'green')
            return hosts
        elapsed = time.monotonic() - start
        if elapsed + WAIT_POLL_SEC > limit:
            if limit > 0:
                say('Waited %s: %d submitted fileset(s) are still listed in RSC.' % (format_duration(elapsed), len(present)), 'yellow')
            else:
                say('%d submitted fileset(s) are still listed in RSC (not waiting, --wait-for-filesets-sec is 0).' % len(present), 'yellow')
            return hosts
        say('  %d submitted fileset(s) are still listed. Checking again in %ds (waiting up to %s in total).' % (
            len(present), WAIT_POLL_SEC, format_duration(limit)))
        time.sleep(WAIT_POLL_SEC)


def refresh_filesets(rows, hosts):
    """Set finalFileset and settle the fileset status from a fresh inventory."""
    present = set(ikey(f['id']) for h in hosts for f in h['filesets'])
    for r in rows:
        if not r['filesetId']:
            continue
        here = ikey(r['filesetId']) in present
        r['finalFileset'] = 'Still present' if here else 'Gone'
        if not here and r['filesetStatus'] in ('Delete submitted', 'Delete not confirmed', 'Delete failed'):
            r['filesetStatus'] = 'Deleted'


def delete_hosts(ctx, plan, rows, check=True, only=None):
    """One call per batch: the RSC bulkDeleteHost mutation with the RSC host ids (the default), or POST /v1/host/bulk-delete with
    the CDM host ids (--cdm-api). Then, unless check is False (the monitor reads the inventory itself), the host list is read again
    (RSC or CDM) to see which hosts are gone. The reply of the call is not trusted."""
    rsc = not ctx.args.cdm_api
    where = 'RSC' if rsc else 'the CDM cluster'
    targets = list(only) if only is not None else [p for p in plan.values() if p['status'] == 'To be deleted']
    if not targets:
        say('No hosts to delete.')
        return
    calls = batches_by_cluster(targets, ctx.args.batch_size)
    say('Deleting %d host(s) on %d cluster(s) through %s (a call never mixes clusters).' % (
        len(targets), len(unique_clusters(targets)), 'RSC (bulkDeleteHost)' if rsc else 'the CDM cluster (POST /v1/host/bulk-delete)'))
    done = 0
    for number, batch in enumerate(calls, 1):
        pause_before_batch(ctx, number, len(calls), 'host delete')
        announce_batch(ctx, 'host delete', number, len(calls), batch, len(targets), done, batch[0].get('cluster') or '')
        done += len(batch)
        started = time.monotonic()
        try:
            if rsc:
                data = invoke_rsc(ctx, M_DELETE_HOSTS, {'ids': [p['deleteId'] for p in batch]}, read_timeout=ctx.timeout)
                if not dig(data, 'bulkDeleteHost', 'success'):
                    raise RuntimeError('bulkDeleteHost did not return success')
            else:
                cdm_call(ctx, 'POST', '/v1/host/bulk-delete', body=[p['deleteId'] for p in batch], read_timeout=ctx.timeout)
            status, detail, color = 'Delete submitted', '%s accepted the request' % where, 'green'
        except Unconfirmed as exc:
            status, detail, color = 'Delete not confirmed', ('The request was sent but the result is not known: %s. It may still delete them, '
                                                             'check the final state (finalHost) and rerun to retry what is left.' % exc), 'yellow'
        except RuntimeError as exc:
            status, detail, color = 'Delete failed', str(exc), 'red'
        for p in batch:
            p['status'] = status
            p['detail'] = detail
        say('  Host delete call %d/%d: %d host(s), %s%s' % (number, len(calls), len(batch), status.lower(), took(started)), color)
        if color != 'green':
            say('    %s' % detail, color)
        apply_host_plan(rows, plan, True)
        write_status(ctx, rows)
    if not check:
        return
    say('Reading the %s host list again to confirm...' % ('RSC' if rsc else 'CDM'))
    read_start = time.monotonic()
    try:
        if rsc:
            present = set(ikey(h['hostId']) for h in read_inventory(ctx))
        else:
            present = set(ikey(h.get('id')) for h in read_cdm_hosts(ctx))
        say('Host list read%s' % took(read_start))
    except RuntimeError as exc:
        say('Could not read the host list: %s. The hosts are marked as submitted but not confirmed.' % exc, 'yellow')
        return
    for p in targets:
        here = ikey(p['deleteId']) in present
        p['finalHost'] = 'Still present' if here else 'Gone'
        if not here:
            p['status'] = 'Deleted'
            p['detail'] = 'The host is no longer listed in %s' % where
        elif p['status'] == 'Delete submitted':
            p['detail'] = '%s accepted the request but the host is still listed. Check again later.' % where
    apply_host_plan(rows, plan, True)


def print_summary(ctx, rows, plan, do_fileset, do_host):
    say('')
    say('Summary', 'cyan')
    fs_counts = Counter(r['filesetStatus'] for r in rows if r['filesetId'])
    for status, count in sorted(fs_counts.items()):
        say('  Filesets  %-36s %d' % (status, count))
    if do_host:
        for status, count in sorted(Counter(p['status'] for p in plan.values()).items()):
            say('  Hosts     %-36s %d' % (status, count))
    say('')
    say('Status CSV: %s' % ctx.status_path, 'green')


def needs_attention(rows, plan, do_host):
    bad_fs = ('Delete failed', 'Delete not confirmed', 'Delete submitted')
    if any(r['filesetId'] and (r['filesetStatus'] in bad_fs or r['finalFileset'] == 'Still present') for r in rows):
        return True
    if do_host and any(p['status'] in ('Skipped', 'Delete failed', 'Delete not confirmed', 'Delete submitted') or
                       p['finalHost'] == 'Still present' for p in plan.values()):
        return True
    return False


def confirm(ctx, rows, plan, do_fileset, do_host):
    if ctx.args.skip_confirm:
        return True
    n_fs = sum(1 for r in rows if r['filesetStatus'] == 'To be deleted')
    n_host = sum(1 for p in plan.values() if p['status'] == 'To be deleted')
    parts = []
    if do_fileset:
        parts.append('%d fileset(s)' % n_fs)
    if do_host:
        parts.append('%d host(s)' % n_host)
    say('This DELETES %s. It cannot be undone.' % ' and '.join(parts), 'red')
    answer = input('Type y or yes to continue: ').strip().lower()
    return answer in ('y', 'yes')


def run_delete(ctx, do_fileset, do_host):
    args = ctx.args
    csv_rows = read_csv_rows(args.csv_path)
    ctx.status_path = '%sdelete_fileset_host_status-%s.csv' % (args.csv_output_prefix, ctx.out_time)
    csv_fs_ids = set(ikey(r['filesetId']) for r in csv_rows if r['filesetId'])

    cluster_id = cluster_name = None
    cdm_by_name = {} if args.cdm_api else None   # None means the hosts are deleted through RSC, the default
    if do_host and args.cluster_name:
        cluster_id, cluster_name = get_cluster(ctx, args.cluster_name)
    if do_host and args.cdm_api:
        cdm_authenticate(ctx, cluster_id, cluster_name)
        say('Reading the hosts of the CDM cluster...')
        read_start = time.monotonic()
        cdm_by_name = index_cdm_hosts(read_cdm_hosts(ctx))
        say('CDM host list read%s' % took(read_start))

    scope = os_scope(args)
    say('Reading the %s host and fileset inventory from RSC (all clusters)...' % scope)
    read_start = time.monotonic()
    hosts = read_inventory(ctx)
    say('Inventory read%s' % took(read_start))
    inv_by_id = {ikey(h['hostId']): h for h in hosts}
    fs_index = {ikey(f['id']): h for h in hosts for f in h['filesets']}
    say('RSC has %d %s host(s) with %d fileset(s).' % (len(hosts), scope, len(fs_index)))

    rows = build_rows(csv_rows, inv_by_id, fs_index, do_fileset)
    plan = plan_hosts(ctx, rows, inv_by_id, csv_fs_ids, cdm_by_name, cluster_id, pending_ok=do_fileset) if do_host else {}
    apply_host_plan(rows, plan, do_host)
    print_plan(ctx, csv_rows, rows, inv_by_id, fs_index, plan, do_fileset, do_host, cluster_name)
    write_status(ctx, rows)
    say('Status CSV: %s' % ctx.status_path)

    if args.dry_run:
        say('')
        say('Dry run: nothing was sent to RSC or the CDM cluster. The status CSV shows what WOULD be done.', 'yellow')
        return 0
    nothing_fs = not do_fileset or not any(r['filesetStatus'] == 'To be deleted' for r in rows)
    nothing_host = not do_host or not any(p['status'] == 'To be deleted' for p in plan.values())
    if nothing_fs and nothing_host:
        say('Nothing to delete.')
        print_summary(ctx, rows, plan, do_fileset, do_host)
        return 1 if needs_attention(rows, plan, do_host) else 0
    if not confirm(ctx, rows, plan, do_fileset, do_host):
        say('Aborted. Nothing was deleted.')
        return 0

    monitor_code = None
    try:
        if do_fileset:
            step_start = time.monotonic()
            delete_filesets(ctx, rows)
            say('Fileset deletion step finished%s' % took(step_start), 'cyan')
            if any(r['filesetStatus'] in ('Delete submitted', 'Delete not confirmed') for r in rows):
                hosts = reread_after_filesets(ctx, rows)
                refresh_filesets(rows, hosts)
                inv_by_id = {ikey(h['hostId']): h for h in hosts}
            write_status(ctx, rows)
        if do_host:
            plan = plan_hosts(ctx, rows, inv_by_id, csv_fs_ids, cdm_by_name, cluster_id, pending_ok=False)
            apply_host_plan(rows, plan, True)
            write_status(ctx, rows)
            step_start = time.monotonic()
            delete_hosts(ctx, plan, rows)
            say('Host deletion step finished%s' % took(step_start), 'cyan')
            write_status(ctx, rows)
        if args.monitor_status:
            # --monitor-status goes on polling the inventory after the steps, until nothing more is removed
            monitor_code = monitor_status(ctx, rows, plan, None, csv_fs_ids, cdm_by_name, cluster_id, do_fileset, do_host)
            write_status(ctx, rows)
    except KeyboardInterrupt:
        for r in rows:
            if r['filesetStatus'] == 'To be deleted':
                r['filesetStatus'] = 'Interrupted (not confirmed)'
            if r['hostStatus'] == 'To be deleted':
                r['hostStatus'] = 'Interrupted (not confirmed)'
        write_status(ctx, rows)
        say('')
        say('Interrupted. Anything marked Interrupted (not confirmed) was not sent. A call already sent may still complete, check RSC.', 'yellow')
        say('Status CSV: %s' % ctx.status_path, 'green')
        return 130
    say('Total run time: %s' % format_duration(time.monotonic() - ctx.start), 'cyan')
    print_summary(ctx, rows, plan, do_fileset, do_host)
    if monitor_code is not None:
        return monitor_code
    return 1 if needs_attention(rows, plan, do_host) else 0


### MONITOR ###
# --monitor-status: many deletes time out (RSC answers with its own gateway timeout after about 300 seconds) while RSC goes on deleting in
# the background, so right after the calls most filesets and hosts still look present. The monitor reads the inventory again and again and
# reports what has gone, as long as more keeps going. It never sends a delete again for something that was already sent (that call may still
# be running). The one thing it sends itself: a host that was left out of the host step only because its filesets were not gone yet is
# deleted as soon as the poll shows its filesets gone.


def monitor_counts(rows, plan, do_fileset, do_host):
    """How many filesets and hosts of the CSV are still in RSC, out of how many were in RSC when the run started."""
    fs = [r for r in rows if r['filesetId'] and r['filesetStatus'] != 'Already gone']
    hosts = [p for p in plan.values() if p['status'] != 'Already gone'] if do_host else []
    return {'filesets': len(fs) if do_fileset else 0, 'filesetsLeft': sum(1 for r in fs if r['finalFileset'] != 'Gone') if do_fileset else 0,
            'hosts': len(hosts), 'hostsLeft': sum(1 for p in hosts if p['finalHost'] != 'Gone')}


def apply_poll(rows, plan, hosts_inv, cdm_present, do_fileset, do_host, rsc):
    """Fill finalFileset and finalHost from a fresh read and settle the statuses of what was sent. A skipped host (its filesets were not
    gone) is never marked Deleted: it was not sent."""
    fs_present = set(ikey(f['id']) for h in hosts_inv for f in h['filesets'])
    host_present = set(ikey(h['hostId']) for h in hosts_inv) if rsc else cdm_present
    if do_fileset:
        for r in rows:
            if not r['filesetId'] or r['filesetStatus'] == 'Already gone':
                continue
            if ikey(r['filesetId']) in fs_present:
                r['finalFileset'] = 'Still present'
            else:
                r['finalFileset'] = 'Gone'
                if r['filesetStatus'] in ('Delete submitted', 'Delete not confirmed', 'Delete failed'):
                    r['filesetStatus'] = 'Deleted'
    if do_host:
        for p in plan.values():
            if p['status'] in ('Already gone',):
                continue
            check = ikey(p['hostId']) if rsc else ikey(p['deleteId'])
            sent = p['status'] in ('Delete submitted', 'Delete not confirmed', 'Delete failed', 'Deleted')
            if not sent and not p.get('wasSkipped'):
                continue
            if rsc or p['deleteId']:
                here = check in host_present
                p['finalHost'] = 'Still present' if here else 'Gone'
                if not here and p['status'] in ('Delete submitted', 'Delete not confirmed', 'Delete failed'):
                    p['status'] = 'Deleted'
                    p['detail'] = 'The host is no longer listed'
    apply_host_plan(rows, plan, do_host)


def monitor_ready_hosts(ctx, rows, plan, hosts_inv, csv_fs_ids, cdm_by_name, cluster_id):
    """Hosts that were skipped only because filesets of the CSV were still in RSC, and whose filesets are all gone now. They are planned
    again with the fresh inventory and the ones that come out 'To be deleted' are returned, updated in place (never a host that was
    already sent: only plan entries marked blockedByFilesets are looked at)."""
    waiting = {ikey(k): p for k, p in plan.items() if p['status'] == 'Skipped' and p.get('blockedByFilesets')}
    if not waiting:
        return []
    inv_by_id = {ikey(h['hostId']): h for h in hosts_inv}
    sub_rows = [r for r in rows if ikey(r['hostId']) in waiting]
    again = plan_hosts(ctx, sub_rows, inv_by_id, csv_fs_ids, cdm_by_name, cluster_id, pending_ok=False)
    ready = []
    for key, entry in again.items():
        old = waiting.get(ikey(key))
        if old is not None and entry['status'] == 'To be deleted':
            old.update({'status': 'To be deleted', 'detail': '', 'cdmId': entry['cdmId'], 'deleteId': entry['deleteId'],
                        'wasSkipped': True, 'blockedByFilesets': False})
            ready.append(old)
    return ready


def wait_for_next_poll(ctx):
    interval = ctx.args.monitor_interval_sec
    at = (datetime.now() + timedelta(seconds=interval)).strftime('%H:%M:%S')
    say('Next poll in %s (at %s). Press Ctrl+C at any time to stop monitoring: the status CSV is saved after every poll.'
        % (format_duration(interval), at), 'cyan')
    time.sleep(interval)


def print_monitor_poll(poll, cur, prev, do_fileset, do_host):
    base = 'the start of the monitor' if prev is None else 'the last poll'
    say('Monitor poll %d results, compared with %s:' % (poll, base), 'cyan')
    for label, total, left, on in (('Filesets still in RSC', cur['filesets'], cur['filesetsLeft'], do_fileset),
                                   ('Hosts still in RSC', cur['hosts'], cur['hostsLeft'], do_host)):
        if not on:
            continue
        if prev is None:
            change = 'first read'
        else:
            key = 'filesetsLeft' if label.startswith('Filesets') else 'hostsLeft'
            gone = prev[key] - left
            change = ('%d more gone' % gone) if gone > 0 else ('%d more present' % -gone if gone < 0 else 'no change')
        say('  %-24s %5d of %d   (%s)' % (label + ':', left, total, change))


def monitor_status(ctx, rows, plan, hosts_inv, csv_fs_ids, cdm_by_name, cluster_id, do_fileset, do_host):
    """Poll the inventory until nothing more is removed. Poll 1 comes right after the delete steps. Each poll fills finalFileset and
    finalHost, settles the statuses (Delete submitted -> Deleted as things disappear), sends the host delete for hosts whose filesets are
    now gone, and prints how many filesets and hosts are still in RSC and how many went away since the last poll. It stops when nothing of
    the CSV is left, or when nothing more was removed for --monitor-retries polls in a row (3, 15 minutes at the 5 minute interval). A poll
    right after the monitor sent host deletes does not count, those need a poll to show. Ctrl+C stops it at any time. It never sends a
    delete again for something that was already sent. Returns the exit code."""
    args = ctx.args
    rsc = not args.cdm_api
    interval = args.monitor_interval_sec
    retries = args.monitor_retries
    say('')
    say('Monitoring status (--monitor-status): the inventory is read now, and again every %s. It stops when everything in the CSV is gone, or when nothing '
        'more was removed for %d polls in a row (%s of checking).' % (format_duration(interval), retries, format_duration(retries * interval)), 'cyan')
    say('  Deletes that were already sent are never sent again. A host that was left out only because its filesets were not gone yet is deleted as soon as they are.')
    say('  Press Ctrl+C at any time to stop. Rerun the same command later to continue.')
    prev = None
    quiet = 0
    held = False
    poll = 0
    failures = 0
    stop_reason = 'stopped'
    interrupted = False
    try:
        while True:
            say('Monitor poll %d: reading the inventory%s...' % (poll + 1, '' if rsc else ' and the CDM host list'))
            started = time.monotonic()
            try:
                inv = hosts_inv if poll == 0 and hosts_inv is not None else read_inventory(ctx)
                cdm_present = None if rsc else set(ikey(h.get('id')) for h in read_cdm_hosts(ctx))
            except Exception as exc:
                failures += 1
                say('  The inventory could not be read (%d of 3 tries): %s' % (failures, exc), 'red')
                if failures >= 3:
                    stop_reason = 'the inventory could not be read three times in a row'
                    break
                wait_for_next_poll(ctx)
                continue
            failures = 0
            poll += 1
            hosts_inv = inv
            say('Monitor poll %d: inventory read%s' % (poll, took(started)))
            apply_poll(rows, plan, inv, cdm_present, do_fileset, do_host, rsc)
            sent_now = []
            if do_host:
                ready = monitor_ready_hosts(ctx, rows, plan, inv, csv_fs_ids, cdm_by_name, cluster_id)
                if ready:
                    say('Monitor poll %d: the filesets of %d host(s) are gone, deleting those host(s) now' % (poll, len(ready)), 'cyan')
                    delete_hosts(ctx, plan, rows, check=False, only=ready)
                    sent_now = ready
                    apply_host_plan(rows, plan, do_host)
            cur = monitor_counts(rows, plan, do_fileset, do_host)
            print_monitor_poll(poll, cur, prev, do_fileset, do_host)
            write_status(ctx, rows)
            left = cur['filesetsLeft'] + cur['hostsLeft']
            if left == 0:
                stop_reason = 'everything in the CSV is gone'
                break
            if prev is not None:
                progress = (prev['filesetsLeft'] - cur['filesetsLeft']) + (prev['hostsLeft'] - cur['hostsLeft'])
                if progress > 0 or held:
                    quiet = 0
                else:
                    quiet += 1
                    if quiet >= retries:
                        stop_reason = 'nothing more was removed for %d poll(s) in a row (%s of checking)' % (quiet, format_duration(quiet * interval))
                        break
                    say('Nothing more removed since the last poll (%d of %d in a row before the monitor stops, %s of checking so far). Any removal starts the count again.'
                        % (quiet, retries, format_duration(quiet * interval)), 'yellow')
            held = bool(sent_now)
            prev = cur
            wait_for_next_poll(ctx)
    except KeyboardInterrupt:
        interrupted = True
        stop_reason = 'stopped with Ctrl+C'
        write_status(ctx, rows)
    print_monitor_results(rows, plan, poll, stop_reason, do_fileset, do_host)
    if interrupted:
        return 130
    return 1 if needs_attention(rows, plan, do_host) else 0


def print_monitor_results(rows, plan, poll, stop_reason, do_fileset, do_host):
    cur = monitor_counts(rows, plan, do_fileset, do_host)
    say('')
    say('Monitor finished after %d poll(s): %s' % (poll, stop_reason), 'cyan')
    if do_fileset:
        say('  Filesets: %d of %d gone' % (cur['filesets'] - cur['filesetsLeft'], cur['filesets']), 'green' if cur['filesetsLeft'] == 0 else None)
    if do_host:
        say('  Hosts:    %d of %d gone' % (cur['hosts'] - cur['hostsLeft'], cur['hosts']), 'green' if cur['hostsLeft'] == 0 else None)
    still_fs = [r for r in rows if r['finalFileset'] == 'Still present']
    still_host = [p for p in plan.values() if p['finalHost'] == 'Still present']
    skipped = [p for p in plan.values() if p['status'] == 'Skipped']
    if still_fs or still_host:
        say('  Still in RSC: %d fileset(s), %d host(s). They were sent for deletion and RSC has not removed them. Rerun the same command later to see'
            % (len(still_fs), len(still_host)), 'yellow')
        say('  where they got to (what is already gone is reported as Already gone), or check them in RSC.', 'yellow')
    if skipped:
        say('  %d host(s) were skipped (see the status CSV for each reason) and were not deleted.' % len(skipped), 'yellow')


### MAIN ###


def print_usage_summary():
    say('')
    say('delete_fileset_host.py', 'cyan')
    say('List Windows and Linux hosts and filesets in RSC, then delete the filesets and the hosts listed in a CSV (both through RSC by default).')
    say('')
    say('  1. List everything:      python3 delete_fileset_host.py --rsc-service-account-json ./rsc-sa.json')
    say("  2. List one SLA:         python3 delete_fileset_host.py --rsc-service-account-json ./rsc-sa.json --sla 'Bronze'")
    say('  3. Delete from the CSV:  python3 delete_fileset_host.py --rsc-service-account-json ./rsc-sa.json \\')
    say('                             --csv-path ./rubrik_host_fileset_inventory-<time>.csv --dry-run')
    say('     --cluster-name is optional here: without it the hosts on any cluster are deleted, with it only that cluster.')
    say('     Hosts through the cluster CDM REST API instead of RSC: add --cdm-api (needs --cluster-name).')
    say('')
    say('  Runs 1 and 2 only write a CSV (effective SLA per fileset, all clusters, Windows and Linux). Edit it to keep only what you')
    say('  want to delete. Add --windows-only or --linux-only to list just one OS (inventory runs only).')
    say('  Run 3 deletes the filesets in the CSV through RSC (snapshots expired immediately, or --relic-snapshots to keep them),')
    say('  then deletes the hosts through RSC (bulkDeleteHost), or through the CDM REST API of --cluster-name with --cdm-api.')
    say('  A host is deleted only if no fileset is left on it.')
    say('  --do-only-delete-fileset or --do-only-delete-host runs one step. Add --dry-run first. You confirm with y or yes.')
    say('  --monitor-status: after the deletes, keep reading the inventory every 5 minutes while filesets and hosts keep disappearing, and delete')
    say('  the hosts whose filesets have gone. Stops after 3 polls with nothing more removed. Ctrl+C stops it at any time, rerun to continue.')
    say("  Run 'python3 delete_fileset_host.py --help' for every option.")
    say('')


def build_parser():
    parser = argparse.ArgumentParser(
        description='List the Windows and Linux hosts and filesets in RSC to a CSV (all, or one effective SLA with --sla), then delete the '
                    'filesets in a CSV through RSC (snapshots expired immediately by default) and then the hosts, through RSC '
                    '(default) or the CDM REST API of one cluster (--cdm-api).',
        epilog='IMPORTANT: run 3 (--csv-path) deletes real filesets and hosts. Run with --dry-run first.',
        allow_abbrev=False)
    parser.add_argument('--rsc-service-account-json', help='Path to the RSC Service Account JSON. Required. RSC reads client_id, client_secret and access_token_uri. The same file logs in to the CDM cluster node, using only client_id and client_secret.')
    parser.add_argument('--cluster-name', '--clusterName', dest='cluster_name', help='Exact name of a cluster. Optional for the host deletion through RSC (the default): without it the hosts on any cluster are deleted, with it only the hosts on that cluster, and a host on another cluster is skipped. Required with --cdm-api, which deletes through that cluster\'s REST API. Not used for the inventory runs, which cover every cluster, or for the fileset deletion.')
    parser.add_argument('--cdm-api', action='store_true', help='Delete the hosts through the CDM REST API of --cluster-name (POST /v1/host/bulk-delete, by CDM host id) instead of RSC (bulkDeleteHost, the default). Requires --cluster-name. The node address is read from RSC, or given with --cdm-cluster-address, and the same service account logs in to it. The final check reads the CDM host list. The filesets are still deleted through RSC.')
    parser.add_argument('--sla', help='Inventory run only: limit the CSV to the filesets whose effective SLA name is this (exact, case-insensitive, an inherited SLA counts) and to the hosts that own them.')
    parser.add_argument('--windows-only', action='store_true', help='Inventory run only: list only the Windows hosts and filesets. By default both Windows and Linux are listed. Cannot be combined with --linux-only or --csv-path (a deletion run always reads both, so every host in the CSV is found).')
    parser.add_argument('--linux-only', action='store_true', help='Inventory run only: list only the Linux hosts and filesets. By default both Windows and Linux are listed. Cannot be combined with --windows-only or --csv-path (a deletion run always reads both, so every host in the CSV is found).')
    parser.add_argument('--csv-path', help='The CSV to delete from, as written by an inventory run or a previous deletion run. It needs a hostId column and a filesetId column. It is not modified. Without it the script only writes an inventory CSV.')
    parser.add_argument('--relic-snapshots', action='store_true', help='Keep the snapshots of the deleted filesets as relics in Unmanaged Objects (preserveSnapshots=true). Without it the snapshots are expired immediately.')
    parser.add_argument('--do-only-delete-fileset', dest='do_only_fileset', action='store_true', help='Only delete the filesets in the CSV, then stop. No host deletion and no --cluster-name needed.')
    parser.add_argument('--do-only-delete-host', dest='do_only_host', action='store_true', help='Only delete the hosts in the CSV that have no filesets left in RSC, then stop. No fileset deletion. A host that still has a fileset is skipped.')
    parser.add_argument('--batch-size', type=int, default=10, help='Filesets (or hosts) per call, never mixing clusters (a call holds the objects of one cluster only, so a cluster with fewer objects than this gets a smaller call). Calls run one at a time: wait for each API reply or timeout, then --batch-delay-sec before the next call. Default: 10')
    parser.add_argument('--batch-delay-sec', type=int, default=DEFAULT_BATCH_DELAY, help='Seconds to wait before each call after the first, within each step. Default: 60. Use 0 for no pause.')
    parser.add_argument('--timeout-sec', type=int, default=None, help='How many seconds to wait for RSC (fileset delete) or the CDM cluster (host delete) to answer each call. Default: 900. A timeout does not mean the call failed, so check the final state.')
    parser.add_argument('--monitor-status', action='store_true', help='After the delete steps, keep reading the inventory and following what RSC removes. Many deletes time out while RSC goes on deleting in the background, so right after the calls most filesets and hosts still look present. Each poll fills finalFileset and finalHost, settles Delete submitted to Deleted as items disappear, prints how many filesets and hosts are still in RSC and how many went away since the last poll, and deletes any host that was left out only because its filesets were not gone yet as soon as they are. It never sends a delete again for something already sent. It stops when nothing of the CSV is left, or when nothing more was removed for --monitor-retries polls in a row. There is no time limit: press Ctrl+C at any time, the status CSV is saved after every poll. Rerun the same command later to continue. Ignored with --dry-run.')
    parser.add_argument('--monitor-interval-sec', type=int, default=DEFAULT_MONITOR_INTERVAL, help='With --monitor-status: seconds to wait between inventory polls. Default: 300 (5 minutes).')
    parser.add_argument('--monitor-retries', type=int, default=DEFAULT_MONITOR_RETRIES, help='With --monitor-status: how many polls in a row with nothing more removed before the monitor stops. Default: 3, so about 15 minutes of checking at the 5 minute interval. Any removal starts the count again, and so does a poll right after the monitor sent host deletes.')
    parser.add_argument('--wait-for-filesets-sec', type=int, default=0, help='After the fileset step, keep reading the RSC inventory every 30 seconds for up to this many seconds, until the submitted filesets are gone, before the host step. Default: 0 (read once, and skip hosts whose filesets are still listed; rerun with --do-only-delete-host later).')
    parser.add_argument('--cdm-cluster-address', help='Optional, with --cdm-api: the IP address or host name of the CDM node to use for the host deletion. Without it the node address is read from RSC for --cluster-name.')
    parser.add_argument('--csv-output-prefix', default='./rubrik_', help='Location and prefix for the output CSVs. The name and timestamp are appended. The directory must exist. Default: ./rubrik_')
    parser.add_argument('--verify-ssl', action='store_true', help='Verify the TLS certificate. Off by default, so self-signed certificates work.')
    parser.add_argument('--dry-run', action='store_true', help='Show the plan and write the status CSV, but delete nothing. The CDM cluster is logged in to and read, nothing is sent to delete.')
    parser.add_argument('--skip-confirm', action='store_true', help='Skip the confirmation prompt (y or yes).')
    return parser


def run(ctx):
    args = ctx.args
    if not args.rsc_service_account_json:
        die('--rsc-service-account-json is required.')
    if args.batch_size < 1:
        die('--batch-size must be 1 or greater.')
    if args.batch_delay_sec < 0:
        die('--batch-delay-sec must be 0 or greater.')
    if args.timeout_sec is not None and args.timeout_sec < 1:
        die('--timeout-sec must be 1 or greater.')
    if args.wait_for_filesets_sec < 0:
        die('--wait-for-filesets-sec must be 0 or greater.')
    if args.monitor_interval_sec < 1:
        die('--monitor-interval-sec must be 1 or greater.')
    if args.monitor_retries < 1:
        die('--monitor-retries must be 1 or greater.')
    if args.monitor_status and not args.csv_path:
        die('--monitor-status follows a deletion, so it needs --csv-path.')
    if args.monitor_status and args.dry_run:
        say('--monitor-status is ignored with --dry-run, nothing is deleted.', 'yellow')
    if args.do_only_fileset and args.do_only_host:
        die('Use only one of --do-only-delete-fileset and --do-only-delete-host.')
    if args.csv_path and args.sla:
        die('--sla only applies to the inventory run. Filter first, then pass the CSV it wrote with --csv-path.')
    if args.windows_only and args.linux_only:
        die('Use only one of --windows-only and --linux-only. Without either, both Windows and Linux are listed.')
    if args.csv_path and (args.windows_only or args.linux_only):
        die('--windows-only and --linux-only only apply to the inventory run. A deletion run reads both Windows and Linux, so every '
            'host in the CSV is found. Filter the CSV when you write it, then pass it with --csv-path.')
    if not args.csv_path:
        for flag, on in (('--do-only-delete-fileset', args.do_only_fileset), ('--do-only-delete-host', args.do_only_host),
                         ('--relic-snapshots', args.relic_snapshots)):
            if on:
                die('%s needs --csv-path. Without a CSV the script only writes an inventory CSV.' % flag)
    do_fileset = not args.do_only_host
    do_host = not args.do_only_fileset
    if args.cdm_api and not args.cluster_name:
        die('--cdm-api deletes the hosts through the CDM REST API of one cluster, so --cluster-name is required with it. Add\n'
            '--cluster-name <cluster>, or drop --cdm-api to delete the hosts through RSC (the default, any cluster).')
    if args.cdm_cluster_address and not args.cdm_api:
        die('--cdm-cluster-address is for the CDM host deletion, so it needs --cdm-api (and --cluster-name).')
    if args.cdm_api and args.do_only_fileset:
        say('--cdm-api is ignored with --do-only-delete-fileset, no hosts are deleted.', 'yellow')
    if args.relic_snapshots and not do_fileset:
        say('--relic-snapshots is ignored with --do-only-delete-host, no filesets are deleted.', 'yellow')
    if args.wait_for_filesets_sec and not do_fileset:
        say('--wait-for-filesets-sec is ignored with --do-only-delete-host, no filesets are deleted.', 'yellow')

    configure_tls(ctx)
    say('Run started %s (every line below starts with the time it was printed)' % datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
    authenticate(ctx)
    if not args.csv_path:
        return run_inventory(ctx)
    try:
        return run_delete(ctx, do_fileset, do_host)
    finally:
        cdm_logout(ctx)


def main():
    if len(sys.argv) == 1:
        print_usage_summary()
        return 0
    ctx = Ctx(build_parser().parse_args())
    try:
        return run(ctx)
    except Stop as exc:
        say('ERROR: %s' % exc, 'red')
        return 1
    except RuntimeError as exc:
        say('ERROR: %s' % exc, 'red')
        return 1
    except KeyboardInterrupt:
        say('Interrupted.', 'yellow')
        return 130


if __name__ == '__main__':
    sys.exit(main())
