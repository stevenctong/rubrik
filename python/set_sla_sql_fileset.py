#!/usr/bin/env python3
"""
Title: set_sla_sql_fileset.py
Description: Assigns an SLA Domain to the SQL instances or filesets on a list of hosts in
Rubrik Security Cloud (RSC). Python port of the "-action Apply" path of
computer/Powershell/Set-SLA-SQL-Fileset.ps1. The timing test (-action Test) and the inventory
writers (-getSqlInventory / -getFilesetInventory) are not part of this script, they stay in the
PowerShell script, and this script can read the inventory CSVs they write (--inventory-csv).
Works against RSC-P and RSC (see SQL hosts on RSC-P and RSC below).

--assign (required, except with --check-apply-csv-status, --apply-sql-properties-only and --get-sql-inventory) chooses the workload: sqlOnly, filesetOnly or both.
With --assign both, ONE host list (--hosts or --host-csv-path) is used for SQL and for filesets, and
the run is two independent passes, SQL first and then filesets. Each pass resolves its objects, shows
its own plan, asks for its own confirmation, assigns, and writes its own Apply CSV. A failure in one pass does
not stop the other, and the exit code is 1 if either pass had a problem. The same host list is used for both, so
a host that is only a SQL host, or only a fileset host, is skipped (with the reason) in the other pass.

Author: Steven Tong
GitHub: stevenctong
Date: 11/17/26
Updated: 12/17/26 (retries, summaries, --get-sql-inventory, the SQL lookup in bulk for both runs, options at a glance. SQL log backup properties: hasLogConfigFromSla is set before the SLA is assigned, --apply-sql-properties-only skips what is already set and reads the inventory in bulk, calls hold one kind of object, the log backup configuration is shown before and after)

Requires Python 3.9+ and the 'requests' package.

How it works
- Finds the objects on the listed hosts, live from RSC or from an inventory CSV (--inventory-csv).
- SQL: what the SLA is assigned to. A SQL host can be protected at the host's instance, at an Availability Group (AG) or at a Failover
  Cluster Instance (FCI). Each is an object in the run, with its own SLA state read from RSC, so the same rules apply to all of
  them: one already on the target SLA is skipped (AlreadyOnTarget), one with a pending SLA is skipped (SkippedPending), one on a
  different SLA is reassigned, and the rest are assigned in batches and polled. What a listed host gets, live from RSC:
    a node of an FCI                the FCI (plus any instance of its own). No AG check: an AG is not expected under an FCI
    only AG databases               the AG(s), not the SQL instance(s)
    databases in and outside an AG  the AG(s) and the SQL instance(s), so the databases outside the AG are protected too
    no AG databases                 the SQL instance(s), as before
  An object that several listed hosts reach (every replica of an AG, every node of an FCI) is assigned once, under the first host
  that reaches it. Its row lists the hosts (agInfo column of the Apply CSV), and a later host with nothing of its own left is
  recorded as CoveredByAg (not a failure). The object column reads 'AG: <name>' or 'FCI: <name>'. The plan shows, per host, what
  will be assigned.
  Availability Groups: the script lists the host's databases and takes the AG from each database's logical path (the same lookup as
  powershell/RSC/Check-Assign-SLA-SQL-AG.ps1), then reads each AG from RSC. --skip-ag-check turns it off.
  Failover Cluster Instances: in RSC an FCI is a WindowsCluster above its node hosts. Its SQL instance(s) sit under the cluster, not
  under any node, so a node used to be skipped as 'SQL host has no SQL instances'. At the start of the SQL pass the script reads the
  FCI inventory once (the FCIs on --cluster-name, with their node hosts, instances and SLA state). A listed node comes back into the
  run with the FCI as its object, even if only one of the FCI's nodes is listed. --skip-fci-check turns it off.
  Neither applies to --inventory-csv (the inventory has no AG or FCI rows) or to filesets.
- SQL log backup properties: just before the SLA is assigned, the script also updates the log backup properties of the same objects, the
  way the RSC UI does (hasLogConfigFromSla true), see SQL log backup properties below. --skip-sql-properties-update turns it off.
- Filesets: each host must have the fileset template (--fileset-name or --fileset-template-id)
  applied. The template must already exist and is never created or changed. Hosts that do not have
  it get it applied with bulkCreateFilesets (one call per cluster, after confirmation).
- Skips what it cannot or should not change, says which and why, and carries on with the rest: a host that
  cannot be used (see Skipped hosts below), an object with any pending SLA, and an object whose effective SLA is
  already the target. A rerun is therefore safe.
- Shows the plan and asks you to confirm with y or yes in any case (--dry-run shows the plan only, --skip-confirm skips the prompt).
- Writes the Apply CSV with the starting SLA of every object before changing anything, sends the
  assignments, then rewrites the same file with the outcomes. It is written twice per pass and not in between,
  so if the run is interrupted (Ctrl+C) while polling, the file still shows the starting state (every object
  Pending) even for assignments RSC already accepted. Nothing is reverted by an interrupt. Use
  --check-apply-csv-status afterwards to see where each object is now.
  --apply-mode Bulk (default) sends up to --batch-size objects per call (default 50),
  all on --cluster-name and all of one kind (SQL instances,
  Availability Groups or FCIs, so no call mixes kinds). Availability Groups go --ag-batch-size per call (default 50, the same).
  --apply-mode Single sends one call per host. A failed call does not stop the remaining calls.
- Unless --skip-polling is used, polls every object until RSC shows the SLA, for up to --timeout-sec.
- Exits 1 if any call failed, timed out, was not attempted, or a template could not be applied.
  Nothing is reverted. The target SLA can also be DO_NOT_PROTECT or NO_ASSIGNMENT (--sla-name).

SLA per workload
- --sla-name (or --sla-id) is the SLA for every workload in the run. With --assign both, SQL and filesets
  usually need different SLAs, so give --sql-sla-name and --fileset-sla-name (or the -id versions). Each applies
  to its own pass only and overrides --sla-name / --sla-id for that workload. You can also give --sla-name for one
  workload and a specific option for the other. A workload with no SLA at all is an error.
- All SLAs are looked up before the first pass starts, so a wrong SLA name stops the run before anything changes.

IMPORTANT: This changes real SLA assignments, and for SQL the log backup properties of the objects it assigns. Run with --dry-run first
to review what will be touched.

SQL hosts on RSC-P and RSC
- RSC-P returns SQL hosts as PhysicalHost objects and RSC returns them as MssqlHost objects (typeFilter MSSQL_HOST),
  and a query for the wrong one returns no hosts. The SQL host lookup tries PhysicalHost (RSC-P) first, then
  MSSQL_HOST (RSC), uses the first that returns hosts for the rest of the run, and prints which one it used. The
  fileset lookup is the same on both. --debug reports how many hosts each type returned.

RBS state (the rbsState column)
- Every host's RBS connection state is read from RSC in the same lookup that finds the host (no extra query): the
  connectionStatus on a PhysicalHost, or physicalHostMetadata.connectionStatus on an MssqlHost. It is shown as RSC
  reports it, for example CONNECTED, DISCONNECTED, BADLY_CONFIGURED or UNAUTHORIZED, and as unknown when RSC
  returned none (or when an --inventory-csv written before this column existed is used).
- It is a column in the plan table, in every Apply CSV row (including skipped hosts, when RSC returned the host)
  and in the host CSV (--host-csv-path). A warning lists hosts known not to be CONNECTED. The SLA is still assigned
  to them, but they will not back up until they reconnect. Nothing is skipped because of the state.
- With --inventory-csv the state comes from the inventory's rbsState column, as of when it was taken.
- The host CSV has one rbsState column. A later pass overwrites it only for hosts it actually read, so --assign
  both never replaces a state with unknown. A dry run or a cancelled run refreshes this column and nothing else.

Polling
- After the assignment calls are accepted, one query per 50 objects reads each object's SLA state by ID
  (no host, template or inventory lookups). An object is done when nothing is pending and its effective
  SLA is the target. Only objects whose call was accepted are polled.
- Default is every 30 seconds (--poll-interval-sec), for up to 3600 seconds, 60 minutes (--timeout-sec). Each round
  prints progress and when the next poll is, for example: 3/5 effective, 40s elapsed, next poll in 30s
- The timeout is counted per pass, so --assign both can wait up to twice as long. When polling starts the script
  prints the timeout and how to change it (--timeout-sec <seconds>).
- Done objects get status Applied (with effectiveSec). Objects not done by the timeout get Timeout and
  the run exits 1. Timeout does not mean the assignment failed: RSC accepted the call and may still apply the SLA
  after the script stopped waiting. A host whose objects all timed out is Unconfirmed (not Failed) in the host
  summary and in its host CSV cell, and the Apply CSV error column says so. Use --check-apply-csv-status to see
  where they are now. The time to effective is only accurate to within one poll interval.
- --skip-polling (alias --no-wait) submits and exits. Accepted objects are recorded as Submitted, and a
  rerun skips any that are still pending (SkippedPending).

SQL log backup properties (SQL pass, on by default)
- When the RSC UI assigns an SLA to SQL objects it first updates their log backup properties, and this script does the same. It always
  sends hasLogConfigFromSla = true, which makes the log backup settings come from the SLA Domain. copyOnly and hostLogRetention are left
  out of the update unless you set them, so RSC keeps what it has:
    --sql-copy-only true|false             copyOnly for every object
    --sql-host-log-retention <seconds>     hostLogRetention for every object: a positive number of seconds, -1 (delete log files
                                           immediately) or -2 (keep all log files)
    host CSV columns copyOnly and hostLogRetention (optional)   the same, per host. A cell overrides the command line option, a blank
                                           cell sends nothing. A value that cannot be read stops the run before anything changes.
  An AG or FCI that several listed hosts reach is one object, assigned once under the first host, and takes that first host's values
  (a warning lists the objects whose hosts' values differ).
- It is coupled to the assignment, call group by call group: the update goes first, then the assignment, for the same objects. An
  object is updated only when it is assigned in this run, so an object already on the target SLA or with an SLA pending (skipped for the
  assignment) is not touched. It is also skipped when its log backup configuration already shows the properties (hasLogConfigFromSla true and
  every value you set equal to what RSC shows): its propertiesStatus is AlreadySet, no call is made for it and the SLA is still assigned.
  --force-sql-properties-update updates every object that is assigned. If an update fails, the objects of that call are not assigned and
  get status PropertiesFailed. The rest of the run goes on. A rerun is safe: the update can be sent again. The update is cut per assign
  group so the two stay together: of a group of 50 objects only the ones that need the update get it (say 30), then the SLA is assigned
  to all 50 (less any whose update failed). The plan shows, by kind of object (SQL instances, Availability Groups, FCIs), how many were
  found, are already on the SLA, have one pending, get the SLA, already have the properties and need the update, and how many API calls
  each step takes. At the end, once the SLA polling is done, the inventory is read once more, as in --apply-sql-properties-only, and every
  object whose update was accepted is checked: one that does not show the properties yet gets propertiesStatus Unconfirmed (its status
  keeps the SLA outcome), is listed at the end, and makes the run exit 1. The configuration read is the afterLogConfig column.
- What is called, one bulk call per call group (a call group holds one kind of object and one cluster, so there are no half-empty calls;
  with --apply-mode Single a host with an AG and instances is one group and its update is one call per kind):
    SQL instance        bulkUpdateMssqlPropertiesOnHost, for the instance's host. This is what the RSC UI does, and it covers every instance
                        on that host, including one that is skipped for the assignment
    Availability Group  bulkUpdateMssqlAvailabilityGroup
    FCI                 bulkUpdateMssqlPropertiesOnWindowsCluster (built from the RSC schema, not captured from the UI, so test it on one
                        FCI first)
  The assignment itself is unchanged (--assign-mutation, default AssignSla).
- The log backup configuration RSC shows is read before the update (the plan table and beforeLogConfig in the Apply CSV) and again after
  it (afterLogConfig), by object id, 50 per query. An instance shows hasLogConfigFromSla, hostLogRetention and the log backup frequency
  and retention, an AG also shows copyOnly, an FCI shows its instances. RSC shows -2 and -3 for the frequency and retention while the SLA
  supplies them. The read is best effort: if it fails the run goes on with a blank configuration. RSC may apply an update a little after it
  accepts it, so an object not yet showing hasLogConfigFromSla true after the update is listed as a note, not a failure.
- --skip-sql-properties-update leaves the update out and assigns the SLA only, as before.
- The properties calls are written to the assignment log too (--assign-log).

--apply-sql-properties-only (SQL, no SLA)
- Updates the log backup properties of the listed SQL objects (instance, Availability Group, FCI) and nothing else: no SLA is read,
  assigned or waited for, so it also covers objects that already have an SLA. It needs no --assign and no SLA option. The hosts, the
  AG and FCI lookups, --apply-mode, --batch-size, --inventory-csv, the host CSV columns above, --dry-run and --skip-confirm work as in a
  normal run. The host CSV's executed columns are not changed (its rbsState column is refreshed).
- It updates only what needs it, as the normal run does. Every object's current log backup configuration is known before anything is sent (see Inventory below),
  and an object that already shows hasLogConfigFromSla true, with every value you set (copyOnly, hostLogRetention) equal to what RSC
  shows, is left alone: status AlreadySet, no call, and its afterLogConfig is the current configuration. An object is updated when RSC
  returned no configuration for it, when you set copyOnly for an instance (an instance does not show copyOnly, so it cannot be
  compared), or when an FCI's instances differ. A host's instances are updated through one host call that writes to all of them, so a
  host is sent when any of its listed instances needs it. --force-sql-properties-update updates every object. If nothing needs an
  update the run makes no update calls and exits 0.
- Inventory (the SQL pass of a normal run reads it the same way): with --sql-lookup auto (the default) and 20 or more hosts listed, the inventory is read in bulk. One listing returns every
  SQL host on --cluster-name with its instances, their log backup configuration and its database count. One listing returns every
  Availability Group with its configuration and the replica hosts of its databases. The FCI listing carries the configuration of the
  FCI's instances. Your hosts are then matched locally (exact name, case insensitive, same skip reasons), and an AG's databases on a host,
  taken from the AG listing, are compared with the host's database count to decide the same rule as the SQL pass (only AG databases:
  the AG, others as well: the AG and the instances). So there is no query per host and no read by id: a listed host costs nothing extra.
  With fewer hosts, one query per host is cheaper, and the configuration is read by id, 50 per query. --sql-lookup bulk or per-host
  forces either. If RSC cuts an AG's database list short in the listing, the AGs are found host by host instead, and an object the
  listings returned no configuration for is read by id. --inventory-csv reads no live inventory, so its objects are read by id.
- The default batch is 50 objects per call (--batch-size), and 50 Availability Groups (--ag-batch-size), one kind of object per call.
  How RSC behaves for this update (seen in two runs of about 1,400 objects, from the assign logs):
  - How long a call takes to return depends on the batch size: about 1 to 2 seconds per host, so 20 hosts take 20 to 40 seconds and 50
    hosts 70 to 95 seconds.
  - After a successful call, every further call fails after exactly 30 seconds with GraphQL error 500 "An unexpected internal error
    occurred", for about 2 to 2.5 minutes. The next call that succeeded started 120 to 150 seconds after the previous success ended,
    with 4 or 5 failed calls in between, whatever the batch size. A call that fails like that changes nothing.
  - An Availability Group call is not rejected. It takes 90 to 160 seconds whether it holds 1 AG or 18.
  So bigger batches get more done in each quiet period (default 50), and a call that fails with a server error (HTTP 5xx or GraphQL
  code 5xx) is sent again after --properties-retry-wait-sec (default 30) seconds, up to --properties-retries times (default 7). A
  rejected call takes its own 30 seconds, so a retry costs about 60 seconds and 7 retries cover about 7 minutes, more than the busy
  period. A call that succeeds stops the retrying. Other errors are not retried. Every retry prints a timestamped line with the retry
  number and how many are left. Each attempt is an entry in the assignment log (--assign-log) with its attempt number, when it returned
  and how long it took. The CSV records, per object, how many retries its call needed (propertiesRetries) and when it finished
  (propertiesAt).
- After the inventory the Plan ends with a Summary: the hosts in the CSV (skipped, covered, with objects) and, for SQL instances,
  Availability Groups and FCIs, how many were found, how many already have the properties, how many will be updated and how many API
  calls that takes.
- At the end it reads the inventory once more (the same bulk listings when they were used, otherwise the updated objects by id) and sets
  each updated object's final status. One that now shows the properties stays PropertiesApplied. One that does not (RSC may still be
  applying it, or returned no configuration) becomes PropertiesUnconfirmed: it is not a failure, but the run exits 1, as for a timeout.
  A rerun then sends only what is still missing. The configuration read at the end is the afterLogConfig column.
- Output: <prefix>sql_properties_apply-<timestamp>.csv (the same columns as the Apply CSV, status PropertiesApplied, AlreadySet or
  PropertiesFailed) and, with --assign-log, <prefix>sql_properties_log-<timestamp>.txt. Exit code 1 if an update failed or a host was
  skipped.

--get-sql-inventory (read-only inventory of the SQL objects and their log backup settings)
- Writes <prefix>sql_inventory-<timestamp>.csv with a row for every SQL instance, Availability Group and FCI, and a column for each setting:
  hasLogConfigFromSla, hostLogRetention, logBackupFrequencyInSeconds, logBackupRetentionInHours and copyOnly (shown for an AG, blank for an
  instance, which RSC does not report it for; an FCI shows its instances' values). Also the cluster, host, RBS state, kind of object, object
  name and id, the AGs' member hosts and databases (agInfo), the SLA assignment, effective SLA and pending SLA, and needsPropertiesUpdate
  (yes when hasLogConfigFromSla is not true, or a value you set with --sql-copy-only / --sql-host-log-retention differs).
- It reads everything: no host list and no --assign. --cluster-name limits it to one cluster (without it, every cluster), --sla-name or
  --sla-id to the objects whose effective SLA is that one (DO_NOT_PROTECT and NO_ASSIGNMENT work too). It uses the bulk listings of the
  SQL lookup (all hosts, all AGs, the FCI listing), so it costs a few calls whatever the size. Every instance is listed, even one whose
  databases are all in an Availability Group (which the SLA run would assign at the AG), since this is an inventory and not a plan.
- It changes nothing and asks nothing. The last lines print the summary (objects found, how many take their log backup settings from the
  SLA, how many do not, how many mix both (an FCI whose instances differ), how many returned no configuration, how many need the update)
  and the full path of the file.

Checking an Apply CSV later (--check-apply-csv-status, read-only)
- Reads the objects in an Apply CSV, looks up each one's current SLA in RSC by ID, and writes the same file name
  with _checked added (rubrik_sql_sla_apply-<time>_checked.csv), in the same folder. The original is not changed,
  and an existing _checked file is overwritten, so you can check again as often as you like.
- Adds three columns: currentPendingSLA, currentEffectiveSLA (SLA names) and checkResult, which is one of
  Effective on target, Pending, Different SLA (compared with the row's targetSla), Not found (RSC no longer
  returns the object) or Lookup failed. Rows with no object (skipped hosts) are left blank.
- It needs only --rsc-service-account-json. Use it after a cancelled run, when the file still says Pending or
  Submitted, or to see where a run got to. The exit code is 1 only if a lookup failed.

Skipped hosts (the default, nothing to turn on)
- A host that cannot be used is skipped, not fatal. The rest are applied. A host is skipped when it is not found by
  exact name on --cluster-name, when more than one host has the name, when a SQL host has no SQL instances (for
  example a cluster node, whose instances sit under the cluster), when a fileset host's cluster does not have
  exactly one fileset template of that name, or when a host is not in the --inventory-csv.
- Every skipped host is listed in the plan (grouped by reason) and again at the end. In the Apply CSV it gets a row
  with no object, its skip status in status and hostStatus, and the reason in the error column. In the host CSV its
  executed_sql / executed_fileset cell reads: Skipped: <reason> <time>
- The exit code is 1 if any host was skipped. If every listed host is skipped, nothing is assigned. A dry run
  shows the skips, writes no Apply CSV, changes no SLA and exits 0 (it does refresh the host CSV's rbsState).
- A problem that affects every host (the fileset template does not exist) still stops the pass, and every host's
  cell reads: Not run: <reason>

Debug (--debug, SQL pass, read-only)
- Before resolving hosts, lists every SQL host RSC returns once with no cluster filter and once with the
  --cluster-name filter (same relic and replicated filters as the real lookup, no name filter). Nothing is
  listed on screen. Only the counts and the file locations are printed.
- Writes <prefix>sql_debug_hosts_all_clusters-<timestamp>.csv, <prefix>sql_debug_hosts_cluster-<timestamp>.csv,
  <prefix>sql_debug_listed_hosts-<timestamp>.csv (for each listed host: returned exactly, a similar name such as a
  short name versus an FQDN, or not returned) and <prefix>sql_debug_raw-<timestamp>.json (the exact filters sent
  and the raw response). The host files include each host's rbsState. The run then continues
  as normal, so add --dry-run to look without changing any SLA.

Apply CSV columns: the PowerShell script's columns, plus rbsState after hostStatus and agInfo after objectId. agInfo is blank unless the
object is an Availability Group (the listed hosts it was reached through and the databases seen) or an FCI (the listed hosts it was reached
through, its node hosts and its instances). Their object column reads 'AG: <name>' or 'FCI: <name>'.
The SQL Apply CSV also ends with eight log backup columns: beforeLogConfig (the configuration RSC showed before), propertiesStatus
(Applied, Failed, AlreadySet or Unconfirmed, blank for an object that was not updated), propertiesSec (how long the last attempt of its call took),
propertiesRetries (how many times the call was sent again after a server error), propertiesAt (when the call finished or last failed, local
time), propertiesSent (what was sent), propertiesError (the reason for a failure, with "after N retries") and afterLogConfig (read again
after the update).

Statuses in the Apply CSV
  Applied          SLA assigned and RSC shows it
  Submitted        call accepted, not checked (--skip-polling)
  AlreadyOnTarget  effective SLA was already the target, skipped
  SkippedPending   an SLA was already pending, skipped, rerun later
  CallFailed       the assignment call failed (error column has the reason)
  Timeout          call accepted but RSC did not show the SLA within --timeout-sec (it may still apply it)
  NotAttempted     the run stopped before this object was sent
  TemplateFailed   the fileset template could not be applied to the host
  SkippedNotFound     host not found by exact name on the cluster, skipped (no object row, reason in error)
  SkippedNoInstances  SQL host with no SQL instances, skipped
  SkippedAmbiguous    more than one host has the name, skipped
  SkippedNoTemplate   fileset template missing or not unique on the host's cluster, skipped
  NotInInventory      host is not in the --inventory-csv, skipped
  CoveredByAg         SQL host whose only Availability Group(s) or FCI are assigned through another host in this run (not a failure)
  PropertiesFailed    the log backup properties update failed, so the SLA was not assigned (error column has the reason)
  PropertiesApplied   log backup properties updated and, with --apply-sql-properties-only, seen in the final inventory (in a normal run the
                      propertiesStatus column shows it)
  AlreadySet          log backup properties already as wanted, not updated (--apply-sql-properties-only; not a failure)
  PropertiesUnconfirmed  update accepted, but the final inventory does not show it yet (rerun later). With --apply-sql-properties-only it is the
                      status, in a normal run the status keeps the SLA outcome and propertiesStatus reads Unconfirmed

Options at a glance (--help has the full text of each, defaults in brackets)

  Pick one mode
    --assign sqlOnly|filesetOnly|both   Assign an SLA. SQL and filesets are separate passes on the same host list.
    --apply-sql-properties-only         Only update the SQL log backup properties, whatever the SLA. No SLA is assigned.
    --get-sql-inventory                 Read-only: every SQL instance, AG and FCI with its SLA and each log backup setting, in a CSV.
    --check-apply-csv-status FILE       Read-only: where each object of an earlier Apply CSV is now.
  Login and scope
    --rsc-service-account-json FILE     The RSC service account JSON (required).
    --cluster-name NAME                 The one cluster to work on (required, except with --get-sql-inventory: every cluster).
    --verify-ssl                        Verify the TLS certificate [off].
    --csv-output-prefix PREFIX          Folder and prefix of every output file [./rubrik_].
  Hosts
    --hosts H1 H2 ...                   Host names on the command line.
    --host-csv-path FILE                Host CSV (hostname, host, name or sqlhost), updated in place. May have copyOnly / hostLogRetention.
    --inventory-csv FILE ...            Inventory CSV from the PowerShell script, instead of reading RSC.
    --inventory-max-age-hours N         Warn if that file is older [24].
  SLA
    --sla-name / --sla-id               The SLA for every workload (DO_NOT_PROTECT and NO_ASSIGNMENT work too).
    --sql-sla-name / --sql-sla-id       The SLA for the SQL pass only.   --fileset-sla-name / --fileset-sla-id   For the fileset pass only.
    --assign-mutation NAME              AssignSla or AssignSlasForSnappableHierarchies [AssignSla].
    --skip-polling (--no-wait)          Submit and exit without waiting for the SLA to show.
    --poll-interval-sec N [30]          --timeout-sec N [3600]
  Filesets
    --fileset-name NAME / --fileset-template-id ID   The existing template.    --host-root WINDOWS_HOST_ROOT|LINUX_HOST_ROOT [windows]
    --recheck-fileset-ids               Look each host up again after applying the template.
  Batching
    --apply-mode Bulk|Single            Many objects per call, or one call per host [Bulk].
    --batch-size N [50]                 --ag-batch-size N [50]
  SQL log backup properties
    --skip-sql-properties-update        Assign the SLA only, as before.
    --sql-copy-only true|false          Send copyOnly for every object [not sent].
    --sql-host-log-retention SECONDS    Send hostLogRetention: a number, -1 (delete log files at once) or -2 (keep all) [not sent].
    --force-sql-properties-update       Update objects that already show the config.
    --properties-retries N [7]          Retries of a call that fails with a server error.   --properties-retry-wait-sec N [30]
  SQL inventory
    --sql-lookup auto|bulk|per-host     How the inventory is read [auto: bulk at 20 or more hosts].
    --skip-ag-check / --skip-fci-check  Do not look for Availability Groups / FCIs.
    --debug                             Write the SQL hosts RSC returns to files, and the bulk-versus-per-host AG comparison.
  Run control
    --dry-run                           Show the plan, change nothing.   --skip-confirm   Skip the y/yes prompt.
    --assign-log                        Write the details of every call, and every retry attempt, to a text file.

Examples (add --dry-run to any of them to see the plan without changing any SLA)

  # SQL instances on three hosts, hosts on the command line
  python3 set_sla_sql_fileset.py --rsc-service-account-json ./rsc-sa.json --assign sqlOnly \\
    --hosts sql01 sql02 sql03 --sla-name Gold --cluster-name cluster01

  # SQL and filesets in one run, each with its own SLA
  python3 set_sla_sql_fileset.py --rsc-service-account-json ./rsc-sa.json --assign both \\
    --host-csv-path ./hosts.csv --fileset-name Temp --sql-sla-name MSSQL_Gold --fileset-sla-name WIN_Gold \\
    --cluster-name cluster01

  # SQL and filesets, hosts from a CSV (hostname, host, name or sqlhost column)
  # Writes the last status and time into executed_sql and executed_fileset in hosts.csv, and keeps hosts.csv.bak
  python3 set_sla_sql_fileset.py --rsc-service-account-json ./rsc-sa.json --assign both \\
    --host-csv-path ./hosts.csv --fileset-name Temp --sla-name Gold --cluster-name cluster01

  # Linux filesets only. --host-root must match where the template was created
  python3 set_sla_sql_fileset.py --rsc-service-account-json ./rsc-sa.json --assign filesetOnly \\
    --hosts linux01,linux02 --host-root LINUX_HOST_ROOT --fileset-name Temp --sla-name Gold \\
    --cluster-name cluster01

  # Use a fileset template ID instead of its name
  python3 set_sla_sql_fileset.py --rsc-service-account-json ./rsc-sa.json --assign filesetOnly \\
    --hosts host01 host02 --fileset-template-id <template id> --sla-name Gold --cluster-name cluster01

  # Submit and exit without waiting, then rerun later to see what is still pending
  python3 set_sla_sql_fileset.py --rsc-service-account-json ./rsc-sa.json --assign sqlOnly \\
    --hosts sql01 --sla-name Gold --cluster-name cluster01 --skip-polling

  # Hosts not found? Show what RSC returns for SQL hosts with and without the cluster filter
  python3 set_sla_sql_fileset.py --rsc-service-account-json ./rsc-sa.json --assign sqlOnly \\
    --hosts sql01 --sla-name Gold --cluster-name cluster01 --debug --dry-run

  # TLS certificate verification is off by default, so a self-signed certificate works. Turn it on with:
  python3 set_sla_sql_fileset.py --rsc-service-account-json ./rsc-sa.json --assign sqlOnly \\
    --hosts sql01 --sla-name Gold --cluster-name cluster01 --verify-ssl

  # Read-only inventory of every SQL object and its log backup settings, written to rubrik_sql_inventory-<time>.csv. Add --cluster-name and/or
  # --sla-name to narrow it
  python3 set_sla_sql_fileset.py --rsc-service-account-json ./rsc-sa.json --get-sql-inventory --cluster-name cluster01

  # Check an Apply CSV later: current SLA of every object, written to rubrik_sql_sla_apply-<time>_checked.csv
  python3 set_sla_sql_fileset.py --rsc-service-account-json ./rsc-sa.json --check-apply-csv-status ./rubrik_sql_sla_apply-<time>.csv

  # Assign the SLA and also send copyOnly false and hostLogRetention 3600 (RSC waits an hour before it deletes log files from the host,
  # this is not the retention of the log backups, which comes from the SLA). The log backup properties (hasLogConfigFromSla true) are
  # sent before the assignment by default, and copyOnly / hostLogRetention only when you set them (or in the host CSV columns)
  python3 set_sla_sql_fileset.py --rsc-service-account-json ./rsc-sa.json --assign sqlOnly \\
    --host-csv-path ./hosts.csv --sla-name Gold --cluster-name cluster01 --sql-copy-only false --sql-host-log-retention 3600

  # Objects that already have their SLA: only update the log backup properties of every listed SQL object, no SLA is assigned
  python3 set_sla_sql_fileset.py --rsc-service-account-json ./rsc-sa.json --apply-sql-properties-only \\
    --host-csv-path ./hosts.csv --cluster-name cluster01

  # Set instances to Do Not Protect (existing snapshots are retained)
  python3 set_sla_sql_fileset.py --rsc-service-account-json ./rsc-sa.json --assign sqlOnly \\
    --hosts sql01 --sla-name DO_NOT_PROTECT --cluster-name cluster01

  # Use SQL and fileset inventory CSVs from the PowerShell script, no host or object searches in RSC
  python3 set_sla_sql_fileset.py --rsc-service-account-json ./rsc-sa.json --assign both \\
    --inventory-csv ./rubrik_sql_inventory-<time>.csv ./rubrik_fileset_inventory-<time>.csv \\
    --host-csv-path ./hosts.csv --fileset-name Temp --sla-name Gold --cluster-name cluster01

  # Large run: 100 objects per call, poll every 60 seconds, log every call, skip the confirmation prompt
  python3 set_sla_sql_fileset.py --rsc-service-account-json ./rsc-sa.json --assign sqlOnly \\
    --host-csv-path ./hosts.csv --sla-name Gold --cluster-name cluster01 --batch-size 100 \\
    --poll-interval-sec 60 --assign-log --skip-confirm

Output (<workload> is sql or fileset), same names as the PowerShell script:
- <prefix><workload>_sla_apply-<timestamp>.csv, one per pass per run (a run with --assign both writes two). It has
  the PowerShell script's columns plus rbsState after hostStatus, agInfo after objectId and, at the end, the six log backup columns
  (see Apply CSV columns).
- <prefix><workload>_sla_apply-<timestamp>_checked.csv (only with --check-apply-csv-status, overwritten each check)
- <prefix><workload>_sla_assign_log-<timestamp>.txt (only with --assign-log)
- <prefix>sql_properties_apply-<timestamp>.csv and <prefix>sql_properties_log-<timestamp>.txt (only with --apply-sql-properties-only)
- <prefix>sql_inventory-<timestamp>.csv (only with --get-sql-inventory)
- Host CSV (--host-csv-path): updated in place. It always gets three columns: executed_sql and executed_fileset,
  each holding the host's last status and time for that workload, for example: Assigned 2026-11-17 14:05, and
  rbsState, the host's RBS connection state (state only, no time). A run changes only the executed column for its
  own workload (sqlOnly leaves executed_fileset as it was), so each column keeps the result of its last run.
  The original is kept once as <file>.bak. A dry run or a cancelled run changes no SLA and never writes an executed
  cell, but it does refresh the rbsState column, since it read each host's state.

The host CSV can also have the optional columns copyOnly (true or false) and hostLogRetention (seconds, -1 or -2) for the SQL log backup
properties. They are read only, the script never changes them.

Inventory CSVs are written by the PowerShell script (-getSqlInventory / -getFilesetInventory).
With --assign both, give two files after --inventory-csv, one SQL and one fileset, in either order.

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
from datetime import datetime, timezone

import requests

### CONSTANTS ###

PAGE_SIZE = 100
POLL_CHUNK = 50
OK_STATUSES = ('Applied', 'AlreadyOnTarget', 'Submitted')
BAD_STATUSES = ('CallFailed', 'Timeout', 'NotAttempted', 'TemplateFailed', 'PropertiesFailed', 'PropertiesUnconfirmed')

COLORS = {'red': '31', 'green': '32', 'yellow': '33', 'cyan': '36'}

APPLY_COLUMNS = [
    'workload', 'host', 'cluster', 'hostStatus', 'rbsState', 'object', 'objectId', 'agInfo', 'beforeAssignment',
    'beforeSla', 'beforeSlaId', 'beforePendingSla', 'targetSla', 'assignMutation', 'applyMode',
    'callGroup', 'callSec', 'effectiveSec', 'status', 'error',
    'beforeLogConfig', 'propertiesStatus', 'propertiesSec', 'propertiesRetries', 'propertiesAt', 'propertiesSent', 'propertiesError', 'afterLogConfig'
]
# Hosts that are skipped (and recorded) instead of stopping the run: status -> label used on the console
SKIP_HOST_LABELS = {
    'SkippedNotFound': 'Not found',
    'SkippedNoInstances': 'No SQL instances',
    'SkippedAmbiguous': 'More than one host with that name',
    'SkippedNoTemplate': 'Fileset template not usable on the host cluster',
    'NotInInventory': 'Not in the inventory CSV',
}

INVENTORY_REQUIRED_COLUMNS = [
    'inventoryVersion', 'workload', 'rowType', 'host', 'hostId', 'clusterId', 'objectId',
    'templateId', 'templateName', 'collectedAt'
]

# SQL host object types, tried in this order until one returns hosts:
#   (typeFilter value, GraphQL type of the host node, product)
# RSC-P (the primary) returns SQL hosts as PhysicalHost, and RSC returns them as MssqlHost (MSSQL_HOST)
SQL_HOST_TYPES = [('PhysicalHost', 'PhysicalHost', 'RSC-P'), ('MSSQL_HOST', 'MssqlHost', 'RSC')]

# Where each SQL host type keeps its RBS connection status (replaces __HOST_STATUS__ in the SQL host query)
SQL_HOST_STATUS_FIELDS = {
    'PhysicalHost': 'connectionStatus {\n              connectivity\n            }',
    'MssqlHost': 'physicalHostMetadata {\n              connectionStatus {\n                connectivity\n              }\n            }',
}

HOST_COLUMNS = ['hostname', 'host', 'name', 'sqlhost']
ASSIGN_CHOICES = ['sqlOnly', 'filesetOnly', 'both']

### GRAPHQL ###

Q_CLUSTER_BY_NAME = '''query ClusterByNameQuery($filter: ClusterFilterInput) {
    allClusterConnection(filter: $filter, sortBy: ClusterName, sortOrder: ASC) {
      nodes {
        id
        name
      }
    }
  }'''

Q_SLA_BY_NAME = '''query SLADomainsForNameFilterQuery($filter: [GlobalSlaFilterInput!]) {
    slaDomains(filter: $filter) {
      nodes {
        id
        name
        __typename
      }
      __typename
    }
  }'''

# SQL hosts. __HOST_TYPE__ is replaced with the object type of the host: PhysicalHost (what the RSC UI sends, and
# the only type some RSC deployments return) or MssqlHost (typeFilter MSSQL_HOST), see SQL_HOST_TYPES
Q_SQL_HOST_INSTANCES = '''query MssqlHostInstancesQuery($first: Int!, $after: String, $filter: [Filter!], $instanceFilter: [Filter!], $typeFilter: [HierarchyObjectTypeEnum!]) {
    mssqlTopLevelDescendants(after: $after, first: $first, filter: $filter, sortBy: NAME, sortOrder: ASC, typeFilter: $typeFilter) {
      edges {
        cursor
        node {
          id
          name
          objectType
          ... on __HOST_TYPE__ {
            cluster {
              id
              name
            }
            __HOST_STATUS__
            instanceDescendantConnection: descendantConnection(filter: $instanceFilter, typeFilter: [MssqlInstance]) {
              edges {
                node {
                  id
                  name
                  slaAssignment
                  effectiveSlaDomain {
                    id
                    name
                  }
                  pendingSla {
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

# The databases of a SQL host. A database in an Availability Group (AG) has the AG in its logicalPath (objectType
# MssqlAvailabilityGroup, with the AG's id in fid). The SLA of an AG is read from the AG itself, see Q_AVAILABILITY_GROUP.
# __HOST_TYPE__ is the GraphQL type the SQL host lookup returned (PhysicalHost on RSC-P, MssqlHost on RSC), see SQL_HOST_TYPES. A fragment on
# the wrong type matches nothing and the host would look as if it had no AG. The filter leaves out archived, mounted and log-shipping
# secondary databases, as the RSC UI does.
Q_SQL_HOST_DATABASES = '''query MssqlHostDatabasesQuery($id: UUID!, $typeFilter: [HierarchyObjectTypeEnum!], $filter: [Filter!], $first: Int, $after: String) {
    hierarchyObject(fid: $id) {
      id
      name
      ... on __HOST_TYPE__ {
        databaseDescendantConnection: descendantConnection(typeFilter: $typeFilter, filter: $filter, first: $first, after: $after) {
          edges {
            node {
              id
              name
              logicalPath {
                fid
                name
                objectType
              }
              ... on MssqlDatabase {
                isInAvailabilityGroup
              }
            }
          }
          pageInfo {
            endCursor
            hasNextPage
          }
        }
      }
    }
  }'''

# One Availability Group, with its own SLA state (what the assignment is checked against)
Q_AVAILABILITY_GROUP = '''query MssqlAvailabilityGroupQuery($fid: UUID!) {
    mssqlAvailabilityGroup(fid: $fid) {
      id
      name
      slaAssignment
      effectiveSlaDomain {
        id
        name
      }
      pendingSla {
        id
        name
      }
      cluster {
        id
        name
      }
    }
  }'''

# SQL Failover Cluster Instances (FCIs). In RSC an FCI is a WindowsCluster object above its node hosts: its SQL instance(s) sit under the
# cluster, not under any one host, and the SLA is set on the cluster. One query returns every FCI with its node hosts and its own SLA
# state (same query as the RSC UI, trimmed to the fields used).
Q_FCI_INVENTORY = '''query MssqlFailoverClusterInventoryQuery($first: Int!, $after: String, $filter: [Filter!], $instanceDescendantFilter: [Filter!]) {
    mssqlTopLevelDescendants(after: $after, first: $first, filter: $filter, sortBy: NAME, sortOrder: ASC, typeFilter: [WindowsCluster]) {
      edges {
        cursor
        node {
          id
          name
          objectType
          slaAssignment
          effectiveSlaDomain {
            id
            name
          }
          ... on CdmHierarchyObject {
            pendingSla {
              id
              name
            }
            cluster {
              id
              name
            }
          }
          ... on WindowsCluster {
            hosts {
              id
              name
            }
            instanceDescendantConnection: descendantConnection(filter: $instanceDescendantFilter, typeFilter: [MssqlInstance]) {
              count
              nodes {
                ... on MssqlInstance {
                  id
                  name
                  networkName
                  activeNode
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

Q_TEMPLATES_BY_NAME = '''query FilesetTemplatesByNameQuery($hostRoot: HostRoot!, $first: Int!, $after: String, $filter: [Filter!]!) {
    filesetTemplates(hostRoot: $hostRoot, first: $first, after: $after, filter: $filter, sortBy: NAME, sortOrder: ASC) {
      edges {
        node {
          id
          name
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

Q_TEMPLATE_BY_ID = '''query FilesetTemplateByIdQuery($fid: UUID!) {
    filesetTemplate(fid: $fid) {
      id
      name
      cluster {
        id
        name
      }
    }
  }'''

Q_HOST_FILESETS = '''query PhysicalHostFilesetsQuery($hostRoot: HostRoot!, $first: Int!, $after: String, $filter: [Filter!]!, $childFilter: [Filter!]) {
    physicalHosts(hostRoot: $hostRoot, filter: $filter, first: $first, after: $after, sortBy: NAME, sortOrder: ASC) {
      edges {
        node {
          id
          name
          cluster {
            id
            name
          }
          connectionStatus {
            connectivity
          }
          physicalChildConnection(typeFilter: [LinuxFileset, WindowsFileset], filter: $childFilter) {
            edges {
              node {
                id
                name
                objectType
                slaAssignment
                effectiveSlaDomain {
                  id
                  name
                }
                pendingSla {
                  id
                  name
                }
                ... on LinuxFileset {
                  filesetTemplate {
                    id
                    name
                  }
                }
                ... on WindowsFileset {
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

Q_BULK_CREATE_FILESETS = '''mutation BulkCreateFilesetsMutation($clusterUuid: String!, $definitions: [FilesetCreateInput!]!) {
    bulkCreateFilesets(input: {clusterUuid: $clusterUuid, definitions: $definitions}) {
      data {
        filesetSummary {
          hostId
          templateId
          slaAssignable {
            id
          }
        }
      }
    }
  }'''

Q_ASSIGN_SLA = '''mutation AssignSlaMutation($input: AssignSlaInput!) {
      assignSla(input: $input) {
        success
        __typename
      }
    }'''

Q_ASSIGN_SLAS_HIERARCHIES = '''mutation AssignSlasForSnappableHierarchiesMutation($globalExistingSnapshotRetention: GlobalExistingSnapshotRetention, $globalSlaOptionalFid: UUID, $globalSlaAssignType: SlaAssignTypeEnum!, $objectIds: [UUID!]!, $applicableSnappableTypes: [WorkloadLevelHierarchy!], $shouldApplyToExistingSnapshots: Boolean, $shouldApplyToNonPolicySnapshots: Boolean, $userNote: String) {
    assignSlasForSnappableHierarchies(globalExistingSnapshotRetention: $globalExistingSnapshotRetention, globalSlaOptionalFid: $globalSlaOptionalFid, globalSlaAssignType: $globalSlaAssignType, objectIds: $objectIds, applicableSnappableTypes: $applicableSnappableTypes, shouldApplyToExistingSnapshots: $shouldApplyToExistingSnapshots, shouldApplyToNonPolicySnapshots: $shouldApplyToNonPolicySnapshots, userNote: $userNote) {
      success
      __typename
    }
  }'''

# SQL log backup properties. The RSC UI sends one of these before it assigns the SLA to a SQL object. The host update and the
# Availability Group update are the ones the UI sent (captured). The Windows cluster update (an FCI) is built from the RSC schema and has
# not been captured.
Q_UPDATE_SQL_HOST_PROPERTIES = '''mutation BulkUpdateMssqlPropertiesOnHostMutation($input: BulkUpdateMssqlPropertiesOnHostInput!) {
    bulkUpdateMssqlPropertiesOnHost(input: $input) {
      items {
        mssqlInstanceSummary {
          id
          name
          __typename
        }
        __typename
      }
      __typename
    }
  }'''

Q_UPDATE_SQL_AG_PROPERTIES = '''mutation BulkUpdateMssqlAvailabilityGroupMutation($input: BulkUpdateMssqlAvailabilityGroupInput!) {
    bulkUpdateMssqlAvailabilityGroup(input: $input) {
      items {
        mssqlAvailabilityGroupSummary {
          snappable {
            slaAssignable {
              id
              __typename
            }
            __typename
          }
          mssqlSlaRelatedProperties {
            copyOnly
            hasLogConfigFromSla
            hostLogRetention
            logBackupFrequencyInSeconds
            logRetentionHours
            __typename
          }
          __typename
        }
        __typename
      }
      __typename
    }
  }'''

Q_UPDATE_SQL_FCI_PROPERTIES = '''mutation BulkUpdateMssqlPropertiesOnWindowsClusterMutation($input: BulkUpdateMssqlPropertiesOnWindowsClusterInput!) {
    bulkUpdateMssqlPropertiesOnWindowsCluster(input: $input) {
      items {
        mssqlInstanceSummary {
          id
          name
          __typename
        }
        __typename
      }
      __typename
    }
  }'''

# The log backup configuration RSC shows for a SQL instance (and for each instance of an FCI), and for an Availability Group (which also has
# copyOnly). Read with the same root fields the RSC UI uses (mssqlInstance, mssqlAvailabilityGroup), see get_log_configs.
LOG_CONFIG_FIELDS = 'hasLogConfigFromSla hostLogRetention logBackupFrequencyInSeconds logBackupRetentionInHours'
LOG_CONFIG_AG_FIELDS = LOG_CONFIG_FIELDS + ' copyOnly'

# --apply-sql-properties-only reads the inventory in bulk when many hosts are listed (see use_bulk_lookup): every SQL host on the cluster in
# one listing, then every Availability Group in one listing, and the hosts of the CSV are matched locally. The queries are cut down to what
# that path uses: the objects with their SLA state (a normal run decides from it), the log backup configuration, and for the AG rule the
# database count of each host and the replica hosts of each AG database. __HOST_TYPE__ and __HOST_STATUS__ are replaced as in Q_SQL_HOST_INSTANCES.
Q_SQL_HOSTS_BULK = '''query MssqlHostsBulkQuery($first: Int!, $after: String, $filter: [Filter!], $instanceFilter: [Filter!], $databaseFilter: [Filter!], $typeFilter: [HierarchyObjectTypeEnum!]) {
    mssqlTopLevelDescendants(after: $after, first: $first, filter: $filter, sortBy: NAME, sortOrder: ASC, typeFilter: $typeFilter) {
      edges {
        node {
          id
          name
          ... on __HOST_TYPE__ {
            cluster {
              id
              name
            }
            __HOST_STATUS__
            instanceDescendantConnection: descendantConnection(filter: $instanceFilter, typeFilter: [MssqlInstance]) {
              edges {
                node {
                  id
                  name
                  slaAssignment
                  effectiveSlaDomain {
                    id
                    name
                  }
                  pendingSla {
                    id
                    name
                  }
                  ... on MssqlInstance {
                    hasLogConfigFromSla
                    hostLogRetention
                    logBackupFrequencyInSeconds
                    logBackupRetentionInHours
                  }
                }
              }
            }
            databaseDescendantConnection: descendantConnection(filter: $databaseFilter, typeFilter: [Mssql]) {
              count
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

# Every Availability Group on a cluster with its configuration, and for each of its databases the hosts that hold a replica. This is the
# RSC UI's Availability Group list query cut down, and it replaces listing the databases of every host and reading every AG.
Q_SQL_AGS_BULK = '''query MssqlAvailabilityGroupsBulkQuery($first: Int, $after: String, $filters: [MssqlAvailabilityGroupVirtualGroupFilterInput!]) {
    mssqlAvailabilityGroupVirtualGroups(first: $first, after: $after, filters: $filters) {
      edges {
        node {
          groups {
            id
            name
            cluster {
              id
              name
            }
            slaAssignment
            effectiveSlaDomain {
              id
              name
            }
            pendingSla {
              id
              name
            }
            copyOnly
            hasLogConfigFromSla
            hostLogRetention
            logBackupFrequencyInSeconds
            logBackupRetentionInHours
            logicalChildConnection {
              count
              pageInfo {
                hasNextPage
              }
              nodes {
                ... on MssqlDatabase {
                  name
                  replicas {
                    isArchived
                    instance {
                      logicalPath {
                        fid
                      }
                    }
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

# The FCI inventory with the log backup configuration of the instances in place of fields that are not used (networkName, activeNode)
Q_FCI_INVENTORY_PROPS = Q_FCI_INVENTORY.replace('''                  networkName
                  activeNode
''', '''                  hasLogConfigFromSla
                  hostLogRetention
                  logBackupFrequencyInSeconds
                  logBackupRetentionInHours
''')
assert Q_FCI_INVENTORY_PROPS != Q_FCI_INVENTORY

# With this many hosts listed, --apply-sql-properties-only reads the inventory in bulk (one listing) instead of one query per host
BULK_LOOKUP_MIN_HOSTS = 20
# How RSC behaves for the SQL log backup properties update (seen in two runs of about 1,400 objects on one cluster, from the assign logs):
# - How long a call takes to return depends on the batch size: about 1 to 2 seconds per host, so 20 hosts took 20 to 40 seconds and 50 hosts
#   70 to 95 seconds.
# - After a successful call, every further call fails after exactly 30 seconds with GraphQL error 500 "An unexpected internal error
#   occurred". That went on for about 2 to 2.5 minutes: the next call that succeeded started 120 to 150 seconds after the previous success
#   ended, with 4 or 5 failed calls in between, whatever the batch size. A call that fails like that changes nothing.
# - An Availability Group call is not rejected. It takes 90 to 160 seconds whether it holds 1 AG or 18.
# So a bigger batch gets more done in each quiet period (the default is 50), and a call that fails with a server error is sent again (see
# DEFAULT_PROPERTIES_RETRIES). Objects per call when --batch-size is not given, for the SLA assignment and the log backup properties alike.
DEFAULT_BATCH_SIZE = 50
# A properties call that fails with a server error (HTTP 5xx, or GraphQL code 5xx) is sent again after DEFAULT_PROPERTIES_RETRY_WAIT seconds,
# up to DEFAULT_PROPERTIES_RETRIES times. A rejected call takes its own 30 seconds, so a retry costs about 60 seconds and 7 retries cover about
# 7 minutes, well over the 2 to 2.5 minutes RSC stays busy after a success. A call that succeeds stops the retrying. Other errors are not retried.
DEFAULT_PROPERTIES_RETRIES = 7
DEFAULT_PROPERTIES_RETRY_WAIT = 30

### HELPERS ###


class Ctx(object):
    """Run state shared by the functions below."""

    def __init__(self, args):
        self.args = args
        # Shared by every pass
        self.workloads = []
        self.sla_by_workload = {}
        self.host_names = []
        self.host_csv = None
        self.inventory_by_workload = {}
        self.session = requests.Session()
        self.verify = False
        self.endpoint = None
        self.headers = None
        self.cluster_id = None
        self.sql_host_type = None
        self.date_string = ''
        # Set at the start of each pass (SQL, then Fileset)
        self.workload = 'SQL'
        self.inventory_path = None
        self.fileset_name = args.fileset_name
        self.csv_apply_output = None
        self.assign_log_output = None
        self.assign_call_number = 0
        self.assign_log_cluster = ''
        self.assign_log_target = ''
        self.assign_log_attempt = ''    # 'attempt 2 of 8' while a properties call is being retried (shown in the assign log)
        self.ag_notes = []      # per SQL host: what the Availability Group check found (set by resolve_live_sql)
        self.fci_notes = []     # per listed host that is an FCI node: what the FCI check found (set by resolve_live_sql)
        self.host_properties = {}   # host name (lower case) -> copyOnly / hostLogRetention from the host CSV (set by read_host_properties)
        self.bulk_configs = None    # object id (lower case) -> log backup configuration, set when the inventory was read in bulk (resolve_live_sql_bulk)

    def executed_column(self):
        """Host CSV column this pass writes: 'executed_sql' or 'executed_fileset'."""
        return 'executed_%s' % self.workload.lower()


class Stop(Exception):
    """A run-stopping error with a message meant for the user."""


def say(text='', color=None):
    if color and sys.stdout.isatty():
        print('\033[%sm%s\033[0m' % (COLORS[color], text))
    else:
        print(text)
    sys.stdout.flush()


def die(text):
    print(text, file=sys.stderr)
    sys.exit(1)


def ieq(a, b):
    """Case-insensitive equality, the way PowerShell -eq compares strings."""
    return ('' if a is None else str(a)).casefold() == ('' if b is None else str(b)).casefold()


def ikey(value):
    return ('' if value is None else str(value)).lower()


def dig(obj, *keys):
    for key in keys:
        if isinstance(obj, dict):
            obj = obj.get(key)
        else:
            return None
    return obj


def fmt_cell(value):
    if value is None:
        return ''
    if isinstance(value, bool):
        return 'True' if value else 'False'
    if isinstance(value, float):
        text = repr(value)
        return text[:-2] if text.endswith('.0') else text
    return str(value)


def write_csv(path, rows, columns):
    with open(path, 'w', newline='', encoding='utf-8') as handle:
        writer = csv.writer(handle, quoting=csv.QUOTE_ALL, lineterminator='\n')
        writer.writerow(columns)
        for row in rows:
            writer.writerow([fmt_cell(row.get(col)) for col in columns])


def read_csv_rows(path):
    with open(path, newline='', encoding='utf-8-sig') as handle:
        reader = csv.DictReader(handle, restval='')
        fieldnames = list(reader.fieldnames or [])
        rows = []
        for raw in reader:
            rows.append({k: ('' if v is None else v) for k, v in raw.items() if k is not None})
    return fieldnames, rows


def print_table(rows, columns):
    if not rows:
        return
    cells = [{c: fmt_cell(r.get(c)) for c in columns} for r in rows]
    widths = {c: max([len(c)] + [len(r[c]) for r in cells]) for c in columns}
    say(' '.join(c.ljust(widths[c]) for c in columns).rstrip())
    say(' '.join('-' * len(c) for c in columns))
    for r in cells:
        say(' '.join(r[c].ljust(widths[c]) for c in columns).rstrip())
    say('')


def group_by(items, key_func):
    """Group items in order of first appearance. Returns a list of (name, [items])."""
    groups = {}
    order = []
    for item in items:
        key = key_func(item)
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(item)
    return [(key, groups[key]) for key in order]


def unique_ordered(values):
    seen = set()
    out = []
    for value in values:
        if value not in seen:
            seen.add(value)
            out.append(value)
    return out


def split_names(values):
    """Accept '--hosts a b' and '--hosts a,b'."""
    out = []
    for value in values or []:
        out.extend(part.strip() for part in str(value).split(','))
    return [v for v in out if v]


### RSC ACCESS ###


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

    payload = {
        'grant_type': 'client_credentials',
        'client_id': sa['client_id'],
        'client_secret': sa['client_secret'],
    }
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
    ctx.headers = {
        'Content-Type': 'application/json',
        'Accept': 'application/json',
        'Authorization': 'Bearer %s' % token,
    }
    say('Connected to RSC: %s' % rubrik_url, 'green')


def invoke_rsc(ctx, query, variables=None):
    """Send a GraphQL request, raise on HTTP or GraphQL errors, return the data and the call seconds."""
    payload = {'query': query, 'variables': variables or {}}
    start = time.monotonic()
    resp = ctx.session.post(ctx.endpoint, json=payload, headers=ctx.headers, timeout=(15, 300), verify=ctx.verify)
    seconds = time.monotonic() - start
    if resp.status_code >= 400:
        raise RuntimeError('RSC returned HTTP %d: %s' % (resp.status_code, resp.text[:500]))
    body = resp.json()
    if body.get('errors'):
        raise RuntimeError(json.dumps(body['errors'], separators=(',', ':')))
    return {'data': body.get('data') or {}, 'seconds': seconds}


def paginate(ctx, query, base_variables, root_key):
    nodes = []
    after = None
    while True:
        variables = dict(base_variables)
        if after:
            variables['after'] = after
        result = invoke_rsc(ctx, query, variables)['data'].get(root_key) or {}
        for edge in result.get('edges') or []:
            nodes.append(edge.get('node'))
        page = result.get('pageInfo') or {}
        after = page.get('endCursor')
        if not page.get('hasNextPage') or not after:
            break
    return nodes


def get_cluster_id_by_name(ctx, name):
    data = invoke_rsc(ctx, Q_CLUSTER_BY_NAME, {'filter': {'name': [name]}})['data']
    nodes = [n for n in (dig(data, 'allClusterConnection', 'nodes') or []) if ieq(n.get('name'), name)]
    if not nodes:
        raise Stop('No cluster found with the exact name: %s' % name)
    if len(nodes) >= 2:
        raise Stop('More than one cluster has the name: %s' % name)
    return nodes[0]['id']


def resolve_sla_spec(ctx, name=None, sla_id=None):
    """Turn an SLA name or ID into the spec the assign mutation needs."""
    if sla_id:
        return {'type': 'protectWithSlaId', 'slaId': sla_id, 'label': sla_id}
    if ieq(name, 'DO_NOT_PROTECT'):
        return {'type': 'doNotProtect', 'slaId': '', 'label': 'DO_NOT_PROTECT'}
    if ieq(name, 'NO_ASSIGNMENT'):
        return {'type': 'noAssignment', 'slaId': '', 'label': 'NO_ASSIGNMENT'}
    say('Looking up SLA Domain: %s' % name)
    data = invoke_rsc(ctx, Q_SLA_BY_NAME, {'filter': [{'field': 'NAME', 'text': name}]})['data']
    exact = [n for n in (dig(data, 'slaDomains', 'nodes') or []) if ieq(n.get('name'), name)]
    if not exact:
        raise Stop('No SLA Domain found with the exact name: %s' % name)
    if len(exact) >= 2:
        raise Stop('Multiple SLA Domains found with the exact name: %s. Use the SLA ID instead.' % name)
    return {'type': 'protectWithSlaId', 'slaId': exact[0]['id'], 'label': exact[0]['name']}


def fetch_sql_hosts(ctx, host_filter):
    """Get SQL hosts with their instances. Tries each host type in SQL_HOST_TYPES and returns the first
    that returns hosts. Returns (nodes, type_used, attempts, variables), where attempts lists
    (typeFilter, host count) for every type tried and type_used is None when none returned hosts."""
    attempts = []
    variables = None
    # Once a host type has returned hosts, use only that one for the rest of the run
    types = [t for t in SQL_HOST_TYPES if t[0] == ctx.sql_host_type] or SQL_HOST_TYPES
    for type_filter, fragment_type, product in types:
        query = Q_SQL_HOST_INSTANCES.replace('__HOST_TYPE__', fragment_type).replace('__HOST_STATUS__', SQL_HOST_STATUS_FIELDS[fragment_type])
        variables = {
            'first': PAGE_SIZE,
            'filter': host_filter,
            'instanceFilter': [{'field': 'IS_ARCHIVED', 'texts': ['false']}],
            'typeFilter': [type_filter],
        }
        nodes = paginate(ctx, query, variables, 'mssqlTopLevelDescendants')
        attempts.append((type_filter, len(nodes)))
        if nodes:
            if ctx.sql_host_type != type_filter:
                ctx.sql_host_type = type_filter
                say('SQL hosts are returned as %s (%s)' % (type_filter, product))
            return nodes, type_filter, attempts, variables
    return [], None, attempts, variables


def get_sql_host_instances(ctx, host_name):
    host_filter = [
        {'field': 'NAME', 'texts': [host_name]},
        {'field': 'IS_RELIC', 'texts': ['false']},
        {'field': 'IS_REPLICATED', 'texts': ['false']},
        {'field': 'CLUSTER_ID', 'texts': [ctx.cluster_id]},
    ]
    return fetch_sql_hosts(ctx, host_filter)[0]


def get_filesets_for_host(ctx, host_name):
    host_filter = [
        {'field': 'NAME', 'texts': [host_name]},
        {'field': 'IS_RELIC', 'texts': ['false']},
        {'field': 'IS_REPLICATED', 'texts': ['false']},
        {'field': 'IS_KUPR_HOST', 'texts': ['false']},
        {'field': 'CLUSTER_ID', 'texts': [ctx.cluster_id]},
    ]
    variables = {
        'hostRoot': ctx.args.host_root,
        'first': PAGE_SIZE,
        'filter': host_filter,
        'childFilter': [
            {'field': 'IS_GHOST', 'texts': ['false']},
            {'field': 'IS_RELIC', 'texts': ['false']},
        ],
    }
    return paginate(ctx, Q_HOST_FILESETS, variables, 'physicalHosts')


def get_templates_by_name(ctx, name, host_root):
    variables = {
        'hostRoot': host_root,
        'first': PAGE_SIZE,
        'filter': [
            {'field': 'NAME', 'texts': [name]},
            {'field': 'CLUSTER_ID', 'texts': [ctx.cluster_id]},
        ],
    }
    return paginate(ctx, Q_TEMPLATES_BY_NAME, variables, 'filesetTemplates')


def get_template_by_id(ctx, template_id):
    data = invoke_rsc(ctx, Q_TEMPLATE_BY_ID, {'fid': template_id})['data']
    return data.get('filesetTemplate')


def new_filesets_on_cluster(ctx, cluster_id, definitions):
    defs = [{
        'hostId': d['hostId'],
        'templateId': d['templateId'],
        'isPassthrough': False,
        'enableSymlinkResolution': False,
        'enableHardlinkSupport': False,
    } for d in definitions]
    return invoke_rsc(ctx, Q_BULK_CREATE_FILESETS, {'clusterUuid': cluster_id, 'definitions': defs})


def host_type_name(ctx):
    """The GraphQL type of the SQL hosts of this RSC: what the host lookup settled on (PhysicalHost on RSC-P, MssqlHost on RSC)."""
    for type_filter, fragment_type, _ in SQL_HOST_TYPES:
        if type_filter == ctx.sql_host_type:
            return fragment_type
    return SQL_HOST_TYPES[0][1]


def get_host_database_ags(ctx, host_id):
    """The databases of one SQL host (not archived, not mounted, not a log-shipping secondary, as the RSC UI lists them) and, for the
    ones in an Availability Group, the AG. Returns (total database count, a dict
    AG id -> {'id', 'name', 'databases': [database names]}). A database flagged as in an AG whose logical path has no AG is
    counted as not in an AG, and listed in the second part of the return value for the warning."""
    ags = {}
    total = 0
    odd = []
    after = None
    while True:
        variables = {'id': host_id, 'typeFilter': ['Mssql'], 'first': 1000, 'filter': [
            {'field': 'IS_LOG_SHIPPING_SECONDARY', 'texts': ['false']}, {'field': 'IS_MOUNT', 'texts': ['false']},
            {'field': 'IS_ARCHIVED', 'texts': ['false']}]}
        if after:
            variables['after'] = after
        query = Q_SQL_HOST_DATABASES.replace('__HOST_TYPE__', host_type_name(ctx))
        data = invoke_rsc(ctx, query, variables)['data']
        connection = dig(data, 'hierarchyObject', 'databaseDescendantConnection') or {}
        for edge in connection.get('edges') or []:
            node = (edge or {}).get('node') or {}
            if not node.get('id'):
                continue
            total += 1
            if not node.get('isInAvailabilityGroup'):
                continue
            ag = next((p for p in (node.get('logicalPath') or []) if p and p.get('objectType') == 'MssqlAvailabilityGroup' and p.get('fid')), None)
            if ag is None:
                odd.append(node.get('name'))
                continue
            entry = ags.setdefault(ikey(ag['fid']), {'id': ag['fid'], 'name': ag.get('name') or ag['fid'], 'databases': []})
            entry['databases'].append(node.get('name'))
        page = connection.get('pageInfo') or {}
        after = page.get('endCursor')
        if not page.get('hasNextPage') or not after:
            break
    return total, ags, odd


def get_availability_group(ctx, fid):
    """One AG with its own SLA state, or None when RSC does not return it."""
    return invoke_rsc(ctx, Q_AVAILABILITY_GROUP, {'fid': fid})['data'].get('mssqlAvailabilityGroup')


def add_availability_groups(ctx, host_objs, provider=None, ag_nodes=None):
    """For each resolved SQL host, find the Availability Groups its databases are in (the databases are listed, the AG is taken from each
    database's logical path), read each AG from RSC for its own SLA state, and decide what the host is assigned:
      only AG databases   the AG(s), not the instance
      no AG databases     the instance(s), as before
      both                the AG(s) and the instance(s)
    An AG is an object like an instance: it goes in the host's 'instances' list, so the decision (already on the target, pending, assign),
    the batching, the polling and the Apply CSV treat it the same way. An AG that several hosts reach is assigned once, under the first
    host that reaches it, and the other hosts are listed in its row. A host that is a node of an FCI is left out (add_failover_clusters ran
    first and gave it the FCI): an AG is not expected under an FCI. Returns the list of host notes for the plan.
    For the bulk lookup, provider(host) returns the host's (database count, AGs, odd) from an AG listing (or None to look that host up on its
    own) and ag_nodes holds the AGs already read (AG id in lower case -> node), so neither is queried again."""
    notes = []
    seen = {}
    for host in host_objs:
        if host.get('fci'):
            continue        # a node of an FCI: the FCI is assigned (see add_failover_clusters). An AG is not expected under an FCI, so no AG check
        if not host.get('id'):
            continue
        try:
            got = provider(host) if provider else None
            total, ags, odd = got if got is not None else get_host_database_ags(ctx, host['id'])
        except Exception as exc:
            say("  Could not list the databases of %s, so its AGs are not checked and its instances are assigned: %s" % (host['name'], exc), 'yellow')
            notes.append({'host': host['name'], 'agCount': 0, 'agDatabases': 0, 'otherDatabases': None, 'agNames': '', 'rule': 'instance',
                          'text': 'databases could not be listed (%s)' % str(exc)[:120]})
            continue
        ag_db = sum(len(a['databases']) for a in ags.values())
        other = total - ag_db
        if odd:
            say("  %s: %d database(s) are flagged as in an AG but their logical path has no AG (%s): treated as not in an AG" % (
                host['name'], len(odd), ', '.join(str(x) for x in odd[:3])), 'yellow')
        if not ags:
            notes.append({'host': host['name'], 'agCount': 0, 'agDatabases': 0, 'otherDatabases': total, 'agNames': '', 'rule': 'instance',
                          'text': 'no databases in an AG: the instance(s) are assigned'})
            continue
        ag_objects = []
        shared = []
        for key, a in ags.items():
            if key in seen:
                seen[key]['hosts'].append(host['name'])
                shared.append(a['name'])
                continue
            node = (ag_nodes or {}).get(ikey(a['id']))
            try:
                if node is None:
                    node = get_availability_group(ctx, a['id'])
            except Exception as exc:
                say("  Could not read AG %s from RSC (%s), it is assigned without a state check" % (a['name'], str(exc)[:120]), 'yellow')
            cluster = (node or {}).get('cluster') or {}
            obj = object_from_node(host['name'], host['id'], cluster.get('id') or (host['instances'][0]['clusterId'] if host['instances'] else None),
                                   cluster.get('name') or (host['instances'][0]['clusterName'] if host['instances'] else None),
                                   node or {'id': a['id'], 'name': a['name']}, host.get('rbsState') or 'unknown')
            obj['instanceName'] = 'AG: %s' % ((node or {}).get('name') or a['name'])
            obj['instanceId'] = a['id']
            obj['isAg'] = True
            obj['agDatabases'] = list(a['databases'])
            obj['agHosts'] = [host['name']]
            if node is None:
                obj['state'] = None
            seen[key] = {'obj': obj, 'hosts': obj['agHosts']}
            ag_objects.append(obj)
        names = ', '.join(unique_ordered(a['name'] for a in ags.values()))
        if not ag_objects and other == 0:
            # every AG of this host was already taken by an earlier host: nothing of its own to assign, but it is not a problem
            host['coveredByAg'] = ', '.join(unique_ordered(a['name'] for a in ags.values()))
            host['coveredKind'] = 'Availability Group(s)'
        if other > 0:
            rule = 'both'
            text = '%d database(s) are in an AG (%s) and %d are not: the AG(s) and the instance(s) are assigned' % (ag_db, names, other)
            host['instances'] = ag_objects + host['instances']
        else:
            rule = 'ag'
            text = 'all %d database(s) are in an AG (%s): the AG(s) are assigned, not the instance(s)' % (ag_db, names)
            host['instances'] = ag_objects
        if shared:
            text += ' (%s also reached through another host, assigned once)' % ', '.join(unique_ordered(shared))
        notes.append({'host': host['name'], 'agCount': len(ags), 'agDatabases': ag_db, 'otherDatabases': other, 'agNames': names, 'rule': rule, 'text': text})
    return notes


def print_ag_notes(notes):
    """The AG findings, one line per host that has them, in the plan."""
    with_ag = [n for n in notes if n['agCount']]
    if not with_ag and not notes:
        return
    say('  Availability Groups:')
    say('    %d of %d SQL host(s) have databases in an AG (%d distinct AG(s)). An AG is assigned the SLA itself, and counted once however many hosts reach it.' % (
        len(with_ag), len(notes), len(unique_ordered(n['agNames'] for n in with_ag if n['agNames']))))
    for n in notes:
        if n['agCount'] or n['rule'] == 'instance' and n['otherDatabases'] is None:
            say('    %s: %s' % (n['host'], n['text']), 'yellow' if n['rule'] == 'both' or n['otherDatabases'] is None else None)
    both = [n for n in with_ag if n['rule'] == 'both']
    if both:
        say('    %d host(s) have databases both in and outside an AG: they get the AG(s) and the instance(s), so the databases outside the AG are protected too.' % len(both), 'yellow')


def get_fci_inventory(ctx):
    """Every SQL Failover Cluster Instance (a WindowsCluster) on --cluster-name, with its node hosts and its own SLA state. One paginated
    query, read once per run. Returns a list of dicts: id, name, hosts (node host names), hostIds (lower-case node name -> host id),
    instances (names), instanceIds, clusterId, clusterName and node (the raw FCI node, which holds its SLA state)."""
    variables = {
        'first': PAGE_SIZE,
        'filter': [
            {'field': 'IS_RELIC', 'texts': ['false']},
            {'field': 'IS_REPLICATED', 'texts': ['false']},
        ] + ([{'field': 'CLUSTER_ID', 'texts': [ctx.cluster_id]}] if ctx.cluster_id else []),
        'instanceDescendantFilter': [{'field': 'IS_ARCHIVED', 'texts': ['false']}],
    }
    out = []
    for node in paginate(ctx, Q_FCI_INVENTORY_PROPS if ctx.bulk_configs is not None else Q_FCI_INVENTORY, variables, 'mssqlTopLevelDescendants'):
        if not node or not node.get('id'):
            continue
        cluster = node.get('cluster') or {}
        instances = [n.get('name') for n in (dig(node, 'instanceDescendantConnection', 'nodes') or []) if n and n.get('name')]
        instance_ids = [n.get('id') for n in (dig(node, 'instanceDescendantConnection', 'nodes') or []) if n and n.get('id')]
        if ctx.bulk_configs is not None:
            for n in (dig(node, 'instanceDescendantConnection', 'nodes') or []):
                cfg = config_of_node(n)
                if n and n.get('id') and cfg:
                    ctx.bulk_configs[ikey(n['id'])] = cfg
        out.append({
            'id': node['id'], 'name': node.get('name') or node['id'],
            'hosts': [h.get('name') for h in (node.get('hosts') or []) if h and h.get('name')],
            'hostIds': {ikey(h.get('name')): h.get('id') for h in (node.get('hosts') or []) if h and h.get('name')},
            'instances': instances, 'instanceIds': instance_ids, 'clusterId': cluster.get('id') or ctx.cluster_id, 'clusterName': cluster.get('name') or ctx.args.cluster_name,
            'node': node,
        })
    return out


def fci_object(fci, host_name, host_id, rbs):
    """An FCI as an object like an instance, so the decision, batching, polling and the Apply CSV treat it the same way."""
    node = fci['node']
    obj = object_from_node(host_name, host_id, fci['clusterId'], fci['clusterName'], node, rbs)
    obj['instanceName'] = 'FCI: %s' % fci['name']
    obj['instanceId'] = fci['id']
    obj['isFci'] = True
    obj['agHosts'] = [host_name]          # the hosts of the run that reach this FCI (shown in the agInfo column)
    obj['agDatabases'] = []
    obj['fciNodes'] = list(fci['hosts'])
    obj['fciInstances'] = list(fci['instances'])
    obj['fciInstanceIds'] = list(fci['instanceIds'])      # the FCI has no log backup configuration of its own, its instances do
    return obj


def add_failover_clusters(ctx, host_objs, skipped):
    """Match the listed hosts to the FCIs they are nodes of, and put each FCI in the run as an object. The FCI inventory is read once.
      a host that is a node of an FCI    the FCI is assigned (once, however many of its nodes are listed, even if only one is)
      the same host also has instances   the instances (and AGs) are assigned as well
      a host that has no instances of its own and was skipped for that (or not found as a SQL host) comes back into the run, since
      its instances are under the FCI, with its host id from the FCI inventory (so Single apply mode makes one call per host)
    The Availability Group check is not run on an FCI node (an AG is not expected under an FCI). A listed node whose FCI is assigned through
    an earlier listed node has nothing of its own to assign: it is marked covered (not a failure). Returns the notes for the plan."""
    notes = []
    try:
        fcis = get_fci_inventory(ctx)
    except Exception as exc:
        say('  Could not read the FCI inventory, so FCIs are not checked: %s' % str(exc)[:200], 'yellow')
        return notes
    by_host = {}
    for f in fcis:
        for h in f['hosts']:
            by_host.setdefault(ikey(h), []).append(f)
    say('  %d FCI(s) on %s (%d node host(s))' % (len(fcis), ('cluster %s' % ctx.args.cluster_name) if ctx.cluster_id else 'all clusters', len(by_host)))
    objs = {ikey(h['name']): h for h in host_objs}
    seen = {}
    # the hosts of the run: the ones resolved, and the ones skipped because they have no instances (an FCI node) or were not found
    reclaim = {ikey(x['host']): x for x in skipped if x['status'] in ('SkippedNoInstances', 'SkippedNotFound')}
    order = [h['name'] for h in host_objs] + [x['host'] for x in skipped if x['status'] in ('SkippedNoInstances', 'SkippedNotFound')]
    for name in order:
        key = ikey(name)
        mine = by_host.get(key)
        if not mine:
            continue
        host = objs.get(key)
        sk = reclaim.get(key)
        if host is None:
            # a skipped node host (no instances of its own: they are under the FCI): it comes back into the run with the FCI as its object,
            # and with its host id from the FCI inventory
            host = {'name': name, 'id': next((f['hostIds'].get(key) for f in mine if f['hostIds'].get(key)), None),
                    'rbsState': (sk or {}).get('rbsState') or 'unknown', 'instances': []}
            host_objs.append(host)
            objs[key] = host
            if sk is not None:
                skipped.remove(sk)
        fci_objs = []
        shared = []
        for f in mine:
            if ikey(f['id']) in seen:
                seen[ikey(f['id'])]['agHosts'].append(name)
                shared.append(f['name'])
                continue
            obj = fci_object(f, name, host.get('id'), host.get('rbsState') or 'unknown')
            seen[ikey(f['id'])] = obj
            fci_objs.append(obj)
        own = [o for o in host['instances'] if not o.get('isFci')]
        had_own = bool(own)
        host['instances'] = fci_objs + own
        names = ', '.join(unique_ordered(f['name'] for f in mine))
        if not fci_objs and not had_own:
            host['coveredByAg'] = names       # reuse the covered-host status: its only object is assigned through an earlier host
            host['coveredKind'] = 'FCI'
        host['fci'] = names
        text = 'node of FCI %s: the FCI is assigned' % names
        if had_own:
            text += ', and so are the host\'s own instance(s)/AG(s)'
        if shared:
            text += ' (%s also reached through another host, assigned once)' % ', '.join(unique_ordered(shared))
        nodes_listed = ', '.join(unique_ordered(h for f in mine for h in f['hosts']))
        text += '. FCI nodes: %s' % nodes_listed
        notes.append({'host': name, 'fci': names, 'text': text, 'hadOwn': had_own})
    return notes


def print_fci_notes(notes, total_hosts):
    """The FCI findings, one line per listed host that is an FCI node, in the plan."""
    if not notes:
        return
    say('  Failover Cluster Instances (FCI):')
    say('    %d of %d listed host(s) are nodes of an FCI (%d distinct FCI(s)). The SLA is assigned on the FCI, once, however many of its nodes are listed.' % (
        len(notes), total_hosts, len(unique_ordered(n['fci'] for n in notes))))
    for n in notes:
        say('    %s: %s' % (n['host'], n['text']), 'yellow' if n['hadOwn'] else None)


def ag_info_text(obj):
    """For the Apply CSV (agInfo column): for an Availability Group the hosts that reach it and its databases on them, blank for any other
    object."""
    if obj.get('isFci'):
        return 'FCI reached through host(s): %s; FCI nodes: %s; instances: %s' % (
            ', '.join(obj.get('agHosts') or []), ', '.join(obj.get('fciNodes') or []), ', '.join(obj.get('fciInstances') or []))
    if not obj.get('isAg'):
        return ''
    dbs = obj.get('agDatabases') or []
    shown = ', '.join(str(d) for d in dbs[:8]) + (' ... and %d more' % (len(dbs) - 8) if len(dbs) > 8 else '')
    return 'AG reached through host(s): %s; databases seen: %d (%s)' % (', '.join(obj.get('agHosts') or []), len(dbs), shown)


def get_sla_states(ctx, object_ids):
    """Current SLA state of objects, 50 per query."""
    states = []
    for start in range(0, len(object_ids), POLL_CHUNK):
        chunk = object_ids[start:start + POLL_CHUNK]
        var_defs = []
        fields = []
        variables = {}
        for i, object_id in enumerate(chunk):
            var_defs.append('$id%d: UUID!' % i)
            fields.append('o%d: hierarchyObject(fid: $id%d) { id slaAssignment effectiveSlaDomain { id name } '
                          '... on CdmHierarchyObject { pendingSla { id name } } }' % (i, i))
            variables['id%d' % i] = object_id
        query = 'query PendingSlaBatchQuery(' + ', '.join(var_defs) + ') { ' + ' '.join(fields) + ' }'
        data = invoke_rsc(ctx, query, variables)['data']
        for value in data.values():
            if value:
                states.append(value)
    return states


### SLA LOGIC ###


def is_sla_effective(state, spec):
    """True when nothing is pending and the object shows the target SLA."""
    if state.get('pendingSla'):
        return False
    assignment = state.get('slaAssignment')
    effective_id = dig(state, 'effectiveSlaDomain', 'id')
    if spec['type'] == 'protectWithSlaId':
        return ieq(assignment, 'Direct') and ieq(effective_id, spec['slaId'])
    if spec['type'] == 'doNotProtect':
        return ieq(assignment, 'Direct') and ieq(effective_id, 'DO_NOT_PROTECT')
    if spec['type'] == 'noAssignment':
        return not ieq(assignment, 'Direct')
    return False


def get_sla_decision(state, spec):
    """Assign, SkippedPending (any pending SLA) or AlreadyOnTarget (effective SLA is already the target)."""
    if state is None:
        return 'Assign'
    if state.get('pendingSla'):
        return 'SkippedPending'
    effective_id = dig(state, 'effectiveSlaDomain', 'id')
    if spec['type'] == 'protectWithSlaId' and ieq(effective_id, spec['slaId']):
        return 'AlreadyOnTarget'
    if spec['type'] == 'doNotProtect' and ieq(effective_id, 'DO_NOT_PROTECT'):
        return 'AlreadyOnTarget'
    if spec['type'] == 'noAssignment' and not ieq(state.get('slaAssignment'), 'Direct'):
        return 'AlreadyOnTarget'
    return 'Assign'


def write_assign_log(ctx, mutation, query, variables, response=None, error_text='', seconds=None, count=None):
    """Append one entry to the assignment log (--assign-log). The time on the first line is when the call returned (or failed) and Seconds
    is how long it took, so the call started that long before. A retried properties call has one entry per attempt. Never raises."""
    if not ctx.args.assign_log:
        return
    try:
        ctx.assign_call_number += 1
        ids = variables.get('objectIds') or dig(variables, 'input', 'objectIds') or []
        lines = ['=' * 100]
        lines.append('Call %d  %s' % (ctx.assign_call_number, datetime.now().strftime('%Y-%m-%d %H:%M:%S')))
        lines.append('Mutation:  %s' % mutation)
        if ctx.assign_log_attempt:
            lines.append('Attempt:   %s' % ctx.assign_log_attempt)
        lines.append('Workload:  %s' % ctx.workload)
        lines.append('Target:    %s' % ctx.assign_log_target)
        lines.append('Cluster:   %s' % ctx.assign_log_cluster)
        lines.append('Objects:   %d' % (len(ids) if count is None else count))
        if seconds is not None:
            lines.append('Seconds:   %s' % fmt_cell(round(seconds, 3)))
        lines.append('Result:    %s' % ('FAILED' if error_text else 'OK'))
        if error_text:
            lines.append('Error:     %s' % error_text)
        lines.append('')
        lines.append('Query:')
        lines.append(query)
        lines.append('')
        lines.append('Variables:')
        lines.append(json.dumps(variables, indent=2))
        lines.append('')
        lines.append('Response:')
        lines.append(json.dumps(response, indent=2) if response is not None else '(none)')
        lines.append('')
        with open(ctx.assign_log_output, 'a', encoding='utf-8') as handle:
            handle.write('\n'.join(lines) + '\n')
    except Exception as exc:
        say('Could not write the assignment log (%s): %s' % (ctx.assign_log_output, exc), 'yellow')


def set_object_sla(ctx, object_ids, spec):
    """Assign an SLA spec to a list of objects in one call, using the chosen mutation."""
    protect = spec['type'] == 'protectWithSlaId'
    if ctx.args.assign_mutation == 'AssignSla':
        mutation = 'assignSla'
        query = Q_ASSIGN_SLA
        assign_input = {
            'slaDomainAssignType': spec['type'],
            'slaOptionalId': spec['slaId'] if protect else None,
            'objectIds': list(object_ids),
            'existingSnapshotRetention': None if protect else 'RETAIN_SNAPSHOTS',
            'shouldApplyToExistingSnapshots': False if protect else None,
            'shouldApplyToNonPolicySnapshots': False,
            'userNote': '',
        }
        variables = {'input': assign_input}
        fail_text = 'assignSla did not return success'
    else:
        mutation = 'assignSlasForSnappableHierarchies'
        query = Q_ASSIGN_SLAS_HIERARCHIES
        variables = {
            'objectIds': list(object_ids),
            'globalSlaAssignType': spec['type'],
            'globalSlaOptionalFid': spec['slaId'] if protect else None,
            'globalExistingSnapshotRetention': None if protect else 'RETAIN_SNAPSHOTS',
            'shouldApplyToExistingSnapshots': False if protect else None,
            'shouldApplyToNonPolicySnapshots': False,
            'userNote': '',
        }
        fail_text = 'assignSlasForSnappableHierarchies did not return success for all objects'

    try:
        result = invoke_rsc(ctx, query, variables)
    except Exception as exc:
        write_assign_log(ctx, mutation, query, variables, error_text=str(exc))
        raise
    returned = result['data'].get(mutation)
    results = returned if isinstance(returned, list) else ([returned] if returned is not None else [])
    if not results or any((r or {}).get('success') is not True for r in results):
        write_assign_log(ctx, mutation, query, variables, response=result['data'],
                         seconds=result['seconds'], error_text=fail_text)
        raise RuntimeError(fail_text)
    write_assign_log(ctx, mutation, query, variables, response=result['data'], seconds=result['seconds'])
    return result


def split_into_batches(items, size):
    return [items[i:i + size] for i in range(0, len(items), size)]


# The kinds of SQL object, in the order their calls go out. Filesets are all 'instance' here, so for them this changes nothing.
KIND_ORDER = ('instance', 'ag', 'fci')


def get_call_groups(objects, mode, size, ag_size=None):
    """Split objects into call groups. Bulk is batches of size, cut per cluster and then per kind of SQL object (instances, Availability
    Groups, FCIs), so a call never mixes clusters or kinds and every batch is full. Availability Groups are slow to update, so they are
    batched by ag_size when it is given. Single is one call per host (a host that has an AG as well as instances is one call group, and
    its properties update is then one call per kind)."""
    groups = []
    for _, cluster_objects in group_by(objects, lambda o: o['clusterId']):
        if mode == 'Single':
            for _, host_objects in group_by(cluster_objects, lambda o: o['hostId']):
                groups.append(host_objects)
        else:
            by_kind = sorted(group_by(cluster_objects, sql_object_kind), key=lambda g: KIND_ORDER.index(g[0]))
            for kind, kind_objects in by_kind:
                groups.extend(split_into_batches(kind_objects, ag_size if kind == 'ag' and ag_size else size))
    return groups


def format_duration(seconds):
    """3600 -> '60 minutes', 90 -> '1 minute 30 seconds'."""
    minutes, secs = divmod(int(seconds), 60)
    parts = []
    if minutes:
        parts.append('%d minute%s' % (minutes, '' if minutes == 1 else 's'))
    if secs or not parts:
        parts.append('%d second%s' % (secs, '' if secs == 1 else 's'))
    return ' '.join(parts)


def wait_sla_effective(ctx, object_ids, spec, t_start):
    """Poll until every object shows the SLA or the timeout is hit. Prints progress at every poll."""
    effective = {}
    poll_count = 0
    timed_out = False
    wait_start = time.monotonic()
    while True:
        remaining = [i for i in object_ids if ikey(i) not in effective]
        if not remaining:
            break
        if time.monotonic() - wait_start >= ctx.args.timeout_sec:
            timed_out = True
            break
        poll_count += 1
        try:
            states = get_sla_states(ctx, remaining)
            offset = time.monotonic() - t_start
            for state in states:
                if is_sla_effective(state, spec):
                    effective[ikey(state.get('id'))] = offset
        except Exception as exc:
            say('    Poll %d failed: %s' % (poll_count, exc), 'yellow')
        progress = '  %d/%d effective, %ds elapsed' % (len(effective), len(object_ids), round(time.monotonic() - t_start))
        if any(ikey(i) not in effective for i in object_ids):
            say('%s, next poll in %ds' % (progress, ctx.args.poll_interval_sec))
            time.sleep(ctx.args.poll_interval_sec)
        else:
            say(progress)
    return {'effective': effective, 'timedOut': timed_out}


def invoke_apply_sla(ctx, objects, spec, results):
    """Send the SLA assignments for the objects, then wait for completion. For SQL, each call group first gets its log backup properties
    update (update_group_properties), and only the objects whose update was accepted are assigned.
    results is filled in place so partial results survive if something stops the run."""
    args = ctx.args
    for o in objects:
        results[ikey(o['instanceId'])] = {
            'workload': ctx.workload, 'assignMutation': args.assign_mutation, 'applyMode': args.apply_mode,
            'host': o['hostName'], 'object': o['instanceName'], 'objectId': o['instanceId'], 'agInfo': ag_info_text(o),
            'beforeAssignment': o['assignment'], 'beforeSla': o['currentSla'], 'targetSla': spec['label'],
            'callGroup': None, 'callSec': None, 'effectiveSec': None, 'status': 'NotAttempted', 'error': '',
            'beforeLogConfig': config_text(o.get('logConfig')), 'propertiesStatus': '', 'propertiesSec': None, 'propertiesRetries': None,
            'propertiesAt': '', 'propertiesSent': '', 'propertiesError': '', 'afterLogConfig': '',
        }

    todo = []
    for o in objects:
        decision = get_sla_decision(o.get('state'), spec)
        if decision == 'Assign':
            todo.append(o)
        else:
            results[ikey(o['instanceId'])]['status'] = decision
    pending_count = sum(1 for o in objects if results[ikey(o['instanceId'])]['status'] == 'SkippedPending')
    say("%d object(s): %d to assign, %d already on '%s', %d skipped because an SLA is pending" % (
        len(objects), len(todo), len(objects) - len(todo) - pending_count, spec['label'], pending_count))
    if not todo:
        return

    # An object ID must appear once: the same ID twice in one call can fail validation for the whole batch
    todo = [group[0] for _, group in group_by(todo, lambda o: ikey(o['instanceId']))]

    no_cluster = [o for o in todo if not o.get('clusterId')]
    if no_cluster:
        sample = ', '.join('%s/%s' % (o['hostName'], o['instanceName']) for o in no_cluster[:3])
        raise Stop('%d object(s) have no cluster ID, so they cannot be batched safely: %s' % (len(no_cluster), sample))

    groups = get_call_groups(todo, args.apply_mode, effective_batch_size(ctx), args.ag_batch_size)
    t_start = time.monotonic()
    submitted_ids = []
    props_on = ctx.workload == 'SQL' and not args.skip_sql_properties_update
    props_needed = set()
    if props_on:
        # The properties are updated only for the objects whose log backup configuration does not already show them (the others are
        # AlreadySet and are still assigned). --force-sql-properties-update updates every object.
        to_send, props_already = plan_property_updates(ctx, todo)
        props_needed = {ikey(o['instanceId']) for o in to_send}
        for o in props_already:
            row = results[ikey(o['instanceId'])]
            row['propertiesStatus'] = 'AlreadySet'
            row['afterLogConfig'] = config_text(o.get('logConfig'))
    for number, group in enumerate(groups, 1):
        if props_on:
            # The log backup properties go first, for the objects of this call that need them. An object whose update failed is not assigned.
            to_send_group = [o for o in group if ikey(o['instanceId']) in props_needed]
            accepted = update_group_properties(ctx, to_send_group, results, number, len(groups), True) if to_send_group else []
            accepted_ids = set(ikey(o['instanceId']) for o in accepted)
            group = [o for o in group if ikey(o['instanceId']) not in props_needed or ikey(o['instanceId']) in accepted_ids]
            if not group:
                continue
        ids = [o['instanceId'] for o in group]
        ctx.assign_log_cluster = ','.join(unique_ordered(o['clusterId'] for o in group))
        ctx.assign_log_target = spec['label']
        try:
            assign_result = set_object_sla(ctx, ids, spec)
            call_sec = round(assign_result['seconds'], 2)
            say('  Call %d/%d: %d object(s) accepted in %ss' % (number, len(groups), len(ids), fmt_cell(call_sec)))
            for object_id in ids:
                row = results[ikey(object_id)]
                row['callGroup'] = number
                row['callSec'] = call_sec
                row['status'] = 'Submitted'
            submitted_ids.extend(ids)
        except Exception as exc:
            say('  Call %d/%d FAILED for %d object(s): %s' % (number, len(groups), len(ids), exc), 'red')
            for object_id in ids:
                row = results[ikey(object_id)]
                row['callGroup'] = number
                row['status'] = 'CallFailed'
                row['error'] = str(exc)

    if not args.skip_polling and submitted_ids:
        say("Waiting for %d object(s) to show '%s'" % (len(submitted_ids), spec['label']))
        say('  Polling every %ds for up to %ds (%s). Objects not confirmed by then are recorded as Timeout, which does not mean the'
            % (args.poll_interval_sec, args.timeout_sec, format_duration(args.timeout_sec)))
        say('  assignment failed, RSC may still apply it. To change the wait, rerun with --timeout-sec <seconds>, for example'
            ' --timeout-sec 7200. To change how often it polls, use --poll-interval-sec <seconds>.')
        wait = wait_sla_effective(ctx, submitted_ids, spec, t_start)
        for object_id in submitted_ids:
            row = results[ikey(object_id)]
            if ikey(object_id) in wait['effective']:
                row['status'] = 'Applied'
                row['effectiveSec'] = round(wait['effective'][ikey(object_id)], 2)
            else:
                row['status'] = 'Timeout'
                row['error'] = ('accepted by RSC, not seen effective within %ds. RSC may still apply it, check later '
                                'with --check-apply-csv-status' % args.timeout_sec)


### SQL LOG BACKUP PROPERTIES ###

# The log backup configuration RSC returns for an object, in the order it is shown. hasLogConfigFromSla true means the log backup settings
# come from the SLA Domain. RSC shows -2 and -3 in the frequency and retention while the SLA supplies them. Only an AG has copyOnly.
LOG_CONFIG_KEYS = ['hasLogConfigFromSla', 'hostLogRetention', 'logBackupFrequencyInSeconds', 'logBackupRetentionInHours', 'copyOnly']

# One bulk update per kind of SQL object: kind -> (mutation, query, name of the list in the input, name of the id in each entry, label)
SQL_PROPERTY_UPDATES = {
    'instance': ('bulkUpdateMssqlPropertiesOnHost', Q_UPDATE_SQL_HOST_PROPERTIES, 'hostsUpdateProperties', 'hostId', 'SQL instance(s) on the host'),
    'ag': ('bulkUpdateMssqlAvailabilityGroup', Q_UPDATE_SQL_AG_PROPERTIES, 'availabilityGroupsUpdateProperties', 'availabilityGroupId', 'Availability Group(s)'),
    'fci': ('bulkUpdateMssqlPropertiesOnWindowsCluster', Q_UPDATE_SQL_FCI_PROPERTIES, 'windowsClustersUpdateProperties', 'windowsClusterId', 'FCI(s)'),
}


def ts():
    """[HH:MM:SS] in front of the console lines of the properties calls."""
    return '[%s]' % datetime.now().strftime('%H:%M:%S')


def now_text():
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def fmt_cfg(value):
    if isinstance(value, bool):
        return 'true' if value else 'false'
    return fmt_cell(value)


def config_text(cfg):
    """A log backup configuration as one line for the Apply CSV, for example hasLogConfigFromSla=true; hostLogRetention=-1."""
    if not cfg:
        return ''
    return '; '.join('%s=%s' % (key, fmt_cfg(cfg[key])) for key in LOG_CONFIG_KEYS if cfg.get(key) is not None)


def sql_object_kind(obj):
    if obj.get('isFci'):
        return 'fci'
    if obj.get('isAg'):
        return 'ag'
    return 'instance'


def sql_property_target(obj):
    """The id the properties update is sent for. An instance is updated through its host (what the RSC UI does, which covers every instance
    on the host), an AG through the AG, and an FCI through its Windows cluster, whose id is the FCI id."""
    if sql_object_kind(obj) == 'instance':
        return obj.get('hostId')
    return obj.get('instanceId')


def parse_copy_only(text):
    """true or false (also yes, no, y, n, 1, 0). Blank means not set (None). Raises ValueError for anything else."""
    value = str(text).strip().casefold()
    if value == '':
        return None
    if value in ('true', 'yes', 'y', '1'):
        return True
    if value in ('false', 'no', 'n', '0'):
        return False
    raise ValueError("'%s' is not true or false" % str(text).strip())


def parse_host_log_retention(text):
    """Seconds: a positive number, -1 (delete log files immediately) or -2 (keep all log files). Blank means not set (None)."""
    value = str(text).strip()
    if value == '':
        return None
    try:
        number = int(value)
    except ValueError:
        raise ValueError("'%s' is not a whole number" % value)
    if number == 0 or number < -2:
        raise ValueError('%d is not allowed, use a positive number of seconds, -1 (delete log files immediately) or -2 (keep all log files)' % number)
    return number


def read_host_properties(ctx):
    """The optional copyOnly and hostLogRetention columns of the host CSV, per host (ctx.host_properties: host name in lower case ->
    {'copyOnly', 'hostLogRetention'}, a blank cell is None and is left out of the update). Stops the run on a value it cannot read, before
    anything is changed."""
    ctx.host_properties = {}
    info = ctx.host_csv
    if not info:
        return
    columns = {c.casefold(): c for c in info['fieldnames'] if c.casefold() in ('copyonly', 'hostlogretention')}
    if not columns:
        return
    problems = []
    for row in info['rows']:
        host = str(row.get(info['column'], '')).strip()
        if not host:
            continue
        entry = {'copyOnly': None, 'hostLogRetention': None}
        for key, parse, field in (('copyonly', parse_copy_only, 'copyOnly'), ('hostlogretention', parse_host_log_retention, 'hostLogRetention')):
            if key not in columns:
                continue
            try:
                entry[field] = parse(row.get(columns[key], ''))
            except ValueError as exc:
                problems.append('host %s, column %s: %s' % (host, columns[key], exc))
        if entry['copyOnly'] is not None or entry['hostLogRetention'] is not None:
            ctx.host_properties.setdefault(host.lower(), entry)
    if problems:
        die('The host CSV has values the log backup properties cannot use:\n  ' + '\n  '.join(problems[:10])
            + ('\n  ... and %d more' % (len(problems) - 10) if len(problems) > 10 else ''))
    if ctx.host_properties:
        say('Host CSV: copyOnly / hostLogRetention set for %d host(s) (column(s): %s)' % (len(ctx.host_properties), ', '.join(columns.values())))


def host_property_values(ctx, host_name):
    """copyOnly and hostLogRetention for one host: its host CSV cell, else the command line option, else None (left out of the update)."""
    own = ctx.host_properties.get(ikey(host_name)) or {}
    args = ctx.args
    copy_only = own.get('copyOnly')
    if copy_only is None and args.sql_copy_only:
        copy_only = args.sql_copy_only == 'true'
    retention = own.get('hostLogRetention')
    if retention is None and args.sql_host_log_retention is not None:
        retention = args.sql_host_log_retention
    return {'copyOnly': copy_only, 'hostLogRetention': retention}


def sql_property_values(ctx, obj):
    """The values for an object. An instance takes its own host's. An AG or FCI that several listed hosts reach is one object in the run,
    assigned once under the first host that reaches it, and takes that first host's values, so the update and the assignment are one
    decision."""
    hosts = obj.get('agHosts') or [obj.get('hostName')]
    return host_property_values(ctx, hosts[0])


def sql_properties_payload(ctx, obj):
    """What is sent for one object: hasLogConfigFromSla true always, copyOnly and hostLogRetention only when they are set."""
    values = sql_property_values(ctx, obj)
    props = {}
    if values['copyOnly'] is not None:
        props['copyOnly'] = values['copyOnly']
    props['hasLogConfigFromSla'] = True
    if values['hostLogRetention'] is not None:
        props['hostLogRetention'] = values['hostLogRetention']
    return props


def property_conflicts(ctx, objects):
    """AGs and FCIs reached through several listed hosts whose host CSV rows give different values. The first host's values are used, and
    this lists the rest so the difference is not silent."""
    out = []
    for o in objects:
        hosts = o.get('agHosts') or []
        if len(hosts) < 2:
            continue
        first = host_property_values(ctx, hosts[0])
        differ = [h for h in hosts[1:] if host_property_values(ctx, h) != first]
        if differ:
            out.append('%s is reached through several hosts and their copyOnly / hostLogRetention differ (%s differ from %s). '
                       'The values of %s are used.' % (o['instanceName'], ', '.join(differ), hosts[0], hosts[0]))
    return out


def properties_summary(ctx):
    """One line for the plan: what the update sends."""
    args = ctx.args
    extra = []
    if args.sql_copy_only:
        extra.append('copyOnly=%s' % args.sql_copy_only)
    if args.sql_host_log_retention is not None:
        extra.append('hostLogRetention=%d' % args.sql_host_log_retention)
    text = 'hasLogConfigFromSla=true' + (', ' + ', '.join(extra) if extra else '')
    if ctx.host_properties:
        text += ' (%d host(s) have their own copyOnly / hostLogRetention in the host CSV)' % len(ctx.host_properties)
    return text


def count_property_calls(groups):
    """Update calls for these call groups: one per kind of object in each group."""
    return sum(len(unique_ordered(sql_object_kind(o) for o in group)) for group in groups)


def get_log_configs(ctx, instance_ids, ag_ids):
    """Current log backup configuration by object id, 50 per query: SQL instances (and the instances of FCIs) with mssqlInstance, Availability
    Groups with mssqlAvailabilityGroup, the same root fields the RSC UI reads. Returns object id (lower case) -> the fields RSC returned.
    Best effort: a query that fails is a warning, and its objects are left out."""
    configs = {}
    for ids, root, fields in ((instance_ids, 'mssqlInstance', LOG_CONFIG_FIELDS), (ag_ids, 'mssqlAvailabilityGroup', LOG_CONFIG_AG_FIELDS)):
        for start in range(0, len(ids), POLL_CHUNK):
            chunk = ids[start:start + POLL_CHUNK]
            var_defs = []
            selections = []
            variables = {}
            for i, object_id in enumerate(chunk):
                var_defs.append('$id%d: UUID!' % i)
                selections.append('r%d: %s(fid: $id%d) { %s }' % (i, root, i, fields))
                variables['id%d' % i] = object_id
            query = 'query MssqlLogConfigBatchQuery(' + ', '.join(var_defs) + ') { ' + ' '.join(selections) + ' }'
            try:
                data = invoke_rsc(ctx, query, variables)['data']
            except Exception as exc:
                say('  Could not read the log backup configuration of %d object(s): %s' % (len(chunk), str(exc)[:200]), 'yellow')
                continue
            for i, object_id in enumerate(chunk):
                value = data.get('r%d' % i)
                if value:
                    configs[ikey(object_id)] = value
    return configs


def config_ids(obj):
    """The ids whose log backup configuration shows an object's: itself for an instance or an AG, its SQL instances for an FCI (the cluster
    has no configuration of its own)."""
    if obj.get('isFci'):
        return list(obj.get('fciInstanceIds') or [])
    return [obj['instanceId']] if obj.get('instanceId') else []


def object_config(obj, configs):
    """The configuration of one object from get_log_configs, or None. An FCI with several instances shows a value once, or the distinct
    values joined with / when its instances differ."""
    found = [configs[ikey(i)] for i in config_ids(obj) if ikey(i) in configs]
    if not found:
        return None
    if len(found) == 1:
        return found[0]
    merged = {}
    for key in LOG_CONFIG_KEYS:
        values = [f.get(key) for f in found if f.get(key) is not None]
        if values:
            distinct = unique_ordered(fmt_cfg(v) for v in values)
            merged[key] = values[0] if len(distinct) == 1 else '/'.join(distinct)
    return merged


def load_log_configs(ctx, objects, key):
    """Read the log backup configuration of the objects and keep it on each as obj[key] (None when RSC did not return it). Returns how many
    objects have none."""
    instance_ids = unique_ordered(i for o in objects if sql_object_kind(o) != 'ag' for i in config_ids(o))
    ag_ids = unique_ordered(o['instanceId'] for o in objects if sql_object_kind(o) == 'ag')
    configs = get_log_configs(ctx, instance_ids, ag_ids) if (instance_ids or ag_ids) else {}
    for o in objects:
        o[key] = object_config(o, configs)
    return sum(1 for o in objects if o[key] is None)


def print_log_config_table(ctx, objects, actions=None):
    """The log backup configuration RSC shows now for each object, and what the update will send. actions (object id in lower case ->
    text) adds an action column."""
    rows = []
    for o in objects:
        cfg = o.get('logConfig') or {}
        rows.append({
            'hostName': o['hostName'], 'object': o['instanceName'],
            'hasLogConfigFromSla': fmt_cfg(cfg.get('hasLogConfigFromSla')), 'hostLogRetention': fmt_cfg(cfg.get('hostLogRetention')),
            'logFreqSec': fmt_cfg(cfg.get('logBackupFrequencyInSeconds')), 'logRetentionHours': fmt_cfg(cfg.get('logBackupRetentionInHours')),
            'copyOnly': fmt_cfg(cfg.get('copyOnly')),
            'willSend': config_text(sql_properties_payload(ctx, o)).replace('; ', ', '),
            'action': (actions or {}).get(ikey(o['instanceId']), ''),
        })
    print_table(rows, ['hostName', 'object'] + (['action'] if actions else []) +
                ['hasLogConfigFromSla', 'hostLogRetention', 'logFreqSec', 'logRetentionHours', 'copyOnly', 'willSend'])
    if any(not o.get('logConfig') for o in objects):
        say('  A blank configuration means RSC returned none for that object. An instance does not show copyOnly.', 'yellow')


def mark_property_failure(row, number, message, assign_follows, retries=0):
    """The properties update failed for an object: it is not assigned (when an assignment would have followed) and the reason is recorded,
    with how many times the call was sent again and when it last failed."""
    row['callGroup'] = number
    row['propertiesRetries'] = retries
    row['propertiesAt'] = now_text()
    row['propertiesStatus'] = 'Failed'
    row['propertiesError'] = message
    row['status'] = 'PropertiesFailed'
    row['error'] = ('log backup properties were not updated, so the SLA was not assigned: %s' if assign_follows
                    else 'log backup properties were not updated: %s') % message


def is_server_error(exc):
    """True for a server-side failure worth sending again: an HTTP 5xx reply, or a GraphQL error whose code is 5xx (RSC answers HTTP 200 with
    "code":500 inside). A validation or permission error is not."""
    text = str(exc)
    return bool(re.search(r'HTTP 5\d\d', text) or re.search(r'"code":\s*5\d\d', text))


def update_group_properties(ctx, group, results, number, total, assign_follows):
    """Update the log backup properties of the objects of one call group, one bulk call per kind of object (see SQL_PROPERTY_UPDATES), before
    the SLA is assigned to the same objects. results is filled in place. Returns the objects whose update RSC accepted, and only those are
    assigned. A failed call is recorded on its objects as PropertiesFailed and does not stop the rest."""
    ok_ids = set()
    ctx.assign_log_target = 'log backup properties'
    for kind in KIND_ORDER:
        objs = [o for o in group if sql_object_kind(o) == kind]
        if not objs:
            continue
        mutation, query, list_name, id_key, label = SQL_PROPERTY_UPDATES[kind]
        sendable = []
        for o in objs:
            if sql_property_target(o):
                sendable.append(o)
            else:
                mark_property_failure(results[ikey(o['instanceId'])], number, 'no %s id to update' % ('host' if kind == 'instance' else kind.upper()), assign_follows)
        if not sendable:
            continue
        entries = []
        seen = set()
        for o in sendable:
            target = sql_property_target(o)
            if ikey(target) in seen:
                continue        # several instances of one host: one entry
            seen.add(ikey(target))
            entries.append({id_key: target, 'updateProperties': {'mssqlSlaRelatedProperties': sql_properties_payload(ctx, o)}})
        variables = {'input': {list_name: entries}}
        ctx.assign_log_cluster = ','.join(unique_ordered(o['clusterId'] for o in sendable))
        # A server error is probably RSC still busy with the previous update (see DEFAULT_PROPERTIES_RETRIES): wait and send the same call
        # again. Every attempt is written to the assignment log. A failed call changed nothing, so sending it again is safe.
        max_retries = ctx.args.properties_retries
        wait = ctx.args.properties_retry_wait_sec
        retries = 0
        failure = None
        while True:
            ctx.assign_log_attempt = 'attempt %d of %d' % (retries + 1, max_retries + 1)
            started = time.monotonic()
            try:
                result = invoke_rsc(ctx, query, variables)
                if result['data'].get(mutation) is None:
                    raise RuntimeError('%s did not return a result' % mutation)
                break
            except Exception as exc:
                write_assign_log(ctx, mutation, query, variables, seconds=time.monotonic() - started, error_text=str(exc), count=len(entries))
                if retries < max_retries and is_server_error(exc):
                    retries += 1
                    say('  %s Properties call %d/%d: server error for %d %s (RSC is probably still busy after the previous update). Retry %d of %d in %ds, %d left after it' % (
                        ts(), number, total, len(sendable), label, retries, max_retries, wait, max_retries - retries), 'yellow')
                    time.sleep(wait)
                    continue
                failure = exc
                break
        if failure is not None:
            ctx.assign_log_attempt = ''
            text = str(failure) + (' (after %d retries)' % retries if retries else '')
            say('  %s Properties call %d/%d FAILED for %d %s: %s' % (ts(), number, total, len(sendable), label, text), 'red')
            for o in sendable:
                mark_property_failure(results[ikey(o['instanceId'])], number, text, assign_follows, retries)
            continue
        write_assign_log(ctx, mutation, query, variables, response=result['data'], seconds=result['seconds'], count=len(entries))
        ctx.assign_log_attempt = ''
        seconds = round(result['seconds'], 2)
        say('  %s Properties call %d/%d: log backup properties updated for %d %s in %ss%s' % (
            ts(), number, total, len(sendable), label, fmt_cell(seconds), (' (after %d retries)' % retries) if retries else ''))
        for o in sendable:
            row = results[ikey(o['instanceId'])]
            row['callGroup'] = number
            row['propertiesStatus'] = 'Applied'
            row['propertiesSec'] = seconds
            row['propertiesRetries'] = retries
            row['propertiesAt'] = now_text()
            row['propertiesSent'] = config_text(sql_properties_payload(ctx, o))
            ok_ids.add(ikey(o['instanceId']))
    return [o for o in group if ikey(o['instanceId']) in ok_ids]


def read_back_properties(ctx, objects, results):
    """After the updates, read each updated object's log backup configuration again and record it (afterLogConfig). RSC may apply an update
    a little after it accepts it, so an object that does not yet show hasLogConfigFromSla true is reported, not treated as a failure."""
    done = [o for o in objects if results[ikey(o['instanceId'])].get('propertiesStatus') == 'Applied']
    if not done:
        return
    say('%s Reading the log backup configuration of %d updated object(s) again' % (ts(), len(done)))
    load_log_configs(ctx, done, 'logConfigAfter')
    not_yet = []
    for o in done:
        cfg = o.get('logConfigAfter')
        results[ikey(o['instanceId'])]['afterLogConfig'] = config_text(cfg)
        if cfg is None or fmt_cfg(cfg.get('hasLogConfigFromSla')) != 'true':
            not_yet.append(o)
    say('  %d of %d show hasLogConfigFromSla true' % (len(done) - len(not_yet), len(done)), 'yellow' if not_yet else 'green')
    if not_yet:
        say('  Not showing it yet (RSC may still be applying the update, or returned no value): %s%s' % (
            ', '.join('%s/%s' % (o['hostName'], o['instanceName']) for o in not_yet[:10]),
            ' ... and %d more' % (len(not_yet) - 10) if len(not_yet) > 10 else ''), 'yellow')


def run_properties_only_pass(ctx):
    """--apply-sql-properties-only: find the SQL objects of the listed hosts (instances, Availability Groups, FCIs) as the SQL pass does, with
    the log backup configuration RSC shows for each, then update only the objects that need it (hasLogConfigFromSla true, plus copyOnly /
    hostLogRetention when set). An object that already has them is left alone (AlreadySet), --force-sql-properties-update updates every
    object. After the updates the inventory is read once more and each updated object gets its final status (confirm_final_status). No SLA
    is read, assigned or waited for, so objects that already have an SLA are covered. With --sql-lookup auto (the default)
    and BULK_LOOKUP_MIN_HOSTS or more hosts listed, the inventory and the configuration come from bulk listings of the whole cluster
    instead of a query per host. Returns 1 if an update failed or a host was skipped."""
    args = ctx.args
    ctx.workload = 'SQL'
    ctx.inventory_path = ctx.inventory_by_workload.get('SQL')
    ctx.assign_call_number = 0
    ctx.csv_apply_output = '%ssql_properties_apply-%s.csv' % (args.csv_output_prefix, ctx.date_string)
    ctx.assign_log_output = '%ssql_properties_log-%s.txt' % (args.csv_output_prefix, ctx.date_string)

    if args.debug:
        try:
            debug_sql_inventory(ctx)
        except Exception as exc:
            say('DEBUG inventory failed: %s' % exc, 'yellow')

    ctx.bulk_configs = None
    host_objs, _, skipped_hosts = resolve_sql_hosts(ctx)
    covered_hosts = [h for h in host_objs if h.get('coveredByAg') and not h['instances']]
    apply_objects = [group[0] for _, group in group_by([o for h in host_objs for o in h['instances']], lambda o: ikey(o['instanceId']))]

    def skip_rows():
        rows = []
        for x in skipped_hosts:
            row = skip_row(ctx, {'label': ''}, x)
            row['assignMutation'] = ''
            rows.append(row)
        return rows

    if not apply_objects:
        if skipped_hosts:
            say('WARNING: all %d listed host(s) were skipped, so nothing will be updated:' % len(skipped_hosts), 'yellow')
            print_skipped_hosts(skipped_hosts, '  ')
            if args.dry_run:
                dry_run_refresh_rbs(ctx, collect_rbs(host_objs, [], skipped_hosts))
                say('Dry run, nothing changed.')
                return 0
            write_apply_csv(ctx, skip_rows(), APPLY_COLUMNS)
            say('The reason for each host is in the CSV (error column): %s' % ctx.csv_apply_output, 'yellow')
            return 1
        raise Stop('No objects were found to update.')
    no_cluster = [o for o in apply_objects if not o.get('clusterId')]
    if no_cluster:
        sample = ', '.join('%s/%s' % (o['hostName'], o['instanceName']) for o in no_cluster[:3])
        raise Stop('%d object(s) have no cluster ID, so they cannot be batched safely: %s' % (len(no_cluster), sample))

    attach_log_configs(ctx, apply_objects)
    to_update, already_set = plan_property_updates(ctx, apply_objects)
    groups = get_call_groups(to_update, args.apply_mode, effective_batch_size(ctx), args.ag_batch_size)
    actions = {ikey(o['instanceId']): 'Update' for o in to_update}
    actions.update({ikey(o['instanceId']): 'Skip: already set' for o in already_set})

    say('')
    say('Plan', 'cyan')
    say('  Action:                   Update the SQL log backup properties only, no SLA is assigned')
    say('  Source:                   %s' % ('Inventory CSV (%s)' % ctx.inventory_path if ctx.inventory_path else
                                           ('Live RSC lookup, bulk listings' if ctx.bulk_configs is not None else 'Live RSC lookup, one query per host')))
    say('  Properties sent:          %s' % properties_summary(ctx))
    if args.apply_mode == 'Bulk':
        say('  Apply mode:               Bulk (up to %d objects per call, %d for Availability Groups, one kind of object per call)' % (
            effective_batch_size(ctx), args.ag_batch_size))
    else:
        say('  Apply mode:               Single (one call per host)')
    say('')
    print_properties_summary(ctx, host_objs, skipped_hosts, covered_hosts, apply_objects, to_update, already_set, groups)
    if skipped_hosts:
        say('  Skipped, nothing will be updated:', 'yellow')
        print_skipped_hosts(skipped_hosts)
    say('')
    print_table([{'hostName': o['hostName'], 'cluster': o['clusterName'], 'rbsState': o.get('rbsState') or 'unknown', 'object': o['instanceName'],
                  'currentSla': o['currentSla'], 'assignment': o['assignment'], 'action': actions[ikey(o['instanceId'])]} for o in apply_objects],
                ['hostName', 'cluster', 'rbsState', 'object', 'action', 'currentSla', 'assignment'])
    say('Log backup configuration in RSC now, and what is sent (RSC shows -2 and -3 for the frequency and retention while the SLA supplies them):')
    print_log_config_table(ctx, apply_objects, actions)
    for text in property_conflicts(ctx, to_update):
        say('WARNING: %s' % text, 'yellow')
    if to_update:
        say('The log backup properties of %d object(s) will be updated. No SLA is assigned or changed.' % len(to_update), 'yellow')
    else:
        say('Every object already has the properties. Nothing will be updated.', 'green')
    say('')

    if args.dry_run:
        dry_run_refresh_rbs(ctx, collect_rbs(host_objs, [], skipped_hosts))
        say('Dry run, nothing changed.')
        return 0
    if to_update and not args.skip_confirm:
        try:
            answer = input('Continue? Type y or yes (any case) to proceed: ')
        except EOFError:
            answer = ''
        if answer.strip().lower() not in ('y', 'yes'):
            dry_run_refresh_rbs(ctx, collect_rbs(host_objs, [], skipped_hosts))
            say('Cancelled, nothing changed.')
            return 0

    results = {}
    for o in apply_objects:
        already = actions[ikey(o['instanceId'])] != 'Update'
        results[ikey(o['instanceId'])] = {
            'workload': 'SQL', 'host': o['hostName'], 'cluster': o['clusterName'], 'rbsState': o.get('rbsState') or 'unknown',
            'object': o['instanceName'], 'objectId': o['instanceId'], 'agInfo': ag_info_text(o),
            'beforeAssignment': o['assignment'], 'beforeSla': o['currentSla'], 'beforeSlaId': dig(o, 'state', 'effectiveSlaDomain', 'id'),
            'beforePendingSla': dig(o, 'state', 'pendingSla', 'name'), 'targetSla': '', 'assignMutation': '', 'applyMode': args.apply_mode,
            'callGroup': None, 'callSec': None, 'effectiveSec': None, 'status': 'AlreadySet' if already else 'Pending', 'error': '',
            'hostStatus': 'Pending', 'beforeLogConfig': config_text(o.get('logConfig')), 'propertiesSent': '',
            'propertiesStatus': 'AlreadySet' if already else '', 'propertiesSec': None, 'propertiesRetries': None, 'propertiesAt': '',
            'propertiesError': '',
            'afterLogConfig': config_text(o.get('logConfig')) if already else '',
        }
    write_apply_csv(ctx, list(results.values()) + skip_rows(), APPLY_COLUMNS)
    say('CSV created (the configuration of every object before, rewritten with the results at the end): %s' % ctx.csv_apply_output, 'green')

    update_error = None
    try:
        for number, group in enumerate(groups, 1):
            for o in update_group_properties(ctx, group, results, number, len(groups), False):
                results[ikey(o['instanceId'])]['status'] = 'PropertiesApplied'
        confirm_final_status(ctx, to_update, results)
    except Exception as exc:
        update_error = exc
        say('Update stopped: %s' % exc, 'red')
    for row in results.values():
        if row['status'] == 'Pending':
            row['status'] = 'NotAttempted'

    rows = sorted(results.values(), key=lambda r: (str(r['host']).casefold(), str(r['object']).casefold()))
    for _, host_rows in group_by(rows, lambda r: str(r['host']).casefold()):
        ok = [r for r in host_rows if r['status'] in ('PropertiesApplied', 'AlreadySet')]
        unconfirmed = [r for r in host_rows if r['status'] == 'PropertiesUnconfirmed']
        if len(ok) == len(host_rows):
            text = 'PropertiesApplied' if any(r['status'] == 'PropertiesApplied' for r in host_rows) else 'AlreadySet'
        elif len(ok) + len(unconfirmed) == len(host_rows):
            text = 'Partial' if ok else 'Unconfirmed'
        else:
            text = 'Partial' if ok else 'PropertiesFailed'
        for r in host_rows:
            r['hostStatus'] = text
    final_rows = list(rows) + skip_rows()
    for ch in covered_hosts:
        final_rows.append({'workload': 'SQL', 'host': ch['name'], 'hostStatus': 'CoveredByAg', 'rbsState': ch.get('rbsState') or 'unknown',
                           'object': '', 'objectId': '', 'applyMode': args.apply_mode, 'status': 'CoveredByAg',
                           'error': 'its only %s (%s) is updated through another host in this run' % (ch.get('coveredKind') or 'Availability Group(s)', ch['coveredByAg'])})
    write_apply_csv(ctx, final_rows, APPLY_COLUMNS)
    dry_run_refresh_rbs(ctx, collect_rbs(host_objs, [], skipped_hosts))

    say('')
    say('CSV (the configuration before, the update outcome and the configuration after, for every object):', 'green')
    say('  %s' % ctx.csv_apply_output)
    say('')
    say('Results', 'cyan')
    print_table([{'status': name, 'Count': len(group)} for name, group in sorted(group_by(rows, lambda r: r['status']), key=lambda g: g[0].casefold())],
                ['status', 'Count'])
    problem_rows = [r for r in rows if r['status'] in BAD_STATUSES]
    if problem_rows:
        say('Objects that need attention:', 'red')
        print_table(problem_rows, ['host', 'object', 'status', 'error'])
    if skipped_hosts:
        say('WARNING: %d host(s) were skipped, so nothing was updated on them:' % len(skipped_hosts), 'yellow')
        print_skipped_hosts(skipped_hosts, '  ')
    if problem_rows or update_error or skipped_hosts:
        return 1
    return 0


### BULK INVENTORY AND SKIPPING (--apply-sql-properties-only) ###


def effective_batch_size(ctx):
    """--batch-size when it is given, otherwise DEFAULT_BATCH_SIZE (50), for the SLA assignment and the log backup properties alike."""
    args = ctx.args
    return args.batch_size if args.batch_size is not None else DEFAULT_BATCH_SIZE


def resolve_sql_hosts(ctx):
    """The SQL objects of the listed hosts, for the SQL pass of a normal run and for --apply-sql-properties-only alike: from the inventory
    CSV, or live from RSC either in bulk (use_bulk_lookup) or one query per host. Returns (host_objs, pending_hosts, skipped_hosts)."""
    if ctx.inventory_path:
        return resolve_from_inventory(ctx)
    if use_bulk_lookup(ctx):
        return resolve_live_sql_bulk(ctx)
    return resolve_live_sql(ctx)


def attach_log_configs(ctx, objects):
    """Set obj['logConfig'] (the log backup configuration RSC shows now) on each object: from the bulk listings when they were used (an
    object they did not return one for is read by id), otherwise one read by id for every object."""
    if not objects:
        return
    if ctx.bulk_configs is not None:
        for o in objects:
            o['logConfig'] = object_config(o, ctx.bulk_configs)
        missing = [o for o in objects if o['logConfig'] is None]
        if missing:
            say('The listings had no log backup configuration for %d object(s), reading them by id' % len(missing))
            load_log_configs(ctx, missing, 'logConfig')
    else:
        say('Reading the log backup configuration of %d object(s) from RSC' % len(objects))
        load_log_configs(ctx, objects, 'logConfig')


def use_bulk_lookup(ctx):
    """Bulk inventory (every host and AG of the cluster in a few listings) or one query per listed host: bulk when --sql-lookup says so, or
    in auto mode when BULK_LOOKUP_MIN_HOSTS or more hosts are listed (a short list is cheaper per host than listing a whole cluster)."""
    mode = ctx.args.sql_lookup or 'auto'
    if mode == 'bulk':
        return True
    if mode == 'per-host':
        return False
    return len(ctx.host_names) >= BULK_LOOKUP_MIN_HOSTS


def config_of_node(node):
    """The log backup configuration fields of a node that was returned with them, or None when RSC returned none."""
    if not node or node.get('hasLogConfigFromSla') is None:
        return None
    return {key: node[key] for key in LOG_CONFIG_KEYS if node.get(key) is not None}


def fetch_sql_hosts_bulk(ctx):
    """Every SQL host on --cluster-name in one paginated listing (100 per page): its instances with their log backup configuration, and its
    database count. Tries each host type like fetch_sql_hosts and keeps the first that returns hosts."""
    host_filter = [
        {'field': 'IS_RELIC', 'texts': ['false']},
        {'field': 'IS_REPLICATED', 'texts': ['false']},
    ] + ([{'field': 'CLUSTER_ID', 'texts': [ctx.cluster_id]}] if ctx.cluster_id else [])        # no cluster: every cluster (--get-sql-inventory)
    types = [t for t in SQL_HOST_TYPES if t[0] == ctx.sql_host_type] or SQL_HOST_TYPES
    for type_filter, fragment_type, product in types:
        query = Q_SQL_HOSTS_BULK.replace('__HOST_TYPE__', fragment_type).replace('__HOST_STATUS__', SQL_HOST_STATUS_FIELDS[fragment_type])
        variables = {
            'first': PAGE_SIZE,
            'filter': host_filter,
            'instanceFilter': [{'field': 'IS_ARCHIVED', 'texts': ['false']}],
            'databaseFilter': [{'field': 'IS_LOG_SHIPPING_SECONDARY', 'texts': ['false']}, {'field': 'IS_MOUNT', 'texts': ['false']},
                               {'field': 'IS_ARCHIVED', 'texts': ['false']}],
            'typeFilter': [type_filter],
        }
        nodes = [n for n in paginate(ctx, query, variables, 'mssqlTopLevelDescendants') if n and n.get('id')]
        if nodes:
            if ctx.sql_host_type != type_filter:
                ctx.sql_host_type = type_filter
                say('SQL hosts are returned as %s (%s)' % (type_filter, product))
            return nodes
    return []


def get_ags_bulk(ctx):
    """Every Availability Group on --cluster-name in one paginated listing (50 per page). Returns (a list of {'node', 'databases'}, truncated):
    databases are the AG's database nodes with their replicas, and truncated is True when RSC did not return all of an AG's databases in the
    listing (the caller then finds the AGs host by host instead)."""
    variables = {'first': 50, 'filters': [
        {'field': 'IS_RELIC', 'texts': ['false']},
        {'field': 'IS_RBA_ROLE_SECONDARY', 'texts': ['false']},
    ] + ([{'field': 'CLUSTER_UUID', 'texts': [ctx.cluster_id]}] if ctx.cluster_id else [])}
    groups = []
    truncated = False
    for node in paginate(ctx, Q_SQL_AGS_BULK, variables, 'mssqlAvailabilityGroupVirtualGroups'):
        for g in (node or {}).get('groups') or []:
            if not g or not g.get('id') or (ctx.cluster_id and not ieq(dig(g, 'cluster', 'id'), ctx.cluster_id)):
                continue
            child = g.get('logicalChildConnection') or {}
            raw = child.get('nodes') or []
            if dig(child, 'pageInfo', 'hasNextPage') or (child.get('count') is not None and child['count'] > len(raw)):
                truncated = True
            groups.append({'node': g, 'databases': [n for n in raw if n and n.get('name')]})
    return groups, truncated


def add_availability_groups_bulk(ctx, host_objs):
    """The Availability Group check from one listing of every AG instead of a database listing per host and a read per AG. The databases of
    each AG say which hosts hold a replica, so a host's databases in an AG are counted from there, and the rest of the host's databases (its
    database count from the host listing minus those) decide the same rule as add_availability_groups. A host without a database count is
    looked up on its own. If RSC cut an AG's database list short, every AG is found host by host instead."""
    groups, truncated = get_ags_bulk(ctx)
    if truncated:
        say('  RSC returned only part of the databases of an Availability Group in the listing, so the AGs are found host by host instead (slower)', 'yellow')
        return add_availability_groups(ctx, host_objs)
    say('  %d Availability Group(s) on the cluster' % len(groups))
    nodes = {}
    host_ags = {}
    for entry in groups:
        g = entry['node']
        nodes[ikey(g['id'])] = g
        cfg = config_of_node(g)
        if cfg:
            ctx.bulk_configs[ikey(g['id'])] = cfg
        for db in entry['databases']:
            for fid in unique_ordered(ikey(dig(r, 'instance', 'logicalPath')[0].get('fid')) for r in (db.get('replicas') or [])
                                      if r and not r.get('isArchived') and dig(r, 'instance', 'logicalPath')):
                ag = host_ags.setdefault(fid, {}).setdefault(ikey(g['id']), {'id': g['id'], 'name': g.get('name') or g['id'], 'databases': []})
                ag['databases'].append(db['name'])

    verified = []

    def provider(host):
        if host.get('dbCount') is None or not host.get('id'):
            return None
        ags = host_ags.get(ikey(host['id']), {})
        # a host cannot have fewer databases than its AG databases: when the count does not exceed them the two listings do not agree for
        # this host (the AG databases may be counted twice), so it is looked up on its own with the per-host listing
        if ags and host['dbCount'] - sum(len(a['databases']) for a in ags.values()) <= 0:
            verified.append(host['name'])
            return None
        return host['dbCount'], ags, []

    notes = add_availability_groups(ctx, host_objs, provider=provider, ag_nodes=nodes)
    if verified:
        say('  %d host(s) were checked one by one because their database count did not exceed their AG databases: %s%s' % (
            len(verified), ', '.join(verified[:5]), ' ...' if len(verified) > 5 else ''), 'yellow')
    return notes


