#!/usr/bin/env python3
"""
Title: get_archival_stats.py
Description: Pulls archival bandwidth (incoming and outgoing) for CDM clusters from Rubrik Security Cloud (RSC) and writes it to a CSV
file. Re-runs update the existing file rather than duplicate it. Python version of powershell/RSC/Get-Archival-Stats.ps1.

Author: Steven Tong
GitHub: stevenctong
Date: 12/8/26
Updated: 12/9/26 (HTML chart on by default with --no-html, values shown in B/s to TB/s, personal access token JSON supported, --debug-auth)

Requires Python 3.9+ and the 'requests' package.

For each selected CDM cluster, the script reads the RSC archival throughput stats for both directions (INCOMING and OUTGOING) over
the requested range and writes one row per sample:

  Cluster, Time UTC, Incoming, Outgoing

RSC returns one sample per minute (1440 samples for a range of -1d).

Output file:
  Default: <csv-output-prefix><cluster>-archival-<yyyy-MM-dd>.csv, e.g. ./rubrik-vault-az-eastus2-archival-2026-12-08.csv
           With several clusters, one file is written per cluster.
  --csv-path: use that file instead. If it does not exist it is created. If it exists, the new data is merged into it:
    * rows with the same Cluster and Time UTC are replaced with the newest data
    * rows with a new Cluster and Time UTC are appended
    * all other existing rows are left untouched
  The merge key includes the cluster, so --csv-path can be shared by several clusters.

The file is written to a temporary file first and then moved into place, so a failure part way through does not damage existing
history. An existing file that does not have the expected columns is never modified.

The Incoming and Outgoing values are in bytes per second. The CSV keeps the raw numbers. The HTML chart shows them as B/s, KB/s,
MB/s, GB/s or TB/s (steps of 1000), whichever fits each value.

Only a range of -1d has been observed against the API. Other values (such as -7d) are passed to RSC as-is and are untested.
Give a range that starts with a dash either way: --range -7d or --range=-7d.

HTML chart (on by default, --no-html turns it off):
  One self-contained HTML file per run (no internet needed to open it). Each cluster gets a card with its date range and its
  incoming and outgoing throughput side by side, on the same y-axis scale so the two directions compare directly. Each side shows
  the peak and the average while active, with a hover readout, a table view (raw B/s) and a light/dark toggle. It charts the whole
  merged CSV for each cluster, so history built up with --csv-path is all shown.
  Filename: with --csv-path X.csv it is X.html. Otherwise <csv-output-prefix>archival-<yyyy-MM-dd>.html.

Authentication uses an RSC Service Account JSON (client_id, client_secret, access_token_uri):
  RSC Settings -> Users -> Service Account -> assign it a read-only role, download the JSON.
  Pass its path with --rsc-service-account-json (default ./rsc-gaia.json).
  A personal access token JSON works the same way. Its access_token_uri ends in /api/pat_login instead of /api/client_token. Either
  way the script keeps only the scheme and host of access_token_uri and sends every GraphQL call to <host>/api/graphql.
  --debug-auth prints the token request URL, HTTP status and reply (token and secret masked) to check the sign-in step.

TLS certificate verification is off by default, so self-signed certificates work. Add --verify-ssl to turn it on.

The script needs outbound HTTPS (TCP 443) to RSC.
"""

import argparse
import csv
import json
import math
import os
import re
import sys
from datetime import datetime, timezone
from urllib.parse import urlsplit

import requests

### CONSTANTS ###

COLORS = {'red': '31', 'green': '32', 'yellow': '33', 'cyan': '36'}
BANDWIDTH_INCOMING = 'INTERNAL_ARCHIVAL_BANDWIDTH_REQUEST_BANDWIDTH_TYPE_INCOMING'
BANDWIDTH_OUTGOING = 'INTERNAL_ARCHIVAL_BANDWIDTH_REQUEST_BANDWIDTH_TYPE_OUTGOING'
CSV_COLUMNS = ['Cluster', 'Time UTC', 'Incoming', 'Outgoing']   # also the merge key columns (Cluster and Time UTC)
TIME_FORMAT = '%Y-%m-%dT%H:%M:%SZ'
DEFAULT_SERVICE_ACCOUNT = './rsc-gaia.json'

### GRAPHQL ###

Q_CLUSTERS = '''query ClusterFiltersQuery($sortBy: ClusterSortByEnum!, $sortOrder: SortOrder!, $filter: ClusterFilterInput) {
  allClusterConnection(filter: $filter, sortBy: $sortBy, sortOrder: $sortOrder) {
    nodes {
      id
      name
      type
      version
    }
  }
}'''

Q_BANDWIDTH = '''query ArchivalThroughputStatsQuery($input: ArchivalBandwidthStatsInput!) {
  archivalBandwidthStats(input: $input) {
    items {
      stat
      time
    }
  }
}'''

### HELPERS ###


class Stop(Exception):
    """A run-stopping error with a message meant for the user."""


class Ctx(object):
    def __init__(self, args):
        self.args = args
        self.session = requests.Session()
        self.verify = False
        self.endpoint = None
        self.headers = None
        self.date_stamp = datetime.now().strftime('%Y-%m-%d')


def say(text='', color=None):
    """Print a line that starts with the time of day. A blank line stays blank."""
    if text != '':
        text = '[%s] %s' % (datetime.now().strftime('%H:%M:%S'), text)
    if color and sys.stdout.isatty():
        print('\033[%sm%s\033[0m' % (COLORS[color], text))
    else:
        print(text)
    sys.stdout.flush()


def fmt_cell(value):
    return '' if value is None else str(value)


def to_time_key(value):
    """An API time such as 2026-12-06T14:16:00.000Z as a UTC string like 2026-12-06T14:16:00Z, used as the merge key. A time with
    no zone is taken as UTC."""
    text = str(value).strip()
    if text.endswith(('Z', 'z')):
        text = text[:-1] + '+00:00'
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        raise RuntimeError('Cannot read the time value from RSC: %s' % value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).strftime(TIME_FORMAT)


### RSC ACCESS ###


