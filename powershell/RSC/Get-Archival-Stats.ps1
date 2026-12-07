# https://www.rubrik.com/api
<#
.SYNOPSIS
Pulls archival bandwidth (incoming and outgoing) for CDM clusters from RSC and
writes it to a CSV file. Re-runs update the existing file rather than duplicate it.

.DESCRIPTION
For each selected CDM cluster, this script queries the RSC archival throughput
stats for both directions (INCOMING and OUTGOING) over the requested range and
writes one row per sample to a CSV:

  Cluster, Time UTC, Incoming, Outgoing

RSC returns one sample per minute (1440 samples for a range of -1d).

Output file:
- Default: <csvOutputPrefix><cluster>-archival-<yyyy-MM-dd>.csv
  e.g. ./rubrik-vault-az-eastus2-archival-2026-12-07.csv
  When running against multiple clusters, one file is written per cluster.
- If -csvPath is given, that file is used instead. If it does not exist it is
  created. If it exists, the new data is merged into it:
    * rows with the same Cluster and Time UTC are replaced with the newest data
    * rows with a new Cluster and Time UTC are appended
    * all other existing rows are left untouched
  The merge key includes the cluster, so -csvPath can safely be shared by
  several clusters.

The file is written to a temporary file first and then moved into place, so a
failure part way through does not damage existing history.

Run with no parameters to show usage.

.NOTES
Written by Steven Tong for community usage
GitHub: stevenctong
Date: 12/7/26

Requires PowerShell 7+.

The unit of the Incoming / Outgoing values is whatever RSC returns for the
archivalBandwidthStats query. It is not documented in the API schema, so
compare a sample against the RSC archival throughput chart for the same window
before relying on a unit.

Only a range of '-1d' has been observed against the API. Other values (such as
'-7d') are passed to RSC as-is and are untested.

The script requires communication to RSC via outbound HTTPS (TCP 443).

For authentication, use a RSC Service Account:
** RSC Settings Room -> Users -> Service Account -> Assign it a read-only role
** Download the service account JSON
** Define the service account JSON path with -RscServiceAccountJson

.PARAMETER RscServiceAccountJson
File path to the RSC Service Account JSON file. The JSON must contain:
client_id, client_secret, and access_token_uri. Default: ./rsc-gaia.json

.PARAMETER cluster
Name of a single CDM cluster to pull (case-insensitive, exact match). If the
name is not found the available cluster names are listed.

.PARAMETER allClusters
Pull every CDM cluster registered in RSC. This is also the behavior if other
parameters are given but -cluster is not. Cannot be combined with -cluster.

.PARAMETER range
Time range passed to RSC, relative to now. Default: -1d (last 24 hours).

.PARAMETER csvPath
Optional path to a CSV file to create or update. If omitted, the default
filename built from -csvOutputPrefix is used, one file per cluster.

.PARAMETER csvOutputPrefix
Prefix for the default output file. The cluster name and date are appended
automatically: <csvOutputPrefix><cluster>-archival-<yyyy-MM-dd>.csv
The directory must already exist. Ignored if -csvPath is given.
Default: ./rubrik-

.EXAMPLE
./Get-Archival-Stats.ps1 -cluster vault-az-eastus2
Gets the last day of archival bandwidth for one cluster and writes
./rubrik-vault-az-eastus2-archival-<date>.csv. Reads the service account from
./rsc-gaia.json in the current directory.

.EXAMPLE
./Get-Archival-Stats.ps1 -cluster vault-az-eastus2 -RscServiceAccountJson ~/rsc/rsc-gaia.json
Same as above, but reads the service account JSON from the given path.

.EXAMPLE
./Get-Archival-Stats.ps1 -allClusters
Gets the last day of archival bandwidth for every CDM cluster, one CSV per cluster.

.EXAMPLE
./Get-Archival-Stats.ps1 -cluster vault-az-eastus2 -csvPath ./archival-history.csv
Creates ./archival-history.csv, or merges into it if it already exists. Matching
Time UTC rows are updated with the latest values and new times are appended.