def debug_compare_ag_detection(ctx, host_objs):
    """--debug with the bulk lookup: for every host the AG check looked at, run the per-host detection too (the database listing of the host) and
    write both side by side to <prefix>sql_debug_bulk_vs_perhost-<timestamp>.csv, with a match column, so a difference between the two
    lookups on this cluster can be seen. Read-only. Never stops the run."""
    path = '%ssql_debug_bulk_vs_perhost-%s.csv' % (ctx.args.csv_output_prefix, ctx.date_string)
    ids = {ikey(h['name']): h.get('id') for h in host_objs}
    rows = []
    for note in ctx.ag_notes:
        host_id = ids.get(ikey(note['host']))
        row = {'host': note['host'], 'bulkRule': note['rule'], 'bulkAgs': note['agNames'], 'bulkAgDatabases': note['agDatabases'],
               'bulkOtherDatabases': note['otherDatabases'], 'perHostRule': '', 'perHostAgs': '', 'perHostAgDatabases': '',
               'perHostOtherDatabases': '', 'match': ''}
        try:
            total, ags, _ = get_host_database_ags(ctx, host_id)
            ag_db = sum(len(a['databases']) for a in ags.values())
            other = total - ag_db
            rule = 'instance' if not ags else ('both' if other > 0 else 'ag')
            row.update({'perHostRule': rule, 'perHostAgs': ', '.join(unique_ordered(a['name'] for a in ags.values())), 'perHostAgDatabases': ag_db,
                        'perHostOtherDatabases': other, 'match': 'yes' if rule == note['rule'] and set(a['name'] for a in ags.values()) ==
                        set(x.strip() for x in (note['agNames'] or '').split(',') if x.strip()) else 'NO'})
        except Exception as exc:
            row['match'] = 'error: %s' % str(exc)[:80]
        rows.append(row)
    try:
        write_csv(path, rows, ['host', 'bulkRule', 'bulkAgs', 'bulkAgDatabases', 'bulkOtherDatabases', 'perHostRule', 'perHostAgs',
                               'perHostAgDatabases', 'perHostOtherDatabases', 'match'])
    except Exception as exc:
        say('DEBUG: could not write %s: %s' % (path, exc), 'yellow')
        return
    differ = sum(1 for r in rows if r['match'] != 'yes')
    say('DEBUG: bulk and per-host AG detection compared for %d host(s), %d differ. File: %s' % (len(rows), differ, path), 'yellow' if differ else 'green')