def configure_tls(ctx):
    """TLS certificate verification is off unless --verify-ssl is given."""
    if ctx.args.verify_ssl:
        ctx.verify = True
    else:
        ctx.verify = False
        requests.packages.urllib3.disable_warnings(requests.packages.urllib3.exceptions.InsecureRequestWarning)
        say('Note: TLS certificate verification is off (add --verify-ssl to turn it on).', 'yellow')


def base_url(token_uri):
    """The RSC base URL (scheme and host) from the token URI. A service account uses .../api/client_token and a personal access
    token uses .../api/pat_login, and every GraphQL call goes to <base>/api/graphql whichever one was used."""
    parts = urlsplit(token_uri)
    if not parts.scheme or not parts.netloc:
        raise Stop("access_token_uri '%s' is not a full URL." % token_uri)
    return '%s://%s' % (parts.scheme, parts.netloc)


def mask(value):
    """A secret shown as its first 6 characters and its length, never in full."""
    text = fmt_cell(value)
    return '%s... (%d characters)' % (text[:6], len(text)) if len(text) > 6 else '*** (%d characters)' % len(text)


def show_auth_response(uri, resp):
    """--debug-auth: the token request's URL, HTTP status and JSON reply with every token or secret value masked."""
    say('Token request: POST %s -> HTTP %d' % (uri, resp.status_code))
    try:
        body = resp.json()
    except ValueError:
        say('Token reply was not JSON: %s' % resp.text[:300].replace('\n', ' '))
        return
    shown = {}
    for key, value in (body.items() if isinstance(body, dict) else [('body', body)]):
        secret = any(word in str(key).lower() for word in ('token', 'secret', 'password'))
        shown[key] = mask(value) if secret and isinstance(value, str) else value
    say('Token reply: %s' % json.dumps(shown, separators=(',', ':')))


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
        if ctx.args.debug_auth:
            show_auth_response(sa['access_token_uri'], resp)
        resp.raise_for_status()
        token = resp.json().get('access_token')
    except Exception as exc:
        raise Stop('RSC authentication failed: %s' % exc)
    if token is None:
        raise Stop('RSC returned a response but no access token was included.')
    rubrik_url = base_url(sa['access_token_uri'])
    ctx.endpoint = rubrik_url + '/api/graphql'
    ctx.headers = {'Content-Type': 'application/json', 'Accept': 'application/json', 'Authorization': 'Bearer %s' % token}
    say('Connected to RSC: %s' % rubrik_url, 'green')


def invoke_rsc(ctx, query, variables=None, read_timeout=300):
    """Send a GraphQL request and return the data. RSC answers most errors with HTTP 200, so the body is checked too."""
    payload = {'query': query, 'variables': variables or {}}
    try:
        resp = ctx.session.post(ctx.endpoint, json=payload, headers=ctx.headers, timeout=(15, read_timeout), verify=ctx.verify)
    except requests.exceptions.RequestException as exc:
        raise RuntimeError('RSC request failed: %s' % exc)
    if resp.status_code >= 400:
        raise RuntimeError('RSC returned HTTP %d: %s' % (resp.status_code, resp.text[:500]))
    body = resp.json()
    if body.get('errors'):
        raise RuntimeError(json.dumps(body['errors'], separators=(',', ':')))
    return body.get('data') or {}


def read_clusters(ctx):
    """The CDM clusters in RSC as a list of dicts with id and name."""
    variables = {'sortBy': 'ClusterName', 'sortOrder': 'ASC', 'filter': {'productFilters': [{'productType': 'CDM'}]}}
    nodes = (invoke_rsc(ctx, Q_CLUSTERS, variables).get('allClusterConnection') or {}).get('nodes') or []
    return [{'id': n['id'], 'name': n.get('name') or ''} for n in nodes if n and n.get('id')]


def read_bandwidth(ctx, cluster_id, bandwidth_type):
    """The archival bandwidth samples ({stat, time} dicts) for one cluster and one direction."""
    variables = {'input': {'bandwidthType': bandwidth_type, 'clusterUuid': cluster_id, 'range': ctx.args.range}}
    try:
        data = invoke_rsc(ctx, Q_BANDWIDTH, variables)
    except RuntimeError as exc:
        raise RuntimeError('Archival bandwidth query failed (%s, range %s): %s' % (bandwidth_type, ctx.args.range, exc))
    return (data.get('archivalBandwidthStats') or {}).get('items') or []


### CSV ###


def build_rows(cluster_name, incoming, outgoing):
    """Join the incoming and outgoing samples on time into CSV rows, oldest first. A missing sample is left blank, not 0."""
    by_time = {}
    for column, items in (('Incoming', incoming), ('Outgoing', outgoing)):
        for item in items or []:
            if not item:
                continue
            row = by_time.setdefault(to_time_key(item.get('time')), {'Incoming': '', 'Outgoing': ''})
            row[column] = item.get('stat')
    return [{'Cluster': cluster_name, 'Time UTC': key, 'Incoming': by_time[key]['Incoming'], 'Outgoing': by_time[key]['Outgoing']}
            for key in sorted(by_time)]


def row_key(row):
    return (fmt_cell(row.get('Cluster')).casefold(), fmt_cell(row.get('Time UTC')))


def read_existing(path):
    """The rows of an existing output file. Raises Stop, without touching the file, if it does not have the expected columns.
    The columns are compared by name, so a file re-saved by Excel (no quotes, maybe a BOM) is still accepted."""
    with open(path, newline='', encoding='utf-8-sig') as handle:
        reader = csv.DictReader(handle)
        columns = [(name or '').strip() for name in (reader.fieldnames or [])]
        if columns != CSV_COLUMNS:
            raise Stop("Existing file '%s' does not have the expected columns (%s). Not modifying it." % (path, ', '.join(CSV_COLUMNS)))
        return [{col: row.get(col) for col in CSV_COLUMNS} for row in reader]


