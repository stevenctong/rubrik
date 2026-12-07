#!/usr/bin/env python3
"""
Title: get-delete-relics.py
Description: Lists the snapshots of relic objects in Rubrik Security Cloud (RSC) with their source expiry date, and deletes the
snapshots listed in a CSV. A relic is an object that was deleted or unprotected while its snapshots were kept (Unmanaged Objects,
status RELIC). Snapshots with no expiration date (FOREVER) never expire on their own, so they are the ones that need cleaning up.

Author: Steven Tong
GitHub: stevenctong
Date: 12/4/26
Updated: 12/7/26 (--cluster reads one cluster only, --forever-expiration includes UNKNOWN, UNKNOWN never deleted)

Requires Python 3.9+ and the 'requests' package.

The flow has two kinds of run:
  1. No --csv-path: writes a CSV of every snapshot of every relic object on every CDM cluster (all object types: Windows and
     Linux filesets, NAS filesets, volume groups, SAP HANA and so on), with the source expiry date, and stops. Nothing is changed.
       python3 get-delete-relics.py --rsc-service-account-json ./rsc-sa.json
     --forever-expiration writes only the snapshots with no expiration date (FOREVER) and those whose expiry is UNKNOWN.
       python3 get-delete-relics.py --rsc-service-account-json ./rsc-sa.json --forever-expiration
     --cluster limits the run to one cluster, by name or by id, so only that cluster is read:
       python3 get-delete-relics.py --rsc-service-account-json ./rsc-sa.json --cluster sh1-az-westus2 --forever-expiration
     --cluster <name or id> reads only that one cluster (--cluster-name is the same option).
  2. --csv-path <file>: deletes the snapshots listed in the CSV. Review the CSV first (delete the rows you want to keep), then run
     with --dry-run, then without it:
       python3 get-delete-relics.py --rsc-service-account-json ./rsc-sa.json --csv-path ./rubrik_relic_snapshots_forever-<time>.csv --dry-run

The inventory CSV has one row per snapshot, and one row for a relic that has no snapshots. The columns are:
  cluster, clusterId   the cluster the relic is on
  objectName, objectType, location   the relic: its name, its type (for example WINDOWS_FILESET) and where it was (fileset path / host)
  objectId, workloadId   the ids of the relic. The snapshot list is read with the workloadId
  objectStatus         RELIC
  snapshotId, snapshotDate   the snapshot to delete and when it was taken
  sourceExpiry         the expiration date of the snapshot on the source cluster, FOREVER when it has none (a null expiration
                       time), or UNKNOWN when RSC returned no retention for the copy on the cluster (for example a snapshot that
                       now exists only as an archive or replica copy, see otherLocations). UNKNOWN is not FOREVER, and
                       --forever-expiration includes both
  customRetention, onDemand   Yes or No
  retentionLock        NO_MODE, or the lock mode (GOVERNANCE, COMPLIANCE ...) at any location of the snapshot
  legalHold            Yes when the snapshot is on legal hold at any location
  pendingDeletion      Yes when a deletion of the snapshot is already pending
  deleteEligible, skipReason   No, with the reason, for a snapshot that is retention locked, on legal hold, already being
                       deleted, or whose expiry is UNKNOWN. Those rows are in the CSV but are never deleted
  otherLocations       the archival and replica copies of the snapshot, with their expiry
All of this is read from RSC. The snapshot ids are in the CSV so a deletion run can use them directly.

How a deletion run (--csv-path) works
1. The CSV is read. It needs the columns clusterId, objectId and snapshotId. Rows without a snapshotId are ignored.
2. Everything is read again from RSC for the relics in the CSV: each relic object and its snapshots, with their retention. The CSV is
   a list of what you chose, not a source of truth. Each snapshot gets one of these:
     To be deleted    still listed under a relic, and not locked, not on legal hold and not already being deleted
     Already gone     the snapshot, or the whole relic, is no longer in RSC
     Skipped          the relic is no longer a relic (for example it was protected again), the object could not be read,
                      or the snapshot is retention locked, on legal hold, already being deleted or its expiry is UNKNOWN
3. Shows the plan (how many snapshots are in the CSV, how many are still there, how many will be deleted, how many are skipped and
   why) and asks you to confirm with y or yes (--dry-run shows the plan only, --skip-confirm skips the prompt).
4. Deletes the snapshots (deleteSnapshots, from the local copy on the cluster the relic is on), --batch-size snapshots per call,
   one call at a time. Each call waits for RSC to answer (or time out), then the script waits --batch-delay-sec before the next.
5. Reads the snapshots of the relics again and reports which snapshots are gone. Deletion is asynchronous in RSC, so right after
   the calls some snapshots may still be listed: that is normal, rerun the same command later and they show as Already gone.
6. Writes the status CSV (the inventory columns plus deleteStatus, deleteDetail and finalStatus) and prints a summary. The exit
   code is 1 when a call failed or is not confirmed, and 0 otherwise (skipped and still-listed snapshots are in the summary).

Only the snapshots in the CSV are touched, and only the local copy on the cluster. Archival and replica copies of a snapshot are not
targeted. A snapshot is never deleted without a fresh read showing that it is still under a relic and is not protected.

Every console line starts with the time it was printed ([HH:MM:SS]; the run start line has the date), each call prints how long it
took, each step prints its elapsed time, and the run ends with the total run time.

A gateway timeout from RSC (HTTP 502, 503 or 504, or a GraphQL error with one of those codes, which RSC sends after about 300
seconds) is not a failure: the request was sent and may still finish. Those deletes are marked "Delete not confirmed", and the read
afterward shows what happened. Rerun the same command to retry what is left.

Notes on what has and has not been run: the queries and the deleteSnapshots call follow an RSC UI capture (Snapshot Management for
a Windows relic, a Linux fileset and the cluster list). The reply of deleteSnapshots is empty (null), so it cannot show success:
the read afterward does. FOREVER is how a null source expiration time is read, as you asked, and was not checked against a snapshot
known to be kept forever.

UNKNOWN: in a run over 4 clusters, 64 of 636 relic snapshots had no retention for the copy on the cluster. Every one of them had only
an archive or replica copy (see otherLocations), so there is no local copy to delete and its expiry cannot be read from here. They
are listed (and included by --forever-expiration, since their archive copy often has no expiry either) but marked deleteEligible No.
Deleting a snapshot's archive or replica copy is not done by this script.

Authentication uses an RSC Service Account JSON (client_id, client_secret, access_token_uri):
  RSC Settings -> Users -> Service Account -> create one with an appropriate role, download the JSON.
"""