def bulk_host_object(ctx, node):
    """A host (the dict resolve_live_sql returns) from one node of the bulk host listing, with its instances as objects, or None when the host has
    no instances. The log backup configuration of its instances is kept in ctx.bulk_configs."""
    instance_nodes = [e.get('node') for e in (dig(node, 'instanceDescendantConnection', 'edges') or []) if e and e.get('node')]
    if not instance_nodes:
        return None
    cluster = node.get('cluster') or {}
    rbs = rbs_state_of(node)
    instances = [object_from_node(node['name'], node['id'], cluster.get('id'), cluster.get('name'), n, rbs) for n in instance_nodes]
    for n in instance_nodes:
        cfg = config_of_node(n)
        if n.get('id') and cfg:
            ctx.bulk_configs[ikey(n['id'])] = cfg
    return {'name': node['name'], 'id': node['id'], 'rbsState': rbs, 'instances': instances,
            'dbCount': dig(node, 'databaseDescendantConnection', 'count')}


def resolve_live_sql_bulk(ctx):
    """resolve_live_sql from bulk listings: all SQL hosts of the cluster in one listing, matched to the listed hosts locally (exact name, case
    insensitive, with the same skip reasons), then the FCI listing and the AG listing. The log backup configuration of every instance, FCI
    instance and AG comes with the listings and is kept in ctx.bulk_configs by object id."""
    args = ctx.args
    ctx.bulk_configs = {}
    say('Reading every SQL host on cluster %s in one listing (%d host(s) are listed)' % (args.cluster_name, len(ctx.host_names)))
    started = time.monotonic()
    nodes = fetch_sql_hosts_bulk(ctx)
    say('  %d SQL host(s) on the cluster, read in %ds' % (len(nodes), round(time.monotonic() - started)))
    by_name = {}
    for n in nodes:
        by_name.setdefault(str(n.get('name') or '').casefold(), []).append(n)
    host_objs = []
    skipped = []
    for host_name in ctx.host_names:
        found = by_name.get(host_name.casefold(), [])
        if not found:
            skipped.append({'host': host_name, 'status': 'SkippedNotFound',
                            'reason': "no SQL host with this exact name on cluster '%s'" % args.cluster_name})
            continue
        if len(found) >= 2:
            skipped.append({'host': host_name, 'status': 'SkippedAmbiguous', 'reason': 'more than one SQL host has this exact name'})
            continue
        node = found[0]
        host = bulk_host_object(ctx, node)
        if host is None:
            skipped.append({'host': host_name, 'status': 'SkippedNoInstances', 'rbsState': rbs_state_of(node),
                            'reason': 'SQL host has no SQL instances'})
            continue
        host_objs.append(host)
    if not args.skip_fci_check:
        say('Reading the SQL Failover Cluster Instance (FCI) inventory')
        started = time.monotonic()
        ctx.fci_notes = add_failover_clusters(ctx, host_objs, skipped)
        say('FCI check done in %ds: %d listed host(s) are FCI nodes' % (round(time.monotonic() - started), len(ctx.fci_notes)))
    say('Resolved %d of %d SQL host(s), skipping %d' % (len(host_objs), len(ctx.host_names), len(skipped)), 'yellow' if skipped else None)
    if host_objs and not args.skip_ag_check:
        say('Reading the Availability Groups of the cluster')
        started = time.monotonic()
        ctx.ag_notes = add_availability_groups_bulk(ctx, host_objs)
        say('Availability Group check done in %ds' % round(time.monotonic() - started))
        if args.debug:
            debug_compare_ag_detection(ctx, host_objs)
    return host_objs, [], skipped