.EXAMPLE
./Get-Archival-Stats.ps1 -allClusters -range -7d -csvPath ./all-archival.csv
Pulls 7 days for every cluster into one shared CSV.

.EXAMPLE
./Get-Archival-Stats.ps1 -cluster vault-az-eastus2 -csvOutputPrefix ./output/rubrik-
Writes ./output/rubrik-vault-az-eastus2-archival-<date>.csv

#>

### VARIABLES - BEGIN ###

param (
  [CmdletBinding()]
  # File path to the RSC Service Account JSON
  [Parameter(Mandatory=$false)]
  [string]$RscServiceAccountJson = './rsc-gaia.json',
  # CDM cluster name to pull, leave blank to pull all clusters
  [Parameter(Mandatory=$false)]
  [string]$cluster = '',
  # Pull all CDM clusters
  [Parameter(Mandatory=$false)]
  [switch]$allClusters,
  # Time range relative to now, passed to RSC as-is
  [Parameter(Mandatory=$false)]
  [string]$range = '-1d',
  # CSV to create or update, leave blank for the default filename
  [Parameter(Mandatory=$false)]
  [string]$csvPath = '',
  # Default output file prefix, cluster name and date are appended automatically
  # Eg. <csvOutputPrefix><cluster>-archival-<yyyy-MM-dd>.csv - the directory must exist
  [Parameter(Mandatory=$false)]
  [string]$csvOutputPrefix = './rubrik-'
)

$date = Get-Date
$dateStamp = $date.ToString('yyyy-MM-dd')

# Bandwidth direction values used by the RSC API
$bandwidthTypeIncoming = 'INTERNAL_ARCHIVAL_BANDWIDTH_REQUEST_BANDWIDTH_TYPE_INCOMING'
$bandwidthTypeOutgoing = 'INTERNAL_ARCHIVAL_BANDWIDTH_REQUEST_BANDWIDTH_TYPE_OUTGOING'

# Column order of the output CSV, also the merge key columns
$csvColumns = @('Cluster', 'Time UTC', 'Incoming', 'Outgoing')

### VARIABLES - END ###

# Show usage when run with no parameters
if ($PSBoundParameters.Count -eq 0) {
  Write-Host ""
  Write-Host "Get-Archival-Stats.ps1" -ForegroundColor Cyan
  Write-Host "Pulls archival bandwidth (incoming and outgoing) from RSC and writes it to CSV."
  Write-Host ""
  Write-Host "Service account JSON: -RscServiceAccountJson <path>  (default ./rsc-gaia.json)"
  Write-Host ""
  Write-Host "Usage:" -ForegroundColor Cyan
  Write-Host "  ./Get-Archival-Stats.ps1 -cluster <name>"
  Write-Host "      One cluster, writes ./rubrik-<cluster>-archival-<date>.csv"
  Write-Host "  ./Get-Archival-Stats.ps1 -allClusters"
  Write-Host "      Every CDM cluster, one CSV per cluster"
  Write-Host "  ./Get-Archival-Stats.ps1 -cluster <name> -csvPath ./history.csv"
  Write-Host "      Create or update a CSV: same Time UTC rows are updated, new times appended"
  Write-Host "  ./Get-Archival-Stats.ps1 -allClusters -range -7d -csvPath ./history.csv"
  Write-Host "      Change the time range (default -1d)"
  Write-Host ""
  Write-Host "Run 'Get-Help ./Get-Archival-Stats.ps1 -Detailed' for full documentation."
  Write-Host ""
  exit 0
}

if ($allClusters -and -not [string]::IsNullOrEmpty($cluster)) {
  throw "Use either -cluster or -allClusters, not both."
}

# Validate that $RscServiceAccountJson is set
if ([string]::IsNullOrEmpty($RscServiceAccountJson)) {
  throw "-RscServiceAccountJson must be set to the path of the RSC Service Account JSON file"
}