def update_csv(path, new_rows):
    """Create the CSV, or merge rows into it if it exists. Rows with the same Cluster and Time UTC are replaced, new ones are
    appended, the rest are kept. Returns a dict with the updated, appended and total row counts."""
    merged = {}
    if os.path.isfile(path):
        for row in read_existing(path):
            merged[row_key(row)] = row
    updated = appended = 0
    for row in new_rows:
        key = row_key(row)
        if key in merged:
            updated += 1
        else:
            appended += 1
        merged[key] = row
    ordered = sorted(merged.values(), key=lambda r: (fmt_cell(r.get('Cluster')).casefold(), fmt_cell(r.get('Cluster')), fmt_cell(r.get('Time UTC'))))
    # Write to a temp file first so a failure cannot damage the existing history
    temp_path = path + '.tmp'
    try:
        with open(temp_path, 'w', newline='', encoding='utf-8') as handle:
            writer = csv.writer(handle, quoting=csv.QUOTE_ALL, lineterminator='\n')
            writer.writerow(CSV_COLUMNS)
            for row in ordered:
                writer.writerow([fmt_cell(row.get(col)) for col in CSV_COLUMNS])
        os.replace(temp_path, path)
    except OSError as exc:
        if os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                pass
        raise Stop("Failed to write '%s': %s" % (path, exc))
    return {'updated': updated, 'appended': appended, 'total': len(ordered), 'rows': ordered}


def output_path(ctx, cluster_name):
    if ctx.args.csv_path:
        return ctx.args.csv_path
    # Keep the cluster name safe for use in a filename
    safe_name = re.sub(r'[^A-Za-z0-9._-]', '_', cluster_name)
    return '%s%s-archival-%s.csv' % (ctx.args.csv_output_prefix, safe_name, ctx.date_stamp)


### HTML ###