def properties_satisfied(ctx, obj, cfg=None, final=False):
    """True when the object's log backup configuration (cfg, by default the one read before the update) already is what the update would
    set: hasLogConfigFromSla true, and every value that is set (copyOnly, hostLogRetention) equal to what RSC shows. A configuration RSC did
    not return, a value that cannot be read (copyOnly of an instance is not shown) and an FCI whose instances differ are not satisfied, so
    those objects are updated. With final=True (confirming an update that was sent) a copyOnly that RSC does not show is taken as fine,
    since it can never be shown for an instance."""
    cfg = obj.get('logConfig') if cfg is None else cfg
    if not cfg or fmt_cfg(cfg.get('hasLogConfigFromSla')) != 'true':
        return False
    values = sql_property_values(ctx, obj)
    if values['hostLogRetention'] is not None and fmt_cfg(cfg.get('hostLogRetention')) != fmt_cfg(values['hostLogRetention']):
        return False
    if values['copyOnly'] is not None:
        if cfg.get('copyOnly') is None:
            return final
        if fmt_cfg(cfg.get('copyOnly')) != fmt_cfg(values['copyOnly']):
            return False
    return True


def refresh_bulk_configs(ctx):
    """The log backup configuration of every instance, AG and FCI instance on the cluster read again from the same bulk listings as the first
    read. Returns object id (lower case) -> configuration, or None when a listing failed."""
    fresh = {}
    old = ctx.bulk_configs
    ctx.bulk_configs = fresh        # get_fci_inventory adds the configuration of the FCI instances to ctx.bulk_configs
    try:
        for node in fetch_sql_hosts_bulk(ctx):
            for edge in (dig(node, 'instanceDescendantConnection', 'edges') or []):
                n = (edge or {}).get('node') or {}
                cfg = config_of_node(n)
                if n.get('id') and cfg:
                    fresh[ikey(n['id'])] = cfg
        groups, _ = get_ags_bulk(ctx)
        for entry in groups:
            cfg = config_of_node(entry['node'])
            if cfg:
                fresh[ikey(entry['node']['id'])] = cfg
        if not ctx.args.skip_fci_check:
            get_fci_inventory(ctx)
        return fresh
    except Exception as exc:
        say('  Could not read the final inventory in bulk (%s), reading the updated objects by id instead' % str(exc)[:160], 'yellow')
        return None
    finally:
        ctx.bulk_configs = old