import argparse
import csv
import json
import os
import sys
import time
from collections import Counter
from datetime import datetime

import requests

### CONSTANTS ###

PAGE_SIZE = 50                # objects and snapshots per page (the RSC UI asks for 50)
CLUSTER_PAGE_SIZE = 100
RETENTION_BATCH = 20          # snapshot ids per retention call (the RSC UI sent up to 9, so a smaller batch than a page)
COLORS = {'red': '31', 'green': '32', 'yellow': '33', 'cyan': '36'}
PLAN_LIST_LIMIT = 20
DEFAULT_BATCH_SIZE = 5        # snapshots per delete call
DEFAULT_BATCH_DELAY = 30      # seconds to pause between delete calls
DEFAULT_CALL_TIMEOUT = 900    # seconds to wait for each delete call
FOREVER = 'FOREVER'
UNKNOWN = 'UNKNOWN'
GATEWAY_CODES = (502, 503, 504)
LOCATION_VIEW = 'EXCLUDE_EXPIRED_AND_TO_EXPIRE'   # as the RSC UI: snapshots that are expired or about to expire are left out
INVENTORY_COLUMNS = ['cluster', 'clusterId', 'objectName', 'objectType', 'location', 'objectId', 'workloadId', 'objectStatus',
                     'snapshotId', 'snapshotDate', 'sourceExpiry', 'customRetention', 'onDemand', 'retentionLock', 'legalHold',
                     'pendingDeletion', 'deleteEligible', 'skipReason', 'otherLocations']
STATUS_COLUMNS = INVENTORY_COLUMNS + ['deleteStatus', 'deleteDetail', 'finalStatus']

### GRAPHQL ###

Q_CLUSTERS = '''query ClusterListQuery($filter: ClusterFilterInput, $first: Int, $after: String) {
    allClusterConnection(filter: $filter, sortBy: ClusterName, sortOrder: ASC, first: $first, after: $after) {
      edges {
        node {
          id
          name
          status
        }
      }
      pageInfo {
        endCursor
        hasNextPage
      }
    }
  }'''

Q_OBJECTS = '''query RelicObjectsQuery($input: UnmanagedObjectsInput!, $after: String, $first: Int) {
    unmanagedObjects(input: $input, first: $first, after: $after) {
      edges {
        node {
          id
          workloadId
          name
          objectType
          unmanagedStatus
          snapshotCount
          physicalLocation {
            name
            managedId
          }
          cluster {
            id
            name
          }
        }
      }
      pageInfo {
        endCursor
        hasNextPage
      }
    }
  }'''