# One self-contained page: inline CSS and JS, the chart drawn as inline SVG, the data embedded as JSON (no internet needed).
# __DATA__ is replaced with the JSON. Cluster names are untrusted, so the JS only puts them in the page with textContent.
HTML_TEMPLATE = r'''<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Archival Throughput</title>
<style>
:root {
  color-scheme: light;
  --page: #f9f9f7; --surface: #fcfcfb; --ink: #0b0b0b; --ink-2: #52514e; --muted: #898781;
  --grid: #e1e0d9; --axis: #c3c2b7; --border: rgba(11,11,11,0.10); --shadow: 0 4px 16px rgba(11,11,11,0.12);
  --s-in: #2a78d6; --s-out: #eb6834;
}
@media (prefers-color-scheme: dark) {
  :root:where(:not([data-theme="light"])) {
    color-scheme: dark;
    --page: #0d0d0d; --surface: #1a1a19; --ink: #f0efec; --ink-2: #c3c2b7; --muted: #898781;
    --grid: #2c2c2a; --axis: #383835; --border: rgba(255,255,255,0.10); --shadow: 0 4px 16px rgba(0,0,0,0.5);
    --s-in: #3987e5; --s-out: #d95926;
  }
}
:root[data-theme="dark"] {
  color-scheme: dark;
  --page: #0d0d0d; --surface: #1a1a19; --ink: #f0efec; --ink-2: #c3c2b7; --muted: #898781;
  --grid: #2c2c2a; --axis: #383835; --border: rgba(255,255,255,0.10); --shadow: 0 4px 16px rgba(0,0,0,0.5);
  --s-in: #3987e5; --s-out: #d95926;
}
* { box-sizing: border-box; }
body { margin: 0; background: var(--page); color: var(--ink); font: 14px/1.45 system-ui, -apple-system, "Segoe UI", sans-serif; }
.wrap { max-width: 1280px; margin: 0 auto; padding: 28px 16px 48px; }
header { display: flex; flex-wrap: wrap; gap: 12px; align-items: flex-start; justify-content: space-between; }
h1 { margin: 0; font-size: 22px; font-weight: 600; }
.sub { margin-top: 4px; color: var(--ink-2); font-size: 13px; }
button { font: inherit; color: var(--ink-2); background: var(--surface); border: 1px solid var(--border); border-radius: 8px; padding: 6px 12px; cursor: pointer; }
button:hover { color: var(--ink); background: var(--grid); }
button:focus-visible, .grid:focus-visible { outline: 2px solid var(--s-in); outline-offset: 3px; }
.card { background: var(--surface); border: 1px solid var(--border); border-radius: 12px; padding: 20px; margin-top: 20px; }
.card-head { display: flex; flex-wrap: wrap; gap: 8px 16px; align-items: flex-start; justify-content: space-between; margin-bottom: 16px; }
h2 { margin: 0; font-size: 18px; font-weight: 600; overflow-wrap: anywhere; }
.meta { color: var(--ink-2); font-size: 12px; margin-top: 2px; }
.grid { position: relative; display: grid; grid-template-columns: 1fr 1fr; gap: 24px; }
@media (max-width: 720px) { .grid { grid-template-columns: 1fr; } .card { padding: 16px; } }
.panel { min-width: 0; }
.phead { display: flex; align-items: center; gap: 8px; font-weight: 600; font-size: 15px; }
.key { display: inline-block; width: 14px; height: 2px; border-radius: 1px; }
.axisu { margin-left: auto; font-weight: 400; font-size: 12px; color: var(--ink-2); }
.pstats { display: flex; flex-wrap: wrap; gap: 4px 28px; margin: 8px 0 6px; }
.stat { display: flex; flex-direction: column; }
.sv { font-size: 20px; font-weight: 600; }
.sl { font-size: 12px; color: var(--ink-2); }
.plot { position: relative; }
.plot svg { display: block; touch-action: pan-y; }
svg text { font: 11px system-ui, -apple-system, "Segoe UI", sans-serif; fill: var(--ink-2); }
.gl { stroke: var(--grid); stroke-width: 1; }
.ax { stroke: var(--axis); stroke-width: 1; }
.ln { fill: none; stroke-width: 2; stroke-linejoin: round; stroke-linecap: round; }
.ln.in { stroke: var(--s-in); } .ln.out { stroke: var(--s-out); }
.ar { opacity: 0.10; stroke: none; }
.ar.in { fill: var(--s-in); } .ar.out { fill: var(--s-out); }
.xh { stroke: var(--muted); stroke-width: 1; }
.dot { stroke: var(--surface); stroke-width: 4; paint-order: stroke; }
.dot.in { fill: var(--s-in); } .dot.out { fill: var(--s-out); }
.nodata { position: absolute; left: 0; right: 0; top: 40%; text-align: center; color: var(--ink-2); font-size: 12px; pointer-events: none; }
.tip { position: absolute; display: none; z-index: 5; pointer-events: none; background: var(--surface); border: 1px solid var(--border);
  border-radius: 8px; box-shadow: var(--shadow); padding: 8px 10px; font-size: 12px; white-space: nowrap; }
.tip .th { color: var(--ink-2); margin-bottom: 4px; }
.tip .row { display: flex; align-items: center; gap: 8px; }
.tip .row b { font-size: 13px; color: var(--ink); }
.tip .row span.l { color: var(--ink-2); }
.tip .lk { display: inline-block; width: 12px; height: 2px; border-radius: 1px; }
.tablewrap { max-height: 360px; overflow: auto; margin-top: 16px; border: 1px solid var(--border); border-radius: 8px; }
table { border-collapse: collapse; width: 100%; font-size: 12px; }
th, td { padding: 6px 12px; text-align: right; border-bottom: 1px solid var(--grid); font-variant-numeric: tabular-nums; }
th:first-child, td:first-child { text-align: left; }
th { position: sticky; top: 0; background: var(--surface); color: var(--ink-2); font-weight: 600; }
.note { padding: 8px 12px; color: var(--ink-2); font-size: 12px; }
.sr { position: absolute; width: 1px; height: 1px; overflow: hidden; clip: rect(0 0 0 0); white-space: nowrap; }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>Archival throughput</h1>
      <div class="sub" id="sub"></div>
    </div>
    <button type="button" id="theme">Switch theme</button>
  </header>
  <main id="app"></main>
  <noscript><p>This page needs JavaScript to draw the charts. The same data is in the CSV file.</p></noscript>
</div>
<script type="application/json" id="data">__DATA__</script>
<script>
(function () {
  'use strict';
  var D = JSON.parse(document.getElementById('data').textContent);
  var NS = 'http://www.w3.org/2000/svg';
  var M = {l: 52, r: 14, t: 12, b: 30}, H = 240;
  var TABLE_ROWS = 1000;
  var SERIES = [
    {key: 'inc', cls: 'in', label: 'Incoming', css: 'var(--s-in)'},
    {key: 'out', cls: 'out', label: 'Outgoing', css: 'var(--s-out)'}
  ];

  function el(tag, attrs, text) {
    var e = document.createElement(tag);
    if (attrs) { for (var k in attrs) { e.setAttribute(k, attrs[k]); } }
    if (text !== undefined && text !== null) { e.textContent = text; }
    return e;
  }
  function pad(n) { return n < 10 ? '0' + n : '' + n; }
  function fmtHM(s) { var d = new Date(s * 1000); return pad(d.getUTCHours()) + ':' + pad(d.getUTCMinutes()); }
  function fmtFull(s) {
    var d = new Date(s * 1000);
    return d.getUTCFullYear() + '-' + pad(d.getUTCMonth() + 1) + '-' + pad(d.getUTCDate()) + ' ' + fmtHM(s);
  }
  function fmtMD(s) { var d = new Date(s * 1000); return pad(d.getUTCMonth() + 1) + '-' + pad(d.getUTCDate()) + ' ' + fmtHM(s); }
  function day(s) { return Math.floor(s / 86400); }
  function rangeText(a, b) { return day(a) === day(b) ? fmtFull(a) + ' to ' + fmtHM(b) : fmtFull(a) + ' to ' + fmtFull(b); }
  // The values are bytes per second. They are shown as B/s, KB/s, MB/s, GB/s or TB/s (decimal, steps of 1000).
  var RATE_UNITS = ['B/s', 'KB/s', 'MB/s', 'GB/s', 'TB/s'];
  function unitIndex(v) {
    var a = Math.abs(v);
    return a >= 1000 ? Math.min(RATE_UNITS.length - 1, Math.floor(Math.log10(a) / 3)) : 0;
  }
  function scaled(x) {
    var a = Math.abs(x);
    return (a >= 100 ? Math.round(x) : (a >= 10 ? Math.round(x * 10) / 10 : Math.round(x * 100) / 100)).toString();
  }
  function rate(v) {
    if (v === null || v === undefined) { return '-'; }
    var i = unitIndex(v), r = scaled(v / Math.pow(1000, i));
    // 999.6 KB/s rounds to 1000 KB/s, which should read 1 MB/s
    if (Math.abs(Number(r)) >= 1000 && i < RATE_UNITS.length - 1) { i++; r = scaled(v / Math.pow(1000, i)); }
    return r + ' ' + RATE_UNITS[i];
  }
  function exact(v) { return v.toLocaleString() + ' B/s'; }
  function full(v) { return v === null || v === undefined ? 'no sample' : rate(v); }
  function maxOf(a, b) { return b === null ? a : (a === null ? b : Math.max(a, b)); }
  function niceScale(m) {
    if (!(m > 0)) { return {max: 4, step: 1}; }
    var rough = m / 4, mag = Math.pow(10, Math.floor(Math.log10(rough))), n = rough / mag;
    var nice = n <= 1 ? 1 : (n <= 2 ? 2 : (n <= 2.5 ? 2.5 : (n <= 5 ? 5 : 10)));
    var step = nice * mag;
    return {max: step * Math.ceil(m / step - 1e-9), step: step};
  }
  function seriesStats(vals, times) {
    var peak = null, pt = null, sum = 0, act = 0;
    for (var i = 0; i < vals.length; i++) {
      var v = vals[i];
      if (v === null) { continue; }
      if (peak === null || v > peak) { peak = v; pt = times[i]; }
      if (v > 0) { sum += v; act++; }
    }
    return {peak: peak, pt: pt, avg: act ? sum / act : 0, act: act};
  }
  function stat(label, value, title) {
    var d = el('div', {'class': 'stat'});
    var v = el('span', {'class': 'sv'}, value);
    if (title) { v.setAttribute('title', title); }
    d.appendChild(v);
    d.appendChild(el('span', {'class': 'sl'}, label));
    return d;
  }

  // Samples per pixel above 2 are reduced to the peak of each time bucket, so a spike never disappears.
  function bucketize(c, plotW) {
    var n = c.t.length, out = [], maxB = Math.max(50, Math.floor(plotW * 2)), i, b;
    if (n <= maxB) {
      for (i = 0; i < n; i++) { out.push({a: c.t[i], b: c.t[i], x: c.t[i], inc: c.inc[i], out: c.out[i], n: 1}); }
      return {b: out, w: 0};
    }
    var span = c.t[n - 1] - c.t[0], w = Math.max(60, Math.ceil(span / maxB / 60) * 60), key = -1, cur = null;
    for (i = 0; i < n; i++) {
      var k = Math.floor((c.t[i] - c.t[0]) / w);
      if (k !== key) { cur = {a: c.t[i], b: c.t[i], x: 0, inc: null, out: null, n: 0}; out.push(cur); key = k; }
      cur.b = c.t[i]; cur.n++;
      cur.inc = maxOf(cur.inc, c.inc[i]); cur.out = maxOf(cur.out, c.out[i]);
    }
    for (b = 0; b < out.length; b++) { out[b].x = (out[b].a + out[b].b) / 2; }
    return {b: out, w: w};
  }

  function buildCard(c, idx) {
    var n = c.t.length, tmin = c.t[0], tmax = c.t[n - 1];
    var diffs = [], i;
    for (i = 1; i < n; i++) { diffs.push(c.t[i] - c.t[i - 1]); }
    diffs.sort(function (a, b) { return a - b; });
    var median = diffs.length ? diffs[diffs.length >> 1] : 60;
    var maxVal = 0;
    SERIES.forEach(function (s) { c[s.key].forEach(function (v) { if (v !== null && v > maxVal) { maxVal = v; } }); });
    var scale = niceScale(maxVal);
    // One unit for every tick on the axis, so the ticks read 0, 2, 4, 6, 8 MB/s and not a mix of units
    var axisIdx = unitIndex(scale.max), axisDiv = Math.pow(1000, axisIdx);
    var state = {bk: {b: [], w: 0}, thresh: 300, idx: -1};

    var card = el('section', {'class': 'card'});
    var head = el('div', {'class': 'card-head'});
    var titleBox = el('div');
    titleBox.appendChild(el('h2', null, c.name));
    titleBox.appendChild(el('div', {'class': 'meta'}, 'Date range: ' + fmtFull(tmin) + ' to ' + fmtFull(tmax) + ' UTC'));
    head.appendChild(titleBox);
    var tbtn = el('button', {type: 'button', 'aria-expanded': 'false', 'aria-controls': 'tbl' + idx}, 'Table view');
    head.appendChild(tbtn);
    card.appendChild(head);

    var grid = el('div', {'class': 'grid', tabindex: '0', role: 'group',
      'aria-label': 'Incoming and outgoing throughput for ' + c.name + '. Use the left and right arrow keys to read values.'});
    var tip = el('div', {'class': 'tip', 'aria-hidden': 'true'});
    var sr = el('div', {'class': 'sr', 'aria-live': 'polite'});
    var panels = SERIES.map(function (s) {
      var st = seriesStats(c[s.key], c.t);
      var panel = el('div', {'class': 'panel'});
      var ph = el('div', {'class': 'phead'});
      ph.appendChild(el('span', {'class': 'key', style: 'background:' + s.css}));
      ph.appendChild(el('span', null, s.label));
      ph.appendChild(el('span', {'class': 'axisu'}, 'axis in ' + RATE_UNITS[axisIdx]));
      panel.appendChild(ph);
      var ps = el('div', {'class': 'pstats'});
      ps.appendChild(stat('Peak', rate(st.peak), st.peak === null ? '' : exact(st.peak) + ' at ' + fmtFull(st.pt) + ' UTC'));
      ps.appendChild(stat('Average when active', st.act ? rate(st.avg) : '-', st.act ? exact(Math.round(st.avg)) : ''));
      panel.appendChild(ps);
      var plot = el('div', {'class': 'plot'});
      var svg = document.createElementNS(NS, 'svg');
      svg.setAttribute('role', 'img');
      svg.setAttribute('aria-label', s.label + ' throughput for ' + c.name + ', peak ' + (st.peak === null ? 'none' : rate(st.peak)));
      plot.appendChild(svg);
      var nodata = null;
      if (st.peak === null || st.peak === 0) {
        nodata = el('div', {'class': 'nodata'}, 'No traffic in this window');
        plot.appendChild(nodata);
      }
      panel.appendChild(plot);
      grid.appendChild(panel);
      return {s: s, plot: plot, svg: svg, W: 0, xh: null, dot: null};
    });
    grid.appendChild(tip);
    grid.appendChild(sr);
    card.appendChild(grid);

    function xOf(P, t) {
      var pw = P.W - M.l - M.r;
      return tmax === tmin ? M.l + pw / 2 : M.l + (t - tmin) / (tmax - tmin) * pw;
    }
    function yOf(v) { return M.t + (1 - v / scale.max) * (H - M.t - M.b); }

    function segments(key) {
      var segs = [], cur = null, prev = null;
      state.bk.b.forEach(function (b) {
        var v = b[key];
        if (v === null) { cur = null; return; }
        if (cur && prev && (b.a - prev.b) > state.thresh) { cur = null; }
        if (!cur) { cur = []; segs.push(cur); }
        cur.push(b); prev = b;
      });
      return segs;
    }

    // The SVG text below is built only from numbers and fixed strings, never from cluster names.
    function draw(P) {
      var W = P.plot.clientWidth;
      P.W = W;
      P.svg.setAttribute('width', W);
      P.svg.setAttribute('height', H);
      P.svg.setAttribute('viewBox', '0 0 ' + W + ' ' + H);
      var h = '', v, y, x, t;
      for (v = 0; v <= scale.max + scale.step / 1000; v += scale.step) {
        y = yOf(v).toFixed(1);
        h += '<line class="' + (v === 0 ? 'ax' : 'gl') + '" x1="' + M.l + '" x2="' + (W - M.r) + '" y1="' + y + '" y2="' + y + '"/>';
        h += '<text x="' + (M.l - 8) + '" y="' + (Number(y) + 4) + '" text-anchor="end">' + scaled(v / axisDiv) + '</text>';
      }
      var multiDay = day(tmin) !== day(tmax);
      for (i = 0; i < 5; i++) {
        t = tmin + (tmax - tmin) * i / 4;
        x = xOf(P, t).toFixed(1);
        h += '<text x="' + x + '" y="' + (H - 10) + '" text-anchor="' + (i === 0 ? 'start' : (i === 4 ? 'end' : 'middle')) + '">' +
          (multiDay ? fmtMD(t) : fmtHM(t)) + '</text>';
        if (tmax === tmin) { break; }
      }
      var base = yOf(0).toFixed(1);
      segments(P.s.key).forEach(function (seg) {
        var pts = seg.map(function (b) { return [xOf(P, b.x).toFixed(1), yOf(b[P.s.key]).toFixed(1)]; });
        if (pts.length === 1) {
          h += '<circle class="dot ' + P.s.cls + '" cx="' + pts[0][0] + '" cy="' + pts[0][1] + '" r="4"/>';
          return;
        }
        var line = 'M' + pts.map(function (p) { return p[0] + ' ' + p[1]; }).join(' L');
        h += '<path class="ar ' + P.s.cls + '" d="' + line + ' L' + pts[pts.length - 1][0] + ' ' + base + ' L' + pts[0][0] + ' ' + base + ' Z"/>';
        h += '<path class="ln ' + P.s.cls + '" d="' + line + '"/>';
      });
      h += '<line class="xh" style="display:none" y1="' + M.t + '" y2="' + (H - M.b) + '"/>';
      h += '<circle class="dot ' + P.s.cls + '" style="display:none" r="4"/>';
      P.svg.innerHTML = h;
      P.xh = P.svg.querySelector('.xh');
      P.dot = P.svg.querySelector('.dot[style]');
    }

    function render() {
      var W0 = panels[0].plot.clientWidth;
      if (!W0) { return; }
      state.bk = bucketize(c, W0 - M.l - M.r);
      state.thresh = Math.max(300, 5 * median, 2 * state.bk.w);
      panels.forEach(draw);
      state.idx = -1;
      tip.style.display = 'none';
    }

    function hide() {
      tip.style.display = 'none';
      state.idx = -1;
      panels.forEach(function (P) {
        if (P.xh) { P.xh.style.display = 'none'; }
        if (P.dot) { P.dot.style.display = 'none'; }
      });
    }

    function show(i, anchor) {
      var b = state.bk.b[i];
      if (!b) { return; }
      state.idx = i;
      panels.forEach(function (P) {
        if (!P.xh) { return; }
        var px = xOf(P, b.x).toFixed(1), v = b[P.s.key];
        P.xh.setAttribute('x1', px); P.xh.setAttribute('x2', px); P.xh.style.display = '';
        if (v === null) { P.dot.style.display = 'none'; }
        else { P.dot.setAttribute('cx', px); P.dot.setAttribute('cy', yOf(v).toFixed(1)); P.dot.style.display = ''; }
      });
      tip.textContent = '';
      var heading = b.n > 1 ? rangeText(b.a, b.b) + ' UTC (peak of ' + b.n + ' samples)' : fmtFull(b.a) + ' UTC';
      tip.appendChild(el('div', {'class': 'th'}, heading));
      SERIES.forEach(function (s) {
        var row = el('div', {'class': 'row'});
        row.appendChild(el('span', {'class': 'lk', style: 'background:' + s.css}));
        row.appendChild(el('b', null, full(b[s.key])));
        row.appendChild(el('span', {'class': 'l'}, s.label));
        tip.appendChild(row);
      });
      tip.style.display = 'block';
      var left = anchor.plot.offsetLeft + xOf(anchor, b.x) + 14;
      if (left + tip.offsetWidth > grid.clientWidth) { left = anchor.plot.offsetLeft + xOf(anchor, b.x) - 14 - tip.offsetWidth; }
      tip.style.left = Math.max(0, left) + 'px';
      tip.style.top = (anchor.plot.offsetTop + M.t + 4) + 'px';
    }

    function nearest(P, px) {
      var bk = state.bk.b, pw = P.W - M.l - M.r;
      var t = tmax === tmin ? tmin : tmin + (px - M.l) / pw * (tmax - tmin);
      var lo = 0, hi = bk.length - 1;
      while (lo < hi) { var mid = (lo + hi) >> 1; if (bk[mid].x < t) { lo = mid + 1; } else { hi = mid; } }
      if (lo > 0 && Math.abs(bk[lo - 1].x - t) <= Math.abs(bk[lo].x - t)) { lo--; }
      return lo;
    }

    panels.forEach(function (P) {
      function move(e) {
        if (!state.bk.b.length) { return; }
        var px = e.clientX - P.svg.getBoundingClientRect().left;
        if (px < M.l - 4 || px > P.W - M.r + 4) { hide(); return; }
        show(nearest(P, px), P);
      }
      P.plot.addEventListener('pointermove', move);
      P.plot.addEventListener('pointerdown', move);
      P.plot.addEventListener('pointerleave', hide);
    });
    grid.addEventListener('keydown', function (e) {
      var nb = state.bk.b.length;
      if (!nb) { return; }
      var i = state.idx < 0 ? nb - 1 : state.idx, step = e.shiftKey ? 10 : 1;
      if (e.key === 'ArrowLeft') { i = Math.max(0, i - step); }
      else if (e.key === 'ArrowRight') { i = Math.min(nb - 1, i + step); }
      else if (e.key === 'Home') { i = 0; }
      else if (e.key === 'End') { i = nb - 1; }
      else if (e.key === 'Escape') { hide(); return; }
      else { return; }
      e.preventDefault();
      show(i, panels[0]);
      var b = state.bk.b[i];
      sr.textContent = fmtFull(b.a) + ' UTC. ' + SERIES.map(function (s) { return s.label + ' ' + full(b[s.key]); }).join('. ');
    });
    grid.addEventListener('focus', function () {
      if (grid.matches(':focus-visible') && state.idx < 0 && state.bk.b.length) { show(state.bk.b.length - 1, panels[0]); }
    });
    grid.addEventListener('blur', hide);

    var tableWrap = null;
    tbtn.addEventListener('click', function () {
      if (!tableWrap) {
        tableWrap = el('div', {'class': 'tablewrap', id: 'tbl' + idx});
        var table = el('table');
        var hr = el('tr');
        ['Time (UTC)', 'Incoming (B/s)', 'Outgoing (B/s)'].forEach(function (t) { hr.appendChild(el('th', null, t)); });
        table.appendChild(el('thead')).appendChild(hr);
        var body = el('tbody');
        for (var r = n - 1; r >= Math.max(0, n - TABLE_ROWS); r--) {
          var tr = el('tr');
          tr.appendChild(el('td', null, fmtFull(c.t[r])));
          tr.appendChild(el('td', null, c.inc[r] === null ? '' : c.inc[r].toLocaleString()));
          tr.appendChild(el('td', null, c.out[r] === null ? '' : c.out[r].toLocaleString()));
          body.appendChild(tr);
        }
        table.appendChild(body);
        if (n > TABLE_ROWS) {
          tableWrap.appendChild(el('div', {'class': 'note'}, 'Showing the latest ' + TABLE_ROWS.toLocaleString() + ' of ' + n.toLocaleString() + ' samples. The CSV has all of them.'));
        }
        tableWrap.appendChild(table);
        card.appendChild(tableWrap);
        tableWrap.hidden = true;
      }
      var open = tableWrap.hidden;
      tableWrap.hidden = !open;
      tbtn.setAttribute('aria-expanded', open ? 'true' : 'false');
      tbtn.textContent = open ? 'Hide table' : 'Table view';
    });

    var pending = false;
    function schedule() {
      if (pending) { return; }
      pending = true;
      requestAnimationFrame(function () { pending = false; render(); });
    }
    if (window.ResizeObserver) { new ResizeObserver(schedule).observe(grid); }
    else { window.addEventListener('resize', schedule); }
    document.getElementById('app').appendChild(card);
    schedule();
  }

  var sub = D.clusters.length + (D.clusters.length === 1 ? ' cluster' : ' clusters') + ' \u00b7 generated ' + D.generated +
    ' UTC \u00b7 times are UTC \u00b7 throughput is bytes per second, shown as KB/s, MB/s or GB/s (the table keeps raw B/s)';
  document.getElementById('sub').textContent = sub;
  D.clusters.forEach(buildCard);

  var root = document.documentElement, themeBtn = document.getElementById('theme');
  function isDark() {
    var t = root.getAttribute('data-theme');
    return t ? t === 'dark' : !!(window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches);
  }
  function label() { themeBtn.textContent = isDark() ? 'Switch to light' : 'Switch to dark'; }
  try { var saved = localStorage.getItem('archival-theme'); if (saved === 'dark' || saved === 'light') { root.setAttribute('data-theme', saved); } } catch (e) { }
  label();
  themeBtn.addEventListener('click', function () {
    var next = isDark() ? 'light' : 'dark';
    root.setAttribute('data-theme', next);
    try { localStorage.setItem('archival-theme', next); } catch (e) { }
    label();
  });
})();
</script>
</body>
</html>
'''