def confirm_final_status(ctx, objects, results, set_status=True):
    """The last step of a SQL run (--apply-sql-properties-only and the SQL pass of a normal run alike): read the inventory once more (the
    bulk listings when they were used for the first read, otherwise the updated objects by id) and check every object whose update RSC
    accepted. One that now shows the properties is confirmed. One that does not, or that RSC returned no configuration for, gets
    propertiesStatus Unconfirmed: it was accepted and RSC may still apply it, so it is not a failure, but the run exits 1, like a timeout.
    A rerun sends only what is still missing. The configuration read here is the afterLogConfig column. With set_status (the properties-only
    run, which has no SLA) the object's status also becomes PropertiesUnconfirmed. In a normal run the status keeps the SLA outcome.
    Returns the objects that are not showing the properties yet."""
    done = [o for o in objects if results[ikey(o['instanceId'])].get('propertiesStatus') == 'Applied']
    if not done:
        return []
    say('%s Reading the inventory once more to confirm the %d update(s)' % (ts(), len(done)))
    fresh = refresh_bulk_configs(ctx) if ctx.bulk_configs is not None else None
    if fresh is not None:
        for o in done:
            o['logConfigFinal'] = object_config(o, fresh)
        missing = [o for o in done if o['logConfigFinal'] is None]
        if missing:
            load_log_configs(ctx, missing, 'logConfigFinal')
    else:
        load_log_configs(ctx, done, 'logConfigFinal')
    not_yet = []
    for o in done:
        row = results[ikey(o['instanceId'])]
        cfg = o.get('logConfigFinal')
        row['afterLogConfig'] = config_text(cfg)
        if cfg is not None and properties_satisfied(ctx, o, cfg, final=True):
            continue
        text = ('accepted by RSC, but the final inventory returned no configuration for it' if cfg is None else
                'accepted by RSC, but the final inventory does not show it yet. RSC may still apply it, rerun later: only what is still missing is sent')
        row['propertiesStatus'] = 'Unconfirmed'
        row['propertiesError'] = text
        if set_status:
            row['status'] = 'PropertiesUnconfirmed'
            row['error'] = text
        not_yet.append(o)
    say('  %d of %d updated object(s) show the properties in the final inventory' % (len(done) - len(not_yet), len(done)),
        'yellow' if not_yet else 'green')
    if not_yet:
        say('  Not showing them yet: %s%s' % (', '.join('%s/%s' % (o['hostName'], o['instanceName']) for o in not_yet[:10]),
                                              ' ... and %d more' % (len(not_yet) - 10) if len(not_yet) > 10 else ''), 'yellow')
    return not_yet


def print_properties_summary(ctx, host_objs, skipped_hosts, covered_hosts, apply_objects, to_update, already_set, groups):
    """The numbers of the run, printed once the inventory is done: the hosts of the CSV, and for each kind of object how many were found,
    how many already have the properties and how many will be updated, with the API calls that takes."""
    say('Summary', 'cyan')
    say('  Hosts in the CSV:         %d' % (len(ctx.host_names) or len(host_objs) + len(skipped_hosts)))
    say('    Skipped:                %d%s' % (len(skipped_hosts), ' (not found, no instances: listed below)' if skipped_hosts else ''),
        'yellow' if skipped_hosts else None)
    if covered_hosts:
        say('    Covered by an AG or FCI reached through another listed host: %d' % len(covered_hosts))
    say('    With objects:           %d' % (len(host_objs) - len(covered_hosts)))
    calls = {}
    for group in groups:
        for kind in unique_ordered(sql_object_kind(o) for o in group):
            calls[kind] = calls.get(kind, 0) + 1
    names = {'instance': 'SQL instances', 'ag': 'Availability Groups', 'fci': 'FCIs'}
    rows = []
    for kind in KIND_ORDER:
        rows.append({'objects': names[kind], 'found': sum(1 for o in apply_objects if sql_object_kind(o) == kind),
                     'alreadySet': sum(1 for o in already_set if sql_object_kind(o) == kind),
                     'toUpdate': sum(1 for o in to_update if sql_object_kind(o) == kind), 'apiCalls': calls.get(kind, 0)})
    rows.append({'objects': 'Total', 'found': len(apply_objects), 'alreadySet': len(already_set), 'toUpdate': len(to_update), 'apiCalls': sum(calls.values())})
    print_table(rows, ['objects', 'found', 'alreadySet', 'toUpdate', 'apiCalls'])
    if ctx.args.force_sql_properties_update:
        say('  --force-sql-properties-update: every object is updated, so none is skipped as already set.')


def print_sql_assign_summary(ctx, apply_objects, decision_by_id, props_needed, props_already, assign_groups, update_groups, props_on):
    """The SQL pass of a normal run, by kind of object (instances, Availability Groups, FCIs): how many were found, how many are already on
    the SLA or have one pending (skipped), how many get the SLA, and with the log backup properties how many already have them and how many
    are updated, and the API calls each step takes."""
    names = {'instance': 'SQL instances', 'ag': 'Availability Groups', 'fci': 'FCIs'}
    set_ids = set(ikey(o['instanceId']) for o in props_already)
    rows = []
    for kind in KIND_ORDER:
        objs = [o for o in apply_objects if sql_object_kind(o) == kind]
        dec = [decision_by_id[ikey(o['instanceId'])] for o in objs]
        row = {'objects': names[kind], 'found': len(objs), 'onSla': dec.count('AlreadyOnTarget'), 'slaPending': dec.count('SkippedPending'),
               'toAssign': dec.count('Assign')}
        if props_on:
            row['propsAlreadySet'] = sum(1 for o in objs if ikey(o['instanceId']) in set_ids)
            row['propsToUpdate'] = sum(1 for o in objs if ikey(o['instanceId']) in props_needed)
            row['updateCalls'] = sum(1 for g in update_groups if any(sql_object_kind(o) == kind for o in g))
        row['assignCalls'] = sum(1 for g in assign_groups if any(sql_object_kind(o) == kind for o in g))
        rows.append(row)
    total = {'objects': 'Total'}
    for key in rows[0]:
        if key != 'objects':
            total[key] = sum(r[key] for r in rows)
    rows.append(total)
    say('')
    say('  By kind of object:')
    print_table(rows, ['objects', 'found', 'onSla', 'slaPending', 'toAssign'] + (['propsAlreadySet', 'propsToUpdate', 'updateCalls'] if props_on else []) + ['assignCalls'])
    if props_on and ctx.args.force_sql_properties_update:
        say('  --force-sql-properties-update: the properties are sent for every object that is assigned.')


def plan_property_updates(ctx, objects):
    """Split the objects into those to update and those that already have the properties (properties_satisfied). --force-sql-properties-update
    updates every object. The instances of a host are updated through one host call that writes to all of them, so a host is sent when any of
    its listed instances needs it. Returns (to_update, already_set), each in the order of objects."""
    needs = {ikey(o['instanceId']): ctx.args.force_sql_properties_update or not properties_satisfied(ctx, o) for o in objects}
    by_host = {}
    for o in objects:
        if sql_object_kind(o) == 'instance' and o.get('hostId'):
            by_host.setdefault(ikey(o['hostId']), []).append(o)
    for host_objects in by_host.values():
        if any(needs[ikey(o['instanceId'])] for o in host_objects):
            for o in host_objects:
                needs[ikey(o['instanceId'])] = True
    return ([o for o in objects if needs[ikey(o['instanceId'])]], [o for o in objects if not needs[ikey(o['instanceId'])]])


### SQL INVENTORY (--get-sql-inventory) ###

SQL_INVENTORY_COLUMNS = ['cluster', 'host', 'rbsState', 'kind', 'object', 'objectId', 'agInfo', 'slaAssignment', 'effectiveSla', 'pendingSla',
                         'hasLogConfigFromSla', 'hostLogRetention', 'logBackupFrequencyInSeconds', 'logBackupRetentionInHours', 'copyOnly',
                         'needsPropertiesUpdate', 'clusterId', 'hostId']


def sla_filter_match(obj, spec):
    """True when the object's effective SLA is the one --sla-name / --sla-id asked for (NO_ASSIGNMENT: not assigned directly)."""
    state = obj.get('state') or {}
    effective = dig(state, 'effectiveSlaDomain', 'id')
    if spec['type'] == 'protectWithSlaId':
        return ieq(effective, spec['slaId'])
    if spec['type'] == 'doNotProtect':
        return ieq(effective, 'DO_NOT_PROTECT')
    return not ieq(state.get('slaAssignment'), 'Direct')


def read_sql_inventory(ctx, spec=None):
    """Every SQL instance, Availability Group and FCI on --cluster-name (every cluster when it is not given), from the bulk listings, with the
    log backup configuration RSC shows for each. spec (an SLA from resolve_sla_spec) keeps only the objects with that effective SLA. An
    instance is listed whatever its Availability Group, since this is an inventory and not a plan. Returns the objects (dicts as elsewhere)."""
    ctx.bulk_configs = {}
    say('Reading every SQL host%s in one listing' % ((' on cluster %s' % ctx.args.cluster_name) if ctx.cluster_id else ' on every cluster'))
    started = time.monotonic()
    nodes = fetch_sql_hosts_bulk(ctx)
    say('  %d SQL host(s), read in %ds' % (len(nodes), round(time.monotonic() - started)))
    host_objs = []
    skipped = []
    for node in nodes:
        host = bulk_host_object(ctx, node)
        if host is None:
            # no instances of its own: a node of an FCI (its instances are under the cluster), which add_failover_clusters picks up
            skipped.append({'host': node['name'], 'status': 'SkippedNoInstances', 'rbsState': rbs_state_of(node), 'reason': 'SQL host has no SQL instances'})
        else:
            host_objs.append(host)
    instance_objects = [o for h in host_objs for o in h['instances']]        # before the FCI and AG checks replace some of them
    if not ctx.args.skip_fci_check:
        say('Reading the SQL Failover Cluster Instance (FCI) inventory')
        ctx.fci_notes = add_failover_clusters(ctx, host_objs, skipped)
    if host_objs and not ctx.args.skip_ag_check:
        say('Reading the Availability Groups')
        ctx.ag_notes = add_availability_groups_bulk(ctx, host_objs)
    others = [o for h in host_objs for o in h['instances'] if o.get('isAg') or o.get('isFci')]
    objects = [group[0] for _, group in group_by(instance_objects + others, lambda o: ikey(o['instanceId']))]
    attach_log_configs(ctx, objects)
    if spec is not None:
        objects = [o for o in objects if sla_filter_match(o, spec)]
    return objects


def run_get_sql_inventory(ctx):
    """--get-sql-inventory: read-only. Write every SQL object on the cluster (or on every cluster) with its SLA and each log backup setting to
    <prefix>sql_inventory-<timestamp>.csv, narrowed to one cluster by --cluster-name and to one SLA by --sla-name / --sla-id."""
    args = ctx.args
    for attr, flag in (('assign', '--assign'), ('check_apply_csv_status', '--check-apply-csv-status'), ('apply_sql_properties_only', '--apply-sql-properties-only'),
                       ('hosts', '--hosts'), ('host_csv_path', '--host-csv-path'), ('inventory_csv', '--inventory-csv'),
                       ('sql_sla_name', '--sql-sla-name'), ('sql_sla_id', '--sql-sla-id'), ('fileset_sla_name', '--fileset-sla-name'),
                       ('fileset_sla_id', '--fileset-sla-id'), ('fileset_name', '--fileset-name'), ('fileset_template_id', '--fileset-template-id'),
                       ('sql_lookup', '--sql-lookup')):
        if getattr(args, attr):
            die('--get-sql-inventory reads the whole inventory and changes nothing. Narrow it with --cluster-name and --sla-name / --sla-id, it cannot be combined with %s.' % flag)
    if not args.rsc_service_account_json:
        die('--rsc-service-account-json is required.')
    if args.sla_name and args.sla_id:
        die('Specify either --sla-name or --sla-id, not both.')
    ctx.workload = 'SQL'
    ctx.inventory_path = None
    ctx.host_names = []
    ctx.date_string = datetime.now().strftime('%Y-%m-%d_%H%M%S')
    configure_tls(ctx)
    authenticate(ctx)
    ctx.cluster_id = get_cluster_id_by_name(ctx, args.cluster_name) if args.cluster_name else None
    if ctx.cluster_id:
        say("Limiting the inventory to cluster '%s' (%s)" % (args.cluster_name, ctx.cluster_id))
    spec = resolve_sla_spec(ctx, args.sla_name, args.sla_id) if (args.sla_name or args.sla_id) else None
    if spec:
        say("Limiting the inventory to objects whose effective SLA is '%s'" % spec['label'])

    objects = read_sql_inventory(ctx, spec)
    names = {'instance': 'SQL instance', 'ag': 'Availability Group', 'fci': 'FCI'}
    rows = []
    for o in objects:
        cfg = o.get('logConfig') or {}
        rows.append({
            'cluster': o['clusterName'], 'host': o['hostName'], 'rbsState': o.get('rbsState') or 'unknown', 'kind': names[sql_object_kind(o)],
            'object': o['instanceName'], 'objectId': o['instanceId'], 'agInfo': ag_info_text(o), 'slaAssignment': o['assignment'],
            'effectiveSla': o['currentSla'], 'pendingSla': dig(o, 'state', 'pendingSla', 'name') or '',
            'hasLogConfigFromSla': fmt_cfg(cfg.get('hasLogConfigFromSla')), 'hostLogRetention': fmt_cfg(cfg.get('hostLogRetention')),
            'logBackupFrequencyInSeconds': fmt_cfg(cfg.get('logBackupFrequencyInSeconds')),
            'logBackupRetentionInHours': fmt_cfg(cfg.get('logBackupRetentionInHours')), 'copyOnly': fmt_cfg(cfg.get('copyOnly')),
            'needsPropertiesUpdate': 'no' if properties_satisfied(ctx, o) else 'yes', 'clusterId': o['clusterId'], 'hostId': o['hostId'],
        })
    rows.sort(key=lambda r: (str(r['cluster']).casefold(), str(r['host']).casefold(), str(r['kind']), str(r['object']).casefold()))
    path = '%ssql_inventory-%s.csv' % (args.csv_output_prefix, ctx.date_string)
    write_csv(path, rows, SQL_INVENTORY_COLUMNS)

    say('')
    say('Summary', 'cyan')
    summary = []
    for kind in KIND_ORDER:
        objs = [o for o in objects if sql_object_kind(o) == kind]
        summary.append({'objects': names[kind] + 's' if kind != 'fci' else 'FCIs', 'found': len(objs),
                        'logConfigFromSla': sum(1 for o in objs if fmt_cfg((o.get('logConfig') or {}).get('hasLogConfigFromSla')) == 'true'),
                        'notFromSla': sum(1 for o in objs if fmt_cfg((o.get('logConfig') or {}).get('hasLogConfigFromSla')) == 'false'),
                        'unknown': sum(1 for o in objs if not o.get('logConfig')),
                        'needsUpdate': sum(1 for o in objs if not properties_satisfied(ctx, o))})
        summary[-1]['mixed'] = summary[-1]['found'] - summary[-1]['logConfigFromSla'] - summary[-1]['notFromSla'] - summary[-1]['unknown']   # an FCI whose instances differ
    summary.append({'objects': 'Total', 'found': len(objects), 'logConfigFromSla': sum(r['logConfigFromSla'] for r in summary),
                    'notFromSla': sum(r['notFromSla'] for r in summary), 'unknown': sum(r['unknown'] for r in summary),
                    'mixed': sum(r['mixed'] for r in summary), 'needsUpdate': sum(r['needsUpdate'] for r in summary)})
    print_table(summary, ['objects', 'found', 'logConfigFromSla', 'notFromSla', 'mixed', 'unknown', 'needsUpdate'])
    if not ctx.cluster_id:
        by_cluster = [{'cluster': name or '', 'objects': len(group)} for name, group in group_by(sorted(objects, key=lambda o: str(o['clusterName']).casefold()), lambda o: o['clusterName'])]
        print_table(by_cluster, ['cluster', 'objects'])
    if not objects:
        say('No SQL objects were found%s.' % (' with that SLA' if spec else ''), 'yellow')
    say('SQL inventory (%d object(s), nothing was changed) written to:' % len(rows), 'green')
    say('  %s' % os.path.abspath(path), 'green')
    return 0