Q_SNAPSHOTS = '''query RelicSnapshotsQuery($snappableId: String!, $first: Int, $after: String, $sortBy: SnapshotQuerySortByField, $sortOrder: SortOrder, $snapshotLocationView: SnapshotLocationView) {
    snapshotsListConnection: snapshotOfASnappableConnection(workloadId: $snappableId, first: $first, after: $after, sortBy: $sortBy, sortOrder: $sortOrder, shouldExcludeCdmSnapshotRetentionInfo: true, shouldShowCdmSnapshotLocationInfoArg: true, snapshotLocationView: $snapshotLocationView) {
      edges {
        node {
          id
          date
          expirationDate
          isOnDemandSnapshot
          ... on CdmSnapshot {
            isCustomRetentionApplied
            isRetentionLocked
            retentionLockModeAcrossLocations
            pendingSnapshotDeletion {
              id: snapshotFid
              status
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

Q_RETENTION = '''query RelicSnapshotsRetentionQuery($snapshotFids: [UUID!]!, $shouldShowSnapshotRetentionInfo: Boolean!, $snapshotLocationView: SnapshotLocationView) {
    allSnapshotsByIds(snapshotFids: $snapshotFids, shouldShowSnapshotRetentionInfo: $shouldShowSnapshotRetentionInfo, snapshotLocationView: $snapshotLocationView) {
      id
      ... on CdmSnapshot {
        snapshotRetentionInfo {
          isCustomRetentionApplied
          archivalInfos {
            name
            isExpirationDateCalculated
            expirationTime
            locationId
            retentionLockMode
            isSnapshotOnLegalHold
          }
          localInfo {
            name
            isExpirationDateCalculated
            expirationTime
            locationId
            retentionLockMode
            isSnapshotOnLegalHold
          }
          replicationInfos {
            name
            isExpirationDateCalculated
            expirationTime
            locationId
            retentionLockMode
            isSnapshotOnLegalHold
          }
        }
      }
    }
  }'''

M_DELETE_SNAPSHOTS = '''mutation DeleteSnapshotsMutation($input: DeleteSnapshotsInput!) {
    deleteSnapshots(input: $input)
  }'''

### HELPERS ###


class Stop(Exception):
    """A run-stopping error with a message meant for the user."""


class Unconfirmed(RuntimeError):
    """The call may or may not have been done: no answer in time, or a gateway timeout (HTTP 502, 503 or 504, or a GraphQL error
    whose code is one of them). The request was sent, so the work may still be running or may have finished: the result is not
    known, which is not a failure."""


class Ctx(object):
    def __init__(self, args):
        self.args = args
        self.session = requests.Session()
        self.verify = False
        self.endpoint = None
        self.headers = None
        self.timeout = args.timeout_sec if args.timeout_sec is not None else DEFAULT_CALL_TIMEOUT
        self.out_time = datetime.now().strftime('%Y-%m-%d_%H%M%S')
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


def yn(value):
    return 'Yes' if value else 'No'


def write_csv(path, rows, columns):
    with open(path, 'w', newline='', encoding='utf-8') as handle:
        writer = csv.writer(handle, quoting=csv.QUOTE_ALL, lineterminator='\n')
        writer.writerow(columns)
        for row in rows:
            writer.writerow([fmt_cell(row.get(col)) for col in columns])


def chunks(items, size):
    return [items[i:i + size] for i in range(0, len(items), size)]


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


def pause_before_call(ctx, number, total):
    """Wait --batch-delay-sec before every delete call after the first. Returns the time the call started."""
    delay = ctx.args.batch_delay_sec
    if number > 1 and delay > 0:
        say('  Waiting %ds before delete call %d/%d (--batch-delay-sec)' % (delay, number, total))
        time.sleep(delay)
    return time.monotonic()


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
    ctx.endpoint = rubrik_url + '/api/graphql'
    ctx.headers = {'Content-Type': 'application/json', 'Accept': 'application/json', 'Authorization': 'Bearer %s' % token}
    say('Connected to RSC: %s' % rubrik_url, 'green')


def invoke_rsc(ctx, query, variables=None, read_timeout=300):
    """Send a GraphQL request and return the data. Raises Unconfirmed when RSC does not answer in time or answers with a gateway
    timeout (also when it is inside an HTTP 200 reply), and RuntimeError on any other HTTP or GraphQL error."""
    payload = {'query': query, 'variables': variables or {}}
    try:
        resp = ctx.session.post(ctx.endpoint, json=payload, headers=ctx.headers, timeout=(15, read_timeout), verify=ctx.verify)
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


def read_clusters(ctx):
    """The CDM clusters, as (id, name, status) dicts. --cluster (also --cluster-name) keeps only the one with that exact name or
    that cluster id, and the run then reads nothing from the other clusters."""
    nodes = paginate(ctx, Q_CLUSTERS, {'first': CLUSTER_PAGE_SIZE, 'filter': {'productFilters': [{'productType': 'CDM'}]}},
                     'allClusterConnection')
    clusters = [{'id': n['id'], 'name': n.get('name') or '', 'status': n.get('status') or ''} for n in nodes if n and n.get('id')]
    if ctx.args.cluster_name:
        want = ctx.args.cluster_name.strip()
        clusters_all = clusters
        clusters = [c for c in clusters_all if ieq(c['name'], want) or ieq(c['id'], want)]
        if not clusters:
            names = ', '.join(sorted(c['name'] for c in clusters_all)[:PLAN_LIST_LIMIT])
            raise Stop('No CDM cluster found with the exact name or id: %s. CDM clusters in RSC: %s' % (want, names or 'none'))
        if len(clusters) > 1:
            raise Stop('More than one CDM cluster matches %s. Use the cluster id.' % want)
        say("Limited to cluster '%s' (%s): no other cluster is read." % (clusters[0]['name'], clusters[0]['id']))
    return clusters


def object_from_node(node, cluster_id, cluster_name):
    return {
        'objectId': node.get('id') or '', 'workloadId': node.get('workloadId') or node.get('id') or '',
        'name': node.get('name') or '', 'type': node.get('objectType') or '', 'status': node.get('unmanagedStatus') or '',
        'location': ' / '.join(str(p.get('name')) for p in (node.get('physicalLocation') or []) if p and p.get('name')),
        'snapshotCount': node.get('snapshotCount'), 'clusterId': cluster_id, 'cluster': cluster_name,
    }


def read_relic_objects(ctx, cluster):
    """Every relic object of one cluster. The query is sent as the RSC UI sends it, with no status filter, and the relics are kept
    here (unmanagedStatus RELIC)."""
    variables = {'first': PAGE_SIZE, 'input': {
        'clusterUuid': cluster['id'], 'sortParam': {'sortOrder': 'ASC', 'type': 'NAME'}, 'retentionSlaDomainIds': [],
        'objectTypes': [], 'unmanagedStatuses': [], 'backupCopyType': 'PRIMARY'}}
    nodes = paginate(ctx, Q_OBJECTS, variables, 'unmanagedObjects')
    return [object_from_node(n, cluster['id'], cluster['name']) for n in nodes if n and n.get('unmanagedStatus') == 'RELIC']


def read_one_object(ctx, cluster_id, cluster_name, object_id):
    """One object of a cluster by its id, whatever its status, or None when RSC does not list it."""
    variables = {'first': PAGE_SIZE, 'input': {'objectId': object_id, 'clusterUuid': cluster_id, 'retentionSlaDomainIds': [],
                                               'objectTypes': [], 'unmanagedStatuses': []}}
    for node in paginate(ctx, Q_OBJECTS, variables, 'unmanagedObjects'):
        if node and ikey(node.get('id')) == ikey(object_id):
            return object_from_node(node, cluster_id, cluster_name)
    return None


def lock_of(node):
    mode = node.get('retentionLockModeAcrossLocations')
    if mode and mode != 'NO_MODE':
        return mode
    return 'LOCKED' if node.get('isRetentionLocked') else 'NO_MODE'


def read_snapshots(ctx, workload_id):
    """Every snapshot of a workload that is not expired or about to expire: id, date, whether it was taken on demand, whether a
    custom retention applies, the lock mode and whether a deletion is pending. The expiry comes from read_retention."""
    variables = {'snappableId': workload_id, 'first': PAGE_SIZE, 'sortBy': 'CREATION_TIME', 'sortOrder': 'DESC',
                 'snapshotLocationView': LOCATION_VIEW}
    snaps = []
    for node in paginate(ctx, Q_SNAPSHOTS, variables, 'snapshotsListConnection'):
        if not node or not node.get('id'):
            continue
        snaps.append({
            'id': node['id'], 'date': node.get('date') or '', 'onDemand': bool(node.get('isOnDemandSnapshot')),
            'custom': bool(node.get('isCustomRetentionApplied')), 'lock': lock_of(node),
            'pending': bool(node.get('pendingSnapshotDeletion')), 'expiry': UNKNOWN, 'hold': False, 'other': '', 'known': False,
        })
    return snaps


def parse_retention(node):
    """From one allSnapshotsByIds item: the source expiry (the local copy: FOREVER when its expiration time is null, UNKNOWN when
    there is no local copy information), the strongest lock mode and any legal hold over all locations, and the other locations."""
    info = node.get('snapshotRetentionInfo') or {}
    local = info.get('localInfo')
    lock = 'NO_MODE'
    hold = False
    others = []
    for kind, locs in (('local', [local] if local else []), ('archive', info.get('archivalInfos') or []),
                       ('replica', info.get('replicationInfos') or [])):
        for loc in locs:
            if not loc:
                continue
            mode = loc.get('retentionLockMode')
            if mode and mode != 'NO_MODE' and lock == 'NO_MODE':
                lock = mode
            hold = hold or bool(loc.get('isSnapshotOnLegalHold'))
            if kind != 'local':
                others.append('%s %s (%s)' % (kind, loc.get('name') or loc.get('locationId') or '', loc.get('expirationTime') or FOREVER))
    if not local:
        expiry = UNKNOWN
    else:
        expiry = local.get('expirationTime') or FOREVER
    return {'expiry': expiry, 'lock': lock, 'hold': hold, 'other': ' | '.join(others)}


def read_retention(ctx, snapshot_ids):
    """The retention of snapshots, RETENTION_BATCH ids per call. Returns (info by lower-case id, ids whose call failed)."""
    found = {}
    failed = []
    for batch in chunks(list(snapshot_ids), RETENTION_BATCH):
        try:
            data = invoke_rsc(ctx, Q_RETENTION, {'snapshotFids': batch, 'shouldShowSnapshotRetentionInfo': True,
                                                'snapshotLocationView': LOCATION_VIEW})
        except RuntimeError as exc:
            say('  Retention lookup failed for %d snapshot(s): %s' % (len(batch), str(exc)[:200]), 'yellow')
            failed.extend(batch)
            continue
        for node in data.get('allSnapshotsByIds') or []:
            if node and node.get('id'):
                found[ikey(node['id'])] = parse_retention(node)
    return found, failed


def apply_retention(snaps, found):
    """Merge the retention into the snapshots. A snapshot RSC returned no retention for the local copy of stays UNKNOWN: it is not
    FOREVER and it is not deletable, since there is no local copy whose expiry is known."""
    for s in snaps:
        r = found.get(ikey(s['id']))
        if r is None:
            continue
        s['expiry'] = r['expiry']
        s['hold'] = r['hold']
        s['other'] = r['other']
        s['known'] = r['expiry'] != UNKNOWN
        if r['lock'] != 'NO_MODE' and s['lock'] == 'NO_MODE':
            s['lock'] = r['lock']


def eligibility(snap):
    """(True, '') when a snapshot may be deleted, otherwise (False, the reason)."""
    if snap['pending']:
        return False, 'a deletion of this snapshot is already pending'
    if snap['lock'] != 'NO_MODE':
        return False, 'retention locked (%s)' % snap['lock']
    if snap['hold']:
        return False, 'on legal hold'
    if not snap['known']:
        return False, 'no retention information for the copy on the cluster (UNKNOWN expiry, see otherLocations)'
    return True, ''


def make_row(obj, snap):
    """One CSV row for a snapshot (snap None for a relic with no snapshots)."""
    row = {'cluster': obj['cluster'], 'clusterId': obj['clusterId'], 'objectName': obj['name'], 'objectType': obj['type'],
           'location': obj['location'], 'objectId': obj['objectId'], 'workloadId': obj['workloadId'], 'objectStatus': obj['status']}
    if snap is not None:
        ok, why = eligibility(snap)
        row.update({'snapshotId': snap['id'], 'snapshotDate': snap['date'], 'sourceExpiry': snap['expiry'],
                    'customRetention': yn(snap['custom']), 'onDemand': yn(snap['onDemand']), 'retentionLock': snap['lock'],
                    'legalHold': yn(snap['hold']), 'pendingDeletion': yn(snap['pending']), 'deleteEligible': yn(ok),
                    'skipReason': why, 'otherLocations': snap['other']})
    return row


### INVENTORY RUN (no CSV) ###


def run_inventory(ctx):
    args = ctx.args
    say('Reading the CDM clusters from RSC...')
    clusters = read_clusters(ctx)
    say('%d CDM cluster(s): %s' % (len(clusters), ', '.join('%s (%s)' % (c['name'], c['status']) for c in clusters)))
    rows = []
    failed_clusters = []
    objects_seen = []
    retention_failed = 0
    for cn, cluster in enumerate(clusters, 1):
        say('[%d/%d] Cluster %s: reading its relic objects...' % (cn, len(clusters), cluster['name']))
        started = time.monotonic()
        try:
            relics = read_relic_objects(ctx, cluster)
        except RuntimeError as exc:
            say('  Could not read the objects of %s: %s' % (cluster['name'], exc), 'red')
            failed_clusters.append(cluster['name'])
            continue
        say('  %d relic object(s)%s' % (len(relics), took(started)))
        for on, obj in enumerate(relics, 1):
            started = time.monotonic()
            try:
                snaps = read_snapshots(ctx, obj['workloadId'])
                found, failed = read_retention(ctx, [s['id'] for s in snaps])
                retention_failed += len(failed)
                apply_retention(snaps, found)
            except RuntimeError as exc:
                say('  [%d/%d] %s (%s): could not read the snapshots: %s' % (on, len(relics), obj['name'], obj['type'], str(exc)[:200]), 'red')
                failed_clusters.append('%s / %s' % (cluster['name'], obj['name']))
                continue
            objects_seen.append(obj)
            say('  [%d/%d] %s (%s, %s): %d snapshot(s)%s' % (on, len(relics), obj['name'], obj['type'], obj['location'] or 'no location', len(snaps), took(started)))
            if not snaps:
                rows.append(make_row(obj, None))
            for s in snaps:
                rows.append(make_row(obj, s))
    snap_rows = [r for r in rows if r.get('snapshotId')]
    forever = [r for r in snap_rows if r['sourceExpiry'] == FOREVER]
    unknown = [r for r in snap_rows if r['sourceExpiry'] == UNKNOWN]
    say('')
    say('Relic objects: %d, snapshots: %d, with no expiration date (FOREVER): %d, expiry UNKNOWN: %d' % (
        len(objects_seen), len(snap_rows), len(forever), len(unknown)), 'cyan')
    by_type = Counter(r['objectType'] for r in snap_rows)
    forever_by_type = Counter(r['objectType'] for r in forever)
    unknown_by_type = Counter(r['objectType'] for r in unknown)
    for t, n in sorted(by_type.items(), key=lambda kv: (-kv[1], kv[0])):
        say('  %-24s %6d snapshot(s), %d FOREVER, %d UNKNOWN' % (t, n, forever_by_type.get(t, 0), unknown_by_type.get(t, 0)))
    if unknown:
        say('%d snapshot(s) have UNKNOWN expiry: RSC returned no retention for the copy on the cluster (often a snapshot that now exists only as an '
            'archive or replica copy, see otherLocations). They are marked deleteEligible No and are not deleted by a deletion run.' % len(unknown), 'yellow')
    blocked = [r for r in snap_rows if r['deleteEligible'] == 'No']
    if blocked:
        say('%d snapshot(s) are marked deleteEligible No (locked, on legal hold, already being deleted or UNKNOWN expiry). '
            'They stay in the CSV and are not deleted by a deletion run.' % len(blocked), 'yellow')
    if retention_failed:
        say('%d snapshot(s) have UNKNOWN expiry because the retention lookup failed.' % retention_failed, 'yellow')
    if args.forever_expiration:
        rows = [r for r in rows if r.get('sourceExpiry') in (FOREVER, UNKNOWN)]
        say('--forever-expiration: writing the %d snapshot(s) with no expiration date (FOREVER) or an expiry that could not be read (UNKNOWN).' % len(rows))
        name = 'relic_snapshots_forever'
    else:
        name = 'relic_snapshots'
    path = '%s%s-%s.csv' % (args.csv_output_prefix, name, ctx.out_time)
    write_csv(path, rows, INVENTORY_COLUMNS)
    say('Inventory CSV: %s' % path, 'green')
    say('To delete from it, remove the rows you want to keep, then run with --csv-path and --dry-run first:')
    say('  python3 get-delete-relics.py --rsc-service-account-json %s --csv-path %s --dry-run' % (args.rsc_service_account_json, path))
    if failed_clusters:
        say('Could not read: %s. Rerun for those (--cluster limits a run to one cluster).' % '; '.join(failed_clusters[:PLAN_LIST_LIMIT]), 'red')
    say('Total run time: %s' % format_duration(time.monotonic() - ctx.start), 'cyan')
    return 1 if failed_clusters else 0


### DELETION RUN (CSV) ###


def read_csv_rows(path):
    """The rows of the CSV that have a snapshotId. Needs the columns clusterId, objectId and snapshotId."""
    if not os.path.isfile(path):
        die('CSV file not found: %s' % path)
    with open(path, newline='', encoding='utf-8-sig') as handle:
        reader = csv.DictReader(handle, restval='')
        fields = list(reader.fieldnames or [])
        rows = list(reader)
    cols = {f.strip().casefold(): f for f in fields}
    for need in ('clusterid', 'objectid', 'snapshotid'):
        if need not in cols:
            die('CSV needs the columns clusterId, objectId and snapshotId, as written by this script. Columns found: %s' % ', '.join(fields))

    def cell(row, name):
        return (row.get(cols[name]) or '').strip() if name in cols else ''

    out = []
    seen = set()
    for r in rows:
        snap_id = cell(r, 'snapshotid')
        if not snap_id or ikey(snap_id) in seen:
            continue
        seen.add(ikey(snap_id))
        out.append({'clusterId': cell(r, 'clusterid'), 'cluster': cell(r, 'cluster'), 'objectId': cell(r, 'objectid'),
                    'workloadId': cell(r, 'workloadid') or cell(r, 'objectid'), 'snapshotId': snap_id,
                    'objectName': cell(r, 'objectname'), 'objectType': cell(r, 'objecttype'), 'location': cell(r, 'location'),
                    'snapshotDate': cell(r, 'snapshotdate'), 'sourceExpiry': cell(r, 'sourceexpiry')})
    if not out:
        die('CSV has no rows with a snapshotId: %s' % path)
    return out


def blank_row(csv_row):
    """A status row from a CSV row, before RSC has been read."""
    row = {c: '' for c in STATUS_COLUMNS}
    row.update({'cluster': csv_row['cluster'], 'clusterId': csv_row['clusterId'], 'objectName': csv_row['objectName'],
                'objectType': csv_row['objectType'], 'location': csv_row['location'], 'objectId': csv_row['objectId'],
                'workloadId': csv_row['workloadId'], 'snapshotId': csv_row['snapshotId'], 'snapshotDate': csv_row['snapshotDate'],
                'sourceExpiry': csv_row['sourceExpiry']})
    return row


def assess(ctx, csv_rows):
    """Read RSC again for every relic in the CSV and decide, for each snapshot, whether it is still there and may be deleted.
    Returns the status rows (the fresh values from RSC where RSC has the snapshot, the CSV values otherwise)."""
    groups = {}
    for r in csv_rows:
        groups.setdefault((ikey(r['clusterId']), ikey(r['objectId'])), []).append(r)
    rows = []
    for gn, ((cid, oid), members) in enumerate(groups.items(), 1):
        first = members[0]
        label = '%s / %s' % (first['cluster'] or first['clusterId'], first['objectName'] or first['objectId'])
        started = time.monotonic()
        try:
            obj = read_one_object(ctx, first['clusterId'], first['cluster'] or first['clusterId'], first['objectId'])
            snaps = []
            if obj is not None and obj['status'] == 'RELIC':
                snaps = read_snapshots(ctx, obj['workloadId'])
                wanted = set(ikey(m['snapshotId']) for m in members)
                found, _ = read_retention(ctx, [s['id'] for s in snaps if ikey(s['id']) in wanted])
                apply_retention(snaps, found)
        except RuntimeError as exc:
            say('  [%d/%d] %s: could not be read again: %s' % (gn, len(groups), label, str(exc)[:200]), 'red')
            for m in members:
                row = blank_row(m)
                row.update({'deleteStatus': 'Skipped', 'deleteDetail': 'The relic could not be read again from RSC: %s' % str(exc)[:300]})
                rows.append(row)
            continue
        live = {ikey(s['id']): s for s in snaps}
        say('  [%d/%d] %s: %s, %d of its snapshot(s) in the CSV%s' % (
            gn, len(groups), label, ('status %s' % obj['status']) if obj else 'not listed in RSC any more', len(members), took(started)))
        for m in members:
            if obj is None:
                row = blank_row(m)
                row.update({'deleteStatus': 'Already gone', 'deleteDetail': 'The relic object is no longer listed in RSC'})
            elif obj['status'] != 'RELIC':
                row = make_row(obj, None)
                row.update({c: '' for c in STATUS_COLUMNS if c not in row})
                row.update({'snapshotId': m['snapshotId'], 'snapshotDate': m['snapshotDate'], 'sourceExpiry': m['sourceExpiry'],
                            'deleteStatus': 'Skipped', 'deleteDetail': 'The object is now %s, not a relic, so its snapshots are not deleted' % obj['status']})
            elif ikey(m['snapshotId']) not in live:
                row = make_row(obj, None)
                row.update({c: '' for c in STATUS_COLUMNS if c not in row})
                row.update({'snapshotId': m['snapshotId'], 'snapshotDate': m['snapshotDate'], 'sourceExpiry': m['sourceExpiry'],
                            'deleteStatus': 'Already gone', 'deleteDetail': 'The snapshot is no longer listed under the relic'})
            else:
                snap = live[ikey(m['snapshotId'])]
                row = make_row(obj, snap)
                row.update({c: '' for c in STATUS_COLUMNS if c not in row})
                if row['deleteEligible'] == 'Yes':
                    row.update({'deleteStatus': 'To be deleted'})
                else:
                    row.update({'deleteStatus': 'Skipped', 'deleteDetail': row['skipReason']})
            rows.append(row)
    return rows


def write_status(ctx, rows):
    write_csv(ctx.status_path, rows, STATUS_COLUMNS)


def print_plan(ctx, csv_rows, rows):
    args = ctx.args
    objects = set((ikey(r['clusterId']), ikey(r['objectId'])) for r in csv_rows)
    clusters = set(ikey(r['clusterId']) for r in csv_rows)
    counts = Counter(r['deleteStatus'] for r in rows)
    todo = [r for r in rows if r['deleteStatus'] == 'To be deleted']
    forever = sum(1 for r in todo if r['sourceExpiry'] == FOREVER)
    say('')
    say('CSV compared with RSC (read again just now)', 'cyan')
    say('  In the CSV:              %d snapshot(s) on %d relic object(s) on %d cluster(s)' % (len(csv_rows), len(objects), len(clusters)))
    say('  Still in RSC:            %d' % (len(csv_rows) - counts.get('Already gone', 0)))
    say('  Already gone from RSC:   %d' % counts.get('Already gone', 0))
    say('')
    say('Plan', 'cyan')
    by_cluster = Counter(ikey(r['clusterId']) for r in todo)
    calls = sum((n + args.batch_size - 1) // args.batch_size for n in by_cluster.values())
    say('  Snapshots to delete:     %d (%d with no expiration date, %d with one), in %d call(s) of up to %d per cluster' % (
        len(todo), forever, len(todo) - forever, calls, args.batch_size))
    say('  Pause between calls:     %s' % (('%ds (--batch-delay-sec)' % args.batch_delay_sec) if args.batch_delay_sec else 'none (--batch-delay-sec 0)'))
    say('  Wait per call:           %s (--timeout-sec)' % format_duration(ctx.timeout))
    say('  Skipped:                 %d (not deleted)' % counts.get('Skipped', 0))
    skipped = [r for r in rows if r['deleteStatus'] == 'Skipped']
    if skipped:
        say('')
        say('Skipped, with the reason:', 'yellow')
        for reason, n in sorted(Counter(r['deleteDetail'] for r in skipped).items(), key=lambda kv: (-kv[1], kv[0]))[:PLAN_LIST_LIMIT]:
            say('  %5d  %s' % (n, reason), 'yellow')
    say('')


def delete_snapshots(ctx, rows):
    """deleteSnapshots, one call per batch of snapshots of one cluster (the location is the cluster the relic is on). The reply is
    empty, so a call that RSC accepts is 'Delete submitted': the read afterward shows whether the snapshots are gone."""
    targets = [r for r in rows if r['deleteStatus'] == 'To be deleted']
    if not targets:
        say('No snapshots to delete.')
        return
    by_cluster = {}
    for r in targets:
        by_cluster.setdefault(ikey(r['clusterId']), []).append(r)
    calls = []
    for cluster_rows in by_cluster.values():
        for batch in chunks(cluster_rows, ctx.args.batch_size):
            calls.append(batch)
    say('Deleting %d snapshot(s) in %d call(s).' % (len(targets), len(calls)))
    done = 0
    for number, batch in enumerate(calls, 1):
        started = pause_before_call(ctx, number, len(calls))
        cluster_id = batch[0]['clusterId']
        first = done + 1
        say('  Submitting delete call %d/%d: snapshots %d-%d of %d (%d on %s). Waiting up to %ds (%s) for the API reply.' % (
            number, len(calls), first, done + len(batch), len(targets), len(batch), batch[0]['cluster'] or cluster_id,
            ctx.timeout, format_duration(ctx.timeout)))
        try:
            invoke_rsc(ctx, M_DELETE_SNAPSHOTS, {'input': {'snapshotIds': [r['snapshotId'] for r in batch], 'locationIds': [cluster_id]}},
                       read_timeout=ctx.timeout)
            status, detail, color = 'Delete submitted', 'RSC accepted the request and deletes the snapshots in the background', 'green'
        except Unconfirmed as exc:
            status, detail, color = 'Delete not confirmed', ('The request was sent but the result is not known: %s. RSC may still delete them, '
                                                             'check finalStatus and rerun to retry what is left.' % exc), 'yellow'
        except RuntimeError as exc:
            status, detail, color = 'Delete failed', str(exc), 'red'
        for r in batch:
            r['deleteStatus'] = status
            r['deleteDetail'] = detail
        done += len(batch)
        say('  Delete call %d/%d: %d snapshot(s), %s%s' % (number, len(calls), len(batch), status.lower(), took(started)), color)
        if color != 'green':
            say('    %s' % detail, color)
        write_status(ctx, rows)


def final_check(ctx, rows):
    """Read the snapshots of the relics that were touched and record whether each submitted snapshot is gone. A snapshot, not a
    wait: RSC deletes in the background, so some may still be listed."""
    touched = {}
    for r in rows:
        if r['deleteStatus'] in ('Delete submitted', 'Delete not confirmed', 'Delete failed'):
            touched.setdefault((ikey(r['clusterId']), ikey(r['objectId'])), []).append(r)
    if not touched:
        return
    say('')
    say('Final check: reading the snapshots of %d relic(s) again (a snapshot, RSC deletes in the background, rerun later to see it settle)' % len(touched), 'cyan')
    started = time.monotonic()
    for (cid, oid), members in touched.items():
        try:
            obj = read_one_object(ctx, members[0]['clusterId'], members[0]['cluster'] or members[0]['clusterId'], members[0]['objectId'])
            present = set(ikey(s['id']) for s in read_snapshots(ctx, obj['workloadId'])) if obj else set()
        except RuntimeError as exc:
            for r in members:
                r['finalStatus'] = 'Final check failed'
                r['deleteDetail'] = ('%s; final check: %s' % (r['deleteDetail'], str(exc)[:200])) if r['deleteDetail'] else str(exc)[:200]
            continue
        for r in members:
            if ikey(r['snapshotId']) in present:
                r['finalStatus'] = 'Still listed'
            else:
                r['finalStatus'] = 'Gone'
                if r['deleteStatus'] in ('Delete submitted', 'Delete not confirmed'):
                    r['deleteStatus'] = 'Deleted'
                    r['deleteDetail'] = 'The snapshot is no longer listed under the relic'
    say('Final check done%s' % took(started))


def print_summary(ctx, rows):
    say('')
    say('Summary', 'cyan')
    for status, n in sorted(Counter(r['deleteStatus'] for r in rows).items()):
        say('  %-24s %d' % (status, n))
    still = sum(1 for r in rows if r['finalStatus'] == 'Still listed')
    if still:
        say('%d snapshot(s) are still listed: RSC deletes in the background. Rerun the same command later, they then show as Already gone.' % still, 'yellow')
    say('Status CSV: %s' % ctx.status_path, 'green')


def needs_attention(rows):
    return any(r['deleteStatus'] in ('Delete failed', 'Delete not confirmed', 'Interrupted (not sent)') for r in rows)


def confirm(ctx, rows):
    if ctx.args.skip_confirm:
        return True
    n = sum(1 for r in rows if r['deleteStatus'] == 'To be deleted')
    objects = len(set((ikey(r['clusterId']), ikey(r['objectId'])) for r in rows if r['deleteStatus'] == 'To be deleted'))
    say('This DELETES %d snapshot(s) from %d relic object(s). It cannot be undone.' % (n, objects), 'red')
    try:
        answer = input('Type y or yes to continue: ').strip().lower()
    except EOFError:
        answer = ''
    return answer in ('y', 'yes')


def run_delete(ctx):
    args = ctx.args
    csv_rows = read_csv_rows(args.csv_path)
    ctx.status_path = '%srelic_snapshots_delete_status-%s.csv' % (args.csv_output_prefix, ctx.out_time)
    say('Reading RSC again for the %d snapshot(s) in the CSV, relic by relic...' % len(csv_rows))
    started = time.monotonic()
    rows = assess(ctx, csv_rows)
    say('Read again%s' % took(started))
    print_plan(ctx, csv_rows, rows)
    write_status(ctx, rows)
    say('Status CSV: %s' % ctx.status_path)
    if args.dry_run:
        say('')
        say('Dry run: nothing was deleted. The status CSV shows what WOULD be done.', 'yellow')
        say('Total run time: %s' % format_duration(time.monotonic() - ctx.start), 'cyan')
        return 0
    if not any(r['deleteStatus'] == 'To be deleted' for r in rows):
        say('Nothing to delete.')
        print_summary(ctx, rows)
        return 0
    if not confirm(ctx, rows):
        say('Aborted. Nothing was deleted.')
        return 0
    try:
        step_start = time.monotonic()
        delete_snapshots(ctx, rows)
        say('Deletion step finished%s' % took(step_start), 'cyan')
        final_check(ctx, rows)
        write_status(ctx, rows)
    except KeyboardInterrupt:
        for r in rows:
            if r['deleteStatus'] == 'To be deleted':
                r['deleteStatus'] = 'Interrupted (not sent)'
        write_status(ctx, rows)
        say('')
        say('Interrupted. Anything marked Interrupted (not sent) was not sent. A call already sent may still complete, check RSC.', 'yellow')
        say('Status CSV: %s' % ctx.status_path, 'green')
        return 130
    say('Total run time: %s' % format_duration(time.monotonic() - ctx.start), 'cyan')
    print_summary(ctx, rows)
    return 1 if needs_attention(rows) else 0


### MAIN ###


def print_usage_summary():
    say('')
    say('get-delete-relics.py', 'cyan')
    say('List the snapshots of relic objects in RSC with their source expiry date, then delete the snapshots listed in a CSV.')
    say('')
    say('  1. List everything:      python3 get-delete-relics.py --rsc-service-account-json ./rsc-sa.json')
    say('  2. FOREVER + UNKNOWN:    python3 get-delete-relics.py --rsc-service-account-json ./rsc-sa.json --forever-expiration')
    say('  One cluster only:        add --cluster <cluster name or id> to run 1 or 2 (nothing is read from the other clusters)')
    say('  3. Delete from the CSV:  python3 get-delete-relics.py --rsc-service-account-json ./rsc-sa.json \\')
    say('                             --csv-path ./rubrik_relic_snapshots_forever-<time>.csv --dry-run')
    say('')
    say('  Runs 1 and 2 only write a CSV (every snapshot of every relic, with sourceExpiry, FOREVER when it has none, UNKNOWN when not readable). Edit it to keep')
    say('  only what you want to delete. --cluster <name or id> reads only that cluster.')
    say('  Run 3 reads RSC again, deletes the snapshots in the CSV that are still under a relic and are not retention locked, on legal')
    say('  hold or already being deleted, and reports which are gone. Add --dry-run first. You confirm with y or yes.')
    say("  Run 'python3 get-delete-relics.py --help' for every option.")
    say('')


def build_parser():
    parser = argparse.ArgumentParser(
        description='List the snapshots of relic objects in RSC to a CSV with their source expiry (all, or only those with no expiration '
                    'date with --forever-expiration), then delete the snapshots listed in a CSV.',
        epilog='IMPORTANT: a run with --csv-path deletes real snapshots. Run with --dry-run first.',
        allow_abbrev=False)
    parser.add_argument('--rsc-service-account-json', help='Path to the RSC Service Account JSON. Required. RSC reads client_id, client_secret and access_token_uri.')
    parser.add_argument('--cluster', '--cluster-name', '--clusterName', dest='cluster_name', metavar='NAME_OR_ID', help='Inventory run only: read only this CDM cluster (its exact name, case-insensitive, or its cluster id). Nothing is read from the other clusters. By default every CDM cluster is read.')
    parser.add_argument('--forever-expiration', action='store_true', help='Inventory run only: write only the snapshots with no expiration date (sourceExpiry FOREVER) and those whose expiry could not be read (UNKNOWN). UNKNOWN ones are marked deleteEligible No.')
    parser.add_argument('--csv-path', help='The CSV to delete from, as written by an inventory run. It needs the clusterId, objectId and snapshotId columns. It is not modified. Without it the script only writes an inventory CSV.')
    parser.add_argument('--batch-size', type=int, default=DEFAULT_BATCH_SIZE, help='Snapshots per delete call (all on one cluster). Calls run one at a time: wait for each API reply or timeout, then --batch-delay-sec before the next call. Default: 5')
    parser.add_argument('--batch-delay-sec', type=int, default=DEFAULT_BATCH_DELAY, help='Seconds to wait before each delete call after the first. Default: 30. Use 0 for no pause.')
    parser.add_argument('--timeout-sec', type=int, default=None, help='How many seconds to wait for RSC to answer each delete call. Default: 900. A timeout does not mean the call failed, so check the final state.')
    parser.add_argument('--csv-output-prefix', default='./rubrik_', help='Location and prefix for the output CSVs. The name and timestamp are appended. The directory must exist. Default: ./rubrik_')
    parser.add_argument('--verify-ssl', action='store_true', help='Verify the TLS certificate. Off by default, so self-signed certificates work.')
    parser.add_argument('--dry-run', action='store_true', help='With --csv-path: read RSC again, show the plan and write the status CSV, but delete nothing.')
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
    if args.csv_path:
        for flag, on in (('--forever-expiration', args.forever_expiration), ('--cluster', args.cluster_name)):
            if on:
                die('%s only applies to the inventory run. Filter first, then pass the CSV it wrote with --csv-path.' % flag)
    elif args.dry_run or args.skip_confirm:
        say('--dry-run and --skip-confirm only apply with --csv-path. This run only writes an inventory CSV.', 'yellow')
    configure_tls(ctx)
    say('Run started %s (every line below starts with the time it was printed)' % datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
    authenticate(ctx)
    if not args.csv_path:
        return run_inventory(ctx)
    return run_delete(ctx)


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