# Require PowerShell 7+
if ($PSVersionTable.PSVersion.Major -lt 7) {
  throw "PowerShell 7+ is required. Current version: $($PSVersionTable.PSVersion)"
}

###### RUBRIK AUTHENTICATION - BEGIN ######

Write-Host "Reading Service Account file: $RscServiceAccountJson"
try {
  $serviceAccountFile = Get-Content -Path "$RscServiceAccountJson" -ErrorAction Stop | ConvertFrom-Json
} catch {
  throw "Failed to read Service Account JSON at '$RscServiceAccountJson': $($_.Exception.Message)"
}

# Validate required fields
$missingFields = @()
if ($null -eq $serviceAccountFile.client_id) { $missingFields += 'client_id' }
if ($null -eq $serviceAccountFile.client_secret) { $missingFields += 'client_secret' }
if ($null -eq $serviceAccountFile.access_token_uri) { $missingFields += 'access_token_uri' }

if ($missingFields.Count -gt 0) {
  throw "Service Account JSON is missing required fields: $($missingFields -join ', ')"
}

# Exchange credentials for bearer token
$payload = @{
  grant_type    = "client_credentials"
  client_id     = $serviceAccountFile.client_id
  client_secret = $serviceAccountFile.client_secret
}

try {
  $response = Invoke-RestMethod -Method POST -Uri $serviceAccountFile.access_token_uri `
    -Body ($payload | ConvertTo-Json) -ContentType 'application/json' -ErrorAction Stop
} catch {
  throw "RSC authentication failed: $($_.Exception.Message)"
}

if ($null -eq $response.access_token) {
  throw "RSC returned a response but no access token was included."
}

# Set connection variables used by the functions below
$rubrikURL = $serviceAccountFile.access_token_uri.Replace("/api/client_token", "")

$global:rubrikConnection = @{
  accessToken = $response.access_token
  bearer = "Bearer $($response.access_token)"
  rubrikURL   = $rubrikURL
}

$endpoint = $rubrikURL + "/api/graphql"

$headers = @{
  'Content-Type'  = 'application/json'
  'Accept'        = 'application/json'
  'Authorization' = "Bearer $($response.access_token)"
}

Write-Host "Connected to RSC: $rubrikURL" -ForegroundColor Green

###### RUBRIK AUTHENTICATION - END ######

###### FUNCTIONS - BEGIN ######

# Get the list of CDM clusters
Function Get-ClusterList {
  $variables = @{
    "sortBy" = "ClusterName"
    "sortOrder" = "ASC"
    "filter" = @{
      "productFilters" = @(
        @{
          "productType" = "CDM"
        }
      )
    }
  }
  $query = @'
query ClusterFiltersQuery($sortBy: ClusterSortByEnum!, $sortOrder: SortOrder!, $filter: ClusterFilterInput) {
  allClusterConnection(filter: $filter, sortBy: $sortBy, sortOrder: $sortOrder) {
    nodes {
      id
      name
      type
      version
    }
  }
}
'@
  $payload = @{
    "query" = $query
    "variables" = $variables
  }
  $result = Invoke-RestMethod -Method POST -Uri $endpoint -Body $($payload | ConvertTo-JSON -Depth 100) -Headers $headers
  if ($result.errors) {
    throw "Cluster list query failed: $($result.errors | ConvertTo-Json -Depth 10 -Compress)"
  }
  return $result.data.allClusterConnection.nodes
}  ### Function Get-ClusterList

# Get archival bandwidth samples for one cluster and one direction
Function Get-ArchivalBandwidth {
  param (
    [CmdletBinding()]
    # Cluster ID (UUID)
    [Parameter(Mandatory=$true)]
    [string]$clusterId,
    # Bandwidth direction value used by the API
    [Parameter(Mandatory=$true)]
    [string]$bandwidthType,
    # Time range relative to now, eg. -1d
    [Parameter(Mandatory=$true)]
    [string]$range
  )
  $variables = @{
    "input" = @{
      "bandwidthType" = $bandwidthType
      "clusterUuid" = $clusterId
      "range" = $range
    }
  }
  $query = @'
query ArchivalThroughputStatsQuery($input: ArchivalBandwidthStatsInput!) {
  archivalBandwidthStats(input: $input) {
    items {
      stat
      time
    }
  }
}
'@
  $payload = @{
    "query" = $query
    "variables" = $variables
  }
  $result = Invoke-RestMethod -Method POST -Uri $endpoint -Body $($payload | ConvertTo-JSON -Depth 100) -Headers $headers
  # GraphQL returns HTTP 200 for most errors so check the body
  if ($result.errors) {
    throw "Archival bandwidth query failed ($bandwidthType, range $range): $($result.errors | ConvertTo-Json -Depth 10 -Compress)"
  }
  return $result.data.archivalBandwidthStats.items
}  ### Function Get-ArchivalBandwidth

# Convert an API time value to a UTC string, used as the merge key
Function ConvertTo-UtcTimeKey {
  param (
    [Parameter(Mandatory=$true)]
    $time
  )
  $format = "yyyy-MM-dd'T'HH:mm:ss'Z'"
  $culture = [System.Globalization.CultureInfo]::InvariantCulture
  # Invoke-RestMethod usually converts ISO timestamps to DateTime already
  if ($time -is [datetime]) {
    return $time.ToUniversalTime().ToString($format, $culture)
  }
  $styles = [System.Globalization.DateTimeStyles]::AssumeUniversal
  return [DateTimeOffset]::Parse([string]$time, $culture, $styles).UtcDateTime.ToString($format, $culture)
}  ### Function ConvertTo-UtcTimeKey

# Join the incoming and outgoing samples on time into CSV rows
Function ConvertTo-BandwidthRows {
  param (
    [Parameter(Mandatory=$true)]
    [string]$clusterName,
    $incoming,
    $outgoing
  )
  $byTime = @{}
  foreach ($item in @($incoming)) {
    if ($null -eq $item) { continue }
    $key = ConvertTo-UtcTimeKey -time $item.time
    if (-not $byTime.ContainsKey($key)) { $byTime[$key] = @{ Incoming = ''; Outgoing = '' } }
    $byTime[$key].Incoming = $item.stat
  }
  foreach ($item in @($outgoing)) {
    if ($null -eq $item) { continue }
    $key = ConvertTo-UtcTimeKey -time $item.time
    if (-not $byTime.ContainsKey($key)) { $byTime[$key] = @{ Incoming = ''; Outgoing = '' } }
    $byTime[$key].Outgoing = $item.stat
  }
  # A missing sample is left blank rather than written as 0
  $rows = foreach ($key in ($byTime.Keys | Sort-Object)) {
    [PSCustomObject] @{
      "Cluster" = $clusterName
      "Time UTC" = $key
      "Incoming" = $byTime[$key].Incoming
      "Outgoing" = $byTime[$key].Outgoing
    }
  }
  return @($rows)
}  ### Function ConvertTo-BandwidthRows

# Create the CSV, or merge rows into it if it exists. Rows with the same
# Cluster and Time UTC are replaced, new ones are appended, the rest are kept.
Function Update-ArchivalCsv {
  param (
    [Parameter(Mandatory=$true)]
    [string]$path,
    [Parameter(Mandatory=$true)]
    [AllowEmptyCollection()]
    [object[]]$newRows,
    [Parameter(Mandatory=$true)]
    [string[]]$columns
  )
  $merged = @{}
  $existingCount = 0
  if (Test-Path -Path $path -PathType Leaf) {
    # Do not touch a file that is not one of ours. Compare parsed column names
    # so a file re-saved by Excel (no quotes) is still accepted
    $existingRows = @(Import-Csv -Path $path)
    $headerLine = Get-Content -Path $path -TotalCount 1
    $existingColumns = @($headerLine.Split(',') | ForEach-Object { $_.Trim().Trim('"') })
    if (($existingColumns -join ',') -ne ($columns -join ',')) {
      throw "Existing file '$path' does not have the expected columns ($($columns -join ', ')). Not modifying it."
    }
    foreach ($row in $existingRows) {
      $merged["$($row.Cluster)|$($row.'Time UTC')"] = $row
      $existingCount++
    }
  }
  $updated = 0
  $appended = 0
  foreach ($row in $newRows) {
    $key = "$($row.Cluster)|$($row.'Time UTC')"
    if ($merged.ContainsKey($key)) { $updated++ } else { $appended++ }
    $merged[$key] = $row
  }
  $sorted = $merged.Values | Sort-Object -Property 'Cluster', 'Time UTC'
  # Write to a temp file first so a failure cannot damage the existing history
  $tempPath = "$path.tmp"
  try {
    $sorted | Select-Object -Property $columns | Export-Csv -Path $tempPath -NoTypeInformation -ErrorAction Stop
    Move-Item -Path $tempPath -Destination $path -Force -ErrorAction Stop
  } catch {
    if (Test-Path -Path $tempPath) { Remove-Item -Path $tempPath -Force -ErrorAction SilentlyContinue }
    throw "Failed to write '$path': $($_.Exception.Message)"
  }
  return [PSCustomObject] @{
    "Existing" = $existingCount
    "Updated" = $updated
    "Appended" = $appended
    "Total" = @($merged.Values).Count
  }
}  ### Function Update-ArchivalCsv

###### FUNCTIONS - END ######

Write-Host "Getting a list of CDM clusters"
$clusterList = @(Get-ClusterList)
Write-Host "Found $($clusterList.Count) CDM clusters" -foregroundcolor green

if ([string]::IsNullOrEmpty($cluster)) {
  $selectedClusters = $clusterList
} else {
  $selectedClusters = @($clusterList | Where-Object { $_.name -eq $cluster })
  if ($selectedClusters.Count -eq 0) {
    Write-Error "Cluster '$cluster' was not found. Available CDM clusters:"
    $clusterList | ForEach-Object { Write-Host "  $($_.name)" }
    exit 1
  }
}

$clusterCount = 1
foreach ($clusterObj in $selectedClusters) {
  Write-Host "[$clusterCount / $($selectedClusters.Count)] Getting archival bandwidth for: $($clusterObj.name), range: $range"

  $incoming = Get-ArchivalBandwidth -clusterId $clusterObj.id -bandwidthType $bandwidthTypeIncoming -range $range
  $outgoing = Get-ArchivalBandwidth -clusterId $clusterObj.id -bandwidthType $bandwidthTypeOutgoing -range $range

  $rows = ConvertTo-BandwidthRows -clusterName $clusterObj.name -incoming $incoming -outgoing $outgoing

  if ($rows.Count -eq 0) {
    Write-Host "  No archival bandwidth samples returned, nothing written." -foregroundcolor yellow
    $clusterCount++
    continue
  }

  if ([string]::IsNullOrEmpty($csvPath)) {
    # Keep the cluster name safe for use in a filename
    $safeName = $clusterObj.name -replace '[^A-Za-z0-9._-]', '_'
    $csvOutput = "${csvOutputPrefix}${safeName}-archival-${dateStamp}.csv"
  } else {
    $csvOutput = $csvPath
  }

  $summary = Update-ArchivalCsv -path $csvOutput -newRows $rows -columns $csvColumns

  Write-Host "  Samples fetched: $($rows.Count), rows updated: $($summary.Updated), rows appended: $($summary.Appended), total rows in file: $($summary.Total)" -foregroundcolor green
  Write-Host "  Wrote: $csvOutput" -foregroundcolor green
  $clusterCount++
}