### HOST CSV ###


def read_host_csv(ctx, path, columns):
    """Read the host name column. Also remembers the file so the executed column can be written back."""
    if not os.path.isfile(path):
        die('CSV file not found: %s' % path)
    fieldnames, rows = read_csv_rows(path)
    if not rows:
        die('CSV file has no rows: %s' % path)
    column = next((c for c in fieldnames if c.casefold() in columns), None)
    if not column:
        die('CSV needs a header column named one of: %s' % ', '.join(columns))
    ctx.host_csv = {'path': os.path.abspath(path), 'fieldnames': fieldnames, 'rows': rows, 'column': column}
    return [r.get(column, '') for r in rows]


def update_host_csv_executed(ctx, executed_by_host, rbs_by_host=None):
    """Write each host's last status and time into this pass's column ('executed_sql' or 'executed_fileset'),
    and its RBS state into the 'rbsState' column. executed_by_host=None writes only rbsState (a dry run).
    The file always gets all three columns. A run only changes the executed column of its own workload, so the
    other keeps the result of its last run. rbsState is overwritten only for hosts whose state this pass read,
    so a pass that cannot find a host keeps the state an earlier pass read. A host never read shows 'unknown'. The file is written to a temporary file and moved into place, and the
    original is kept once as <file>.bak. The rows are kept in memory so the next pass (--assign both)
    builds on the file the first pass already wrote."""
    info = ctx.host_csv
    if not info:
        return
    stamp = datetime.now().strftime('%Y-%m-%d %H:%M')
    columns = list(info['fieldnames'])
    col_names = {}
    for wanted in ('executed_sql', 'executed_fileset'):
        col_names[wanted] = next((c for c in columns if c.casefold() == wanted), wanted)
        if col_names[wanted] not in columns:
            columns.append(col_names[wanted])
    executed_col = col_names[ctx.executed_column()]
    rbs_col = next((c for c in columns if c.casefold() == 'rbsstate'), 'rbsState')
    if rbs_col not in columns:
        columns.append(rbs_col)
    rbs_by_host = rbs_by_host or {}
    out = []
    for row in info['rows']:
        copy = dict(row)
        for name in col_names.values():
            copy.setdefault(name, '')
        copy.setdefault(rbs_col, '')
        host_value = str(row.get(info['column'], '')).strip()
        if executed_by_host is not None and host_value and host_value.lower() in executed_by_host:
            copy[executed_col] = ('%s %s' % (executed_by_host[host_value.lower()], stamp)).strip()
        if host_value and host_value.lower() in rbs_by_host:
            copy[rbs_col] = rbs_by_host[host_value.lower()]
        elif not copy[rbs_col]:
            copy[rbs_col] = 'unknown'
        out.append(copy)
    backup = info['path'] + '.bak'
    tmp = info['path'] + '.tmp'
    try:
        write_csv(tmp, out, columns)
        if not os.path.exists(backup):
            with open(info['path'], 'rb') as src, open(backup, 'wb') as dst:
                dst.write(src.read())
        os.replace(tmp, info['path'])
        info['rows'] = out
        info['fieldnames'] = columns
        say("Updated the '%s' and '%s' columns in: %s" % (rbs_col, executed_col, info['path']) if executed_by_host is not None
            else "Updated the '%s' column in: %s" % (rbs_col, info['path']), 'green')
    except Exception as exc:
        say('Could not update the host CSV (%s): %s' % (info['path'], exc), 'yellow')
        if executed_by_host is not None:
            say('The results are still in the Apply CSV: %s' % ctx.csv_apply_output, 'yellow')
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def set_host_csv_not_run(ctx, reason='stopped before any change'):
    """The pass stopped before any change for a reason that affects every host (for example the fileset template
    does not exist). Record 'Not run: <reason>' for every host in the host CSV."""
    if not ctx.host_csv:
        return
    update_host_csv_executed(ctx, {h.lower(): 'Not run: %s' % reason for h in ctx.host_names})


def write_apply_csv(ctx, rows, columns):
    """Write the Apply CSV through a temporary file. Never raises: a problem writing it must not stop an assignment."""
    tmp = ctx.csv_apply_output + '.tmp'
    try:
        write_csv(tmp, rows, columns)
        os.replace(tmp, ctx.csv_apply_output)
    except Exception as exc:
        say('Could not write the Apply CSV (%s): %s' % (ctx.csv_apply_output, exc), 'yellow')
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


### INVENTORY CSV ###


def parse_collected_at(text):
    match = re.match(r'^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})?$', text.strip())
    if not match:
        raise ValueError('unrecognized timestamp')
    base = match.group(1)
    if match.group(2):
        base += '.' + match.group(2).ljust(6, '0')[:6]
    tz = match.group(3)
    if tz == 'Z':
        parsed = datetime.fromisoformat(base).replace(tzinfo=timezone.utc)
    elif tz:
        parsed = datetime.fromisoformat(base + tz)
    else:
        parsed = datetime.fromisoformat(base)
    return parsed.astimezone(timezone.utc)


def read_inventory_csv(ctx, path, expected_workload):
    fieldnames, rows = read_csv_rows(path)
    if not rows:
        raise Stop('Inventory CSV has no rows: %s' % path)
    for col in INVENTORY_REQUIRED_COLUMNS:
        if col not in fieldnames:
            raise Stop("Inventory CSV is missing the '%s' column. Create it with -getSqlInventory or "
                       "-getFilesetInventory in the PowerShell script: %s" % (col, path))
    workloads = unique_ordered(r['workload'] for r in rows)
    if len(workloads) != 1 or not ieq(workloads[0], expected_workload):
        raise Stop("Inventory CSV is for '%s' but this run is for '%s': %s" % (','.join(workloads), expected_workload, path))
    collected = None
    try:
        collected = parse_collected_at(rows[0]['collectedAt'])
    except Exception:
        say('Could not read the collection time from the inventory CSV, so its age is unknown.', 'yellow')
    if collected:
        age_hours = (datetime.now(timezone.utc) - collected).total_seconds() / 3600
        say('Inventory collected %s (%s hour(s) ago): %s' % (
            collected.astimezone().strftime('%Y-%m-%d %H:%M'), fmt_cell(round(age_hours, 1)), path))
        if age_hours > ctx.args.inventory_max_age_hours:
            say('WARNING: the inventory is older than %d hour(s). Objects added or removed since then are not '
                'reflected. Rerun -getSqlInventory or -getFilesetInventory in the PowerShell script to refresh it.'
                % ctx.args.inventory_max_age_hours, 'yellow')
    return rows


### OBJECT BUILDERS ###


def rbs_state_of(node):
    """RBS connection status of a host node, for example CONNECTED or DISCONNECTED. RSC-P and the fileset host
    query keep it on connectionStatus, RSC keeps it under physicalHostMetadata. 'unknown' when RSC returned none."""
    return (dig(node, 'connectionStatus', 'connectivity')
            or dig(node, 'physicalHostMetadata', 'connectionStatus', 'connectivity') or 'unknown')


def collect_rbs(host_objs, need_template_hosts, skipped_hosts):
    """Host name (lower case) -> RBS state for every host whose state was actually read. Hosts whose state is
    unknown are left out so they never overwrite a state an earlier pass read."""
    out = {}
    for h in list(host_objs) + list(need_template_hosts):
        if h.get('rbsState') and h['rbsState'] != 'unknown':
            out[str(h['name']).lower()] = h['rbsState']
    for x in skipped_hosts:
        if x.get('rbsState') and x['rbsState'] != 'unknown':
            out[str(x['host']).lower()] = x['rbsState']
    return out


def object_from_node(host_name, host_id, cluster_id, cluster_name, node, rbs_state='unknown'):
    return {
        'hostName': host_name, 'hostId': host_id, 'clusterId': cluster_id, 'clusterName': cluster_name,
        'rbsState': rbs_state,
        'instanceName': node.get('name'), 'instanceId': node.get('id'),
        'assignment': node.get('slaAssignment'), 'currentSla': dig(node, 'effectiveSlaDomain', 'name'),
        'state': {
            'id': node.get('id'), 'slaAssignment': node.get('slaAssignment'),
            'effectiveSlaDomain': node.get('effectiveSlaDomain'), 'pendingSla': node.get('pendingSla'),
        },
    }


def object_from_inventory_row(first, row):
    pending = None
    if row.get('pendingSlaId'):
        pending = {'id': row['pendingSlaId'], 'name': row.get('pendingSla')}
    return {
        'hostName': first['host'], 'hostId': first['hostId'], 'clusterId': first['clusterId'],
        'clusterName': first.get('clusterName'), 'rbsState': first.get('rbsState') or 'unknown',
        'instanceName': row.get('objectName'), 'instanceId': row['objectId'],
        'assignment': row.get('slaAssignment'), 'currentSla': row.get('effectiveSla'),
        'state': {
            'id': row['objectId'], 'slaAssignment': row.get('slaAssignment'),
            'effectiveSlaDomain': {'id': row.get('effectiveSlaId'), 'name': row.get('effectiveSla')},
            'pendingSla': pending,
        },
    }


def debug_sql_inventory(ctx):
    """--debug: list every SQL host RSC returns, once with no cluster filter and once with the --cluster-name
    filter, to show what the host lookup can see. Uses the same relic and replicated filters as the real
    lookup but no name filter. Writes everything to files (one CSV per variant, a comparison CSV for the listed
    hosts, and one raw JSON file) and prints only the counts and the file paths. Never stops the run."""
    args = ctx.args
    base_filter = [
        {'field': 'IS_RELIC', 'texts': ['false']},
        {'field': 'IS_REPLICATED', 'texts': ['false']},
    ]
    variants = [
        ('all_clusters', 'No cluster filter', base_filter),
        ('cluster', "Cluster filter '%s' (%s)" % (args.cluster_name, ctx.cluster_id),
         base_filter + [{'field': 'CLUSTER_ID', 'texts': [ctx.cluster_id]}]),
    ]
    columns = ['host', 'hostId', 'cluster', 'clusterId', 'objectType', 'rbsState', 'instanceCount', 'instances']
    say('')
    say('=' * 100)
    say('DEBUG: SQL host inventory from RSC (written to files, not printed)', 'cyan')
    say('=' * 100)
    raw = {}
    rows_by_variant = {}
    for key, label, host_filter in variants:
        say('')
        say(label, 'cyan')
        say('  filter sent: %s' % json.dumps(host_filter))
        try:
            nodes, type_used, attempts, variables = fetch_sql_hosts(ctx, host_filter)
        except Exception as exc:
            say('  query failed: %s' % exc, 'red')
            raw[key] = {'label': label, 'filter': host_filter, 'error': str(exc)}
            continue
        say('  host types tried: %s' % ', '.join('%s=%d' % a for a in attempts))
        raw[key] = {'label': label, 'typeUsed': type_used, 'attempts': attempts, 'variables': variables, 'nodes': nodes}
        rows = []
        for node in nodes:
            cluster = node.get('cluster') or {}
            instances = [e.get('node') or {} for e in (dig(node, 'instanceDescendantConnection', 'edges') or [])]
            rows.append({
                'host': node.get('name'), 'hostId': node.get('id'), 'cluster': cluster.get('name'),
                'clusterId': cluster.get('id'), 'objectType': node.get('objectType'), 'rbsState': rbs_state_of(node),
                'instanceCount': len(instances),
                'instances': ' | '.join('%s (%s)' % (i.get('name'), dig(i, 'effectiveSlaDomain', 'name')) for i in instances),
            })
        rows.sort(key=lambda r: str(r['host']).casefold())
        rows_by_variant[key] = rows
        say('  %d SQL host(s) returned%s' % (len(rows), (' (typeFilter %s)' % type_used) if type_used else ''))
        csv_path = '%ssql_debug_hosts_%s-%s.csv' % (args.csv_output_prefix, key, ctx.date_string)
        try:
            write_csv(csv_path, rows, columns)
            say('  CSV: %s' % csv_path)
        except Exception as exc:
            say('  Could not write %s: %s' % (csv_path, exc), 'yellow')

    if ctx.host_names:
        say('')
        say('Listed hosts versus what RSC returned (details in the CSV)', 'cyan')
        check_rows = []
        for name in ctx.host_names:
            row = {'listedHost': name}
            short = name.casefold().split('.')[0]
            for key, _, _ in variants:
                rows = rows_by_variant.get(key)
                if rows is None:
                    row[key] = 'query failed'
                    continue
                exact = [r for r in rows if ieq(r['host'], name)]
                if exact:
                    row[key] = 'exact match on ' + ', '.join(unique_ordered(str(r['cluster']) for r in exact))
                    continue
                near = [str(r['host']) for r in rows if short and short in str(r['host']).casefold()]
                row[key] = ('similar: ' + ', '.join(near[:3])) if near else 'not returned'
            check_rows.append(row)
        compare_path = '%ssql_debug_listed_hosts-%s.csv' % (args.csv_output_prefix, ctx.date_string)
        try:
            write_csv(compare_path, check_rows, ['listedHost', 'all_clusters', 'cluster'])
            say('  CSV: %s' % compare_path)
        except Exception as exc:
            say('  Could not write %s: %s' % (compare_path, exc), 'yellow')
        for key, label, _ in variants:
            found = sum(1 for r in check_rows if str(r[key]).startswith('exact match'))
            say('  %d of %d listed host(s) returned with: %s' % (found, len(check_rows), label))

    raw_path = '%ssql_debug_raw-%s.json' % (args.csv_output_prefix, ctx.date_string)
    try:
        with open(raw_path, 'w', encoding='utf-8') as handle:
            json.dump(raw, handle, indent=2)
        say('Raw responses (exact filters sent and the full reply): %s' % raw_path)
    except Exception as exc:
        say('Could not write %s: %s' % (raw_path, exc), 'yellow')
    say('Debug files are in: %s' % os.path.abspath(os.path.dirname(args.csv_output_prefix) or '.'), 'green')
    say('=' * 100)
    say('')


### HOST RESOLUTION ###


def resolve_from_inventory(ctx):
    """Build host_objs and pending_hosts from the inventory CSV, without querying RSC for hosts or objects.
    A listed host that cannot be used (not in the inventory, appears twice, no SQL instances, no usable template)
    is skipped and returned in the skipped list as {'host', 'status', 'reason'}. A host in the inventory that has
    no fileset from the template is returned in pending_hosts so the template is applied before the SLA."""
    args = ctx.args
    rows_all = read_inventory_csv(ctx, ctx.inventory_path, ctx.workload)
    host_rows = [r for r in rows_all if r['rowType'].casefold() in ('host', 'instance', 'fileset')]
    inv_hosts_all = [group for _, group in group_by(host_rows, lambda r: r['hostId'])]

    # Only hosts on the --cluster-name cluster are used
    inv_hosts = [g for g in inv_hosts_all if ieq(g[0]['clusterId'], ctx.cluster_id)]
    other_cluster = [g for g in inv_hosts_all if not ieq(g[0]['clusterId'], ctx.cluster_id)]
    if other_cluster:
        say("The inventory has %d host(s) on other clusters, which are not used because --cluster-name is '%s'."
            % (len(other_cluster), args.cluster_name), 'yellow')

    skipped = []
    wanted = []
    if ctx.host_names:
        for host_name in ctx.host_names:
            match = [g for g in inv_hosts if ieq(g[0]['host'], host_name)]
            if not match:
                if any(ieq(g[0]['host'], host_name) for g in other_cluster):
                    reason = "in the inventory on another cluster, not '%s'" % args.cluster_name
                else:
                    reason = 'not in the inventory CSV'
                skipped.append({'host': host_name, 'status': 'NotInInventory', 'reason': reason})
            elif len(match) > 1:
                skipped.append({'host': host_name, 'status': 'SkippedAmbiguous',
                                'reason': 'appears more than once in the inventory with different host IDs, rerun the inventory'})
            else:
                wanted.append(match[0])
    else:
        wanted = inv_hosts

    host_objs = []

    if ctx.workload == 'SQL':
        for group in wanted:
            first = group[0]
            inst_rows = [r for r in group if ieq(r['rowType'], 'Instance')]
            if not inst_rows:
                skipped.append({'host': first['host'], 'status': 'SkippedNoInstances', 'rbsState': first.get('rbsState') or 'unknown',
                                'reason': 'SQL host has no SQL instances in the inventory'})
                continue
            instances = [object_from_inventory_row(first, r) for r in inst_rows]
            host_objs.append({'name': first['host'], 'id': first['hostId'], 'rbsState': first.get('rbsState') or 'unknown', 'instances': instances})
    else:
        template_rows = [r for r in rows_all if ieq(r['rowType'], 'Template')]
        if args.fileset_template_id:
            match = [r for r in template_rows if ieq(r['templateId'], args.fileset_template_id)]
            if not match:
                set_host_csv_not_run(ctx, "fileset template ID '%s' is not in the inventory" % args.fileset_template_id)
                raise Stop("Fileset template ID '%s' is not in the inventory. Rerun -getFilesetInventory in the PowerShell script." % args.fileset_template_id)
            ctx.fileset_name = match[0]['templateName']
        else:
            match = [r for r in template_rows if ieq(r['templateName'], ctx.fileset_name)]
            if not match:
                set_host_csv_not_run(ctx, "fileset template '%s' is not in the inventory" % ctx.fileset_name)
                raise Stop("Fileset template '%s' is not in the inventory. Check the name or rerun -getFilesetInventory in the PowerShell script." % ctx.fileset_name)
        for group in wanted:
            first = group[0]
            host_template = [r for r in match if ieq(r['clusterId'], first['clusterId'])]
            if len(host_template) != 1:
                skipped.append({'host': first['host'], 'status': 'SkippedNoTemplate', 'rbsState': first.get('rbsState') or 'unknown',
                                'reason': "expected 1 fileset template '%s' on cluster '%s', found %d" % (
                                    ctx.fileset_name, first.get('clusterName'), len(host_template))})
                continue
            tid = host_template[0]['templateId']
            fs_rows = [r for r in group if ieq(r['rowType'], 'Fileset') and ieq(r['templateId'], tid)]
            instances = [object_from_inventory_row(first, r) for r in fs_rows]
            host_objs.append({
                'name': first['host'], 'id': first['hostId'], 'clusterId': first['clusterId'], 'rbsState': first.get('rbsState') or 'unknown',
                'clusterName': first.get('clusterName'), 'templateId': tid, 'instances': instances,
            })

    if skipped:
        say('Skipping %d host(s) that cannot be used from the inventory (reasons below and in the CSVs)' % len(skipped), 'yellow')
    pending_hosts = []
    if ctx.workload == 'Fileset':
        pending_hosts = [h for h in host_objs if not h['instances']]
    return host_objs, pending_hosts, skipped


def resolve_live_sql(ctx):
    say('Resolving %d SQL host(s)' % len(ctx.host_names))
    host_objs = []
    skipped = []
    for host_name in ctx.host_names:
        found = [n for n in get_sql_host_instances(ctx, host_name) if ieq(n.get('name'), host_name)]
        if not found:
            skipped.append({'host': host_name, 'status': 'SkippedNotFound',
                            'reason': "no SQL host with this exact name on cluster '%s'" % ctx.args.cluster_name})
            continue
        if len(found) >= 2:
            skipped.append({'host': host_name, 'status': 'SkippedAmbiguous',
                            'reason': 'more than one SQL host has this exact name'})
            continue
        node = found[0]
        instance_nodes = [e.get('node') for e in (dig(node, 'instanceDescendantConnection', 'edges') or [])]
        if not instance_nodes:
            skipped.append({'host': host_name, 'status': 'SkippedNoInstances', 'rbsState': rbs_state_of(node),
                            'reason': 'SQL host has no SQL instances'})
            continue
        cluster = node.get('cluster') or {}
        rbs = rbs_state_of(node)
        instances = [object_from_node(node['name'], node['id'], cluster.get('id'), cluster.get('name'), n, rbs)
                     for n in instance_nodes]
        host_objs.append({'name': node['name'], 'id': node['id'], 'rbsState': rbs, 'instances': instances})
    if not ctx.args.skip_fci_check:
        say('Reading the SQL Failover Cluster Instance (FCI) inventory')
        started = time.monotonic()
        ctx.fci_notes = add_failover_clusters(ctx, host_objs, skipped)
        say('FCI check done in %ds: %d listed host(s) are FCI nodes' % (round(time.monotonic() - started), len(ctx.fci_notes)))
    say('Resolved %d of %d SQL host(s), skipping %d' % (len(host_objs), len(ctx.host_names), len(skipped)),
        'yellow' if skipped else None)
    if host_objs and not ctx.args.skip_ag_check:
        say('Checking the databases of %d SQL host(s) for Availability Groups' % len(host_objs))
        started = time.monotonic()
        ctx.ag_notes = add_availability_groups(ctx, host_objs)
        say('Availability Group check done in %ds' % round(time.monotonic() - started))
    return host_objs, [], skipped


def resolve_live_fileset(ctx):
    args = ctx.args
    if args.fileset_template_id:
        say("Resolving fileset template ID '%s'" % args.fileset_template_id)
        try:
            tmpl = get_template_by_id(ctx, args.fileset_template_id)
        except Exception as exc:
            set_host_csv_not_run(ctx, 'could not look up fileset template ID %s' % args.fileset_template_id)
            raise Stop('Could not look up fileset template ID %s: %s' % (args.fileset_template_id, exc))
        if not tmpl:
            set_host_csv_not_run(ctx, 'no fileset template found with ID %s' % args.fileset_template_id)
            raise Stop('No fileset template found with ID: %s' % args.fileset_template_id)
        templates = [tmpl]
        ctx.fileset_name = tmpl['name']
    else:
        say("Resolving fileset template '%s'" % ctx.fileset_name)
        templates = [t for t in get_templates_by_name(ctx, ctx.fileset_name, args.host_root)
                     if ieq(t.get('name'), ctx.fileset_name)]
        if not templates:
            searched = "%s on cluster '%s'" % (args.host_root, args.cluster_name)
            other_root = 'WINDOWS_HOST_ROOT' if args.host_root == 'LINUX_HOST_ROOT' else 'LINUX_HOST_ROOT'
            hint = ''
            try:
                elsewhere = [t for t in get_templates_by_name(ctx, ctx.fileset_name, other_root)
                             if ieq(t.get('name'), ctx.fileset_name)]
                if elsewhere:
                    where = ', '.join(unique_ordered(dig(t, 'cluster', 'name') for t in elsewhere))
                    hint = ' A template with that name exists under %s (cluster: %s). Use --host-root %s.' % (
                        other_root, where, other_root)
            except Exception:
                pass
            set_host_csv_not_run(ctx, "no fileset template named '%s' under %s" % (ctx.fileset_name, searched))
            raise Stop("No fileset template found with exact name '%s' under %s.%s" % (ctx.fileset_name, searched, hint))

    say('Resolving %d host(s)' % len(ctx.host_names))
    host_objs = []
    skipped = []
    for host_name in ctx.host_names:
        found = [h for h in get_filesets_for_host(ctx, host_name) if ieq(h.get('name'), host_name)]
        if not found:
            skipped.append({'host': host_name, 'status': 'SkippedNotFound',
                            'reason': "no host with this exact name under %s on cluster '%s'" % (args.host_root, args.cluster_name)})
            continue
        if len(found) >= 2:
            skipped.append({'host': host_name, 'status': 'SkippedAmbiguous', 'reason': 'more than one host has this exact name'})
            continue
        host = found[0]
        cluster = host.get('cluster') or {}
        host_template = [t for t in templates if ieq(dig(t, 'cluster', 'id'), cluster.get('id'))]
        if len(host_template) != 1:
            skipped.append({'host': host_name, 'status': 'SkippedNoTemplate', 'rbsState': rbs_state_of(host),
                            'reason': "expected 1 fileset template '%s' on cluster '%s', found %d" % (
                                ctx.fileset_name, cluster.get('name'), len(host_template))})
            continue
        children = [e.get('node') for e in (dig(host, 'physicalChildConnection', 'edges') or [])]
        matching = [c for c in children if ieq(dig(c, 'filesetTemplate', 'id'), host_template[0]['id'])]
        rbs = rbs_state_of(host)
        instances = [object_from_node(host['name'], host['id'], cluster.get('id'), cluster.get('name'), n, rbs)
                     for n in matching]
        host_objs.append({
            'name': host['name'], 'id': host['id'], 'clusterId': cluster.get('id'), 'rbsState': rbs,
            'clusterName': cluster.get('name'), 'templateId': host_template[0]['id'], 'instances': instances,
        })
    say('Resolved %d of %d host(s), skipping %d' % (len(host_objs), len(ctx.host_names), len(skipped)),
        'yellow' if skipped else None)
    pending_hosts = [h for h in host_objs if not h['instances']]
    return host_objs, pending_hosts, skipped


### TEMPLATE APPLICATION ###


def apply_templates(ctx, need_template_hosts, apply_objects, spec):
    """Apply the fileset template to hosts that do not have it, and add the new filesets to apply_objects.
    Default: the fileset IDs returned by the template call are used as they are. With --recheck-fileset-ids
    each host is looked up again. Returns (template_rows, unverified)."""
    args = ctx.args
    template_rows = []
    unverified = False
    say("Applying fileset template '%s' to %d host(s) on cluster '%s'" % (
        ctx.fileset_name, len(need_template_hosts), args.cluster_name), 'cyan')

    def failed_row(host_name, error):
        return {
            'workload': ctx.workload, 'assignMutation': args.assign_mutation, 'applyMode': args.apply_mode,
            'host': host_name, 'object': ctx.fileset_name, 'objectId': '',
            'beforeAssignment': '', 'beforeSla': '', 'targetSla': spec['label'],
            'callGroup': None, 'callSec': None, 'effectiveSec': None,
            'status': 'TemplateFailed', 'error': error,
        }

    for cluster_id, hosts in group_by(need_template_hosts, lambda h: h['clusterId']):
        definitions = [{'hostId': h['id'], 'templateId': h['templateId']} for h in hosts]
        template_error = ''
        created_ids = []
        try:
            create_result = new_filesets_on_cluster(ctx, cluster_id, definitions)
            created = dig(create_result['data'], 'bulkCreateFilesets', 'data') or []
            created_ids = [i for i in (dig(c, 'filesetSummary', 'slaAssignable', 'id') for c in created) if i]
            say('  Applied to %d host(s) in %ss, %d fileset ID(s) returned' % (
                len(hosts), fmt_cell(round(create_result['seconds'], 2)), len(created_ids)))
        except Exception as exc:
            template_error = str(exc)
            say('  FAILED to apply the template to %d host(s): %s' % (len(hosts), template_error), 'red')

        if template_error:
            for h in hosts:
                template_rows.append(failed_row(h['name'], template_error))
            continue

        if args.recheck_fileset_ids:
            for h in hosts:
                found = [x for x in get_filesets_for_host(ctx, h['name']) if ieq(x.get('id'), h['id'])]
                children = []
                if len(found) == 1:
                    children = [e.get('node') for e in (dig(found[0], 'physicalChildConnection', 'edges') or [])]
                new_objs = [object_from_node(h['name'], h['id'], h['clusterId'], h['clusterName'], c, rbs_state_of(found[0]) if len(found) == 1 else h.get('rbsState') or 'unknown')
                            for c in children if ieq(dig(c, 'filesetTemplate', 'id'), h['templateId'])]
                if not new_objs:
                    template_rows.append(failed_row(h['name'], 'The fileset was not found on the host after applying the template'))
                else:
                    apply_objects.extend(new_objs)
        else:
            # The response does not say which host each ID belongs to, so a host is shown only when exactly
            # one host was in the call. A new fileset has no SLA and nothing pending.
            single_host = hosts[0] if len(hosts) == 1 else None
            if len(created_ids) != len(hosts):
                unverified = True
                say('  WARNING: %d host(s) were sent but %d fileset ID(s) came back. Use --recheck-fileset-ids '
                    'to confirm each host.' % (len(hosts), len(created_ids)), 'yellow')
            for oid in created_ids:
                host_label = single_host['name'] if single_host else '(new on %s)' % hosts[0]['clusterName']
                apply_objects.append({
                    'hostName': host_label,
                    'rbsState': single_host.get('rbsState') or 'unknown' if single_host else 'unknown',
                    'hostId': single_host['id'] if single_host else 'new-%s' % cluster_id,
                    'clusterId': cluster_id, 'clusterName': hosts[0]['clusterName'],
                    'instanceName': ctx.fileset_name, 'instanceId': oid,
                    'assignment': 'Unassigned', 'currentSla': '',
                    'state': {'id': oid, 'slaAssignment': 'Unassigned',
                              'effectiveSlaDomain': {'id': '', 'name': ''}, 'pendingSla': None},
                })
    return template_rows, unverified


### HOST STATUS ###


def classify(rows, bad_statuses):
    """Host status from its object rows. Failed objects (bad_statuses) are failures. A Timeout is not: RSC accepted
    the call and the script only stopped waiting, so a host with only Timeout objects is Unconfirmed, not Failed.
    Returns (status, ok, bad, skip) where bad holds the failed and the unconfirmed rows, so the detail lists both."""
    ok = [r for r in rows if r['status'] in OK_STATUSES]
    failed = [r for r in rows if r['status'] in bad_statuses and r['status'] != 'Timeout']
    unconfirmed = [r for r in rows if r['status'] == 'Timeout']
    skip = [r for r in rows if r['status'] == 'SkippedPending']
    if not failed and not unconfirmed and not skip:
        status = 'Assigned'
    elif ok:
        status = 'Partial'
    elif failed:
        status = 'Failed' if not unconfirmed else 'Partial'
    elif unconfirmed:
        status = 'Unconfirmed'
    else:
        status = 'Skipped'
    return status, ok, failed + unconfirmed, skip