def parse_sample_time(text):
    """A Time UTC cell such as 2026-12-06T14:16:00Z as epoch seconds, or None if it cannot be read."""
    try:
        return int(datetime.strptime(fmt_cell(text).strip(), TIME_FORMAT).replace(tzinfo=timezone.utc).timestamp())
    except ValueError:
        return None


def to_number(value):
    """A CSV cell as a number, or None when it is blank (a missing sample, which is never plotted as 0) or not a number."""
    text = fmt_cell(value).strip()
    if text == '':
        return None
    try:
        number = float(text)
    except ValueError:
        return None
    if not math.isfinite(number):
        return None
    return int(number) if number == int(number) else number


def build_html(cluster_rows, generated_at):
    """The chart page for [(cluster name, rows)], one section per cluster that has samples, or None if none do. A shared CSV also
    holds other clusters' rows, so only the rows of the named cluster are used."""
    clusters = []
    for name, rows in cluster_rows:
        samples = []
        for row in rows:
            if fmt_cell(row.get('Cluster')).casefold() != name.casefold():
                continue
            stamp = parse_sample_time(row.get('Time UTC'))
            if stamp is not None:
                samples.append((stamp, to_number(row.get('Incoming')), to_number(row.get('Outgoing'))))
        if not samples:
            continue
        samples.sort(key=lambda s: s[0])
        clusters.append({'name': name, 't': [s[0] for s in samples], 'inc': [s[1] for s in samples], 'out': [s[2] for s in samples]})
    if not clusters:
        return None
    payload = {'generated': generated_at.astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M'), 'clusters': clusters}
    # json.dumps writes only ASCII. The three characters below could otherwise close the script tag or start an entity.
    data = json.dumps(payload, separators=(',', ':')).replace('<', '\\u003c').replace('>', '\\u003e').replace('&', '\\u0026')
    return HTML_TEMPLATE.replace('__DATA__', data)


def html_path(ctx):
    if ctx.args.csv_path:
        path = os.path.splitext(ctx.args.csv_path)[0] + '.html'
        # --csv-path foo.html would make the chart overwrite the CSV
        if os.path.normcase(os.path.abspath(path)) == os.path.normcase(os.path.abspath(ctx.args.csv_path)):
            path = ctx.args.csv_path + '.html'
        return path
    return '%sarchival-%s.html' % (ctx.args.csv_output_prefix, ctx.date_stamp)


def write_html(path, text):
    """Write to a temp file first, then move it into place, the same as the CSV."""
    temp_path = path + '.tmp'
    try:
        with open(temp_path, 'w', encoding='utf-8', newline='\n') as handle:
            handle.write(text)
        os.replace(temp_path, path)
    except OSError as exc:
        if os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                pass
        raise Stop("Failed to write '%s': %s" % (path, exc))


### MAIN ###


def print_usage_summary():
    say('')
    say('get_archival_stats.py', 'cyan')
    say('Pulls archival bandwidth (incoming and outgoing) from RSC and writes it to CSV.')
    say('')
    say('Service account JSON: --rsc-service-account-json <path>  (default %s)' % DEFAULT_SERVICE_ACCOUNT)
    say('TLS certificate verification is off by default. Add --verify-ssl to turn it on.')
    say('')
    say('Usage:', 'cyan')
    say('  python3 get_archival_stats.py --cluster <name>')
    say('      One cluster, writes ./rubrik-<cluster>-archival-<date>.csv')
    say('  python3 get_archival_stats.py --all-clusters')
    say('      Every CDM cluster, one CSV per cluster')
    say('  python3 get_archival_stats.py --cluster <name> --csv-path ./history.csv')
    say('      Create or update a CSV: same Time UTC rows are updated, new times appended')
    say('  python3 get_archival_stats.py --all-clusters --range -7d --csv-path ./history.csv')
    say('      Change the time range (default -1d)')
    say('')
    say('HTML chart: every run also writes a chart page (incoming and outgoing per cluster). Add --no-html to skip it.')
    say('  With --csv-path X.csv the page is X.html, otherwise ./rubrik-archival-<date>.html')
    say('')
    say("Run 'python3 get_archival_stats.py --help' for every option.")
    say('')


def build_parser():
    parser = argparse.ArgumentParser(
        description='Pull archival bandwidth (incoming and outgoing) for CDM clusters from RSC and write it to a CSV. An existing CSV '
                    'is updated: rows with the same Cluster and Time UTC are replaced, new times are appended.',
        allow_abbrev=False)
    parser.add_argument('--rsc-service-account-json', default=DEFAULT_SERVICE_ACCOUNT,
                        help='Path to the RSC Service Account JSON (or a personal access token JSON). RSC reads client_id, client_secret and access_token_uri. Default: %s' % DEFAULT_SERVICE_ACCOUNT)
    parser.add_argument('--cluster', '--cluster-name', dest='cluster', metavar='NAME',
                        help='Name of one CDM cluster to pull (case-insensitive, exact match). Without it, every CDM cluster is pulled.')
    parser.add_argument('--all-clusters', action='store_true',
                        help='Pull every CDM cluster registered in RSC. This is also what happens when other options are given but --cluster is not. Cannot be combined with --cluster.')
    parser.add_argument('--range', default='-1d',
                        help='Time range passed to RSC, relative to now. Default: -1d (last 24 hours). Only -1d has been observed against the API.')
    parser.add_argument('--csv-path',
                        help='A CSV to create or update. Without it the default filename built from --csv-output-prefix is used, one file per cluster.')
    parser.add_argument('--csv-output-prefix', default='./rubrik-',
                        help='Prefix for the default output file. The cluster name and date are appended: <prefix><cluster>-archival-<yyyy-MM-dd>.csv. '
                             'The directory must exist. Ignored with --csv-path. Default: ./rubrik-')
    parser.add_argument('--verify-ssl', action='store_true',
                        help='Verify the TLS certificate. Off by default, so self-signed certificates work.')
    parser.add_argument('--debug-auth', action='store_true',
                        help='Print the token request URL, HTTP status and the JSON reply, with the access token and any secret masked (first 6 characters and the length only).')
    parser.add_argument('--no-html', action='store_true',
                        help='Do not write the HTML chart page. By default one page is written per run: X.html next to --csv-path X.csv, or <csv-output-prefix>archival-<date>.html.')
    return parser


def pull_cluster(ctx, cluster, number, total):
    say('[%d / %d] Getting archival bandwidth for: %s, range: %s' % (number, total, cluster['name'], ctx.args.range))
    incoming = read_bandwidth(ctx, cluster['id'], BANDWIDTH_INCOMING)
    outgoing = read_bandwidth(ctx, cluster['id'], BANDWIDTH_OUTGOING)
    rows = build_rows(cluster['name'], incoming, outgoing)
    if not rows:
        say('  No archival bandwidth samples returned, nothing written.', 'yellow')
        return
    path = output_path(ctx, cluster['name'])
    summary = update_csv(path, rows)
    say('  Samples fetched: %d, rows updated: %d, rows appended: %d, total rows in file: %d'
        % (len(rows), summary['updated'], summary['appended'], summary['total']), 'green')
    say('  Wrote: %s' % path, 'green')
    return {'name': cluster['name'], 'rows': summary['rows']}


def run(ctx):
    args = ctx.args
    if args.all_clusters and args.cluster:
        raise Stop('Use either --cluster or --all-clusters, not both.')
    if not args.rsc_service_account_json:
        raise Stop('--rsc-service-account-json must be set to the path of the RSC Service Account JSON file.')
    configure_tls(ctx)
    authenticate(ctx)
    say('Getting a list of CDM clusters')
    clusters = read_clusters(ctx)
    say('Found %d CDM clusters' % len(clusters), 'green')
    if args.cluster:
        want = args.cluster.strip().casefold()
        selected = [c for c in clusters if c['name'].casefold() == want]
        if not selected:
            names = ', '.join(sorted(c['name'] for c in clusters)) or 'none'
            raise Stop("Cluster '%s' was not found. Available CDM clusters: %s" % (args.cluster, names))
    else:
        selected = clusters
    results = []
    for number, cluster in enumerate(selected, 1):
        result = pull_cluster(ctx, cluster, number, len(selected))
        if result:
            results.append((result['name'], result['rows']))
    if args.no_html:
        return 0
    html = build_html(results, datetime.now(timezone.utc)) if results else None
    if html is None:
        say('No archival samples in this run, so no HTML chart was written.', 'yellow')
        return 0
    path = html_path(ctx)
    try:
        write_html(path, html)
    except Stop as exc:
        # The CSV files are already written, so a failed HTML page does not fail the run
        say('ERROR: %s' % exc, 'red')
        return 0
    say('Wrote HTML chart: %s' % path, 'green')
    return 0


def join_range_value(argv):
    """argparse reads '--range -7d' as a flag called -7d. Join the two into --range=-7d so both spellings work."""
    out = []
    i = 0
    while i < len(argv):
        if argv[i] == '--range' and i + 1 < len(argv) and argv[i + 1].startswith('-'):
            out.append('--range=%s' % argv[i + 1])
            i += 2
        else:
            out.append(argv[i])
            i += 1
    return out


def main():
    if len(sys.argv) == 1:
        print_usage_summary()
        return 0
    ctx = Ctx(build_parser().parse_args(join_range_value(sys.argv[1:])))
    try:
        return run(ctx)
    except (Stop, RuntimeError) as exc:
        say('ERROR: %s' % exc, 'red')
        return 1
    except KeyboardInterrupt:
        say('Interrupted.', 'yellow')
        return 130


if __name__ == '__main__':
    sys.exit(main())