def skip_row(ctx, spec, skip):
    """Apply CSV row for a skipped host: no object, the skip status, and the reason in the error column."""
    return {
        'workload': ctx.workload, 'host': skip['host'], 'hostStatus': skip['status'], 'rbsState': skip.get('rbsState', 'unknown'),
        'object': '', 'objectId': '',
        'targetSla': spec['label'], 'assignMutation': ctx.args.assign_mutation, 'applyMode': ctx.args.apply_mode,
        'status': skip['status'], 'error': skip['reason'],
    }


def print_skipped_hosts(skipped_hosts, indent='    '):
    """Print the skipped hosts grouped by why they were skipped. The reason for each host is in the CSVs."""
    for status, group in group_by(skipped_hosts, lambda x: x['status']):
        say('%s%s (%d): %s' % (indent, SKIP_HOST_LABELS.get(status, status), len(group), ', '.join(x['host'] for x in group)), 'yellow')


def build_host_log_rows(ctx, apply_rows, need_template_hosts, skipped_hosts, unverified):
    rows_in_run = list(apply_rows)
    host_groups = group_by(rows_in_run, lambda r: ('' if r['host'] is None else str(r['host'])).casefold())
    new_on_groups = [g for g in host_groups if g[1][0]['host'].casefold().startswith('(new on ')]
    host_groups = [g for g in host_groups if not g[1][0]['host'].casefold().startswith('(new on ')]
    template_host_names = set(h['name'].casefold() for h in need_template_hosts)

    host_log_rows = []
    for _, rows_for_host in sorted(host_groups, key=lambda g: g[0]):
        name = rows_for_host[0]['host']
        status, ok, bad, skip = classify(rows_for_host, BAD_STATUSES)
        template_applied = (name.casefold() in template_host_names
                            and not any(r['status'] == 'TemplateFailed' for r in rows_for_host))
        host_log_rows.append({
            'workload': ctx.workload, 'host': name, 'status': status, 'templateApplied': template_applied,
            'objects': len(rows_for_host),
            'slaAssigned': sum(1 for r in rows_for_host if r['status'] in ('Applied', 'Submitted')),
            'alreadyOnTarget': sum(1 for r in rows_for_host if r['status'] == 'AlreadyOnTarget'),
            'skippedPending': len(skip), 'notAssigned': len(bad),
            'detail': '; '.join('%s: %s' % (r['object'], r['status']) for r in bad + skip),
        })

    if new_on_groups:
        shared_rows = [r for _, rows in new_on_groups for r in rows]
        shared_status, _, shared_bad, shared_skip = classify(shared_rows, ('CallFailed', 'Timeout', 'NotAttempted'))
        have_row = set(h['host'].lower() for h in host_log_rows)
        failed_template_hosts = set(str(r['host']).lower() for r in apply_rows if r['status'] == 'TemplateFailed')
        if unverified:
            detail = 'unverified: fewer fileset IDs came back than hosts were sent, rerun with --recheck-fileset-ids to confirm this host'
        else:
            detail = 'new filesets on the cluster, shared result (not tied to this host)'
        for nh in need_template_hosts:
            if nh['name'].lower() in have_row or nh['name'].lower() in failed_template_hosts:
                continue
            host_log_rows.append({
                'workload': ctx.workload, 'host': nh['name'], 'status': shared_status, 'templateApplied': True,
                'objects': len(shared_rows),
                'slaAssigned': sum(1 for r in shared_rows if r['status'] in ('Applied', 'Submitted')),
                'alreadyOnTarget': sum(1 for r in shared_rows if r['status'] == 'AlreadyOnTarget'),
                'skippedPending': len(shared_skip), 'notAssigned': len(shared_bad), 'detail': detail,
            })

    for skip in skipped_hosts:
        host_log_rows.append({
            'workload': ctx.workload, 'host': skip['host'], 'status': skip['status'], 'templateApplied': False,
            'objects': 0, 'slaAssigned': 0, 'alreadyOnTarget': 0, 'skippedPending': 0, 'notAssigned': 0,
            'detail': skip['reason'],
        })
    return host_log_rows


def executed_text(row):
    status = row['status']
    if status == 'Assigned':
        if row['templateApplied'] and row['detail'].casefold().startswith('unverified:'):
            return 'TemplateApplied+Assigned (unverified, fewer fileset IDs than hosts, use --recheck-fileset-ids)'
        if row['templateApplied']:
            return 'TemplateApplied+Assigned'
        if row['objects'] > 0 and row['alreadyOnTarget'] == row['objects']:
            return 'AlreadyOnTarget'
        return 'Assigned'
    if status == 'Partial':
        return 'Partial: %d of %d objects, %s' % (row['slaAssigned'] + row['alreadyOnTarget'], row['objects'], row['detail'])
    if status == 'Failed':
        return 'Failed: %s' % row['detail']
    if status == 'Unconfirmed':
        return 'Unconfirmed: accepted by RSC, not seen effective before the timeout, check later (%s)' % row['detail']
    if status == 'Skipped':
        return 'Skipped: pending SLA, %s' % row['detail']
    if status in SKIP_HOST_LABELS:
        return 'Skipped: %s' % row['detail']
    if status == 'CoveredByAg':
        return 'CoveredByAg: %s' % row['detail']
    return str(status)


### CHECK AN APPLY CSV ###

CHECK_COLUMNS = ['currentPendingSLA', 'currentEffectiveSLA', 'checkResult']


def check_result(row, state):
    """Compare an object's current SLA with the target SLA recorded in its Apply CSV row."""
    if state is None:
        return 'Not found'
    if dig(state, 'pendingSla', 'name') or dig(state, 'pendingSla', 'id'):
        return 'Pending'
    target = str(row.get('targetSla') or '').strip()
    if not target:
        return 'Checked'
    eff_id = dig(state, 'effectiveSlaDomain', 'id')
    eff_name = dig(state, 'effectiveSlaDomain', 'name')
    if ieq(target, 'NO_ASSIGNMENT'):
        on_target = not ieq(state.get('slaAssignment'), 'Direct')
    elif ieq(target, 'DO_NOT_PROTECT'):
        on_target = ieq(eff_id, 'DO_NOT_PROTECT')
    else:
        on_target = ieq(eff_name, target) or ieq(eff_id, target)
    return 'Effective on target' if on_target else 'Different SLA'


def run_check_apply_csv_status(ctx):
    """--check-apply-csv-status: read the objects in an Apply CSV, look up their current SLA in RSC, and write
    <name>_checked.csv with currentPendingSLA, currentEffectiveSLA and checkResult added. Read-only in RSC."""
    args = ctx.args
    path = args.check_apply_csv_status
    for attr, flag in (('assign', '--assign'), ('hosts', '--hosts'), ('host_csv_path', '--host-csv-path'),
                       ('inventory_csv', '--inventory-csv'), ('sla_name', '--sla-name'), ('sla_id', '--sla-id'),
                       ('sql_sla_name', '--sql-sla-name'), ('sql_sla_id', '--sql-sla-id'),
                       ('fileset_sla_name', '--fileset-sla-name'), ('fileset_sla_id', '--fileset-sla-id'),
                       ('fileset_name', '--fileset-name'), ('fileset_template_id', '--fileset-template-id'),
                       ('apply_sql_properties_only', '--apply-sql-properties-only'), ('get_sql_inventory', '--get-sql-inventory')):
        if getattr(args, attr):
            die('--check-apply-csv-status only reads an Apply CSV and checks it, so it cannot be combined with %s.' % flag)
    if not args.rsc_service_account_json:
        die('--rsc-service-account-json is required.')
    if not os.path.isfile(path):
        die('Apply CSV not found: %s' % path)
    base, ext = os.path.splitext(path)
    if base.endswith('_checked'):
        die('That file is already a checked file. Give the original Apply CSV: %s' % path)
    out_path = '%s_checked%s' % (base, ext or '.csv')

    fieldnames, rows = read_csv_rows(path)
    if not rows or 'objectId' not in fieldnames:
        die("Not an Apply CSV (it needs an 'objectId' column and at least one row): %s" % path)

    object_ids = unique_ordered(r['objectId'].strip() for r in rows if r.get('objectId', '').strip())
    say('Apply CSV: %s (%d row(s), %d object(s) to look up)' % (path, len(rows), len(object_ids)))

    configure_tls(ctx)
    authenticate(ctx)

    states = {}
    failed = {}
    for start in range(0, len(object_ids), POLL_CHUNK):
        chunk = object_ids[start:start + POLL_CHUNK]
        try:
            for state in get_sla_states(ctx, chunk):
                states[ikey(state.get('id'))] = state
        except Exception as exc:
            for object_id in chunk:
                failed[ikey(object_id)] = str(exc)
            say('  Lookup failed for %d object(s): %s' % (len(chunk), exc), 'yellow')

    columns = list(fieldnames) + [c for c in CHECK_COLUMNS if c not in fieldnames]
    out_rows = []
    for row in rows:
        new = dict(row)
        object_id = row.get('objectId', '').strip()
        if not object_id:
            new.update({'currentPendingSLA': '', 'currentEffectiveSLA': '', 'checkResult': ''})
        elif ikey(object_id) in failed:
            new.update({'currentPendingSLA': '', 'currentEffectiveSLA': '', 'checkResult': 'Lookup failed'})
        else:
            state = states.get(ikey(object_id))
            new['currentPendingSLA'] = dig(state, 'pendingSla', 'name') or '' if state else ''
            new['currentEffectiveSLA'] = dig(state, 'effectiveSlaDomain', 'name') or '' if state else ''
            new['checkResult'] = check_result(row, state)
        out_rows.append(new)

    tmp = out_path + '.tmp'
    try:
        write_csv(tmp, out_rows, columns)
        os.replace(tmp, out_path)
    except Exception as exc:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
        die('Could not write %s: %s' % (out_path, exc))

    say('')
    say('Checked at %s' % datetime.now().strftime('%Y-%m-%d %H:%M:%S'), 'cyan')
    counts = [{'checkResult': name, 'Count': len(group)}
              for name, group in sorted(group_by([r for r in out_rows if r['checkResult']], lambda r: r['checkResult']),
                                        key=lambda g: g[0].casefold())]
    print_table(counts, ['checkResult', 'Count'])
    no_object = sum(1 for r in out_rows if not r.get('objectId', '').strip())
    if no_object:
        say('%d row(s) have no object (skipped hosts) and are left blank.' % no_object)
    say('Checked CSV (the same file is overwritten on each check): %s' % out_path, 'green')
    return 1 if failed else 0


### ARGUMENTS ###


def ci_choice(options):
    def convert(value):
        for option in options:
            if option.casefold() == value.casefold():
                return option
        raise argparse.ArgumentTypeError('invalid choice: %r (choose from %s)' % (value, ', '.join(options)))
    return convert


def print_usage_summary():
    say('')
    say('set_sla_sql_fileset.py', 'cyan')
    say('Assign an SLA in RSC to SQL instances, to filesets, or to both, on a list of hosts.')
    say('Python port of the Apply path of Set-SLA-SQL-Fileset.ps1. Hosts come from a CSV or a host list.')
    say('')
    say('--assign is required: sqlOnly, filesetOnly or both', 'cyan')
    say('  sqlOnly:      python3 set_sla_sql_fileset.py --rsc-service-account-json ./rsc-sa.json --assign sqlOnly --host-csv-path ./hosts.csv --sla-name Gold --cluster-name cluster01')
    say('  filesetOnly:  python3 set_sla_sql_fileset.py --rsc-service-account-json ./rsc-sa.json --assign filesetOnly --host-csv-path ./hosts.csv --fileset-name Temp --sla-name Gold --cluster-name cluster01')
    say('  both:         python3 set_sla_sql_fileset.py --rsc-service-account-json ./rsc-sa.json --assign both --host-csv-path ./hosts.csv --fileset-name Temp --sql-sla-name MSSQL_Gold --fileset-sla-name WIN_Gold --cluster-name cluster01')
    say('  SLA:          --sla-name is for every workload. With both, use --sql-sla-name and --fileset-sla-name (or the -id versions).')
    say('  both = two independent passes on the same host list, SQL first and then filesets. Each has its own plan,')
    say('  its own confirmation, and its own Apply CSV. A failure in one pass does not stop the other.')
    say('')
    say('FILESETS', 'cyan')
    say('  --fileset-name (or --fileset-template-id) must already exist. Hosts without it get it applied first.')
    say('')
    say('SQL INVENTORY', 'cyan')
    say('  python3 set_sla_sql_fileset.py --rsc-service-account-json ./rsc-sa.json --get-sql-inventory [--cluster-name cluster01] [--sla-name Gold]')
    say('  Read-only: every SQL instance, AG and FCI with its SLA and each log backup setting, in sql_inventory-<time>.csv (its path is printed at the end).')
    say('')
    say('SQL LOG BACKUP PROPERTIES', 'cyan')
    say('  Before the SLA is assigned to SQL objects, hasLogConfigFromSla true is sent for them (copyOnly and hostLogRetention only when you set')
    say('  them: --sql-copy-only, --sql-host-log-retention, or copyOnly / hostLogRetention columns in the host CSV). The log backup configuration')
    say('  RSC shows is read before and after, and is in the Apply CSV. Turn it off with --skip-sql-properties-update.')
    say('  Objects that already have an SLA: python3 set_sla_sql_fileset.py --rsc-service-account-json ./rsc-sa.json --apply-sql-properties-only --host-csv-path ./hosts.csv --cluster-name cluster01')
    say('  It skips objects that already have the properties (--force-sql-properties-update sends them anyway; a normal run skips them too and still assigns the SLA) and, with 20 or more hosts')
    say('  listed, reads the inventory in bulk (one listing of the cluster) instead of one query per host. Default batch: 50 objects per call.')
    say('  A properties call that fails with a server error (after a success RSC rejects calls for about 2 to 2.5 minutes) is sent again after 30')
    say('  seconds, up to 7 times (--properties-retries, --properties-retry-wait-sec). Each retry prints the retry number and how many are left.')
    say('')
    say('FROM AN INVENTORY', 'cyan')
    say('  Add --inventory-csv <file> (written by the PowerShell script, -getSqlInventory / -getFilesetInventory).')
    say('  With --assign both give two files, one SQL and one fileset.')
    say('')
    say('FILES', 'cyan')
    say('  Creates:    sql_sla_apply-<time>.csv, fileset_sla_apply-<time>.csv   starting SLA of every object, then its outcome and host status')
    say('              sql_sla_assign_log-<time>.txt, fileset_sla_assign_log-<time>.txt   from --assign-log: every SLA assignment call')
    say("  Updates:    your --host-csv-path file, in place: 'executed_sql' and 'executed_fileset' get each host's last status")
    say("              and time for that workload (a run changes only its own column), and 'rbsState' gets its RBS connection")
    say("              state. The original is kept once as <file>.bak.")
    say('  New files go in the current folder, or where --csv-output-prefix points.')
    say('')
    say('CHECK A RUN LATER', 'cyan')
    say('  python3 set_sla_sql_fileset.py --rsc-service-account-json ./rsc-sa.json --check-apply-csv-status ./rubrik_sql_sla_apply-<time>.csv')
    say('  Writes rubrik_sql_sla_apply-<time>_checked.csv with currentPendingSLA, currentEffectiveSLA and checkResult. Read-only.')
    say('')
    say('ALL RUNS', 'cyan')
    say('  --cluster-name is required: every lookup and every assignment call is on that one cluster.')
    say('  Add --dry-run to preview: it changes no SLA and writes no Apply CSV (it refreshes the host CSV rbsState column).')
    say('  Apply changes real SLAs and never reverts them.')
    say('  You are asked to confirm (y or yes, any case) before anything changes. Add --skip-confirm to skip that.')
    say('  --hosts (a list on the command line) can replace the CSV. Then no host CSV is updated.')
    say('  A host that cannot be used is skipped, not fatal: the rest are applied. Each skip and its reason is in the plan, the')
    say('  Apply CSV (error column) and the host CSV, and the exit code is 1 if any host was skipped.')
    say('  Hosts not found? Add --debug: it writes the SQL hosts RSC returns, with and without the cluster filter, to files.')
    say('  TLS certificate verification is off by default (self-signed certificates work). Add --verify-ssl to verify.')
    say("  Run 'python3 set_sla_sql_fileset.py --help' for every option.")
    say('')


def build_parser():
    parser = argparse.ArgumentParser(
        description='Assign an SLA Domain to the SQL instances or filesets on a list of hosts in RSC. '
                    'Python port of the Apply path of Set-SLA-SQL-Fileset.ps1.',
        epilog='IMPORTANT: this changes real SLA assignments and never reverts them. Run with --dry-run first.',
        allow_abbrev=False)
    parser.add_argument('--rsc-service-account-json', help='Path to the RSC Service Account JSON (client_id, client_secret, access_token_uri). Required.')
    parser.add_argument('--cluster-name', help='Exact name of the one cluster to work on. Required. Every lookup and every assignment call is on this cluster.')
    parser.add_argument('--assign', type=ci_choice(ASSIGN_CHOICES), help='What to assign: sqlOnly (SQL instances), filesetOnly (filesets of --fileset-name) or both (SQL pass, then fileset pass, on the same host list). Required, except with --check-apply-csv-status and --apply-sql-properties-only.')
    parser.add_argument('--check-apply-csv-status', metavar='APPLY_CSV', help='Read-only. Look up the current SLA of every object in an Apply CSV and write <name>_checked.csv next to it with currentPendingSLA, currentEffectiveSLA and checkResult columns added (an existing _checked file is overwritten). Needs only --rsc-service-account-json. Use it after a cancelled run, or to see where a run got to.')
    parser.add_argument('--hosts', nargs='+', metavar='HOST', help='Host names (exact match, case-insensitive). Space or comma separated. Used for SQL and for filesets. The CSV wins if both are given.')
    parser.add_argument('--host-csv-path', help='Host CSV with a hostname, host, name or sqlhost column. Updated in place with executed_sql and executed_fileset (the last status and time for each host in that workload) and rbsState (the host RBS connection state). The original is kept once as <file>.bak.')
    parser.add_argument('--fileset-name', help='Name of the existing fileset template (exact match). Hosts without it get it applied. Never created or changed.')
    parser.add_argument('--fileset-template-id', help='ID of the existing fileset template, instead of --fileset-name.')
    parser.add_argument('--host-root', type=ci_choice(['WINDOWS_HOST_ROOT', 'LINUX_HOST_ROOT']), default='WINDOWS_HOST_ROOT', help='Host type for fileset hosts and templates. Default: WINDOWS_HOST_ROOT')
    parser.add_argument('--sla-name', help='SLA Domain name to assign (exact match). Can also be DO_NOT_PROTECT or NO_ASSIGNMENT. Use this or --sla-id. With --assign both it is used for both passes unless --sql-sla-* or --fileset-sla-* is given. SQL and filesets usually need different SLAs, so with both use the workload-specific options.')
    parser.add_argument('--sla-id', help='SLA Domain ID to assign. Use this or --sla-name.')
    parser.add_argument('--sql-sla-name', help='SLA Domain name for the SQL pass only. Overrides --sla-name / --sla-id for SQL. Same values as --sla-name.')
    parser.add_argument('--sql-sla-id', help='SLA Domain ID for the SQL pass only. Overrides --sla-name / --sla-id for SQL.')
    parser.add_argument('--fileset-sla-name', help='SLA Domain name for the fileset pass only. Overrides --sla-name / --sla-id for filesets. Same values as --sla-name.')
    parser.add_argument('--fileset-sla-id', help='SLA Domain ID for the fileset pass only. Overrides --sla-name / --sla-id for filesets.')
    parser.add_argument('--assign-mutation', type=ci_choice(['AssignSla', 'AssignSlasForSnappableHierarchies']), default='AssignSla', help='GraphQL mutation used to assign the SLA. Default: AssignSla')
    parser.add_argument('--apply-mode', type=ci_choice(['Bulk', 'Single']), default='Bulk', help='Bulk sends up to --batch-size objects per call, Single sends one call per host. Default: Bulk')
    parser.add_argument('--batch-size', type=int, default=None, help='Maximum objects per call with --apply-mode Bulk. A call holds one kind of object (SQL instances, Availability Groups, FCIs, or filesets) on one cluster. Default: 50')
    parser.add_argument('--ag-batch-size', type=int, default=50, help='Maximum Availability Groups per call with --apply-mode Bulk (SQL only). Default: 50, the same as --batch-size. An AG call took 90 to 160 seconds whether it held 1 AG or 18, so a big batch costs no extra time. Lower it if calls time out (the script waits up to 300 seconds for a call).')
    parser.add_argument('--assign-log', action='store_true', help='Write the details of every assignment call, and for SQL every log backup properties call, to <prefix><workload>_sla_assign_log-<timestamp>.txt (<prefix>sql_properties_log-<timestamp>.txt with --apply-sql-properties-only)')
    parser.add_argument('--skip-polling', '--no-wait', dest='skip_polling', action='store_true', help='Submit the assignments and exit without polling. The state is recorded as Submitted.')
    parser.add_argument('--recheck-fileset-ids', action='store_true', help='Fileset hosts: after applying the template, look each host up again instead of using the returned fileset IDs.')
    parser.add_argument('--inventory-csv', nargs='+', metavar='CSV', help='Inventory CSV from the PowerShell script (-getSqlInventory / -getFilesetInventory). Host, cluster, template and object IDs and SLA state come from it instead of RSC. With --assign both give two files, one SQL and one fileset (matched by the workload in each file).')
    parser.add_argument('--inventory-max-age-hours', type=int, default=24, help='With --inventory-csv, warn if the file is older than this. Default: 24')
    parser.add_argument('--poll-interval-sec', type=int, default=30, help='Seconds between polls. Default: 30')
    parser.add_argument('--timeout-sec', type=int, default=3600, help='Maximum seconds to wait for all objects to show the SLA, counted per pass. Default: 3600 (60 minutes). An object not confirmed by then is recorded as Timeout, which does not mean the assignment failed.')
    parser.add_argument('--csv-output-prefix', default='./rubrik_', help='Location and prefix for output files. The report name and timestamp are appended. The directory must exist. Default: ./rubrik_')
    parser.add_argument('--verify-ssl', action='store_true', help='Verify the TLS certificate. Off by default, so self-signed certificates work. With verification off the token and every API call could be intercepted, so add this on a network you do not trust.')
    parser.add_argument('--skip-fci-check', action='store_true', help='SQL only: do not read the SQL Failover Cluster Instance (FCI) inventory. By default one read finds the FCIs on --cluster-name, and a listed host that is a node of an FCI gets the SLA on the FCI (once, however many of its nodes are listed). Use this to assign instances only, as before: a node of an FCI is then skipped again as having no SQL instances. A node of an FCI is not checked for Availability Groups (an AG is not expected under an FCI). Not used with --inventory-csv, which has no FCI rows.')
    parser.add_argument('--skip-ag-check', action='store_true', help='SQL only: do not look for Availability Groups. By default the databases of every SQL host are checked, and a database in an AG gets the SLA on the AG (not on the instance). Use this to assign instances only, as before. A node of an FCI is not checked (an AG is not expected under an FCI). Not used with --inventory-csv, which has no AG rows.')
    parser.add_argument('--debug', action='store_true', help='SQL pass only: before resolving hosts, get every SQL host RSC returns with no cluster filter and with the --cluster-name filter, compare with the listed hosts, and write the results to sql_debug_*.csv and sql_debug_raw-*.json (nothing is listed on screen). Read-only.')
    parser.add_argument('--dry-run', action='store_true', help='Show the plan and exit without changing any SLA. No Apply CSV is written. The host CSV (--host-csv-path) rbsState column is refreshed, since the run reads each host state.')
    parser.add_argument('--apply-sql-properties-only', action='store_true', help='SQL only: update the log backup properties (hasLogConfigFromSla true, plus --sql-copy-only / --sql-host-log-retention and the host CSV copyOnly / hostLogRetention columns when set) of the listed instances, Availability Groups and FCIs, and nothing else. An object that already has them is skipped (--force-sql-properties-update sends it anyway). No SLA is read, assigned or waited for, so it also covers objects that already have an SLA. Needs no --assign and no SLA option.')
    parser.add_argument('--skip-sql-properties-update', action='store_true', help='SQL only: do not update the log backup properties before the SLA is assigned (by default hasLogConfigFromSla true is sent first, for the objects being assigned).')
    parser.add_argument('--sql-copy-only', type=ci_choice(['true', 'false']), metavar='true|false', help='SQL log backup properties: send copyOnly true or false for every object. Left out of the update when not given. A copyOnly cell in the host CSV overrides it for that host.')
    parser.add_argument('--sql-host-log-retention', type=int, metavar='SECONDS', help='SQL log backup properties: send hostLogRetention for every object, in seconds (how long RSC waits before it deletes log files from the host, not the retention of the log backups): a positive number, -1 (delete log files immediately) or -2 (keep all log files). Left out of the update when not given. A hostLogRetention cell in the host CSV overrides it for that host.')
    parser.add_argument('--force-sql-properties-update', action='store_true', help='Update the log backup properties of every object, including those whose log backup configuration already is what the update would set. By default those are left alone and shown as AlreadySet (with an SLA assignment they are still assigned the SLA). Applies to the SQL pass of a normal run and to --apply-sql-properties-only.')
    parser.add_argument('--sql-lookup', type=ci_choice(['auto', 'bulk', 'per-host']), help='How the SQL inventory is read, for the SQL pass of a normal run and for --apply-sql-properties-only. bulk lists every SQL host, Availability Group and FCI of the cluster once and matches your hosts locally (with the log backup configuration, no query per host). per-host queries each listed host. auto (the default) uses bulk when %d or more hosts are listed.' % BULK_LOOKUP_MIN_HOSTS)
    parser.add_argument('--properties-retries', type=int, default=DEFAULT_PROPERTIES_RETRIES, help='SQL log backup properties: how many times a call that fails with a server error (HTTP 5xx, or GraphQL code 5xx such as "An unexpected internal error occurred") is sent again. After a successful call RSC rejected the next calls for about 2 to 2.5 minutes, each after 30 seconds, and a rejected call changes nothing. Default: %d (about %d minutes with the wait and the 30 seconds a rejected call takes). 0 turns it off.' % (DEFAULT_PROPERTIES_RETRIES, DEFAULT_PROPERTIES_RETRIES))
    parser.add_argument('--properties-retry-wait-sec', type=int, default=DEFAULT_PROPERTIES_RETRY_WAIT, help='SQL log backup properties: seconds to wait before a failed call is sent again. Default: %d' % DEFAULT_PROPERTIES_RETRY_WAIT)
    parser.add_argument('--get-sql-inventory', action='store_true', help='Read-only: write every SQL instance, Availability Group and FCI with its SLA and each log backup setting (hasLogConfigFromSla, hostLogRetention, log backup frequency and retention, copyOnly) to <prefix>sql_inventory-<timestamp>.csv, and print where the file is. Reads the whole inventory in bulk. --cluster-name narrows it to one cluster (otherwise every cluster), --sla-name / --sla-id to the objects with that effective SLA. Needs no host list and no --assign.')
    parser.add_argument('--skip-confirm', action='store_true', help='Skip the confirmation prompt (y or yes).')
    return parser


def validate_and_collect_hosts(ctx):
    """Validate the arguments and build the shared host list. Sets ctx.workloads, ctx.host_names and
    ctx.inventory_by_workload."""
    args = ctx.args
    if not args.rsc_service_account_json:
        die('--rsc-service-account-json is required.')
    if args.inventory_max_age_hours < 1:
        die('--inventory-max-age-hours must be 1 or greater.')
    if args.batch_size is not None and args.batch_size < 1:
        die('--batch-size must be 1 or greater.')
    if args.ag_batch_size < 1:
        die('--ag-batch-size must be 1 or greater.')
    if args.properties_retries < 0 or args.properties_retry_wait_sec < 0:
        die('--properties-retries and --properties-retry-wait-sec must be 0 or greater.')
    if not args.cluster_name:
        die('Runs need --cluster-name. Every lookup, and every assignment call, is on that one cluster.')
    if args.poll_interval_sec < 1:
        die('--poll-interval-sec must be 1 or greater.')

    # --assign chooses the workloads, in the order the passes run
    if args.apply_sql_properties_only:
        if args.assign:
            die('--apply-sql-properties-only only updates the log backup properties. Do not give --assign with it.')
        if args.skip_sql_properties_update:
            die('--apply-sql-properties-only and --skip-sql-properties-update cannot be combined.')
        for flag, used in (('--sla-name', args.sla_name), ('--sla-id', args.sla_id), ('--sql-sla-name', args.sql_sla_name),
                           ('--sql-sla-id', args.sql_sla_id), ('--fileset-sla-name', args.fileset_sla_name), ('--fileset-sla-id', args.fileset_sla_id),
                           ('--fileset-name', args.fileset_name), ('--fileset-template-id', args.fileset_template_id)):
            if used:
                die('%s does not apply with --apply-sql-properties-only, which assigns no SLA.' % flag)
        ctx.workloads = ['SQL']
        if args.sql_lookup and args.inventory_csv:
            die('--sql-lookup does not apply with --inventory-csv, which reads no live inventory.')
    else:
        ctx.workloads = {'sqlonly': ['SQL'], 'filesetonly': ['Fileset'], 'both': ['SQL', 'Fileset']}[args.assign.lower()]
        if args.sql_lookup and ('SQL' not in ctx.workloads or args.inventory_csv):
            die('--sql-lookup only applies to a SQL pass that reads the live inventory (not --assign filesetOnly, not --inventory-csv).')
        if args.force_sql_properties_update and ('SQL' not in ctx.workloads or args.skip_sql_properties_update):
            die('--force-sql-properties-update only applies to a SQL pass that updates the log backup properties.')
    if args.sql_copy_only or args.sql_host_log_retention is not None:
        if 'SQL' not in ctx.workloads:
            die('--sql-copy-only and --sql-host-log-retention only apply to the SQL pass (--assign sqlOnly or both).')
        if args.skip_sql_properties_update:
            die('--sql-copy-only and --sql-host-log-retention have no effect with --skip-sql-properties-update.')
        if args.sql_host_log_retention is not None:
            try:
                parse_host_log_retention(args.sql_host_log_retention)
            except ValueError as exc:
                die('--sql-host-log-retention: %s' % exc)

    # The SLA for each workload: its own option, otherwise the shared --sla-name / --sla-id
    def pick_sla(prefix, label, shared_only_ok):
        own_name = getattr(args, '%s_sla_name' % prefix)
        own_id = getattr(args, '%s_sla_id' % prefix)
        if own_name and own_id:
            die('Specify either --%s-sla-name or --%s-sla-id, not both.' % (prefix, prefix))
        if own_name or own_id:
            return own_name, own_id
        if args.sla_name and args.sla_id:
            die('Specify either --sla-name or --sla-id, not both.')
        if args.sla_name or args.sla_id:
            return args.sla_name, args.sla_id
        die('Provide the %s SLA with --%s-sla-name or --%s-sla-id%s.' % (
            label, prefix, prefix, ' (or --sla-name / --sla-id for every workload)' if shared_only_ok else ''))

    ctx.sla_by_workload = {}
    for workload in ([] if args.apply_sql_properties_only else ctx.workloads):
        prefix = 'sql' if workload == 'SQL' else 'fileset'
        ctx.sla_by_workload[workload] = pick_sla(prefix, 'SQL' if workload == 'SQL' else 'fileset', True)
    # A workload-specific SLA for a workload this run does not cover would be silently ignored, so refuse it
    for prefix, label, workload in (('sql', 'SQL', 'SQL'), ('fileset', 'fileset', 'Fileset')):
        if workload not in ctx.workloads and (getattr(args, '%s_sla_name' % prefix) or getattr(args, '%s_sla_id' % prefix)):
            die('--%s-sla-name / --%s-sla-id only apply when --assign includes %s (--assign %s).' % (
                prefix, prefix, label, args.assign))

    # Fileset-only options are rejected for sqlOnly so they are never silently ignored
    if 'Fileset' not in ctx.workloads:
        for flag, used in (('--fileset-name', args.fileset_name), ('--fileset-template-id', args.fileset_template_id),
                           ('--recheck-fileset-ids', args.recheck_fileset_ids)):
            if used:
                die('%s only applies with --assign filesetOnly or both.' % flag)
        if args.host_root != 'WINDOWS_HOST_ROOT':
            die('--host-root only applies with --assign filesetOnly or both.')
    else:
        if not args.fileset_name and not args.fileset_template_id:
            die('Provide the fileset template with --fileset-name or --fileset-template-id.')
        if args.fileset_name and args.fileset_template_id:
            die('Specify either --fileset-name or --fileset-template-id, not both.')

    # Inventory CSVs: one per workload, matched by the workload column in each file
    for path in args.inventory_csv or []:
        if not os.path.isfile(path):
            die('Inventory CSV not found: %s' % path)
    if args.inventory_csv:
        for path in args.inventory_csv:
            _, peek_rows = read_csv_rows(path)
            if not peek_rows or not peek_rows[0].get('workload'):
                die("Inventory CSV has no rows or no 'workload' column: %s" % path)
            workload = 'SQL' if ieq(peek_rows[0]['workload'], 'SQL') else 'Fileset'
            if workload not in ctx.workloads:
                die("Inventory CSV %s is for %s, which this run does not use (%s)." % (
                    path, workload, '--apply-sql-properties-only' if args.apply_sql_properties_only else '--assign %s' % args.assign))
            if workload in ctx.inventory_by_workload:
                die('Two %s inventory CSVs were given. Give at most one per workload.' % workload)
            ctx.inventory_by_workload[workload] = path
        missing = [w for w in ctx.workloads if w not in ctx.inventory_by_workload]
        if missing and len(ctx.workloads) > 1:
            die('--inventory-csv with --assign both needs one file for each workload. Missing: %s.' % ', '.join(missing))

    hosts = split_names(args.hosts)
    if args.host_csv_path:
        if hosts:
            say('Both --hosts and --host-csv-path were given. Using the hosts in the CSV and ignoring --hosts.', 'yellow')
        names = read_host_csv(ctx, args.host_csv_path, HOST_COLUMNS)
    else:
        names = hosts
    ctx.host_names = unique_ordered([str(n).strip() for n in names if str(n).strip()])
    if not ctx.host_names and not args.inventory_csv:
        die('Provide hosts with --hosts and/or --host-csv-path.')


### MAIN ###


def configure_tls(ctx):
    """TLS certificate verification is off unless --verify-ssl is given."""
    if ctx.args.verify_ssl:
        ctx.verify = True
    else:
        ctx.verify = False
        requests.packages.urllib3.disable_warnings(requests.packages.urllib3.exceptions.InsecureRequestWarning)
        say('Note: TLS certificate verification is off (add --verify-ssl to turn it on).', 'yellow')


def run(ctx):
    """Shared setup, then one pass per workload (SQL first, then Fileset for --assign both).
    Each pass is independent: a failure in one does not stop the next. Returns 1 if any pass had a problem."""
    args = ctx.args
    validate_and_collect_hosts(ctx)
    read_host_properties(ctx)
    ctx.date_string = datetime.now().strftime('%Y-%m-%d_%H%M%S')

    configure_tls(ctx)

    authenticate(ctx)

    # Resolve --cluster-name once. Template and host lookups then filter by this cluster ID.
    ctx.cluster_id = get_cluster_id_by_name(ctx, args.cluster_name)
    say("Limiting lookups to cluster '%s' (%s)" % (args.cluster_name, ctx.cluster_id))

    if args.apply_sql_properties_only:
        return run_properties_only_pass(ctx)

    # Resolve every SLA before any pass runs, so a wrong SLA name stops the run before anything changes.
    # Workloads that share the same SLA are looked up once.
    specs = {}
    cache = {}
    for workload in ctx.workloads:
        name, sla_id = ctx.sla_by_workload[workload]
        key = (name, sla_id)
        if key not in cache:
            try:
                cache[key] = resolve_sla_spec(ctx, name, sla_id)
            except Stop as exc:
                raise Stop('%s SLA: %s' % (workload, exc))
        specs[workload] = cache[key]

    exit_code = 0
    for workload in ctx.workloads:
        if len(ctx.workloads) > 1:
            say('')
            say('=' * 100)
            say('Pass %d of %d: %s' % (ctx.workloads.index(workload) + 1, len(ctx.workloads), workload), 'cyan')
            say('=' * 100)
        try:
            code = run_pass(ctx, workload, specs[workload])
        except Stop as exc:
            say('ERROR (%s pass): %s' % (workload, exc), 'red')
            code = 1
        except KeyboardInterrupt:
            raise
        except Exception as exc:
            say('ERROR (%s pass): %s' % (workload, exc), 'red')
            code = 1
        if code:
            exit_code = 1
    if len(ctx.workloads) > 1:
        say('')
        say('Both passes finished. Exit code %d (1 means a pass had a problem, see the pass above).' % exit_code)
    return exit_code


def print_plan_counts(ctx, host_objs, need_template_hosts, skipped_hosts, apply_objects, todo_objects, on_target_count, pending_count):
    """The counts of the plan, as a reconciliation from the hosts submitted down to what will be assigned. The hosts that are
    skipped are listed by name under the plan, with the reason for each. The lines that count objects (SQL instances or
    filesets, not hosts) say so, since a host can have more than one."""
    fileset = ctx.workload == 'Fileset'
    skipped = len(skipped_hosts)
    remaining = len(host_objs) + len(need_template_hosts)
    # Hosts listed by the user. With an inventory CSV and no host list every host of the inventory is used, so there is no
    # list to count and the hosts found (usable plus skipped) are shown instead.
    if ctx.host_names:
        submitted = len(ctx.host_names)
        submitted_label = 'Total hosts submitted'
    else:
        submitted = remaining + skipped
        submitted_label = 'Total hosts (inventory)'
    if skipped:
        by_reason = ', '.join('%s %d' % (SKIP_HOST_LABELS.get(st, st), len(g)) for st, g in group_by(skipped_hosts, lambda x: x['status']))
        skipped_text = '%d (%s), listed below' % (skipped, by_reason)
    else:
        skipped_text = '0'
    # What will be assigned: the existing objects that need it, and, for filesets, the one new fileset per host that still
    # needs the template applied (it gets the SLA right after it is created)
    to_assign = len(todo_objects) + len(need_template_hosts)
    say('  %-25s %d' % (submitted_label + ':', submitted))
    say('  %-25s %s' % ('Skipped hosts:', skipped_text), 'yellow' if skipped else None)
    say('  %-25s %d' % ('Remaining hosts:', remaining))
    if fileset and need_template_hosts:
        cluster_count = len(unique_ordered(h['clusterId'] for h in need_template_hosts))
        say('  %-25s %d already have the fileset template applied, %d need it applied first (%d bulkCreateFilesets call(s))' % (
            '  of which:', len(host_objs), len(need_template_hosts), cluster_count))
    obj = 'filesets' if fileset else 'instances'
    say('  %-25s %d %s' % ('Already on the SLA:', on_target_count, obj + ' (effective SLA is already the target)'))
    say('  %-25s %d %s' % ('SLA already pending:', pending_count, obj + (' (skipped, an assignment is already in flight)' if pending_count else '')),
        'yellow' if pending_count else None)
    say('  %-25s %d %s' % ('To assign the SLA to:', to_assign, obj + (' (%d existing, %d new from the template)' % (len(todo_objects), len(need_template_hosts))
                                                                         if fileset and need_template_hosts else '')))


def dry_run_refresh_rbs(ctx, rbs_by_host):
    """A dry run or a cancelled run changes no SLA, but it did read each host's RBS state, so the host CSV's
    rbsState column is refreshed. The executed columns are not touched."""
    if ctx.host_csv:
        update_host_csv_executed(ctx, None, rbs_by_host)


def run_pass(ctx, workload, target_spec):
    """Resolve, plan, confirm, assign and report for one workload."""
    args = ctx.args
    ctx.workload = workload
    ctx.inventory_path = ctx.inventory_by_workload.get(workload)
    ctx.fileset_name = args.fileset_name
    ctx.assign_call_number = 0
    workload_prefix = workload.lower()
    ctx.csv_apply_output = '%s%s_sla_apply-%s.csv' % (args.csv_output_prefix, workload_prefix, ctx.date_string)
    ctx.assign_log_output = '%s%s_sla_assign_log-%s.txt' % (args.csv_output_prefix, workload_prefix, ctx.date_string)

    if args.debug and workload == 'SQL':
        try:
            debug_sql_inventory(ctx)
        except Exception as exc:
            say('DEBUG inventory failed: %s' % exc, 'yellow')

    ctx.bulk_configs = None
    if ctx.workload == 'SQL':
        host_objs, pending_hosts, skipped_hosts = resolve_sql_hosts(ctx)
    elif ctx.inventory_path:
        host_objs, pending_hosts, skipped_hosts = resolve_from_inventory(ctx)
    else:
        host_objs, pending_hosts, skipped_hosts = resolve_live_fileset(ctx)

    # Fileset hosts that do not have the template yet get it applied after confirmation
    need_template_hosts = []
    if ctx.workload == 'Fileset':
        need_template_hosts = list(pending_hosts)
        host_objs = [h for h in host_objs if h['instances']]
    for nh in need_template_hosts:
        say("Host %s does not have fileset template '%s'. It will be applied." % (nh['name'], ctx.fileset_name), 'yellow')
    covered_hosts = [h for h in host_objs if h.get('coveredByAg') and not h['instances']]
    apply_objects = [o for h in host_objs for o in h['instances']]

    if not apply_objects and not need_template_hosts:
        if skipped_hosts:
            # Every listed host was skipped: nothing to assign. Record the skips in the Apply CSV and the host CSV
            say('WARNING: all %d listed host(s) were skipped, so nothing will be assigned:' % len(skipped_hosts), 'yellow')
            print_skipped_hosts(skipped_hosts, '  ')
            if args.dry_run:
                dry_run_refresh_rbs(ctx, collect_rbs(host_objs, need_template_hosts, skipped_hosts))
                say('Dry run, no SLA changes made.')
                return 0
            write_apply_csv(ctx, [skip_row(ctx, target_spec, x) for x in skipped_hosts], APPLY_COLUMNS)
            if ctx.host_csv:
                update_host_csv_executed(ctx, {x['host'].lower(): 'Skipped: %s' % x['reason'] for x in skipped_hosts}, collect_rbs(host_objs, need_template_hosts, skipped_hosts))
            say('The reason for each host is in the Apply CSV (error column): %s' % ctx.csv_apply_output, 'yellow')
            return 1
        raise Stop('No objects were found to assign the SLA to.')

    # Every object already carries its current SLA state from the lookup, so there is no separate read
    if not apply_objects:
        say('No existing objects: every host needs the template applied first, and the new filesets are read after that')
    decision_by_id = {ikey(o['instanceId']): get_sla_decision(o.get('state'), target_spec) for o in apply_objects}
    missing_state = [o for o in apply_objects if o.get('state') is None]
    if missing_state:
        say('No SLA state for %d object(s), they will be assigned.' % len(missing_state), 'yellow')
    todo_objects = [o for o in apply_objects if decision_by_id[ikey(o['instanceId'])] == 'Assign']
    on_target_count = sum(1 for v in decision_by_id.values() if v == 'AlreadyOnTarget')
    pending_count = sum(1 for v in decision_by_id.values() if v == 'SkippedPending')
    call_count = len(get_call_groups(todo_objects, args.apply_mode, effective_batch_size(ctx), args.ag_batch_size))
    # SQL log backup properties are updated only for the objects that will be assigned, so an object skipped above is not touched
    props_on = ctx.workload == 'SQL' and not args.skip_sql_properties_update
    props_to_send, props_already = [], []
    if props_on and todo_objects:
        attach_log_configs(ctx, todo_objects)
        # an object that already shows the properties is not updated (it is still assigned), --force-sql-properties-update updates all
        props_to_send, props_already = plan_property_updates(ctx, todo_objects)
    props_needed = set(ikey(o['instanceId']) for o in props_to_send)
    assign_groups = get_call_groups(todo_objects, args.apply_mode, effective_batch_size(ctx), args.ag_batch_size)
    update_groups = [[o for o in g if ikey(o['instanceId']) in props_needed] for g in assign_groups]

    # Show the plan
    say('')
    say('Plan', 'cyan')
    say('  Action:                   Apply')
    if ctx.inventory_path:
        say('  Source:                   Inventory CSV (%s)' % ctx.inventory_path)
    else:
        say('  Source:                   Live RSC lookup%s' % ((', bulk listings' if ctx.bulk_configs is not None else ', one query per host')
                                                               if ctx.workload == 'SQL' else ''))
    say('  Workload:                 %s' % ctx.workload)
    say('  Assign mutation:          %s' % args.assign_mutation)
    say('  Target SLA:               %s' % target_spec['label'])
    if args.apply_mode == 'Bulk':
        say('  Apply mode:               Bulk (up to %d objects per call%s, one kind of object per call)' % (
            effective_batch_size(ctx), (', %d for Availability Groups' % args.ag_batch_size) if ctx.workload == 'SQL' else ''))
    else:
        say('  Apply mode:               Single (one call per host)')
    say('  Poll for completion:      %s' % (not args.skip_polling))
    if ctx.workload == 'SQL':
        say('  Log backup properties:    %s' % (('sent before each assign call: ' + properties_summary(ctx)) if props_on else 'not updated (--skip-sql-properties-update)'))
    if ctx.workload == 'Fileset':
        say('  Fileset template:         %s' % ctx.fileset_name)
    print_plan_counts(ctx, host_objs, need_template_hosts, skipped_hosts, apply_objects, todo_objects, on_target_count, pending_count)
    if ctx.workload == 'SQL':
        print_sql_assign_summary(ctx, apply_objects, decision_by_id, props_needed, props_already, assign_groups, update_groups, props_on)
    if ctx.workload == 'SQL' and ctx.fci_notes:
        print_fci_notes(ctx.fci_notes, len(ctx.host_names) or len(host_objs))
    if ctx.workload == 'SQL' and ctx.ag_notes:
        print_ag_notes(ctx.ag_notes)
    skipped_pending_objs = [o for o in apply_objects if decision_by_id[ikey(o['instanceId'])] == 'SkippedPending']
    if skipped_hosts or skipped_pending_objs:
        say('  Skipped, no SLA will be assigned:', 'yellow')
        if skipped_hosts:
            print_skipped_hosts(skipped_hosts)
        if skipped_pending_objs:
            listing = ', '.join('%s/%s (pending %s)' % (o['hostName'], o['instanceName'], dig(o, 'state', 'pendingSla', 'name'))
                                for o in skipped_pending_objs)
            say('    Objects with an SLA already pending (%d): %s' % (len(skipped_pending_objs), listing), 'yellow')
    say('  API calls to assign:      %d (plus any for the new filesets)' % call_count)
    if props_on:
        say('  Log backup properties:    %d already set (not updated, the SLA is still assigned), %d to update' % (len(props_already), len(props_to_send)))
        say('  API calls to update:      %d (log backup properties, each before its assign call)' % count_property_calls(update_groups))
    say('')
    action_text = {'AlreadyOnTarget': 'Skip: on target', 'SkippedPending': 'Skip: pending'}
    plan_rows = [{
        'hostName': o['hostName'], 'cluster': o['clusterName'], 'rbsState': o.get('rbsState') or 'unknown', 'object': o['instanceName'],
        'assignment': o['assignment'], 'currentSla': o['currentSla'],
        'pendingSla': dig(o, 'state', 'pendingSla', 'name') or '',
        'action': action_text.get(decision_by_id[ikey(o['instanceId'])], 'Assign'),
    } for o in apply_objects]
    for nh in need_template_hosts:
        plan_rows.append({'hostName': nh['name'], 'cluster': nh['clusterName'], 'rbsState': nh.get('rbsState') or 'unknown', 'object': ctx.fileset_name,
                          'assignment': '', 'currentSla': '', 'pendingSla': '', 'action': 'Apply template'})
    print_table(plan_rows, ['hostName', 'cluster', 'rbsState', 'object', 'action', 'currentSla', 'pendingSla', 'assignment'])
    not_connected = unique_ordered((str(r['hostName']), r['rbsState']) for r in plan_rows if r['rbsState'] not in ('CONNECTED', 'unknown') and not str(r['hostName']).startswith('(new on'))
    if not_connected:
        say('WARNING: %d host(s) are not CONNECTED (see the rbsState column). An SLA can still be assigned to them, but they will not back up until they reconnect:' % len(not_connected), 'yellow')
        for state, group in group_by(not_connected, lambda x: x[1]):
            say('  %s (%d): %s' % (state, len(group), ', '.join(x[0] for x in group)), 'yellow')
        say('')
    if props_on and todo_objects:
        say('Log backup configuration in RSC now, and what is sent before the SLA is assigned (RSC shows -2 and -3 for the frequency and retention while the SLA supplies them):')
        print_log_config_table(ctx, todo_objects, dict(
            [(ikey(o['instanceId']), 'Update') for o in props_to_send] + [(ikey(o['instanceId']), 'Skip: already set') for o in props_already]))
        for text in property_conflicts(ctx, props_to_send):
            say('WARNING: %s' % text, 'yellow')
    if todo_objects or need_template_hosts:
        say("'%s' will be assigned to %d object(s). Existing snapshots are retained. Nothing is reverted afterwards."
            % (target_spec['label'], len(todo_objects) + len(need_template_hosts)), 'yellow')
    if need_template_hosts:
        say("Fileset template '%s' will be applied to %d host(s) with bulkCreateFilesets. The template itself is not "
            "changed, and it stays applied to those hosts." % (ctx.fileset_name, len(need_template_hosts)), 'yellow')
    say('')

    if args.dry_run:
        dry_run_refresh_rbs(ctx, collect_rbs(host_objs, need_template_hosts, skipped_hosts))
        say('Dry run, no SLA changes made.')
        return 0

    if (todo_objects or need_template_hosts) and not args.skip_confirm:
        try:
            answer = input('Continue? Type y or yes (any case) to proceed: ')
        except EOFError:
            answer = ''
        if answer.strip().lower() not in ('y', 'yes'):
            dry_run_refresh_rbs(ctx, collect_rbs(host_objs, need_template_hosts, skipped_hosts))
            say('Cancelled, no SLA changes made.')
            return 0

    template_rows = []
    unverified = False
    if need_template_hosts:
        template_rows, unverified = apply_templates(ctx, need_template_hosts, apply_objects, target_spec)

    # Create the Apply CSV before changing anything: one row per object with its starting SLA and status Pending.
    # If the run is interrupted this file still holds the starting state. It is rewritten with the results at the end.
    start_rows = [{
        'workload': ctx.workload, 'host': o['hostName'], 'cluster': o['clusterName'], 'hostStatus': 'Pending',
        'rbsState': o.get('rbsState') or 'unknown', 'object': o['instanceName'], 'objectId': o['instanceId'], 'agInfo': ag_info_text(o),
        'beforeAssignment': o['assignment'], 'beforeLogConfig': config_text(o.get('logConfig')),
        'beforeSla': o['currentSla'], 'beforeSlaId': dig(o, 'state', 'effectiveSlaDomain', 'id'),
        'beforePendingSla': dig(o, 'state', 'pendingSla', 'name'), 'targetSla': target_spec['label'],
        'assignMutation': args.assign_mutation, 'applyMode': args.apply_mode,
        'callGroup': None, 'callSec': None, 'effectiveSec': None, 'status': 'Pending', 'error': '',
    } for o in apply_objects]
    write_apply_csv(ctx, start_rows + [skip_row(ctx, target_spec, x) for x in skipped_hosts], APPLY_COLUMNS)
    say('Apply CSV created (starting SLA of every object, rewritten with the results at the end): %s' % ctx.csv_apply_output, 'green')

    # Send the assignments and wait for completion
    results = {}
    apply_error = None
    try:
        invoke_apply_sla(ctx, apply_objects, target_spec, results)
    except Exception as exc:
        apply_error = exc
        say('Apply stopped: %s' % exc, 'red')
    props_unconfirmed = []
    if props_on:
        # the SLA polling is done: read the inventory once more and check that the updated objects show the properties
        props_unconfirmed = confirm_final_status(ctx, todo_objects, results, set_status=False)
    apply_rows = list(results.values()) + template_rows
    apply_rows = sorted(apply_rows, key=lambda r: (str(r['host']).casefold(), str(r['object']).casefold()))

    host_log_rows = build_host_log_rows(ctx, apply_rows, need_template_hosts, skipped_hosts, unverified)
    for ch in covered_hosts:
        host_log_rows.append({
            'workload': ctx.workload, 'host': ch['name'], 'status': 'CoveredByAg', 'templateApplied': False, 'objects': 0, 'slaAssigned': 0,
            'alreadyOnTarget': 0, 'skippedPending': 0, 'notAssigned': 0,
            'detail': 'its only %s (%s) is assigned through another host in this run' % (ch.get('coveredKind') or 'Availability Group(s)', ch['coveredByAg']),
        })
    rbs_by_host_name = collect_rbs(host_objs, need_template_hosts, skipped_hosts)
    host_status_by_host = {h['host'].lower(): h['status'] for h in host_log_rows}

    # Rewrite the single Apply CSV: each object keeps its starting SLA from the first write and gains its
    # outcome and the host status. Hosts that never produced an object get a row with no object.
    start_by_id = {ikey(r['objectId']): r for r in start_rows}
    final_rows = []
    for r in apply_rows:
        start = start_by_id.get(ikey(r['objectId'])) if r['objectId'] else None
        final_rows.append({
            'workload': ctx.workload, 'host': r['host'], 'cluster': start['cluster'] if start else '',
            'hostStatus': host_status_by_host.get(str(r['host']).lower(), ''),
            'rbsState': start['rbsState'] if start else rbs_by_host_name.get(str(r['host']).lower(), 'unknown'),
            'object': r['object'], 'objectId': r['objectId'], 'agInfo': r.get('agInfo', ''),
            'beforeAssignment': start['beforeAssignment'] if start else r['beforeAssignment'],
            'beforeSla': start['beforeSla'] if start else r['beforeSla'],
            'beforeSlaId': start['beforeSlaId'] if start else '',
            'beforePendingSla': start['beforePendingSla'] if start else '',
            'targetSla': r['targetSla'], 'assignMutation': args.assign_mutation, 'applyMode': args.apply_mode,
            'callGroup': r['callGroup'], 'callSec': r['callSec'], 'effectiveSec': r['effectiveSec'],
            'status': r['status'], 'error': r['error'],
            'beforeLogConfig': r.get('beforeLogConfig', ''), 'propertiesStatus': r.get('propertiesStatus', ''),
            'propertiesSec': r.get('propertiesSec'), 'propertiesRetries': r.get('propertiesRetries'), 'propertiesAt': r.get('propertiesAt', ''),
            'propertiesSent': r.get('propertiesSent', ''),
            'propertiesError': r.get('propertiesError', ''), 'afterLogConfig': r.get('afterLogConfig', ''),
        })
    final_rows.extend(skip_row(ctx, target_spec, x) for x in skipped_hosts)
    for ch in covered_hosts:
        final_rows.append({'workload': ctx.workload, 'host': ch['name'], 'cluster': '', 'hostStatus': 'CoveredByAg',
                           'rbsState': ch.get('rbsState') or 'unknown', 'object': '', 'objectId': '', 'targetSla': target_spec['label'],
                           'assignMutation': args.assign_mutation, 'applyMode': args.apply_mode, 'status': 'CoveredByAg',
                           'error': 'its only %s (%s) is assigned through another host in this run' % (ch.get('coveredKind') or 'Availability Group(s)', ch['coveredByAg'])})
    write_apply_csv(ctx, final_rows, APPLY_COLUMNS)

    # Record each host's last status and time in this workload's column of the host CSV
    if ctx.host_csv:
        update_host_csv_executed(ctx, {h['host'].lower(): executed_text(h) for h in host_log_rows}, rbs_by_host_name)

    say('')
    say('Apply CSV (starting SLA, outcome and host status for every object):', 'green')
    say('  %s' % ctx.csv_apply_output)
    say('')
    say('Results', 'cyan')
    status_rows = [{'status': name, 'Count': len(rows)}
                   for name, rows in sorted(group_by(apply_rows, lambda r: r['status']), key=lambda g: g[0].casefold())]
    print_table(status_rows, ['status', 'Count'])
    prop_rows = [r for r in apply_rows if r.get('propertiesStatus')]
    if prop_rows:
        say('Log backup properties: %d object(s) updated and confirmed, %d already set, %d not shown yet in the final inventory, %d failed (beforeLogConfig, propertiesSent and afterLogConfig are in the Apply CSV)' % (
            sum(1 for r in prop_rows if r['propertiesStatus'] == 'Applied'), sum(1 for r in prop_rows if r['propertiesStatus'] == 'AlreadySet'),
            sum(1 for r in prop_rows if r['propertiesStatus'] == 'Unconfirmed'), sum(1 for r in prop_rows if r['propertiesStatus'] == 'Failed')),
            'red' if any(r['propertiesStatus'] == 'Failed' for r in prop_rows) else ('yellow' if any(r['propertiesStatus'] == 'Unconfirmed' for r in prop_rows) else None))

    problem_rows = [r for r in apply_rows if r['status'] in BAD_STATUSES]
    if problem_rows:
        say('Objects that need attention:', 'red')
        print_table(problem_rows, ['host', 'object', 'status', 'error'])
        timed_out = [r for r in problem_rows if r['status'] == 'Timeout']
        if timed_out:
            say('NOTE: %d object(s) timed out. RSC accepted the assignment, the script just stopped waiting. It may still be applied.'
                % len(timed_out), 'yellow')
            say('Check later with: --check-apply-csv-status %s' % ctx.csv_apply_output, 'yellow')
            say('To wait longer next time, use --timeout-sec <seconds>.', 'yellow')
    say('Hosts', 'cyan')
    host_status_rows = [{'status': name, 'Count': len(rows)}
                        for name, rows in sorted(group_by(host_log_rows, lambda r: r['status']), key=lambda g: g[0].casefold())]
    print_table(host_status_rows, ['status', 'Count'])
    skipped_at_end = [r for r in apply_rows if r['status'] == 'SkippedPending']
    if skipped_at_end:
        say('NOTE: %d object(s) were skipped because an SLA was already pending on them, so no SLA was assigned. '
            'Rerun once the pending SLA has finished:' % len(skipped_at_end), 'yellow')
        print_table(skipped_at_end, ['host', 'object', 'status'])
    if skipped_hosts:
        say('WARNING: %d host(s) were skipped, so no SLA was assigned on them:' % len(skipped_hosts), 'yellow')
        print_skipped_hosts(skipped_hosts, '  ')
        say('The reason for each host is in the Apply CSV (error column)%s: %s' % (
            ' and the host CSV' if ctx.host_csv else '', ctx.csv_apply_output), 'yellow')
    if props_unconfirmed:
        say('NOTE: %d object(s) had their log backup properties update accepted by RSC, but the final inventory does not show it yet. It is not a '
            'failure, RSC may still apply it. Rerun later: only what is still missing is sent, the SLA is already assigned.' % len(props_unconfirmed), 'yellow')
        print_table([{'host': o['hostName'], 'object': o['instanceName'], 'propertiesStatus': 'Unconfirmed'} for o in props_unconfirmed],
                    ['host', 'object', 'propertiesStatus'])
    if problem_rows or apply_error or skipped_hosts or props_unconfirmed:
        return 1
    return 0


def main():
    if len(sys.argv) == 1:
        print_usage_summary()
        return 0
    parser = build_parser()
    args = parser.parse_args()
    if not args.assign and not args.check_apply_csv_status and not args.apply_sql_properties_only and not args.get_sql_inventory:
        parser.error('the following arguments are required: --assign (or use --apply-sql-properties-only or --get-sql-inventory)')
    ctx = Ctx(args)
    try:
        if args.check_apply_csv_status:
            return run_check_apply_csv_status(ctx)
        if args.get_sql_inventory:
            return run_get_sql_inventory(ctx)
        return run(ctx)
    except Stop as exc:
        say('ERROR: %s' % exc, 'red')
        return 1
    except KeyboardInterrupt:
        say('Interrupted.', 'yellow')
        return 130


if __name__ == '__main__':
    sys.exit(main())
