<#
.SYNOPSIS
This script will create a snapshot and disk clone for Epic IRIS ODB backups
in Azure for v2 / Ultra SSDs.

.DESCRIPTION
This script will create a snapshot and disk clone for Epic IRIS ODB backups
in Azure for v2 / Ultra SSDs.

This script works with a PSD1 config file (see rubrik_az_config.psd1).

The source disks are set in the config in one of two ways:
  - sourceDiskPrefix (with sourceVM): the script finds every data disk on the source VM whose
    name starts with the prefix. Useful when the disk names carry a datestamp that changes.
    diskNameStripAfter (e.g. '_') cuts the disk name at the first occurrence of that string
    after the prefix, so the snapshot and cloned disk names stay stable and short.
    e.g. prefix 'vm-relvg_rp_src-prdvg' + strip '_' turns the disk
    'vm-relvg_rp_src-prdvg01_20260924082825' into the base name 'vm-relvg_rp_src-prdvg01'.
  - sourceDisks: an explicit list of exact disk names (used when sourceDiskPrefix is empty).
Snapshots and cloned disks are named <base name>-<suffix>-<datestamp>. The script errors before
the Epic freeze if a generated name exceeds the Azure 80 character limit or two disks share a
base name. Cleanup and the Proxy VM detach only touch resources named exactly that way.

Supports Azure Instant Access Snapshots for Ultra / v2 disks via useInstantSnapshots config flag.
This flag only applies when useRestorePoints is off. With restore points, instant access snapshots
are used only on the staging path described below, and always.

When useRestorePoints is enabled in the config, the script uses Azure VM Restore Points
(ApplicationConsistent mode) for cross-disk consistency instead of individual disk snapshots.
ApplicationConsistent is required for Premium SSD v2 and Ultra disks (CrashConsistent is not
supported for these disk types). All source disks must belong to the same Azure VM. The script
derives the source VM from the disks' ManagedBy property. When 2+ disks are configured without
restore points enabled, the script outputs a recommendation to enable them.
Note: ApplicationConsistent restore points require the Azure VM Agent running in the guest OS.
Azure throttles restore point creation to 3 per VM per hour (HTTP 429).

The script supports creating the snapshots from a Prod VM in one subscription
and creating the clone of the disks to a Proxy VM in another subscription.

Restore points across subscriptions and zones (restorePointTransfer):
Azure can't restore a disk from a restore point into a different subscription, and a disk
restore point is not assumed to restore into a different zone. With restorePointTransfer = 'auto'
(default), when the source and target subscription or zone differ, the script:
  1. Creates the ApplicationConsistent restore point (inside the Epic freeze window, as usual).
  2. Restores each disk from its disk restore point into a staging resource group in the SOURCE
     subscription, in the source disk's zone.
  3. Waits for the restored disks to finish hydrating (an instant access snapshot can't be taken
     of a Premium SSD v2 / Ultra disk that is still hydrating), then takes an incremental instant
     access snapshot of each (ZRS where available, or snapshotStorageType).
  4. Creates the Proxy VM's disks from those snapshots in the target subscription and zone.
  5. Staging snapshots are deleted after snapDaysToKeep. The restored staging disks from previous
     runs are deleted at the end of a successful run, but never a restored disk whose snapshot is
     still copying.
When the subscription and zone match, the disks are restored directly into the target (no staging).
Premium SSD v2 and Ultra disks that have no zone (non-zonal) can't be attached to a non-zonal VM
until a background copy of up to 24 hours finishes, so the script waits for it in that case.

Standalone cleanup (-cleanupUnusedResources, -cleanupAllResources):
Both switches discover resources from the configured source disk base names and the configured suffixes,
show the exact subscription/resource group/name/action list, and require an interactive y/N confirmation.
They never freeze Epic or create a backup. -cleanupUnusedResources keeps attached Proxy disks and their
active dependencies, but deletes unused resources even if their configured retention has not elapsed and
discards unfinished runs. -cleanupAllResources unmounts configured mount points, deactivates VGs, detaches
only matching disks from the configured Proxy VM, and deletes resources whose dependencies are safe to
remove. Both keep the restore point collection itself and disks attached to other VMs. Unknown or active
copy dependencies are reported as kept rather than force-deleted. Changes to source disk names, prefixes
or suffixes can leave older resources outside these exact-name filters, requiring separate manual review.

Resuming an unfinished run (-ResumeLastRun, -ResumePlanOnly):
A run is identified by the datestamp in the names of everything it creates. If a run is stopped (for
example the terminal session drops), the script compares the disks on the Proxy VM with the restore
points, restored disks, snapshots and cloned disks in Azure, picks the newest run newer than the one
mounted, prints its status and asks whether to continue. Continuing re-enters the normal steps with that
run's datestamp, and each step skips what already exists: restored disks still hydrating are waited on,
hydrated ones are snapshotted, existing snapshots get their disks created, and so on up to the mount.
No Epic freeze and no new restore point are made, so the backup holds the data from the original run's
restore point. Only the newest unfinished run is resumed. Older partial runs' disks are cleaned up at
the end; their snapshots and restore points follow their configured age-based retention. A snapshot-mode
run (no restore points) can only be resumed if its whole snapshot set exists. The selected run's
restore point and snapshots are protected from age cleanup while resuming. The source VM must still
have the original disks attached, because their names and disk settings are read from the live VM.
If its instant-access window has expired, the script waits for the cloned disks' background copy
before attaching them; it does not assume a resumed snapshot is still instant access.

For v2 / Ultra disks, the performance config depends on disk size. The script has
some error handling to check for a valid config and sets it to the max value
if the disk config throws an error.

The script performs the following tasks:

0. Azure - Connect with the Managed Identity (user-assigned if managedIdentityClientId is set),
   validate the source and target subscriptions, find the source disks on the source VM
   (sourceDiskPrefix), look up the Proxy VM's zone, and check the generated names fit in 80
   characters. This happens before the freeze so a bad config fails early.
   Takes a lock so only one run per Proxy VM runs at a time (exit 16 if another run is active).
   Then clean up expired snapshots and restore points, and list the Managed Disks left from
   previous runs. Those disks are not deleted yet, they are deleted at the end (step 11).
1. SSH to PROD VM - Freeze IRIS ODB
   ** ssh <user>@<iris_host> 'sudo <instafreeze>'
   ** Also sends command via sleep to automatically 'instathaw' after x minutes
2. Azure - Create snapshots
   2a. (default) Create individual incremental snapshot per disk
   2b. (useRestorePoints) Create ApplicationConsistent VM Restore Point for cross-disk consistency
   2c. (useRestorePoints, subscription or zone differs) After the thaw: restore the disks into the
       staging resource group, wait for hydration, take instant access snapshots of them
3. SSH to PROD VM - Thaw IRIS ODB
   ** ssh <user>@<iris_host> 'sudo <instathaw>'
   ** Logs how long Epic was frozen, and warns (does not fail) if it was longer than the auto-thaw
4. Azure - Wait for snapshot/restore point to be ready
   ** Instant access: waits for InstantAccess state (seconds)
   ** Standard: waits for background copy to reach 100% (minutes)
   ** Restore points: creation is synchronous, then polls each disk restore
      point until completionPercent 100% and accessState Available
5. Azure - Create new Managed Disks from the snapshots/disk restore points for the Proxy VM
   ** Created in the Proxy VM's availability zone, not necessarily the source disk's zone
6. Azure - Wait for Managed Disk to be ready
   ** Instant access and zonal disk: skipped, disk is immediately usable (reads served from snapshot)
   ** Instant access but non-zonal disk: waits for background copy (can't attach until it finishes)
   ** Standard: waits for background copy to reach 100%
7. Proxy VM - Prep the VM for the refreshed Managed Disks
   ** Checks if mounted/active before unmounting (skips if not present)
   ** unmount <mount_points> - exits (41) before the detach if an unmount fails
   ** vgchange -an <volume_groups> - exits (42) before the detach if a VG fails to deactivate
8. Azure - Find Managed Disks matching source disk names on the Proxy VM, detach them
9. Azure - Attach the newly cloned Managed Disks onto the Proxy VM
   ** For 8 and 9 the VM's data disks are read back after each call, and only the disks not yet
      detached / attached are sent again (up to 4 attempts). Exits 40 / 50 listing the disks if
      the VM still doesn't match after the last attempt.
10. Proxy VM - Re-Mount the refreshed Managed Disks
   ** Exits (62) before activating a VG if two devices share an LVM physical volume UUID
      (an old copy of the disks is still attached)
   ** vgchange -ay <volume_groups>
   ** mount <using dev mapper>
11. Azure - Delete the Managed Disks from previous runs (best effort, never fails the run)
   ** Only after steps 1-10 succeeded, so this run's disks are never touched
   ** Deletes the Proxy VM's older cloned disks and the older restored staging disks
   ** Keeps a disk that is still attached, and a restored disk whose snapshot is still copying
   ** Prints which disks were deleted and which were kept, and why
12. Rubrik backup begins

The snapshot and the cloned Managed Disks are named <base name>-<suffix>-<datestamp>, where the
base name is the source disk name (or the name cut by diskNameStripAfter) and the suffixes come
from sourceSnapshotSuffix and targetDiskSuffix.

The script must run as root (sudo pwsh -File ...) because the Proxy VM steps use lvm, mount and
a SCSI rescan. It exits with code 15 before changing anything if it isn't root.

.NOTES
Written by Steven Tong for usage with Rubrik
GitHub: stevenctong
Date: 8/30/24
Updated: 12/29/26

PRE-REQUISITES:
1. IRIS PROD VM has the Proxy VM keys as 'authorized_keys' for SSH commands
2. Mount points created on the Proxy VM - we will use dev-mapper to mount
3. Proxy VM is built with option to "Support Premium SSDs" and also placed
   in a specific Availability Zone that supports v2 / Ultra disks.

   RECOMMENDED when building the Proxy VM:
   - Put it in the SAME SUBSCRIPTION and the SAME AVAILABILITY ZONE as the source VM
     being backed up.
   - At a minimum, put it in the same Availability Zone as the source VM.

   Why:
   - v2 / Ultra disks are zonal and can only be attached to a VM in the same zone.
     Cloned disks are created in the Proxy VM's zone, so a different zone means the
     disk has to be created across zones.
   - Azure does not support restoring a disk from a restore point into a different
     subscription ("Restore from a different subscription is not supported"). When the
     subscription or zone differs, the script uses a staging resource group in the source
     subscription and instant access snapshots instead (see restorePointTransfer). That path
     restores and hydrates a full copy of the disks each run, so it is much slower and uses more
     storage than a Proxy VM in the same subscription and zone, which restores directly.
4. Azure authentication - the script runs from the Proxy VM using a
   Managed Identity (MI) with a Custom Role. Setup steps:

   a. Create a User-assigned Managed Identity and attach it to the Proxy VM:
      - Go to Managed Identities -> Create a new User-assigned MI
      - Go to the Proxy VM -> Identity -> User assigned -> Add the MI
      - Set managedIdentityClientId in the config file to the MI's Client ID
        (Managed Identity -> Overview -> Client ID). If left empty, the script
        uses the system-assigned MI instead.

   b. Create a Custom Role with the following permissions:

      "actions": [
        "Microsoft.Compute/snapshots/read",                     // Contributor, Disk Snapshot Contributor
        "Microsoft.Compute/snapshots/write",                    // Contributor, Disk Snapshot Contributor
        "Microsoft.Compute/snapshots/delete",                   // Contributor, Disk Snapshot Contributor
        "Microsoft.Compute/virtualMachines/attachDetachDataDisks/action",  // Contributor, Virtual Machine Contributor
        "Microsoft.Compute/disks/read",                         // Contributor, Virtual Machine Contributor
        "Microsoft.Compute/disks/write",                        // Contributor, Virtual Machine Contributor
        "Microsoft.Compute/disks/delete",                       // Contributor, Virtual Machine Contributor
        "Microsoft.Compute/disks/beginGetAccess/action",        // Contributor, Disk Snapshot Contributor
        "Microsoft.Compute/virtualMachines/read"                // Contributor, Virtual Machine Contributor, Reader
      ]

      // Additional permissions required when useRestorePoints is enabled:
      "actions": [
        "Microsoft.Compute/restorePointCollections/read",       // Contributor
        "Microsoft.Compute/restorePointCollections/write",      // Contributor
        "Microsoft.Compute/restorePointCollections/delete",     // Contributor
        "Microsoft.Compute/restorePointCollections/restorePoints/read",    // Contributor
        "Microsoft.Compute/restorePointCollections/restorePoints/write",   // Contributor
        "Microsoft.Compute/restorePointCollections/restorePoints/delete",  // Contributor
        "Microsoft.Compute/restorePointCollections/restorePoints/diskRestorePoints/read"  // Contributor
      ]

      // Additional permissions when restore points go through the staging resource group
      // (restorePointTransfer auto/snapshot with a different subscription or zone). The Managed
      // Identity needs these on the staging resource group in the SOURCE subscription, and
      // snapshots/read on that resource group so it can create disks from the snapshots in the
      // target subscription (a role assignment in both subscriptions is needed):
      "actions": [
        "Microsoft.Compute/disks/read",
        "Microsoft.Compute/disks/write",
        "Microsoft.Compute/disks/delete",
        "Microsoft.Compute/snapshots/read",
        "Microsoft.Compute/snapshots/write",
        "Microsoft.Compute/snapshots/delete",
        "Microsoft.Resources/subscriptions/resourceGroups/read"
      ]

      Note: Virtual Machine Contributor does NOT include snapshot or restorePointCollection
      permissions. Disk Snapshot Contributor does NOT include restorePointCollection permissions.
      For a custom role, add all permissions above explicitly.
      The Contributor built-in role covers all permissions listed.

   c. Assign the Custom Role to the MI on each Resource Group that the
      script needs access to (source RG for snapshots, target RG for
      Proxy VM and cloned disks, and the staging RG in the source subscription
      when restore points go through staging):
      - Go to the Resource Group -> Access control (IAM) -> Add role
        assignment -> Select the Custom Role -> For Members, choose
        'Managed identity' and select the MI

 .PARAMETER configFile
 Path to the PSD1 config file containing all instance-specific variables.
 See rubrik_az_config.psd1 for an example.

 .PARAMETER ResumeLastRun
 Continue an unfinished run instead of starting a new one. Reads the disks on the Proxy VM, looks for a
 newer run in Azure (restore points, restored disks, snapshots, cloned disks), prints what it found
 including hydration status, and asks before continuing. The source disk names must still match
 those in the original run. See "Resuming an unfinished run" above.

 .PARAMETER ResumePlanOnly
 Same discovery as -ResumeLastRun, but prints the status and what the next steps would be and stops.
 No Azure resources are changed. It still creates a local transcript and briefly holds the run lock.

 .PARAMETER cleanupUnusedResources
 Inventory script-owned resources and delete those not attached to a VM and not needed by an active
 dependent copy. Ignores age retention and deliberately discards unfinished resumable runs. Prints
 the exact plan and asks for confirmation. Does not unmount or detach Proxy VM disks.

 .PARAMETER cleanupAllResources
 Inventory script-owned resources, ask for confirmation, unmount configured mount points, deactivate
 VGs, detach only script-owned disks from the configured Proxy VM, then delete eligible resources in
 dependency order. Disks on other VMs and resources with incomplete or unknown dependencies are kept.
 The restore point collection container is kept. Requires root on Linux.

 .EXAMPLE
 sudo pwsh -File ./Rubrik-New-v2-Ultra-Snapshot.ps1 -configFile 'rubrik_az_config.psd1'
 Execute the script according to the variables in the config file. Specify
 variables such as mount points, VG, and LV within the config file. Run as root.

 .EXAMPLE
 sudo pwsh -File ./Rubrik-New-v2-Ultra-Snapshot.ps1 -configFile 'rubrik_az_config.psd1' -ResumePlanOnly
 Show how far the last unfinished run got (restore point, restored disks and their hydration, snapshots,
 disks on the Proxy VM) and what would happen next. Changes no Azure resources.

 .EXAMPLE
 sudo pwsh -File ./Rubrik-New-v2-Ultra-Snapshot.ps1 -configFile 'rubrik_az_config.psd1' -ResumeLastRun
 Show the same status, ask to continue, then carry on from the first unfinished step.

 .EXAMPLE
 pwsh -File ./Rubrik-New-v2-Ultra-Snapshot.ps1 -configFile 'rubrik_az_config.psd1' -cleanupUnusedResources
 Show scoped inventory, confirm, and remove resources that are not attached or needed by a copy.

 .EXAMPLE
 sudo pwsh -File ./Rubrik-New-v2-Ultra-Snapshot.ps1 -configFile 'rubrik_az_config.psd1' -cleanupAllResources
 Show scoped inventory, confirm, unmount and detach script-owned Proxy disks, then delete what is safe.

EXIT CODES:
  0  Success
  1  Required Az module missing
  2  Source subscription not found (lists the subscriptions the Managed Identity can see)
  3  Target subscription not found (same listing)
  4  Source disk config error: missing sourceVM, no disk source set, source VM not found,
     or no data disk matches sourceDiskPrefix
  5  Restore points: a source disk is not attached to a VM, or the disks are on different VMs
  6  Restore points: existing collection belongs to a different VM
  7  Restore points: Azure limit of 3 per VM per hour reached
  8  Restore points: Azure VM Agent is not ready on the source VM
  9  Generated snapshot/disk name is over 80 characters, or two disks share a base name
  10 Failed to create a snapshot or restore point, or a source disk was not found
  11 Snapshot provisioning failed
  12 Timed out waiting for snapshots / disk restore points, or an existing one was not found
  13 Proxy VM not found
  14 Staging resource group not found in the source subscription
  15 Not running as root, but the Proxy VM steps need root (run with sudo)
  16 Another run is already in progress for this Proxy VM (lock file in the log directory)
  17 Failed to find or create the restore point collection (found before the Epic freeze)
  18 -ResumeLastRun / -ResumePlanOnly: nothing newer than the mounted run to resume, or it can't be resumed
  19 -ResumeLastRun / -ResumePlanOnly: could not read the Proxy VM or Azure to look for a run
  20 Too many retries creating a Managed Disk
  21 Timed out waiting for a cloned Managed Disk background copy (limit: hydrationTimeoutMins)
  22 Failed to restore a disk from a disk restore point into the staging resource group
  23 Timed out waiting for the restored staging disks to hydrate
  24 Failed to create an instant access snapshot of a restored disk
  25 Timed out waiting for the instant access snapshots to reach InstantAccess state
  26 Cleanup inventory could not be read completely (nothing deleted)
  27 Cleanup was incomplete; some planned resources remain
  28 -cleanupAllResources was used on a host that is not Linux (it must run on the Proxy VM)
  30 Unhandled error creating a Managed Disk
  40 Failed to detach disks from the Proxy VM
  41 Failed to unmount a file system on the Proxy VM (exits before the detach)
  42 Failed to deactivate a volume group on the Proxy VM (exits before the detach)
  50 Failed to attach disks to the Proxy VM
  61 Failed to activate a volume group
  62 Two devices have the same LVM physical volume UUID (old and new copy attached), not activated
  63 Failed to mount a file system
  64 Failed to mount a file system on retry

#>

[CmdletBinding()]
param (
  [Parameter(Mandatory=$true)]
  [string]$configFile,
  [switch]$ResumeLastRun,
  [switch]$ResumePlanOnly,
  [switch]$cleanupUnusedResources,
  [switch]$cleanupAllResources
)

$requiredModules = @('Az.Accounts', 'Az.Compute')
$missingModules = $requiredModules | Where-Object { -not (Get-Module -ListAvailable -Name $_) }
if ($missingModules) {
  foreach ($mod in $missingModules) {
    Write-Error "Required module '$mod' is not installed. Install it with: Install-Module -Name $mod -Repository PSGallery -Scope AllUsers"
  }
  exit 1
}
Import-Module Az.Accounts
Import-Module Az.Compute

# Printed at the start of every run so the log shows which copy of the script ran.
# Keep this in sync with the "Updated" date in the header when the script changes.
$scriptUpdated = '12/29/26'

$date = Get-Date
# $dateString will be appended to all snapshots and managed disks
# If this pattern changes, the logic to delete older snapshots and cloned disks
# will need to be updated
$dateString = $date.ToString("yyyy-MM-dd_HHmm")

## If you need to mount an existing disk, set $dateString below
# $dateString = '2024-10-01_1628'


##### BEGIN - VARIABLES #####

if (-Not (Test-Path $configFile)) {
  throw "File not found: $configFile"
}

$configData = Import-PowerShellDataFile -Path $configFile

# Create local variables from all config keys
foreach ($key in $configData.Keys) {
  New-Variable -Name $key -Value $configData[$key] -Force
}

# Default optional restore point config values
if (-not (Test-Path variable:useRestorePoints)) {
  $useRestorePoints = $false
}
if (-not (Test-Path variable:restorePointCollectionSuffix)) {
  $restorePointCollectionSuffix = 'rubrik-rpc'
}
if (-not (Test-Path variable:restorePointNamePrefix)) {
  $restorePointNamePrefix = 'rubrik-rp'
}
if (-not (Test-Path variable:restorePointDaysToKeep)) {
  $restorePointDaysToKeep = 7
}
if (-not (Test-Path variable:managedIdentityClientId)) {
  $managedIdentityClientId = ''
}

# How restore point data reaches the Proxy VM. See restorePointTransfer in the config file.
#   auto     - restore directly into the target when the subscription and zone match, otherwise
#              restore into a staging resource group, take instant access snapshots, and create
#              the Proxy VM's disks from those snapshots
#   direct   - always restore directly into the target (fails across subscriptions)
#   snapshot - always use the staging resource group + instant access snapshot path
if (-not (Test-Path variable:restorePointTransfer)) {
  $restorePointTransfer = 'auto'
}
if (-not (Test-Path variable:stagingResourceGroup)) {
  $stagingResourceGroup = ''
}
if (-not (Test-Path variable:restoredDiskSuffix)) {
  $restoredDiskSuffix = 'rubrik-rst'
}
# Managed Disks from previous runs (the Proxy VM's cloned disks and the restored staging disks) are
# deleted at the end of a successful run, not by age. These start empty and are filled by the cleanup step.
$previousCloneDisks = @()
$previousRestoredDisks = @()
if (-not (Test-Path variable:snapshotStorageType)) {
  $snapshotStorageType = ''
}
if (-not (Test-Path variable:hydrationTimeoutMins)) {
  $hydrationTimeoutMins = 480
}
if (-not (Test-Path variable:waitForRestoredDiskHydration)) {
  $waitForRestoredDiskHydration = $true
}
if (-not $stagingResourceGroup) {
  $stagingResourceGroup = $sourceResourceGroup
}
if ($restorePointTransfer -notin @('auto', 'direct', 'snapshot')) {
  Write-Error "restorePointTransfer must be 'auto', 'direct' or 'snapshot' (found '$restorePointTransfer')."
  exit 4
}
if ($snapshotStorageType -and $snapshotStorageType -notin @('Standard_LRS', 'Standard_ZRS')) {
  Write-Error "snapshotStorageType must be empty, 'Standard_LRS' or 'Standard_ZRS' (found '$snapshotStorageType')."
  exit 4
}
$restoreViaSnapshot = $false

# Source disk selection: either a disk name prefix (resolved against the source VM) or an explicit list
if (-not (Test-Path variable:sourceVM)) {
  $sourceVM = ''
}
if (-not (Test-Path variable:sourceDiskPrefix)) {
  $sourceDiskPrefix = ''
}
if (-not (Test-Path variable:diskNameStripAfter)) {
  $diskNameStripAfter = ''
}
if (-not (Test-Path variable:sourceDisks)) {
  $sourceDisks = @()
}
if ($sourceDiskPrefix -and -not $sourceVM) {
  Write-Error "sourceDiskPrefix is set but sourceVM is empty. Set sourceVM in the config file to the name of the source VM."
  exit 4
}
if ($sourceDiskPrefix -and -not $executeConnectToAzure) {
  Write-Error "sourceDiskPrefix requires executeConnectToAzure = `$true because the disks are looked up on the source VM."
  exit 4
}
if (-not $sourceDiskPrefix -and $sourceDisks.Count -eq 0) {
  Write-Error "No source disks configured. Set sourceDiskPrefix (and sourceVM) or sourceDisks in the config file."
  exit 4
}
# -ResumeLastRun / -ResumePlanOnly look at the Proxy VM and Azure to find an unfinished run
$resumeMode = [bool]($ResumeLastRun -or $ResumePlanOnly)
$cleanupMode = [bool]($cleanupUnusedResources -or $cleanupAllResources)
if (($cleanupUnusedResources -and $cleanupAllResources) -or ($cleanupMode -and $resumeMode)) {
  Write-Error "Choose only one of -cleanupUnusedResources, -cleanupAllResources, -ResumeLastRun or -ResumePlanOnly."
  exit 4
}
if ($cleanupMode -and -not $executeConnectToAzure) {
  Write-Error "Cleanup requires executeConnectToAzure = `$true to inventory the configured source and target subscriptions."
  exit 4
}
if ($cleanupAllResources -and -not $IsLinux) {
  Write-Error '-cleanupAllResources requires a Linux Proxy VM for unmount and LVM deactivation.'
  exit 28
}
if ($cleanupMode -and (@($sourceSnapshotSuffix, $targetDiskSuffix, $restoredDiskSuffix) | Where-Object { -not $_ }).Count -gt 0) {
  Write-Error "Cleanup suffixes must be nonempty. Check sourceSnapshotSuffix, targetDiskSuffix and restoredDiskSuffix."
  exit 4
}
if ($cleanupMode -and @(@($sourceSnapshotSuffix, $targetDiskSuffix, $restoredDiskSuffix) | Sort-Object -Unique).Count -ne 3) {
  Write-Error "Cleanup suffixes must be distinct so resource types cannot be confused."
  exit 4
}
if ($resumeMode -and -not $executeConnectToAzure) {
  Write-Error "-ResumeLastRun and -ResumePlanOnly need executeConnectToAzure = `$true because they read the Proxy VM and Azure."
  exit 4
}

# Log path derived from config values + date
if ($irisName) {
  $logPath = $logDir + '/' + $logFilename + '-' + $irisName + '-' + $dateString + '.log'
} else {
  $logPath = $logDir + '/' + $logFilename + '-' + $dateString + '.log'
}

if (-Not (Test-Path $logDir)) {
  New-Item -ItemType Directory -Path $logDir -Force | Out-Null
}

Start-Transcript -path $logPath -append

Write-Host ""
if ($cleanupMode) {
  $cleanupSwitch = if ($cleanupAllResources) { '-cleanupAllResources' } else { '-cleanupUnusedResources' }
  Write-Host "Starting Azure resource cleanup ($cleanupSwitch) on $(hostname)"
  Write-Host "Finding script-owned Azure resources to clean up. Nothing is changed until you confirm." -foregroundcolor yellow
} else {
  Write-Host "Starting Azure snapshot and clone script on $(hostname)"
}
$scriptFile = Get-Item -Path $PSCommandPath -ErrorAction SilentlyContinue
Write-Host "Script: $PSCommandPath"
Write-Host "Script updated: $scriptUpdated (file last modified: $(if ($scriptFile) { $scriptFile.LastWriteTime.ToString('yyyy-MM-dd HH:mm:ss') } else { 'unknown' }))"
Write-Host "Config file: $configFile"
Write-Host "Date: $date"
if (-not $cleanupMode) { Write-Host "Date string (appended to resources): $dateString" }
Write-Host "Log file: $logPath"
if ($irisName) {
  Write-Host "IRIS instance: $irisName"
}
Write-Host ""
if (-not $cleanupMode) {
Write-Host "Execution flags:"
Write-Host "  Epic commands: $executeEpicCommands"
Write-Host "  Connect to Azure: $executeConnectToAzure"
Write-Host "  Azure cleanup: $executeAzureCleanup"
Write-Host "  Azure snapshot: $executeAzureSnapshot"
Write-Host "  Instant access snapshots: $useInstantSnapshots"
if ($useInstantSnapshots) {
  Write-Host "  Instant access duration: $instantAccessDurationMins minutes"
}
Write-Host "  Managed Disk clone: $executeManagedDiskClone"
Write-Host "  Proxy disk unmount: $executeProxyDiskUnmountCommands"
Write-Host "  Azure disk detach: $executeAzureDiskDetach"
Write-Host "  Azure disk attach: $executeAzureDiskAttach"
Write-Host "  Proxy mount: $executeProxyMountCommands"
}
if ($cleanupMode) {
  $cleanupName = if ($cleanupAllResources) { 'all script-owned resources' } else { 'unused script-owned resources' }
  Write-Host "Cleanup mode: $cleanupName. Only names built from the configured source disks and suffixes are considered." -foregroundcolor yellow
}

# The Proxy VM steps (SCSI rescan, lvm, mount, umount) need root. Check now, before anything is changed.
if ($IsLinux -and ($cleanupAllResources -or (-not $cleanupMode -and ($executeProxyDiskUnmountCommands -or $executeAzureDiskDetach -or $executeAzureDiskAttach -or $executeProxyMountCommands)))) {
  $currentUid = ([string](id -u)).Trim()
  if ($currentUid -ne '0') {
    Write-Error "This script must run as root because the Proxy VM steps use lvm, mount and a SCSI rescan (running as uid $currentUid). Run it with: sudo pwsh -File $PSCommandPath -configFile $configFile"
    exit 15
  }
}
if (-not $cleanupMode) {
Write-Host "  Copy tags from source disk: $copyTagsFromSource"
Write-Host "  Use Restore Points: $useRestorePoints"
if ($useRestorePoints) {
  Write-Host "  Restore Point consistency: ApplicationConsistent"
  Write-Host "  Restore Point collection suffix: $restorePointCollectionSuffix"
  Write-Host "  Restore Point name prefix: $restorePointNamePrefix"
  Write-Host "  Restore Point days to keep: $restorePointDaysToKeep"
  Write-Host "  Restore Point transfer: $restorePointTransfer"
  if ($restorePointTransfer -ne 'direct') {
    Write-Host "  Staging resource group (source subscription): $stagingResourceGroup"
    Write-Host "  Snapshot storage type: $(if ($snapshotStorageType) { $snapshotStorageType } else { 'Azure default (ZRS where available)' })"
  }
}
}
if ($sourceDiskPrefix) {
  Write-Host "  Source VM: $sourceVM"
  Write-Host "  Source disk prefix: $sourceDiskPrefix"
  Write-Host "  Disk name strip after: '$diskNameStripAfter'"
} else {
  Write-Host "  Source disks (explicit list): $($sourceDisks.Count)"
}
Write-Host ""

# Only one run at a time per Proxy VM. A second run would treat the first run's disks as "previous"
# and could detach or delete them. The lock is a file in the log directory holding the PID of the run.
# A lock whose process is gone (a crashed run) is detected and replaced.
$lockPath = Join-Path $logDir ("rubrik_snapshot_" + $proxyVM + ".lock")
$lockAcquired = $false
for ($lockTry = 0; $lockTry -lt 2 -and -not $lockAcquired; $lockTry++) {
  try {
    $lockStream = [System.IO.File]::Open($lockPath, [System.IO.FileMode]::CreateNew, [System.IO.FileAccess]::Write, [System.IO.FileShare]::None)
    $lockWriter = New-Object System.IO.StreamWriter($lockStream)
    $lockWriter.WriteLine("$PID|$(hostname)|$($date.ToString('yyyy-MM-dd HH:mm:ss'))|$configFile")
    $lockWriter.Close()
    $lockAcquired = $true
  } catch [System.IO.IOException] {
    $lockInfo = (Get-Content -Path $lockPath -ErrorAction SilentlyContinue | Select-Object -First 1)
    $lockParts = if ($lockInfo) { $lockInfo -split '\|' } else { @() }
    $lockPid = if ($lockParts.Count -gt 0 -and $lockParts[0] -match '^\d+$') { [int]$lockParts[0] } else { 0 }
    $lockProcess = if ($lockPid -gt 0) { Get-Process -Id $lockPid -ErrorAction SilentlyContinue } else { $null }
    # A process with the same PID that started after the lock was written is a different process (PID reuse)
    $lockStarted = [datetime]::MinValue
    if ($lockParts.Count -gt 2 -and [datetime]::TryParse($lockParts[2], [ref]$lockStarted) -and $lockProcess) {
      if ($lockProcess.StartTime -gt $lockStarted.AddSeconds(30)) { $lockProcess = $null }
    }
    if ($lockProcess -and $lockProcess.ProcessName -match 'pwsh|powershell') {
      Write-Error "Another run is in progress for Proxy VM '$proxyVM' (PID $lockPid, started $($lockParts[2]), config $($lockParts[3])). Lock file: $lockPath. If that run is no longer running, delete the lock file."
      exit 16
    }
    Write-Host "Removing a stale lock from a run that is no longer running (PID $lockPid): $lockPath" -foregroundcolor yellow
    Remove-Item -Path $lockPath -Force -ErrorAction SilentlyContinue
  }
}
if (-not $lockAcquired) {
  Write-Error "Could not create the lock file $lockPath, exiting..."
  exit 16
}
# Everything from here to the end of the script runs inside this try, so the lock is released by the
# finally block at the very end, including when a step calls exit N on an error.
try {

# Delete log files older than 60 days only on runs that may perform work. -ResumePlanOnly is read-only.
if (-not $ResumePlanOnly) {
  $logRetentionDays = 60
  $logCutoff = $date.AddDays(-$logRetentionDays)
  Get-ChildItem -Path $logDir -Filter "${logFilename}*.log" -ErrorAction SilentlyContinue |
    Where-Object { $_.LastWriteTime -lt $logCutoff } |
    ForEach-Object {
      Write-Host "Deleting log older than $logRetentionDays days: $($_.Name)"
      Remove-Item $_.FullName -Force
    }
}

# IRIS freeze / thaw commands - derived from irisName or config
if ($irisName) {
  $EPIC_FREEZE_CMD = "sudo /epic/${irisName}/bin/instfreeze"
  $EPIC_THAW_CMD = "sudo /epic/${irisName}/bin/instthaw"
} else {
  $EPIC_FREEZE_CMD = $EPIC_FREEZE
  $EPIC_THAW_CMD = $EPIC_THAW
}
# Auto-thaw fires after 8 min as a safety net in case the script fails before sending thaw
$epicAutoThawMins = 8
$EPIC_AUTOTHAW_CMD = "nohup sh -c '(sleep ${epicAutoThawMins}m && ${EPIC_THAW_CMD}) > /dev/null 2>&1 &'"
$epicFreezeStart = $null

# Email subject derived from config + irisName + date
if ($irisName) {
  $emailSubject = $emailSubject + " - " + $irisName + " - " + $date.ToString("yyyy-MM-dd HH:mm")
} else {
  $emailSubject = $emailSubject + " - " + $date.ToString("yyyy-MM-dd HH:mm")
}

# MOUNT_LIST, VG_LIST, LV_LIST - derived from irisName or config
if ($irisName) {
  $MOUNT_LIST = @('/' + $irisName + '01')
  $VG_LIST = @($irisName + 'vg')
  $LV_LIST = @('lv_' + $irisName)
} else {
  $MOUNT_LIST = $MOUNTS
  $VG_LIST = $VGS
  $LV_LIST = $LVS
}

# Dev-Mapper paths derived from VG and LV lists
$DEVMAPPER_LIST = @(for ($i = 0; $i -lt $VG_LIST.count; $i++) {
  "/dev/mapper/$($VG_LIST[$i])-$($LV_LIST[$i])"
})

##### END - VARIABLES #####

# Deletes Azure snapshots older than a cutoff date (snapDaysToKeep). Disks are not deleted by age,
# see Get-PreviousAzureDisks and Remove-AzureDiskList.
# Only touches resources named exactly <base name>-<NameSuffix>-<yyyy-MM-dd_HHmm>,
# i.e. the ones this script creates. Anything else in the resource group is left alone.
function Remove-ExpiredAzureResources {
  param (
    [string]$ResourceGroup,
    [array]$Resources,
    [string]$NameSuffix,
    [datetime]$CutoffDate,
    [int]$RetentionDays,
    [ValidateSet('snapshot','disk')]
    [string]$ResourceType,
    [array]$BaseNames,
    [string]$ProtectedDateString = ''
  )
  $deletedCount = 0
  $keptCount = 0
  $groupedResources = @{}
  foreach ($baseName in $BaseNames) {
    $namePattern = '^' + [regex]::Escape($baseName) + '-' + [regex]::Escape($NameSuffix) + '-(\d{4}-\d{2}-\d{2}_\d{4})$'
    foreach ($resource in $Resources) {
      if ($resource.Name -match $namePattern) {
        $dateKey = $matches[1]
        $dateStamp, $time = $dateKey -split '_'
        $time = $time.Insert(2, ':')
        $resourceDate = [datetime]::ParseExact("$dateStamp $time", 'yyyy-MM-dd HH:mm', $null)
        if (-not $groupedResources.ContainsKey($dateKey)) {
          $groupedResources[$dateKey] = @{ Date = $resourceDate; Items = @() }
        }
        $groupedResources[$dateKey].Items += @{ Name = $resource.Name; Date = $resourceDate }
      }
    }
  }
  foreach ($dateKey in ($groupedResources.Keys | Sort-Object)) {
    $group = $groupedResources[$dateKey]
    $resourceDate = $group.Date
    $expired = $resourceDate -lt $CutoffDate -and $dateKey -ne $ProtectedDateString
    if ($dateKey -eq $ProtectedDateString) {
      Write-Host "  $dateKey (keeping the run being resumed):" -foregroundcolor green
    } elseif ($expired) {
      Write-Host "  $dateKey (expired):" -foregroundcolor yellow
    } else {
      Write-Host "  $dateKey (keeping):" -foregroundcolor green
    }
    foreach ($item in $group.Items) {
      if ($expired) {
        Write-Host "    Deleting: $($item.Name)"
        try {
          if ($ResourceType -eq 'snapshot') {
            $result = Remove-AzSnapshot -ResourceGroupName $ResourceGroup -SnapshotName $item.Name -Force -ErrorAction Stop
          } else {
            $result = Remove-AzDisk -ResourceGroupName $ResourceGroup -DiskName $item.Name -Force -ErrorAction Stop
          }
          Write-Host "    Deletion result: $($result.Status)"
          $deletedCount++
        } catch {
          Write-Host "    WARNING: Failed to delete $($item.Name) - $($_.Exception.Message)" -foregroundcolor red
        }
      } else {
        Write-Host "    $($item.Name)"
        $keptCount++
      }
    }
  }
  Write-Host "${ResourceType} cleanup summary: $deletedCount deleted, $keptCount kept" -foregroundcolor green
}

# Lists the Managed Disks this script created in an earlier run, from a list of disks in a resource group.
# Only disks named exactly <base name>-<DiskSuffix>-<yyyy-MM-dd_HHmm> are returned, and never the
# disks of the current run ($CurrentDateString). Nothing is deleted here.
function Get-PreviousAzureDisks {
  param (
    [array]$Resources,
    [string]$DiskSuffix,
    [array]$BaseNames,
    [string]$CurrentDateString
  )
  $previous = @()
  foreach ($baseName in $BaseNames) {
    $namePattern = '^' + [regex]::Escape($baseName) + '-' + [regex]::Escape($DiskSuffix) + '-(\d{4}-\d{2}-\d{2}_\d{4})$'
    foreach ($resource in $Resources) {
      if ($resource.Name -match $namePattern) {
        $dateKey = $matches[1]
        if ($dateKey -ne $CurrentDateString) {
          $previous += [pscustomobject]@{ Name = $resource.Name; BaseName = $baseName; DateKey = $dateKey }
        }
      }
    }
  }
  return @($previous | Sort-Object DateKey, Name)
}

# Deletes the Managed Disks in a list from Get-PreviousAzureDisks.
# For the restored staging disks pass SnapshotSuffix and SnapshotResourceGroup: an instant access snapshot
# depends on its source disk until the snapshot's background copy completes, so a restored disk is kept
# until the matching snapshot reports CompletionPercent 100.
# A disk that is still attached to a VM is kept. Background copies are not a reason to keep a disk.
# The safety checks run one disk at a time. The deletes then run in the background, MaxParallel at a time:
# as soon as one finishes the next one starts. A delete that takes longer than DeleteTimeoutMins is
# stopped and the disk is reported as kept.
# Returns an object with Deleted (names) and Kept (objects with Name and Reason) for the final summary.
function Remove-AzureDiskList {
  param (
    [string]$ResourceGroup,
    [array]$Disks,
    [string]$DiskSuffix,
    [string]$CurrentDateString,
    [array]$ProtectedNames,
    [string]$SnapshotSuffix,
    [string]$SnapshotResourceGroup,
    [int]$MaxParallel = 4,
    [int]$DeleteTimeoutMins = 15
  )
  $deleted = @()
  $kept = @()
  $toDelete = @()
  # All snapshots in the snapshot resource group, read once, to find the ones taken from each disk
  $allSnapshots = @()
  if ($SnapshotSuffix) {
    $allSnapshots = @(Get-AzSnapshot -ResourceGroupName $SnapshotResourceGroup -ErrorAction SilentlyContinue)
  }
  foreach ($disk in $Disks) {
    # Only ever delete a disk named exactly <base name>-<DiskSuffix>-<datestamp> from an earlier run.
    # This is checked again here, right before the delete, on top of how the list was built.
    $expectedName = "$($disk.BaseName)-${DiskSuffix}-$($disk.DateKey)"
    if ($disk.Name -ne $expectedName -or $disk.DateKey -eq $CurrentDateString -or $ProtectedNames -contains $disk.Name) {
      $reason = "not a disk from a previous run of this script, left alone"
      Write-Host "    Keeping: $($disk.Name) - $reason" -foregroundcolor yellow
      $kept += [pscustomobject]@{ Name = $disk.Name; Reason = $reason }
      continue
    }
    # Look at the disk itself: only delete a disk that is not attached to a VM
    $diskNow = Get-AzDisk -DiskName $disk.Name -ResourceGroupName $ResourceGroup -ErrorAction SilentlyContinue
    if (-not $diskNow) {
      $reason = "not found, already deleted"
      Write-Host "    Skipping: $($disk.Name) - $reason"
      $kept += [pscustomobject]@{ Name = $disk.Name; Reason = $reason }
      continue
    }
    if ($diskNow.ManagedBy -or $diskNow.DiskState -eq 'Attached') {
      $attachedTo = if ($diskNow.ManagedBy) { $diskNow.ManagedBy.Split('/')[-1] } else { 'a VM' }
      $reason = "still attached to $attachedTo"
      Write-Host "    Keeping: $($disk.Name) - $reason" -foregroundcolor yellow
      $kept += [pscustomobject]@{ Name = $disk.Name; Reason = $reason }
      continue
    }
    # A disk from a previous run is deleted even if its own background copy is still running: once the
    # new disks are mounted nothing uses it. The one dependency is a restored staging disk that is the
    # source of a snapshot which is still copying (checked below).
    if ($SnapshotSuffix) {
      # An instant access snapshot depends on its source disk until the snapshot's background copy finishes.
      # Find every snapshot taken from this disk (by the snapshot's source disk, not just by name) and keep
      # the disk while any of them is still copying. The snapshot this script names is also checked.
      $dependents = @($allSnapshots | Where-Object { $_.CreationData.SourceResourceId -and $_.CreationData.SourceResourceId -eq $diskNow.Id })
      $snapshotName = "$($disk.BaseName)-${SnapshotSuffix}-$($disk.DateKey)"
      $namedSnapshot = Get-AzSnapshot -ResourceGroupName $SnapshotResourceGroup -SnapshotName $snapshotName -ErrorAction SilentlyContinue
      if ($namedSnapshot -and -not ($dependents | Where-Object { $_.Name -eq $namedSnapshot.Name })) {
        $dependents += $namedSnapshot
      }
      $stillCopying = @($dependents | Where-Object { $null -ne $_.CompletionPercent -and $_.CompletionPercent -lt 100 })
      if ($stillCopying.Count -gt 0) {
        $reason = "snapshot $($stillCopying[0].Name) is still copying ($($stillCopying[0].CompletionPercent)%)"
        Write-Host "    Keeping: $($disk.Name) - $reason" -foregroundcolor yellow
        $kept += [pscustomobject]@{ Name = $disk.Name; Reason = $reason }
        continue
      }
    }
    $toDelete += $disk
  }

  # Delete in the background, MaxParallel at a time, starting the next one as soon as any one finishes
  $outcome = @{}
  if ($toDelete.Count -gt 0) {
    $deleteStart = Get-Date
    Write-Host "    Deleting $($toDelete.Count) disk(s), up to $MaxParallel at a time..."
    $queue = [System.Collections.Generic.Queue[object]]::new()
    foreach ($d in $toDelete) { $queue.Enqueue($d) }
    $running = @()
    while ($queue.Count -gt 0 -or $running.Count -gt 0) {
      while ($queue.Count -gt 0 -and $running.Count -lt $MaxParallel) {
        $d = $queue.Dequeue()
        Write-Host "    Deleting: $($d.Name)"
        try {
          $job = Remove-AzDisk -ResourceGroupName $ResourceGroup -DiskName $d.Name -Force -AsJob -ErrorAction Stop
          $running += [pscustomobject]@{ Job = $job; Disk = $d; Start = Get-Date }
        } catch {
          Write-Host "    WARNING: Failed to start the delete of $($d.Name) - $($_.Exception.Message)" -foregroundcolor red
          $outcome[$d.Name] = [pscustomobject]@{ Deleted = $false; Reason = "delete failed to start: $($_.Exception.Message)" }
        }
      }
      if ($running.Count -eq 0) { continue }
      [void](Wait-Job -Job @($running | ForEach-Object { $_.Job }) -Any -Timeout 15)
      $stillRunning = @()
      foreach ($r in $running) {
        $secs = [math]::Round(((Get-Date) - $r.Start).TotalSeconds)
        if ($r.Job.State -eq 'Completed' -or $r.Job.State -eq 'Failed' -or $r.Job.State -eq 'Stopped') {
          $jobErr = $null
          [void](Receive-Job -Job $r.Job -ErrorAction SilentlyContinue -ErrorVariable jobErr)
          $errText = ''
          if ($jobErr) { $errText = (@($jobErr) | ForEach-Object { $_.ToString() }) -join '; ' }
          if ($r.Job.State -eq 'Failed' -and -not $errText) {
            $errText = [string]$r.Job.ChildJobs[0].JobStateInfo.Reason.Message
          }
          if ($r.Job.State -eq 'Completed' -and -not $errText) {
            Write-Host "    Deleted: $($r.Disk.Name) (${secs}s)" -foregroundcolor green
            $outcome[$r.Disk.Name] = [pscustomobject]@{ Deleted = $true; Reason = '' }
          } else {
            if (-not $errText) { $errText = "job ended as $($r.Job.State)" }
            Write-Host "    WARNING: Failed to delete $($r.Disk.Name) - $errText" -foregroundcolor red
            $outcome[$r.Disk.Name] = [pscustomobject]@{ Deleted = $false; Reason = "delete failed: $errText" }
          }
          Remove-Job -Job $r.Job -Force -ErrorAction SilentlyContinue
        } elseif (((Get-Date) - $r.Start).TotalMinutes -gt $DeleteTimeoutMins) {
          Stop-Job -Job $r.Job -ErrorAction SilentlyContinue
          Remove-Job -Job $r.Job -Force -ErrorAction SilentlyContinue
          Write-Host "    WARNING: The delete of $($r.Disk.Name) did not finish in $DeleteTimeoutMins minutes, stopped waiting" -foregroundcolor red
          $outcome[$r.Disk.Name] = [pscustomobject]@{ Deleted = $false; Reason = "delete did not finish in $DeleteTimeoutMins minutes" }
        } else {
          $stillRunning += $r
        }
      }
      $running = $stillRunning
    }
    Write-Host "    Delete step took $([math]::Round(((Get-Date) - $deleteStart).TotalSeconds))s for $($toDelete.Count) disk(s)"
    # Report in the original order
    foreach ($d in $toDelete) {
      if ($outcome[$d.Name].Deleted) { $deleted += $d.Name }
      else { $kept += [pscustomobject]@{ Name = $d.Name; Reason = $outcome[$d.Name].Reason } }
    }
  }
  return [pscustomobject]@{ Deleted = $deleted; Kept = $kept }
}

# Prints one status line per poll for a step that waits on several disks, then the disks still waiting.
# e.g. "2026-12-22 00:50:54: Restored disks hydrating: 1 of 4 complete, 3 waiting, overall 25% (00:03:40 elapsed, next poll in 30s)"
# $Pending is a list of hashtables with Name, Pct and optionally Access. Completed disks count as 100%.
function Write-PollStatus {
  param (
    [string]$Label,
    [int]$Done,
    [int]$Total,
    [array]$Pending,
    [int]$ElapsedSecs,
    [int]$NextPollSecs
  )
  $pctSum = $Done * 100
  foreach ($p in $Pending) {
    if ($p.Pct) { $pctSum += $p.Pct }
  }
  $overall = if ($Total -gt 0) { [math]::Round($pctSum / $Total) } else { 0 }
  $elapsedText = '{0:hh\:mm\:ss}' -f [timespan]::FromSeconds($ElapsedSecs)
  $time = Get-Date -format "yyyy-MM-dd HH:mm:ss"
  Write-Host "${time}: ${Label}: $Done of $Total complete, $(@($Pending).Count) waiting, overall ${overall}% (${elapsedText} elapsed, next poll in ${NextPollSecs}s)"
  foreach ($p in $Pending) {
    $accessText = if ($p.Access) { ", access: $($p.Access)" } else { '' }
    $pctText = if ($null -ne $p.Pct) { "$($p.Pct)%" } else { 'n/a' }
    Write-Host "  $($p.Name): ${pctText}${accessText}"
  }
}

# Sends the IRIS ODB thaw command via SSH if Epic commands are enabled
function Send-EpicThawCommand {
  if ($executeEpicCommands) {
    Write-Host "Sending command to thaw IRIS ODB..." -foregroundcolor cyan
    $thawResult = ssh ${EPIC_PRD_USER}@${EPIC_PRD_SERVER} ${EPIC_THAW_CMD} 2>&1
    Write-Host "Thaw result: $thawResult"
    # Log how long Epic was frozen. Only a warning if it ran past the auto-thaw, the run is not failed.
    if ($epicFreezeStart) {
      $frozenFor = (Get-Date) - $epicFreezeStart
      Write-Host ("Epic was frozen for {0}m {1}s, auto-thaw is set to {2} minutes" -f [math]::Floor($frozenFor.TotalMinutes), $frozenFor.Seconds, $epicAutoThawMins)
      if ($frozenFor.TotalMinutes -gt $epicAutoThawMins) {
        Write-Host "WARNING: Epic was frozen longer than the $epicAutoThawMins minute auto-thaw, so the auto-thaw may have released it before the snapshot or restore point was complete. The backup may not be consistent." -foregroundcolor red
      }
      $script:epicFreezeStart = $null
    }
    if ($LASTEXITCODE -eq 0) {
      # Cleared only when the thaw command succeeded, so the finally block below retries a failed thaw
      $script:epicFrozen = $false
    } else {
      Write-Host "WARNING: the thaw command returned exit code $LASTEXITCODE. The 8 minute auto-thaw is the fallback." -foregroundcolor red
    }
  }
}

# Calls the attachDetachDataDisks REST API to attach/detach disks from a VM.
# Uses Invoke-AzRestMethod instead of Update-AzVM to avoid requiring NIC join permissions.
# The VM's real data disks are the source of truth: after each call the VM is read back, and only the
# disks that are not yet in the wanted state are sent again. If disks are still not attached (attach) or
# still attached (detach) after MaxRetries calls, the function returns Success = $false.
function Invoke-AttachDetachDataDisks {
  param(
    [string]$SubscriptionId,
    [string]$ResourceGroup,
    [string]$VMName,
    [hashtable]$Body,
    [int]$MaxRetries = 4,
    [ValidateSet('attach', 'detach')]
    [string]$Operation = 'attach'
  )
  $apiVersion = '2026-04-01'
  $vmPath = "/subscriptions/$SubscriptionId/resourceGroups/$ResourceGroup/providers/Microsoft.Compute/virtualMachines/$VMName"
  $apiPath = "${vmPath}/attachDetachDataDisks?api-version=$apiVersion"
  $listKey = if ($Operation -eq 'attach') { 'dataDisksToAttach' } else { 'dataDisksToDetach' }
  $remaining = @($Body[$listKey])

  for ($attempt = 1; $attempt -le $MaxRetries; $attempt++) {
    if ($attempt -gt 1) {
      $randomInterval = Get-Random -Minimum 20 -Maximum 60
      Write-Host "  Retry $attempt/$MaxRetries for $($remaining.Count) disk(s) - waiting ${randomInterval}s before next attempt..."
      Start-Sleep -Seconds $randomInterval
    }
    $jsonBody = @{ $listKey = $remaining } | ConvertTo-Json -Depth 5
    try {
      Write-Host "  Calling attachDetachDataDisks REST API to $Operation $($remaining.Count) disk(s) (attempt $attempt/$MaxRetries)..."
      $response = Invoke-AzRestMethod -Method POST -Path $apiPath -Payload $jsonBody -ErrorAction Stop
      if ($response.StatusCode -eq 200) {
        Write-Host "  API returned 200 - operation completed synchronously" -foregroundcolor green
      } elseif ($response.StatusCode -eq 202) {
        Write-Host "  API returned 202 - operation accepted, polling for completion..."
        # Azure-AsyncOperation reports an explicit status (InProgress, Succeeded, Failed, Canceled),
        # so it is preferred. Location reports 202 while running and the final result when done.
        $asyncUrl = ($response.Headers | Where-Object { $_.Key -eq 'Azure-AsyncOperation' }).Value | Select-Object -First 1
        $locationUrl = ($response.Headers | Where-Object { $_.Key -eq 'Location' }).Value | Select-Object -First 1
        $pollUrl = if ($asyncUrl) { $asyncUrl } else { $locationUrl }
        if ($pollUrl) {
          $pollCount = 0
          $pollMax = 60
          $done = $false
          while (-not $done -and $pollCount -lt $pollMax) {
            $pollCount++
            Start-Sleep -Seconds 10
            $pollResponse = Invoke-AzRestMethod -Method GET -Uri $pollUrl -ErrorAction Stop
            $pollBody = $pollResponse.Content | ConvertFrom-Json -ErrorAction SilentlyContinue
            if ($asyncUrl) {
              switch ($pollBody.status) {
                'Succeeded' { Write-Host "  Async operation succeeded" -foregroundcolor green; $done = $true }
                { $_ -in @('Failed', 'Canceled') } {
                  $errorMsg = if ($pollBody.error.message) { $pollBody.error.message } else { $pollResponse.Content }
                  Write-Host "  Async operation $($pollBody.status): $errorMsg" -foregroundcolor red
                  $done = $true
                }
                default {
                  if ($pollCount % 3 -eq 0) { Write-Host "  Still in progress... ($($pollCount * 10)s elapsed)" }
                }
              }
            } else {
              if ($pollResponse.StatusCode -eq 202) {
                if ($pollCount % 3 -eq 0) { Write-Host "  Still in progress... ($($pollCount * 10)s elapsed)" }
              } elseif ($pollResponse.StatusCode -in @(200, 204)) {
                Write-Host "  Async operation completed ($($pollResponse.StatusCode))" -foregroundcolor green
                $done = $true
              } else {
                $errorMsg = if ($pollBody.error.message) { $pollBody.error.message } else { $pollResponse.Content }
                Write-Host "  Async operation returned $($pollResponse.StatusCode): $errorMsg" -foregroundcolor red
                $done = $true
              }
            }
          }
          if (-not $done) {
            Write-Host "  Polling timed out after $($pollMax * 10)s, checking the VM's disks" -foregroundcolor yellow
          }
        } else {
          Write-Host "  No Azure-AsyncOperation or Location header in the 202 response, checking the VM's disks" -foregroundcolor yellow
        }
      } else {
        $errorContent = $response.Content | ConvertFrom-Json -ErrorAction SilentlyContinue
        $errorMsg = if ($errorContent.error.message) { $errorContent.error.message } else { $response.Content }
        Write-Host "  API returned $($response.StatusCode): $errorMsg" -foregroundcolor red
      }
    } catch {
      Write-Host "  Error during $Operation - $($_.Exception.Message)" -foregroundcolor red
    }

    # Whatever the API said, read the VM's data disks and work out which disks still need the operation
    try {
      $vmResponse = Invoke-AzRestMethod -Method GET -Path "${vmPath}?api-version=$apiVersion" -ErrorAction Stop
      $vmJson = $vmResponse.Content | ConvertFrom-Json -ErrorAction Stop
      $attachedIds = @($vmJson.properties.storageProfile.dataDisks | ForEach-Object { $_.managedDisk.id })
    } catch {
      Write-Host "  Could not read the VM's data disks - $($_.Exception.Message)" -foregroundcolor red
      continue
    }
    if ($Operation -eq 'attach') {
      $remaining = @($remaining | Where-Object { $attachedIds -notcontains $_.diskId })
    } else {
      $remaining = @($remaining | Where-Object { $attachedIds -contains $_.diskId })
    }
    if ($remaining.Count -eq 0) {
      Write-Host "  VM check: all disks are $(if ($Operation -eq 'attach') { 'attached' } else { 'detached' })" -foregroundcolor green
      return @{ Success = $true }
    }
    $stillText = if ($Operation -eq 'attach') { 'not attached yet' } else { 'still attached' }
    Write-Host "  VM check: $($remaining.Count) disk(s) ${stillText}:" -foregroundcolor yellow
    foreach ($r in $remaining) { Write-Host "    $($r.diskId.Split('/')[-1])" }
  }

  $stillText = if ($Operation -eq 'attach') { 'not attached' } else { 'still attached' }
  $names = ($remaining | ForEach-Object { $_.diskId.Split('/')[-1] }) -join ', '
  return @{ Success = $false; Error = "After $MaxRetries attempt(s), $($remaining.Count) disk(s) are $stillText to ${VMName}: $names" }
}

# Lists every subscription the current identity (Managed Identity) can see.
# Used to help troubleshoot a "subscription not found" error. Only subscriptions where
# the identity has at least one role assignment are returned by Get-AzSubscription.
function Show-AzVisibleSubscriptions {
  Write-Host ""
  Write-Host "These are all the subscriptions the current Managed Identity can see:" -foregroundcolor yellow
  try {
    $visibleSubs = @(Get-AzSubscription -ErrorAction Stop)
    if ($visibleSubs.Count -eq 0) {
      Write-Host "  (none) - the Managed Identity has no role assignment on any subscription" -foregroundcolor red
    } else {
      $visibleSubs | Format-Table Name, Id, State, TenantId -AutoSize | Out-String -Width 200 | Write-Host
    }
  } catch {
    Write-Host "  Unable to list subscriptions: $($_.Exception.Message)" -foregroundcolor red
  }
  Write-Host "Check the subscription IDs in the config file and the Managed Identity role assignments." -foregroundcolor yellow
}

# Rebuilds the names of this run's snapshots, restored disks and cloned disks from $dateString.
# Called once when the names are first built, and again when -ResumeLastRun switches to an earlier run.
function Update-RunNames {
  foreach ($disk in $sourceDisks) {
    $sourceDiskToSnapshot[$disk] = "$($sourceDiskBase[$disk])-${sourceSnapshotSuffix}-${dateString}"
    $sourceDiskToTargetDisk[$disk] = "$($sourceDiskBase[$disk])-${targetDiskSuffix}-${dateString}"
    $sourceDiskToRestored[$disk] = "$($sourceDiskBase[$disk])-${restoredDiskSuffix}-${dateString}"
  }
}

# Reads the disk restore points of a restore point and reports which are ready to restore from.
# Also fills $diskRestorePointMap (source disk name to disk restore point ID).
# Returns Ready (disk names), Pending (Name, Pct, Access) and Missing (source disks with no disk restore point).
function Get-DiskRestorePointStatus {
  param([string]$RestorePointName)
  $rp = Get-AzRestorePoint -ResourceGroupName $sourceResourceGroup `
    -RestorePointCollectionName $restorePointCollectionName `
    -Name $RestorePointName -InstanceView -ErrorAction Stop
  $ready = @()
  $pending = @()
  $seen = @()
  foreach ($dataDisk in $rp.SourceMetadata.StorageProfile.DataDisks) {
    $diskName = $dataDisk.ManagedDisk.Id.Split('/')[-1]
    if ($sourceDisks -contains $diskName) {
      $diskRestorePointMap[$diskName] = $dataDisk.DiskRestorePoint.Id
      $seen += $diskName
      $drpResponse = Invoke-AzRestMethod -Path "$($dataDisk.DiskRestorePoint.Id)?api-version=2026-03-02" -Method GET
      $drpProps = ($drpResponse.Content | ConvertFrom-Json).properties
      if ($drpProps.completionPercent -eq 100 -and $drpProps.snapshotAccessState -eq 'Available') {
        $ready += $diskName
      } else {
        $pending += @{ Name = $diskName; Pct = $drpProps.completionPercent; Access = $drpProps.snapshotAccessState }
      }
    }
  }
  $missing = @($sourceDisks | Where-Object { $seen -notcontains $_ })
  return [pscustomobject]@{ Ready = $ready; Pending = $pending; Missing = $missing }
}

# Azure exposes the restore points in a collection through GET on the collection with
# $expand=restorePoints, not through a GET on the nested /restorePoints path. Used by resume,
# the creation throttle check, and age-based cleanup.
function Get-CollectionRestorePoints {
  $rpcArmId = "/subscriptions/$sourceSubscriptionId/resourceGroups/$sourceResourceGroup/providers/Microsoft.Compute/restorePointCollections/$restorePointCollectionName"
  $rpcUri = "${rpcArmId}?api-version=2026-04-01&`$expand=restorePoints"
  $response = Invoke-AzRestMethod -Path $rpcUri -Method GET -ErrorAction Stop
  if ($response.StatusCode -ne 200) {
    $errorBody = $response.Content | ConvertFrom-Json -ErrorAction SilentlyContinue
    $detail = if ($errorBody.error.message) { $errorBody.error.message } else { $response.Content }
    throw "Restore point collection GET returned HTTP $($response.StatusCode): $detail"
  }
  $collection = $response.Content | ConvertFrom-Json -ErrorAction Stop
  return @($collection.properties.restorePoints)
}

# Resume support. Finds the newest run (datestamp) that is newer than the one mounted on the Proxy VM and
# has restore points, restored disks, snapshots or cloned disks in Azure. Nothing is changed.
# A run is identified by the datestamp in the names of everything it created.
function Get-ResumeRun {
  $runs = @{}
  $newRun = { param($key) [pscustomobject]@{ DateKey = $key; RestorePoint = $false; Restored = 0; Snapshots = 0; Clones = 0 } }
  $snapshotRG = if ($restoreViaSnapshot) { $stagingResourceGroup } else { $sourceResourceGroup }

  # Source subscription: restore points, restored disks and snapshots
  if ($sourceSubscriptionId -ne $targetSubscriptionId) { [void](Set-AzContext -Subscription $sourceSubscriptionId -ErrorAction Stop) }
  if ($useRestorePoints -and $restorePointCollectionName) {
    try {
      foreach ($rp in @(Get-CollectionRestorePoints)) {
        if ($rp.name -match ('^' + [regex]::Escape($restorePointNamePrefix) + '-(\d{4}-\d{2}-\d{2}_\d{4})$')) {
          $key = $matches[1]
          if (-not $runs.ContainsKey($key)) { $runs[$key] = & $newRun $key }
          $runs[$key].RestorePoint = $true
        }
      }
    } catch {
      if ($_.Exception.Message -match '404|NotFound|not found') {
        Write-Host "  Restore point collection not found; checking disks and snapshots instead" -foregroundcolor yellow
      } else {
        throw "Could not list the restore points: $($_.Exception.Message)"
      }
    }
  }
  $snapshots = @(Get-AzSnapshot -ResourceGroup $snapshotRG -ErrorAction Stop)
  foreach ($s in @(Get-PreviousAzureDisks -Resources $snapshots -DiskSuffix $sourceSnapshotSuffix -BaseNames $diskBaseNames -CurrentDateString 'none')) {
    if (-not $runs.ContainsKey($s.DateKey)) { $runs[$s.DateKey] = & $newRun $s.DateKey }
    $runs[$s.DateKey].Snapshots++
  }
  if ($restoreViaSnapshot) {
    $restored = @(Get-AzDisk -ResourceGroup $stagingResourceGroup -ErrorAction Stop)
    foreach ($d in @(Get-PreviousAzureDisks -Resources $restored -DiskSuffix $restoredDiskSuffix -BaseNames $diskBaseNames -CurrentDateString 'none')) {
      if (-not $runs.ContainsKey($d.DateKey)) { $runs[$d.DateKey] = & $newRun $d.DateKey }
      $runs[$d.DateKey].Restored++
    }
  }

  # Target subscription: the cloned disks, and which of them are attached to the Proxy VM
  if ($sourceSubscriptionId -ne $targetSubscriptionId) { [void](Set-AzContext -Subscription $targetSubscriptionId -ErrorAction Stop) }
  $clones = @(Get-AzDisk -ResourceGroup $targetResourceGroup -ErrorAction Stop)
  foreach ($d in @(Get-PreviousAzureDisks -Resources $clones -DiskSuffix $targetDiskSuffix -BaseNames $diskBaseNames -CurrentDateString 'none')) {
    if (-not $runs.ContainsKey($d.DateKey)) { $runs[$d.DateKey] = & $newRun $d.DateKey }
    $runs[$d.DateKey].Clones++
  }
  $proxy = Get-AzVM -ResourceGroupName $targetResourceGroup -Name $proxyVM -ErrorAction Stop
  $attached = @($proxy.StorageProfile.DataDisks | ForEach-Object { [pscustomobject]@{ Name = $_.Name } })
  $attachedRuns = @(Get-PreviousAzureDisks -Resources $attached -DiskSuffix $targetDiskSuffix -BaseNames $diskBaseNames -CurrentDateString 'none')
  $mountedKey = if ($attachedRuns.Count -gt 0) { ($attachedRuns | Sort-Object DateKey | Select-Object -Last 1).DateKey } else { $null }
  # A run whose disks are attached but whose file systems are not mounted (a run stopped before the mount)
  # is not finished, so it does not count as the run in use and can be the one that is resumed.
  if ($mountedKey -and $IsLinux) {
    $allMounted = $true
    foreach ($m in $MOUNT_LIST) {
      mountpoint -q "${MOUNT_BASE}${m}" 2>$null
      if ($LASTEXITCODE -ne 0) { $allMounted = $false }
    }
    if (-not $allMounted) {
      $olderAttached = @($attachedRuns | Where-Object { $_.DateKey -ne $mountedKey } | Sort-Object DateKey)
      $mountedKey = if ($olderAttached.Count -gt 0) { ($olderAttached | Select-Object -Last 1).DateKey } else { $null }
    }
  }
  if ($sourceSubscriptionId -ne $targetSubscriptionId) { [void](Set-AzContext -Subscription $sourceSubscriptionId -ErrorAction Stop) }

  $newer = @($runs.Values | Where-Object { -not $mountedKey -or [string]::CompareOrdinal($_.DateKey, $mountedKey) -gt 0 } | Sort-Object DateKey -Descending)
  return [pscustomobject]@{ MountedKey = $mountedKey; Run = ($newer | Select-Object -First 1); Newer = $newer }
}

# An absent resource is expected during resume discovery. Other Azure errors are not: fail discovery
# rather than reporting the resource as missing and accidentally trying to create it again.
function Get-OptionalResumeResource {
  param([string]$ResourceType, [string]$ResourceGroup, [string]$Name)
  try {
    if ($ResourceType -eq 'disk') {
      return Get-AzDisk -DiskName $Name -ResourceGroupName $ResourceGroup -ErrorAction Stop
    }
    return Get-AzSnapshot -SnapshotName $Name -ResourceGroupName $ResourceGroup -ErrorAction Stop
  } catch {
    if ($_.Exception.Message -match '404|ResourceNotFound|NotFound|not found') { return $null }
    throw
  }
}

# Resume support. Reads the state in Azure of one run and says what the next step is.
function Get-ResumeStatus {
  param([string]$DateKey, [bool]$HasRestorePoint)
  $snapshotRG = if ($restoreViaSnapshot) { $stagingResourceGroup } else { $sourceResourceGroup }
  $pct = { param($o) if ($null -ne $o.CompletionPercent) { [int]$o.CompletionPercent } else { 100 } }
  $s = [ordered]@{ DateKey = $DateKey; Age = $null; RestorePoint = $false; DrpReady = 0; DrpTotal = $diskCount
    Restored = @(); Snapshots = @(); Clones = @(); Attached = 0; Mounted = $null; MountTotal = $MOUNT_LIST.Count
    Next = ''; CanResume = $true }
  $s.Age = (Get-Date) - [datetime]::ParseExact($DateKey, 'yyyy-MM-dd_HHmm', $null)

  if ($sourceSubscriptionId -ne $targetSubscriptionId) { [void](Set-AzContext -Subscription $sourceSubscriptionId -ErrorAction Stop) }
  if ($useRestorePoints -and $HasRestorePoint) {
    $rpName = "${restorePointNamePrefix}-${DateKey}"
    # The restore point was seen in the collection listing. A failure reading it now is an API error,
    # not proof that it is missing; let the caller report exit 19 instead of guessing.
    $s.RestorePoint = $true
    $s.DrpReady = @((Get-DiskRestorePointStatus -RestorePointName $rpName).Ready).Count
  }
  foreach ($disk in $sourceDisks) {
    $base = $sourceDiskBase[$disk]
    if ($restoreViaSnapshot) {
      $d = Get-OptionalResumeResource -ResourceType disk -ResourceGroup $stagingResourceGroup -Name "${base}-${restoredDiskSuffix}-${DateKey}"
      if ($d) { $s.Restored += [pscustomobject]@{ Name = $d.Name; Pct = (& $pct $d) } }
    }
    $sn = Get-OptionalResumeResource -ResourceType snapshot -ResourceGroup $snapshotRG -Name "${base}-${sourceSnapshotSuffix}-${DateKey}"
    if ($sn) { $s.Snapshots += [pscustomobject]@{ Name = $sn.Name; Pct = (& $pct $sn); State = $sn.SnapshotAccessState } }
  }
  if ($sourceSubscriptionId -ne $targetSubscriptionId) { [void](Set-AzContext -Subscription $targetSubscriptionId -ErrorAction Stop) }
  foreach ($disk in $sourceDisks) {
    $c = Get-OptionalResumeResource -ResourceType disk -ResourceGroup $targetResourceGroup -Name "$($sourceDiskBase[$disk])-${targetDiskSuffix}-${DateKey}"
    if ($c) { $s.Clones += [pscustomobject]@{ Name = $c.Name; Pct = (& $pct $c) } }
  }
  $proxy = Get-AzVM -ResourceGroupName $targetResourceGroup -Name $proxyVM -ErrorAction Stop
  $attachedNames = @($proxy.StorageProfile.DataDisks | ForEach-Object { $_.Name })
  $s.Attached = @($s.Clones | Where-Object { $attachedNames -contains $_.Name }).Count
  if ($IsLinux) {
    $mountedCount = 0
    foreach ($m in $MOUNT_LIST) { mountpoint -q "${MOUNT_BASE}${m}" 2>$null; if ($LASTEXITCODE -eq 0) { $mountedCount++ } }
    $s.Mounted = $mountedCount
  }
  if ($sourceSubscriptionId -ne $targetSubscriptionId) { [void](Set-AzContext -Subscription $sourceSubscriptionId -ErrorAction Stop) }

  # Work out the first step that is not finished
  $total = $diskCount
  $hydrating = @($s.Restored | Where-Object { $_.Pct -lt 100 }).Count -gt 0
  if ($s.Clones.Count -eq $total -and $s.Attached -eq $total -and $s.Mounted -eq $s.MountTotal) {
    $next = "nothing left to do except deleting the disks from previous runs"
  } elseif ($s.Clones.Count -eq $total) {
    $next = "swap the Proxy VM's disks (unmount and detach the old ones, attach these) and mount"
  } elseif ($s.Snapshots.Count -eq $total) {
    $next = "create the Proxy VM's disks from the snapshots, swap the disks and mount"
  } elseif ($restoreViaSnapshot -and $s.Restored.Count -eq $total -and $hydrating) {
    $next = "wait for the restored disks to finish hydrating, take the instant access snapshots, create the Proxy VM's disks, swap and mount"
  } elseif ($restoreViaSnapshot -and $s.Restored.Count -eq $total) {
    $next = "take the instant access snapshots, create the Proxy VM's disks, swap and mount"
  } elseif ($s.RestorePoint) {
    $next = if ($restoreViaSnapshot) { "restore the missing disks from the restore point, wait for hydration, take the instant access snapshots, create the Proxy VM's disks, swap and mount" } else { "create the Proxy VM's disks from the restore point, swap and mount" }
  } elseif (-not $useRestorePoints -and $s.Snapshots.Count -gt 0) {
    $next = "the snapshot set is incomplete and can't be finished later, because snapshots are taken inside the Epic freeze. Run the script normally"
    $s.CanResume = $false
  } else {
    $next = "nothing usable was found for this run. Run the script normally"
    $s.CanResume = $false
  }
  $s.Next = $next
  return [pscustomobject]$s
}

# Resume support. Prints what Get-ResumeStatus found, including hydration status.
function Show-ResumePlan {
  param($Status, [string]$MountedKey)
  $total = $diskCount
  $line = { param($label, $text) Write-Host ("  {0,-22} {1}" -f $label, $text) }
  $pctText = {
    param($items)
    $below = @($items | Where-Object { $_.Pct -lt 100 })
    if ($below.Count -eq 0) { 'all complete' } else {
      $avg = [math]::Round((@($items | ForEach-Object { $_.Pct }) | Measure-Object -Average).Average)
      $min = ($items | ForEach-Object { $_.Pct } | Measure-Object -Minimum).Minimum
      "$($below.Count) still copying, average ${avg}%, slowest ${min}%"
    }
  }
  $age = $Status.Age
  Write-Host ""
  if ($restoreViaSnapshot) {
    Write-Host "Restored disk hydration for run $($Status.DateKey):" -foregroundcolor green
    foreach ($disk in $sourceDisks) {
      $restoredName = "$($sourceDiskBase[$disk])-${restoredDiskSuffix}-$($Status.DateKey)"
      $restored = $Status.Restored | Where-Object { $_.Name -eq $restoredName } | Select-Object -First 1
      if ($restored) {
        Write-Host "  ${restoredName}: $($restored.Pct)% complete"
      } else {
        Write-Host "  ${restoredName}: not found" -foregroundcolor yellow
      }
    }
    Write-Host ""
  }
  Write-Host "Resume plan" -foregroundcolor green
  Write-Host ("  Mounted on the Proxy VM now: {0}" -f $(if ($MountedKey) { $MountedKey } else { 'none of our disks' }))
  Write-Host ("  Run found:                   {0} (restore point {1}h {2}m old)" -f $Status.DateKey, [math]::Floor($age.TotalHours), $age.Minutes)
  if ($useRestorePoints) {
    & $line 'restore point' $(if ($Status.RestorePoint) { "found, disk restore points ready $($Status.DrpReady) of $total" } else { 'not found' })
  }
  if ($restoreViaSnapshot) {
    & $line 'restored disks' $(if ($Status.Restored.Count -eq 0) { "0 of $total" } else { "$($Status.Restored.Count) of $total, $(& $pctText $Status.Restored)" })
  }
  & $line 'snapshots' $(if ($Status.Snapshots.Count -eq 0) { "0 of $total" } else { "$($Status.Snapshots.Count) of $total, $(& $pctText $Status.Snapshots)" })
  & $line 'Proxy VM disks' $(if ($Status.Clones.Count -eq 0) { "0 of $total" } else { "$($Status.Clones.Count) of $total, $(& $pctText $Status.Clones)" })
  & $line 'attached to Proxy VM' "$($Status.Attached) of $total"
  & $line 'mounted' $(if ($null -eq $Status.Mounted) { 'not checked on this OS' } else { "$($Status.Mounted) of $($Status.MountTotal) mount point(s)" })
  Write-Host ("  Next: {0}" -f $Status.Next) -foregroundcolor yellow
  Write-Host ""
}

# Standalone cleanup inventory. Only exact names made from the configured source base names and suffixes
# are in scope. A failed Azure read stops inventory before any deletion.
function Get-CleanupInventory {
  $inventory = @()
  $seen = @{}
  $initialContext = (Get-AzContext).Subscription.Id
  try {
    Write-Host ""
    Write-Host "Switching to source subscription $sourceSubscriptionId to look for snapshots, restored disks and restore points" -foregroundcolor green
    Set-AzContext -Subscription $sourceSubscriptionId -ErrorAction Stop | Out-Null
    $sourceSnapshotRGs = @($sourceResourceGroup, $stagingResourceGroup) | Select-Object -Unique
    foreach ($rg in $sourceSnapshotRGs) {
      Write-Host "  Looking for snapshots in resource group $rg"
      foreach ($snapshot in @(Get-AzSnapshot -ResourceGroupName $rg -ErrorAction Stop)) {
        foreach ($match in @(Get-PreviousAzureDisks -Resources @($snapshot) -DiskSuffix $sourceSnapshotSuffix -BaseNames $diskBaseNames -CurrentDateString 'none')) {
          $full = Get-AzSnapshot -ResourceGroupName $rg -SnapshotName $match.Name -ErrorAction Stop
          $key = "$sourceSubscriptionId|$rg|snapshot|$($match.Name)".ToLowerInvariant()
          if (-not $seen.ContainsKey($key)) {
            $inventory += [pscustomobject]@{ Kind = 'Snapshot'; Subscription = $sourceSubscriptionId; RG = $rg; Name = $match.Name; Id = $full.Id; Base = $match.BaseName; DateKey = $match.DateKey; SourceId = $full.CreationData.SourceResourceId; Pct = $full.CompletionPercent; Access = $full.SnapshotAccessState; AttachedTo = ''; Action = 'DELETE'; Reason = ''; Outcome = '' }
            $seen[$key] = $true
          }
        }
      }
    }
    Write-Host "  Looking for restored staging disks in resource group $stagingResourceGroup"
    foreach ($disk in @(Get-AzDisk -ResourceGroupName $stagingResourceGroup -ErrorAction Stop)) {
      foreach ($match in @(Get-PreviousAzureDisks -Resources @($disk) -DiskSuffix $restoredDiskSuffix -BaseNames $diskBaseNames -CurrentDateString 'none')) {
        $full = Get-AzDisk -ResourceGroupName $stagingResourceGroup -DiskName $match.Name -ErrorAction Stop
        $key = "$sourceSubscriptionId|$stagingResourceGroup|disk|$($match.Name)".ToLowerInvariant()
        if (-not $seen.ContainsKey($key)) {
          $inventory += [pscustomobject]@{ Kind = 'RestoredDisk'; Subscription = $sourceSubscriptionId; RG = $stagingResourceGroup; Name = $match.Name; Id = $full.Id; Base = $match.BaseName; DateKey = $match.DateKey; SourceId = $full.CreationData.SourceResourceId; Pct = $full.CompletionPercent; Access = ''; AttachedTo = $full.ManagedBy; Action = 'DELETE'; Reason = ''; Outcome = '' }
          $seen[$key] = $true
        }
      }
    }
    if ($restorePointCollectionName) {
      Write-Host "  Looking for restore points in collection $restorePointCollectionName"
      $collection = $null
      try {
        $collection = Get-AzRestorePointCollection -ResourceGroupName $sourceResourceGroup -Name $restorePointCollectionName -ErrorAction Stop
      } catch {
        if ($_.Exception.Message -notmatch '(?i)(?:HTTP|StatusCode:)\s*404\b|\bResourceNotFound\b|\(NotFound\)') { throw }
      }
      if ($collection) {
        if ($collection.Source.Id -and $sourceVMId -and $collection.Source.Id -ne $sourceVMId) { throw "Restore point collection $restorePointCollectionName belongs to a different VM" }
        foreach ($rp in @(Get-CollectionRestorePoints)) {
          if ($rp.name -match ('^' + [regex]::Escape($restorePointNamePrefix) + '-(\d{4}-\d{2}-\d{2}_\d{4})$')) {
            $inventory += [pscustomobject]@{ Kind = 'RestorePoint'; Subscription = $sourceSubscriptionId; RG = $sourceResourceGroup; Name = $rp.name; Id = $rp.id; Base = ''; DateKey = $matches[1]; SourceId = ''; Pct = $null; Access = ''; AttachedTo = ''; Action = 'DELETE'; Reason = ''; Outcome = '' }
          }
        }
        $inventory += [pscustomobject]@{ Kind = 'Collection'; Subscription = $sourceSubscriptionId; RG = $sourceResourceGroup; Name = $restorePointCollectionName; Id = $collection.Id; Base = ''; DateKey = ''; SourceId = ''; Pct = $null; Access = ''; AttachedTo = ''; Action = 'KEEP'; Reason = 'Collection container remains'; Outcome = '' }
      }
    }
    Write-Host "Switching to target subscription $targetSubscriptionId to look for disks on Proxy VM $proxyVM" -foregroundcolor green
    Set-AzContext -Subscription $targetSubscriptionId -ErrorAction Stop | Out-Null
    $proxy = Get-AzVM -ResourceGroupName $targetResourceGroup -Name $proxyVM -ErrorAction Stop
    $attachedIds = @($proxy.StorageProfile.DataDisks | ForEach-Object { $_.ManagedDisk.Id })
    $proxyId = "/subscriptions/$targetSubscriptionId/resourceGroups/$targetResourceGroup/providers/Microsoft.Compute/virtualMachines/$proxyVM"
    Write-Host "  Looking for cloned disks in resource group $targetResourceGroup"
    foreach ($disk in @(Get-AzDisk -ResourceGroupName $targetResourceGroup -ErrorAction Stop)) {
      foreach ($match in @(Get-PreviousAzureDisks -Resources @($disk) -DiskSuffix $targetDiskSuffix -BaseNames $diskBaseNames -CurrentDateString 'none')) {
        $full = Get-AzDisk -ResourceGroupName $targetResourceGroup -DiskName $match.Name -ErrorAction Stop
        $attachedTo = if ($attachedIds -contains $full.Id) { $proxyId } else { $full.ManagedBy }
        $inventory += [pscustomobject]@{ Kind = 'CloneDisk'; Subscription = $targetSubscriptionId; RG = $targetResourceGroup; Name = $match.Name; Id = $full.Id; Base = $match.BaseName; DateKey = $match.DateKey; SourceId = $full.CreationData.SourceResourceId; Pct = $full.CompletionPercent; Access = ''; AttachedTo = $attachedTo; Action = 'DELETE'; Reason = ''; Outcome = '' }
      }
    }
    return @($inventory)
  } finally {
    if ($initialContext) { Set-AzContext -Subscription $initialContext -ErrorAction Stop | Out-Null }
  }
}

# A resource with a retained dependent may not be deleted until that dependent is fully hydrated.
# Source ID is preferred. Base name and datestamp provide a conservative fallback when Azure omits it.
function Get-CleanupDependents {
  param($Parent, [array]$Inventory)
  switch ($Parent.Kind) {
    'Snapshot' { $childKind = 'CloneDisk' }
    'RestoredDisk' { $childKind = 'Snapshot' }
    'RestorePoint' { $childKind = 'RestoredDisk'; $extraKind = 'CloneDisk' }
    default { return @() }
  }
  $children = @($Inventory | Where-Object { $_.Kind -eq $childKind -or ($extraKind -and $_.Kind -eq $extraKind) })
  return @($children | Where-Object {
    if ($Parent.Kind -eq 'RestorePoint') {
      # The REST ID may have different casing or an API-generated disk restore point path.
      # Same-run fallback is conservative when Azure does not return a comparable source ID.
      $_.DateKey -eq $Parent.DateKey -or ($_.SourceId -and $Parent.Id -and
        $_.SourceId.StartsWith("$($Parent.Id)/diskRestorePoints/", [System.StringComparison]::OrdinalIgnoreCase))
    } elseif ($_.SourceId -and $Parent.Id) { $_.SourceId -eq $Parent.Id }
    else { $_.Base -eq $Parent.Base -and $_.DateKey -eq $Parent.DateKey }
  })
}

function Set-CleanupPlan {
  param([array]$Inventory, [bool]$IncludeProxy)
  foreach ($item in $Inventory) {
    if ($item.Kind -eq 'Collection') { continue }
    if ($item.AttachedTo) {
      $isProxy = $item.AttachedTo -ieq "/subscriptions/$targetSubscriptionId/resourceGroups/$targetResourceGroup/providers/Microsoft.Compute/virtualMachines/$proxyVM"
      if (-not ($IncludeProxy -and $isProxy -and $item.Kind -eq 'CloneDisk')) {
        $item.Action = 'KEEP'
        $item.Reason = "Attached to $($item.AttachedTo)"
      }
    }
  }
  # Walk from children to parents: a kept child with unknown/incomplete copy protects its parent.
  foreach ($kind in @('Snapshot', 'RestoredDisk', 'RestorePoint')) {
    foreach ($item in @($Inventory | Where-Object { $_.Kind -eq $kind -and $_.Action -eq 'DELETE' })) {
      foreach ($child in @(Get-CleanupDependents -Parent $item -Inventory $Inventory)) {
        if ($child.Action -eq 'KEEP' -and ($null -eq $child.Pct -or $child.Pct -lt 100)) {
          $item.Action = 'KEEP'
          $item.Reason = "Dependent $($child.Name) is kept and its copy is incomplete or unknown"
          break
        }
      }
    }
  }
  return $Inventory
}

function Show-CleanupResources {
  param([array]$Inventory, [string]$Heading)
  Write-Host ""
  Write-Host $Heading -ForegroundColor Cyan
  Write-Host "  (subscriptions: source $sourceSubscriptionId, target $targetSubscriptionId)"
  foreach ($item in @($Inventory | Sort-Object DateKey, Kind, Name)) {
    $copyText = if ($item.Kind -in @('RestorePoint', 'Collection')) { '' } else { " (copy: $(if ($null -ne $item.Pct) { "$($item.Pct)%" } else { 'unknown' }))" }
    Write-Host "  $($item.Action) $($item.Kind) $($item.RG)/$($item.Name)$copyText $($item.Reason)"
  }
  Write-Host "  Planned deletes: $(@($Inventory | Where-Object { $_.Action -eq 'DELETE' }).Count); kept: $(@($Inventory | Where-Object { $_.Action -eq 'KEEP' }).Count)"
}

# Read each resource and dependency again immediately before removal. When an Azure read is uncertain,
# keep it and let a later cleanup attempt handle it; never interpret an API failure as safe to delete.
function Invoke-CleanupResources {
  param([array]$Inventory)
  $initialContext = (Get-AzContext).Subscription.Id
  try {
    foreach ($kind in @('CloneDisk', 'Snapshot', 'RestoredDisk', 'RestorePoint')) {
      foreach ($item in @($Inventory | Where-Object { $_.Kind -eq $kind -and $_.Action -eq 'DELETE' })) {
        $item.Outcome = 'KEPT'
        try {
          Set-AzContext -Subscription $item.Subscription -ErrorAction Stop | Out-Null
          if ($kind -eq 'RestorePoint') {
            $current = Get-AzRestorePoint -ResourceGroupName $item.RG -RestorePointCollectionName $restorePointCollectionName -Name $item.Name -ErrorAction Stop
          } elseif ($kind -eq 'Snapshot') {
            $current = Get-AzSnapshot -ResourceGroupName $item.RG -SnapshotName $item.Name -ErrorAction Stop
          } else {
            $current = Get-AzDisk -ResourceGroupName $item.RG -DiskName $item.Name -ErrorAction Stop
            if ($current.ManagedBy -or $current.DiskState -eq 'Attached') { throw "Disk is still attached to $($current.ManagedBy)" }
          }
          # Dependents are read live, not from the inventory taken before the prompt. Any failed read keeps the parent.
          foreach ($child in @(Get-CleanupDependents -Parent $item -Inventory $Inventory)) {
            if ($child.Outcome -in @('DELETED', 'NOT FOUND')) { continue }
            Set-AzContext -Subscription $child.Subscription -ErrorAction Stop | Out-Null
            if ($child.Kind -eq 'Snapshot') { $livePct = (Get-AzSnapshot -ResourceGroupName $child.RG -SnapshotName $child.Name -ErrorAction Stop).CompletionPercent }
            else { $livePct = (Get-AzDisk -ResourceGroupName $child.RG -DiskName $child.Name -ErrorAction Stop).CompletionPercent }
            Set-AzContext -Subscription $item.Subscription -ErrorAction Stop | Out-Null
            if ($null -eq $livePct -or $livePct -lt 100) {
              throw "Dependent $($child.Name) is not fully copied (copy: $(if ($null -ne $livePct) { "$livePct%" } else { 'unknown' }))"
            }
          }
          if ($kind -eq 'RestorePoint') { Remove-AzRestorePoint -ResourceGroupName $item.RG -RestorePointCollectionName $restorePointCollectionName -Name $item.Name -ErrorAction Stop | Out-Null }
          elseif ($kind -eq 'Snapshot') { Remove-AzSnapshot -ResourceGroupName $item.RG -SnapshotName $item.Name -Force -ErrorAction Stop | Out-Null }
          else { Remove-AzDisk -ResourceGroupName $item.RG -DiskName $item.Name -Force -ErrorAction Stop | Out-Null }
          $item.Outcome = 'DELETED'
        } catch {
          $item.Reason = $_.Exception.Message
          if ($_.Exception.Message -match '(?i)(?:HTTP|StatusCode:)\s*404\b|\bResourceNotFound\b|\(NotFound\)') { $item.Outcome = 'NOT FOUND' }
          else { $item.Outcome = 'FAILED/KEPT' }
        }
      }
    }
  } finally {
    if ($initialContext) { Set-AzContext -Subscription $initialContext -ErrorAction Stop | Out-Null }
  }
}


# Proxy preparation shared by the normal disk swap and explicit full cleanup.
function Invoke-ProxyUnmount {
  Write-Host ""
  Write-Host "On Proxy VM, unmounting file systems before disk detach" -foregroundcolor green
  Write-Host "Block devices before unmount (lsblk):"
  lsblk
  Write-Host ""
  Write-Host "Current mounts (df -h):"
  df -h
  Write-Host ""
  foreach ($mountPoint in $MOUNT_LIST) {
    $fullPath = "${MOUNT_BASE}${mountPoint}"
    mountpoint -q $fullPath 2>$null
    if ($LASTEXITCODE -ne 0) {
      Write-Host "$fullPath is not mounted, skipping unmount" -foregroundcolor yellow
      continue
    }
    Write-Host "Unmounting $fullPath..."
    $umountOutput = umount $fullPath 2>&1
    $umountExit = $LASTEXITCODE
    Write-Host "umount exit code: $umountExit"
    if ($umountExit -ne 0) {
      Write-Host "umount output: $umountOutput" -foregroundcolor red
      Write-Host "Processes using ${fullPath}:" -foregroundcolor red
      fuser -vm $fullPath 2>&1
      Write-Error "Failed to unmount $fullPath (exit code: $umountExit), exiting before disk detach..."
      exit 41
    }
  }
  Write-Host ""
  Write-Host "Mounts after unmount (df -h):"
  df -h
  Write-Host ""
  Write-Host "Sleeping 60s after unmount..." -foregroundcolor yellow
  Start-Sleep -Seconds 60
  Write-Host ""
  Write-Host "Deactivating volume groups before disk detach" -foregroundcolor green
  Write-Host "Current VGs (vgs):"
  vgs 2>$null
  Write-Host ""
  foreach ($vg_name in $VG_LIST) {
    vgs $vg_name 2>$null | Out-Null
    if ($LASTEXITCODE -ne 0) {
      Write-Host "VG $vg_name not found on this host, skipping deactivation" -foregroundcolor yellow
      continue
    }
    Write-Host "Deactivating VG: $vg_name..."
    $vgchangeOutput = vgchange -an $vg_name 2>&1
    $vgchangeExit = $LASTEXITCODE
    Write-Host "vgchange -an exit code: $vgchangeExit"
    if ($vgchangeExit -ne 0) {
      Write-Host "vgchange output: $vgchangeOutput" -foregroundcolor red
      Write-Error "Failed to deactivate VG $vg_name (exit code: $vgchangeExit), exiting before disk detach..."
      exit 42
    }
  }
}


function Invoke-ProxyDetachScriptDisks {
  param([switch]$IncludeCurrentRun, [string[]]$AllowedDiskIds = @())
  $stepStart = Get-Date
  $currentTime = Get-Date -format "yyyy-MM-dd HH:mm"
  $script:emailBody += "${currentTime}: Detaching disks from Proxy VM `n"
  Write-Host ""
  Write-Host "Detaching existing data disks from the Proxy VM" -foregroundcolor green
  Write-Host "  Proxy VM: $proxyVM (RG: $targetResourceGroup)"

  # Find and detach pre-existing cloned Managed Disks; full cleanup includes the current run.
  # Only disks named exactly <base name>-<targetDiskSuffix>-<yyyy-MM-dd_HHmm> are matched.
  # A failed lookup must stop the run here. An empty result would look like "nothing to detach" and the
  # old disks would stay attached next to the new ones.
  try {
    $vm = Get-AzVM -ResourceGroupName $targetResourceGroup -Name $proxyVM -ErrorAction Stop
  } catch {
    Write-Error "Could not read the Proxy VM '$proxyVM' to find the disks to detach: $($_.Exception.Message)"
    exit 40
  }
  Write-Host "  Current data disks on VM: $($vm.StorageProfile.DataDisks.Count)"
  $diskPattern = '^(' + (($diskBaseNames | ForEach-Object { [regex]::Escape($_) }) -join '|') + ')-' + [regex]::Escape($targetDiskSuffix) + '-\d{4}-\d{2}-\d{2}_\d{4}$'
  # This run's own disks are never detached (they can already be attached when a run is resumed)
  $currentCloneNames = if ($IncludeCurrentRun) { @() } else { @($sourceDiskToTargetDisk.Values) }
  $disksToDetach = @($vm.StorageProfile.DataDisks |
    Where-Object { $_.Name -match $diskPattern -and $currentCloneNames -notcontains $_.Name -and
      (-not $IncludeCurrentRun -or $AllowedDiskIds -contains $_.ManagedDisk.Id) } |
    ForEach-Object { $_.Name })
  if ($disksToDetach.Count -eq 0) {
    Write-Host "  No matching disks found to detach (pattern: $diskPattern)" -foregroundcolor yellow
  } else {
    Write-Host "  Found $($disksToDetach.Count) disk(s) to detach: $($disksToDetach -join ', ')"
  }
  # Detach all matched disks in a single REST API call
  if ($disksToDetach.Count -gt 0) {
    $detachList = @()
    foreach ($diskDetach in $disksToDetach) {
      $diskEntry = $vm.StorageProfile.DataDisks | Where-Object { $_.Name -eq $diskDetach }
      if ($diskEntry.ManagedDisk.Id) {
        $detachList += @{ diskId = $diskEntry.ManagedDisk.Id }
        Write-Host "  Will detach: $diskDetach (LUN $($diskEntry.Lun))"
      } else {
        Write-Host "  Could not resolve resource ID for disk: $diskDetach, skipping" -foregroundcolor yellow
      }
    }
    if ($detachList.Count -gt 0) {
      $detachBody = @{ dataDisksToDetach = $detachList }
      Write-Host "Detaching $($detachList.Count) disk(s) via attachDetachDataDisks API..."
      $detachResult = Invoke-AttachDetachDataDisks `
        -SubscriptionId $targetSubscriptionId `
        -ResourceGroup $targetResourceGroup `
        -VMName $proxyVM `
        -Body $detachBody `
        -MaxRetries 4 `
        -Operation 'detach'
      if (-not $detachResult.Success) {
        Write-Error "Failed to detach disks: $($detachResult.Error)"
        exit 40
      }
      Write-Host "Successfully detached $($detachList.Count) disk(s)" -foregroundcolor green
    }
  }
  # Clean up stale SCSI device nodes from detached disks
  Write-Host ""
  Write-Host "Rescanning SCSI hosts to clean up detached disk nodes..." -foregroundcolor green
  bash -c 'for host in /sys/class/scsi_host/host*/scan; do echo "- - -" > "$host"; done'
  Write-Host "Waiting for device nodes to settle..."
  udevadm settle
  Write-Host ""
  Write-Host "Block devices after detach cleanup (lsblk):"
  lsblk
  Write-Host ""
  Write-Host "Sleeping 60s after detach..." -foregroundcolor yellow
  Start-Sleep -Seconds 60
  Write-Host ""
  Write-Host "Detach completed in $([math]::Round(((Get-Date) - $stepStart).TotalSeconds))s" -foregroundcolor green
} # function Invoke-ProxyDetachScriptDisks



#### Login to Azure and initialization of some variables ####

$currentTime = Get-Date -format "yyyy-MM-dd HH:mm"
$emailBody = "${currentTime}: Starting Azure snapshot script $irisName `n"

if ($executeConnectToAzure) {
  # A user-assigned Managed Identity requires its client ID to be passed as -AccountId.
  # With no client ID configured, the system-assigned Managed Identity is used.
  $connectParams = @{ Identity = $true; ErrorAction = 'Stop' }
  if ($managedIdentityClientId) {
    $connectParams.AccountId = $managedIdentityClientId
    Write-Host "Connecting to Azure with user-assigned Managed Identity, client ID: $managedIdentityClientId"
  } else {
    Write-Host "Connecting to Azure with system-assigned Managed Identity"
  }
  $azLogin = Connect-AzAccount @connectParams
  Write-Host "Logged in as: $($azLogin.Context.Account.Id), Tenant: $($azLogin.Context.Tenant.Id)" -foregroundcolor green
  try {
    $azCtx = Set-AzContext -subscription $sourceSubscriptionId -ErrorAction Stop
  } catch {
    Write-Host "Subscription not found: $sourceSubscriptionId (source subscription) - $($_.Exception.Message)" -foregroundcolor red
    Show-AzVisibleSubscriptions
    exit 2
  }
  Write-Host "Subscription context set to: $($azCtx.Subscription.Name) ($sourceSubscriptionId)" -foregroundcolor green
  # Validate the target subscription now, rather than after the snapshot and clone steps
  if ($targetSubscriptionId -ne $sourceSubscriptionId) {
    try {
      $targetSub = Get-AzSubscription -SubscriptionId $targetSubscriptionId -ErrorAction Stop
      Write-Host "Target subscription found: $($targetSub.Name) ($targetSubscriptionId)" -foregroundcolor green
    } catch {
      Write-Host "Subscription not found: $targetSubscriptionId (target subscription) - $($_.Exception.Message)" -foregroundcolor red
      Show-AzVisibleSubscriptions
      exit 3
    }
  }

  # Premium SSD v2 / Ultra disks are zonal and can only be attached to a VM in the same zone.
  # Cloned disks are created in the Proxy VM's zone, which can differ from the source disk's zone.
  if ($targetSubscriptionId -ne $sourceSubscriptionId) {
    $azCtx = Set-AzContext -Subscription $targetSubscriptionId -ErrorAction Stop
  }
  try {
    $proxyVMInfo = Get-AzVM -ResourceGroupName $targetResourceGroup -Name $proxyVM -ErrorAction Stop
  } catch {
    Write-Error "Proxy VM '$proxyVM' not found in resource group '$targetResourceGroup': $($_.Exception.Message)"
    exit 13
  }
  if ($targetSubscriptionId -ne $sourceSubscriptionId) {
    $azCtx = Set-AzContext -Subscription $sourceSubscriptionId -ErrorAction Stop
  }
  $proxyZone = $null
  if ($proxyVMInfo.Zones -and @($proxyVMInfo.Zones).Count -gt 0) {
    $proxyZone = @($proxyVMInfo.Zones)[0]
    if ($cleanupMode) { Write-Host "Proxy VM '$proxyVM' is in availability zone: $proxyZone" -foregroundcolor green } else { Write-Host "Proxy VM '$proxyVM' is in availability zone: $proxyZone (cloned disks will be created in this zone)" -foregroundcolor green }
  } else {
    Write-Host "WARNING: Proxy VM '$proxyVM' is not in an availability zone. Cloned disks will use the source disk's zone, which v2 / Ultra disks need to match." -foregroundcolor yellow
  }

  # Find the source disks: all data disks on the source VM whose name starts with sourceDiskPrefix.
  # This runs before the Epic freeze so a missing VM or disk fails early.
  if ($sourceDiskPrefix) {
    try {
      $sourceVMInfo = Get-AzVM -ResourceGroupName $sourceResourceGroup -Name $sourceVM -ErrorAction Stop
    } catch {
      Write-Error "Source VM '$sourceVM' not found in resource group '$sourceResourceGroup': $($_.Exception.Message)"
      exit 4
    }
    $matchedDataDisks = @($sourceVMInfo.StorageProfile.DataDisks |
      Where-Object { $_.Name.StartsWith($sourceDiskPrefix, [System.StringComparison]::OrdinalIgnoreCase) } |
      Sort-Object Name)
    if ($matchedDataDisks.Count -eq 0) {
      Write-Error "No data disks on VM '$sourceVM' start with the prefix '$sourceDiskPrefix'. Data disks on the VM:"
      $sourceVMInfo.StorageProfile.DataDisks | Sort-Object Lun | ForEach-Object { Write-Host "  LUN $($_.Lun): $($_.Name)" }
      exit 4
    }
    $sourceDisks = @($matchedDataDisks | ForEach-Object { $_.Name })
    Write-Host ""
    Write-Host "Found $($sourceDisks.Count) data disk(s) on VM '$sourceVM' starting with '$sourceDiskPrefix':" -foregroundcolor green
    foreach ($matchedDisk in $matchedDataDisks) {
      Write-Host "  LUN $($matchedDisk.Lun): $($matchedDisk.Name)"
    }
  }

  # Base name for each source disk, used to build snapshot and cloned disk names.
  # With diskNameStripAfter set, the part of the disk name after the prefix is cut at the first
  # occurrence of that string (e.g. '_' removes a trailing datestamp). The prefix itself is never cut.
  $sourceDiskBase = @{}
  foreach ($disk in $sourceDisks) {
    $baseName = $disk
    if ($sourceDiskPrefix -and $diskNameStripAfter) {
      $remainder = $disk.Substring($sourceDiskPrefix.Length)
      $stripIndex = $remainder.IndexOf($diskNameStripAfter, [System.StringComparison]::Ordinal)
      if ($stripIndex -ge 0) {
        $baseName = $disk.Substring(0, $sourceDiskPrefix.Length + $stripIndex)
      }
    }
    $sourceDiskBase[$disk] = $baseName
  }
  $diskBaseNames = @($sourceDisks | ForEach-Object { $sourceDiskBase[$_] })

  # Two disks must not end up with the same base name
  $duplicateBases = @($diskBaseNames | Group-Object | Where-Object { $_.Count -gt 1 })
  if ($duplicateBases.Count -gt 0) {
    foreach ($dup in $duplicateBases) {
      Write-Error "More than one source disk resolves to the base name '$($dup.Name)': $((($sourceDisks | Where-Object { $sourceDiskBase[$_] -eq $dup.Name })) -join ', ')"
    }
    exit 9
  }

  # Name mappings and info caches used across steps
  $sourceDiskToTargetDisk = @{}
  $sourceDiskToSnapshot = @{}
  $sourceDiskToRestored = @{}
  $sourceDiskInfo = @{}
  $sourceSnapshotInfo = @{}
  Update-RunNames
  $diskCount = $sourceDisks.count

  # Azure limits snapshot and Managed Disk names to 80 characters
  $maxNameLength = 80
  $nameLengthErrors = 0
  foreach ($disk in $sourceDisks) {
    # Every name the script can generate is checked here, once, before anything is changed. Snapshot names
    # are checked whatever the mode because the staging path (restore points through instant access
    # snapshots) creates them too. The restored disk names only exist when restore points are used.
    $namesToCheck = @($sourceDiskToTargetDisk.$disk, $sourceDiskToSnapshot.$disk)
    if ($useRestorePoints) {
      $namesToCheck += $sourceDiskToRestored.$disk
    }
    foreach ($nameToCheck in $namesToCheck) {
      if ($nameToCheck.Length -gt $maxNameLength) {
        Write-Error "Generated name is $($nameToCheck.Length) characters (max $maxNameLength): $nameToCheck"
        $nameLengthErrors++
      }
    }
  }
  if ($nameLengthErrors -gt 0) {
    Write-Error "$nameLengthErrors generated name(s) exceed $maxNameLength characters. Shorten sourceSnapshotSuffix / targetDiskSuffix / restoredDiskSuffix, or set diskNameStripAfter so less of the disk name is used."
    exit 9
  }

  if (-not $cleanupMode -and -not $useRestorePoints -and $sourceDisks.Count -ge 2) {
    Write-Host ""
    Write-Host "  RECOMMENDATION: $($sourceDisks.Count) source disks detected. Consider setting" -foregroundcolor yellow
    Write-Host "  useRestorePoints = `$true in the config file for cross-disk write-order" -foregroundcolor yellow
    Write-Host "  consistency via Azure VM Restore Points." -foregroundcolor yellow
  }
  if (-not $cleanupMode) {
  Write-Host ""
  Write-Host "Date: $date" -foregroundcolor green
  Write-Host "Source Subscription ID: $sourceSubscriptionId" -foregroundcolor green
  Write-Host "Source Resource Group: $sourceResourceGroup" -foregroundcolor green
  Write-Host "Source Snapshot suffix: -${sourceSnapshotSuffix}-${dateString}" -foregroundcolor green
  Write-Host ""
  Write-Host "Target (Proxy VM) Subscription ID: $targetSubscriptionId" -foregroundcolor green
  Write-Host "Target (Proxy VM) Resource Group: $targetResourceGroup" -foregroundcolor green
  Write-Host "Target (Proxy VM) Disk suffix: -${targetDiskSuffix}-${dateString}" -foregroundcolor green
  Write-Host ""
  Write-Host "$diskCount disks will be snapshot and cloned:" -foregroundcolor green
  foreach ($disk in $sourceDisks) {
    Write-Host "Source Disk Name: $disk"
    Write-Host "Source Snapshot Name: $($sourceDiskToSnapshot.$disk)"
    Write-Host "Target Disk Name: $($sourceDiskToTargetDisk.$disk)"
    Write-Host ""
  }
  } else {
    Write-Host ""
    Write-Host "Cleanup scope (only names <base name>-<suffix>-<yyyy-MM-dd_HHmm> are considered):" -foregroundcolor green
    Write-Host "  Base names: $($diskBaseNames -join ', ')"
    Write-Host "  Snapshots: suffix '$sourceSnapshotSuffix' in $sourceSubscriptionId / $sourceResourceGroup (and staging RG $stagingResourceGroup)"
    Write-Host "  Restored staging disks: suffix '$restoredDiskSuffix' in $sourceSubscriptionId / $stagingResourceGroup"
    Write-Host "  Proxy clone disks: suffix '$targetDiskSuffix' in $targetSubscriptionId / $targetResourceGroup (Proxy VM: $proxyVM)"
  }
  Write-Host ""

  #### Restore Points - Source VM Validation ####
  if ($useRestorePoints) {
    $diskRestorePointMap = @{}
    $sourceVMId = $null
    foreach ($disk in $sourceDisks) {
      $diskInfo = Get-AzDisk -DiskName $disk -ResourceGroupName $sourceResourceGroup -ErrorAction Stop
      $sourceDiskInfo[$disk] = $diskInfo
      if (-not $diskInfo.ManagedBy) {
        Write-Error "Source disk '$disk' is not attached to any VM (ManagedBy is empty). All source disks must be attached to the same VM for Restore Points."
        exit 5
      }
      if ($null -eq $sourceVMId) {
        $sourceVMId = $diskInfo.ManagedBy
      } elseif ($diskInfo.ManagedBy -ne $sourceVMId) {
        Write-Error "Source disks belong to different VMs. Disk '$disk' is attached to '$($diskInfo.ManagedBy)' but expected '$sourceVMId'. All source disks must belong to the same VM."
        exit 5
      }
    }

    # Decide how the restored data reaches the Proxy VM.
    # Azure can't restore a disk from a disk restore point into a different subscription, and a disk
    # restore point can't be assumed to restore into a different zone. When either differs, the disks
    # are restored into a staging resource group in the source subscription, snapshotted (instant
    # access), and the Proxy VM's disks are created from those snapshots.
    $subscriptionsDiffer = ($sourceSubscriptionId -ne $targetSubscriptionId)
    $zonesDiffer = $false
    if ($proxyZone) {
      foreach ($disk in $sourceDisks) {
        $zoneOfDisk = $sourceDiskInfo[$disk].Zones
        if ($zoneOfDisk -and @($zoneOfDisk).Count -gt 0 -and @($zoneOfDisk)[0] -ne $proxyZone) {
          $zonesDiffer = $true
        }
      }
    }
    switch ($restorePointTransfer) {
      'snapshot' { $restoreViaSnapshot = $true }
      'direct'   { $restoreViaSnapshot = $false }
      default    { $restoreViaSnapshot = ($subscriptionsDiffer -or $zonesDiffer) }
    }
    Write-Host ""
    if (-not $cleanupMode) { Write-Host "Restore point transfer: $restorePointTransfer (subscriptions differ: $subscriptionsDiffer, zones differ: $zonesDiffer)" -foregroundcolor green }
    if ($restoreViaSnapshot) {
      if (-not $cleanupMode) { Write-Host "  Restored disks go to staging resource group '$stagingResourceGroup' in the source subscription," -foregroundcolor green
      Write-Host "  then instant access snapshots are used to create the Proxy VM's disks." -foregroundcolor green }
      # Cleanup reads the staging resource group in its inventory, which stops with exit 26 if it cannot be read.
      if (-not $cleanupMode) {
        # Fail early if the staging resource group is missing
        $rgResponse = Invoke-AzRestMethod -Path "/subscriptions/$sourceSubscriptionId/resourcegroups/${stagingResourceGroup}?api-version=2021-04-01" -Method GET
        if ($rgResponse.StatusCode -ne 200) {
          Write-Error "Staging resource group '$stagingResourceGroup' was not found or is not readable in the source subscription (HTTP $($rgResponse.StatusCode))."
          exit 14
        }
      }
    } elseif ($subscriptionsDiffer -and -not $cleanupMode) {
      Write-Host "  WARNING: restorePointTransfer is 'direct' but the subscriptions differ. Azure does not support" -foregroundcolor yellow
      Write-Host "  restoring a disk from a restore point into a different subscription, so the clone step will fail." -foregroundcolor yellow
    }

    $sourceVMName = ($sourceVMId -split '/')[-1]
    Write-Host "Source VM for Restore Points: $sourceVMName" -foregroundcolor green
    Write-Host "  VM ARM ID: $sourceVMId"

    $restorePointCollectionName = "${sourceVMName}-${restorePointCollectionSuffix}"
    Write-Host "  Restore Point Collection: $restorePointCollectionName"

    $sourceVMResourceGroup = ($sourceVMId -split '/')[4]
    $vmInfo = Get-AzVM -ResourceGroupName $sourceVMResourceGroup -Name $sourceVMName -ErrorAction Stop
    $vmSize = $vmInfo.HardwareProfile.VmSize
    if (-not $cleanupMode) { Write-Host "  VM Size: $vmSize" }

    # A cleanup-only run does not create restore points, so agent readiness is irrelevant.
    # ApplicationConsistent restore points require the Azure VM Agent for a normal run.
    if (-not $cleanupMode) {
      $vmStatus = Get-AzVM -ResourceGroupName $sourceVMResourceGroup -Name $sourceVMName -Status -ErrorAction Stop
      $agentStatus = ($vmStatus.VMAgent.Statuses | Where-Object { $_.Code -like "ProvisioningState/*" }).DisplayStatus
      if ($agentStatus -eq 'Ready') {
        Write-Host "  VM Agent status: $agentStatus" -foregroundcolor green
      } else {
        Write-Error "Azure VM Agent is not ready (status: '$agentStatus'). ApplicationConsistent restore points require the VM Agent to be running. Check that the agent is installed and the VM can reach 168.63.129.16 on ports 80 and 32526."
        exit 8
      }
      $boostPattern = '(Dsv6|Ddsv6|Edsv6|Esv6|Dasv7|Dadsv7|Easv7|Eadsv7|Faldsv7|Falsv7)'
      if ($vmSize -match $boostPattern) {
        Write-Host ""
        Write-Host "  NOTE: VM size '$vmSize' uses Azure Boost. ApplicationConsistent mode" -foregroundcolor yellow
        Write-Host "  uses the Azure VM Agent to quiesce I/O before snapshotting, providing" -foregroundcolor yellow
        Write-Host "  consistency across all disks regardless of VM SKU." -foregroundcolor yellow
        Write-Host ""
      }
    }

    $vmDataDisks = $vmInfo.StorageProfile.DataDisks
    foreach ($disk in $sourceDisks) {
      $vmDisk = $vmDataDisks | Where-Object { $_.Name -eq $disk }
      if ($vmDisk -and $vmDisk.Caching -eq 'ReadWrite') {
        Write-Host "  NOTE: Disk '$disk' has ReadWrite host caching. ApplicationConsistent mode" -foregroundcolor yellow
        Write-Host "  handles this via VM Agent quiescence." -foregroundcolor yellow
      }
    }

    if (-not $cleanupMode) {
    $osDiskName = $vmInfo.StorageProfile.OsDisk.Name
    Write-Host ""
    Write-Host "  VM disk inventory:" -foregroundcolor green
    Write-Host "    OS disk: $osDiskName (always included)"
    $excludeDiskIds = @()
    foreach ($dataDisk in $vmDataDisks) {
      if ($sourceDisks -contains $dataDisk.Name) {
        Write-Host "    Data disk: $($dataDisk.Name) (LUN $($dataDisk.Lun)) - INCLUDED"
      } else {
        Write-Host "    Data disk: $($dataDisk.Name) (LUN $($dataDisk.Lun)) - EXCLUDED"
        $excludeDiskIds += $dataDisk.ManagedDisk.Id
      }
    }
    Write-Host "  Total disks on VM: $(1 + $vmDataDisks.Count) (1 OS + $($vmDataDisks.Count) data)"
    Write-Host "  Included in restore point: $(1 + $sourceDisks.Count) (1 OS + $($sourceDisks.Count) data)"
    Write-Host "  Excluded from restore point: $($excludeDiskIds.Count)"
    }

    # Check Azure throttle limit: max 3 restore points per VM per hour
    if (-not $resumeMode -and -not $cleanupMode) { try {
      $existingRpc = Get-AzRestorePointCollection -ResourceGroupName $sourceResourceGroup -Name $restorePointCollectionName -ErrorAction Stop
      $existingRPs = @(Get-CollectionRestorePoints)
      if ($existingRPs -and $existingRPs.Count -gt 0) {
        $oneHourAgo = (Get-Date).AddHours(-1)
        $recentRPs = foreach ($rp in $existingRPs) {
          if ($rp.name -match '(\d{4}-\d{2}-\d{2}_\d{4})') {
            $rpTime = [datetime]::ParseExact($matches[1], 'yyyy-MM-dd_HHmm', $null)
            if ($rpTime -gt $oneHourAgo) {
              [PSCustomObject]@{ Name = $rp.name; Date = $rpTime }
            }
          }
        }
        $recentCount = @($recentRPs).Count
        if ($recentCount -ge 3) {
          $oldest = @($recentRPs) | Sort-Object Date | Select-Object -First 1
          $nextAllowed = $oldest.Date.AddHours(1)
          Write-Error "Azure limits restore points to 3 per VM per hour (HTTP 429 throttle). $recentCount created in the last hour: $((@($recentRPs) | ForEach-Object { $_.Name }) -join ', '). Next allowed at approximately: $nextAllowed"
          exit 7
        }
        Write-Host "  Restore points in last hour: $recentCount / 3" -foregroundcolor green
      }
    } catch {
      Write-Host "  No existing Restore Point Collection found (will be created)" -foregroundcolor green
    }
    } else {
      if ($resumeMode) { Write-Host "  No new restore point requested: skipping the creation throttle check" -foregroundcolor green }
    }
  }
}

#### Resume: find the last unfinished run (-ResumeLastRun / -ResumePlanOnly) ####
# Compares what is mounted on the Proxy VM with what exists in Azure, shows what was found, and (after a
# prompt) continues that run instead of starting a new one. Everything below then runs as normal, with
# each step skipping what the run already created. No Epic freeze and no new restore point are done,
# the point in time is the one the original run captured.
$resuming = $false
$restorePointExists = $true
if ($resumeMode) {
  Write-Host ""
  Write-Host "Looking for an unfinished run newer than the one mounted on the Proxy VM..." -foregroundcolor green
  try {
    $resumeFound = Get-ResumeRun
    $resumeStatus = $null
    if ($resumeFound.Run) {
      $resumeStatus = Get-ResumeStatus -DateKey $resumeFound.Run.DateKey -HasRestorePoint $resumeFound.Run.RestorePoint
    }
  } catch {
    Write-Error "Could not read the state of the Proxy VM and the Azure resources for a resume: $($_.Exception.Message)"
    exit 19
  }
  if (-not $resumeFound.Run) {
    Write-Host "Nothing newer than the run mounted on the Proxy VM ($($resumeFound.MountedKey)) was found. Run the script normally." -foregroundcolor yellow
    exit 18
  }
  Show-ResumePlan -Status $resumeStatus -MountedKey $resumeFound.MountedKey
  if ($resumeFound.Newer.Count -gt 1) {
    $otherRuns = (@($resumeFound.Newer | Select-Object -Skip 1) | ForEach-Object { $_.DateKey }) -join ', '
    Write-Host "Other unfinished runs also exist ($otherRuns). Only the newest is resumed, the others are cleaned up at the end as previous runs." -foregroundcolor yellow
  }
  if ($ResumePlanOnly) {
    Write-Host "-ResumePlanOnly: no Azure resources were changed; a local transcript was created." -foregroundcolor green
    exit 0
  }
  if (-not $resumeStatus.CanResume) {
    Write-Host "This run can't be resumed, so nothing was changed." -foregroundcolor yellow
    exit 18
  }
  $answer = Read-Host "Continue this run? (y/N)"
  if ($answer -notmatch '^(y|yes)$') {
    Write-Host "Resume cancelled, nothing was changed." -foregroundcolor yellow
    exit 0
  }

  # Switch the whole script to the resumed run: its datestamp names every object it created
  $resuming = $true
  $dateString = $resumeFound.Run.DateKey
  Update-RunNames
  $restorePointName = "${restorePointNamePrefix}-${dateString}"
  $restorePointExists = [bool]$resumeStatus.RestorePoint
  $executeAzureSnapshot = $true
  $executeManagedDiskClone = $true
  foreach ($disk in $sourceDisks) {
    $sourceDiskInfo[$disk] = Get-AzDisk -DiskName $disk -ResourceGroupName $sourceResourceGroup -ErrorAction Stop
  }
  Write-Host ""
  Write-Host "Resuming run $dateString. The data in this backup is from the restore point taken at that time, no new freeze or restore point is made." -foregroundcolor green
  $emailBody += "$(Get-Date -format 'yyyy-MM-dd HH:mm'): Resuming run $dateString `n"
}

#### Standalone cleanup modes ####
# Inventory and confirm before any Azure mutation. Never freeze Epic or run the backup pipeline here.
if ($cleanupMode) {
  try {
    $resources = @(Get-CleanupInventory)
    $resources = @(Set-CleanupPlan -Inventory $resources -IncludeProxy ([bool]$cleanupAllResources))
  } catch {
    Write-Error "Could not build a complete cleanup inventory: $($_.Exception.Message). Nothing was deleted."
    exit 26
  }
  Show-CleanupResources -Inventory $resources -Heading 'Standalone cleanup plan (exact script-owned names only)'
  $proxyDisksToDetach = @($resources | Where-Object { $_.Kind -eq 'CloneDisk' -and $_.Action -eq 'DELETE' -and $_.AttachedTo -ieq "/subscriptions/$targetSubscriptionId/resourceGroups/$targetResourceGroup/providers/Microsoft.Compute/virtualMachines/$proxyVM" })
  if ($cleanupAllResources -and $proxyDisksToDetach.Count -gt 0) {
    Write-Host "  Also unmount: $((@($MOUNT_LIST | ForEach-Object { $MOUNT_BASE + $_ })) -join ', ')" -foregroundcolor yellow
    Write-Host "  Deactivate VGs: $($VG_LIST -join ', ')" -foregroundcolor yellow
    Write-Host "  Detach from ${proxyVM}: $($proxyDisksToDetach.Name -join ', ')" -foregroundcolor yellow
  }
  $deleteCount = @($resources | Where-Object { $_.Action -eq 'DELETE' }).Count
  $prompt = if ($cleanupAllResources -and $proxyDisksToDetach.Count -gt 0) { "Unmount, deactivate, detach $($proxyDisksToDetach.Count) Proxy disk(s), then delete $deleteCount resource(s)? (y/N)" } else { "Delete $deleteCount resource(s)? (y/N)" }
  $answer = Read-Host $prompt
  if ($answer -notmatch '^(y|yes)$') {
    Write-Host 'Cleanup cancelled; no Azure resources changed.' -foregroundcolor yellow
    exit 0
  }

  if ($cleanupAllResources -and $proxyDisksToDetach.Count -gt 0) {
    # The configured mount and VG names are the same ones used by the normal swap. Never detach a
    # mounted disk; stop before any delete if unmount, VG deactivation or detach fails.
    Set-AzContext -Subscription $targetSubscriptionId -ErrorAction Stop | Out-Null
    Invoke-ProxyUnmount
    Invoke-ProxyDetachScriptDisks -IncludeCurrentRun -AllowedDiskIds @($proxyDisksToDetach | ForEach-Object { $_.Id })
  }

  try {
    Invoke-CleanupResources -Inventory $resources
  } catch {
    Write-Host "WARNING: Cleanup stopped early: $($_.Exception.Message)" -foregroundcolor red
  }
  foreach ($item in $resources) {
    if (-not $item.Outcome) { $item.Outcome = if ($item.Action -eq 'KEEP') { 'KEPT' } else { 'FAILED/KEPT' } }
  }
  Write-Host ""
  Write-Host 'Standalone cleanup results' -foregroundcolor Cyan
  foreach ($item in $resources) {
    Write-Host "  $($item.Outcome) $($item.Kind) $($item.Subscription)/$($item.RG)/$($item.Name) $($item.Reason)"
  }
  Write-Host "  Deleted: $(@($resources | Where-Object { $_.Outcome -eq 'DELETED' }).Count); kept: $(@($resources | Where-Object { $_.Outcome -eq 'KEPT' }).Count); failed: $(@($resources | Where-Object { $_.Outcome -eq 'FAILED/KEPT' }).Count); not found: $(@($resources | Where-Object { $_.Outcome -eq 'NOT FOUND' }).Count)"
  if (@($resources | Where-Object { $_.Outcome -eq 'FAILED/KEPT' }).Count -gt 0) { exit 27 }
  exit 0
}

#### Cleanup older snapshots and restore points, and list the disks from previous runs ####
# Snapshots and restore points are deleted by age here, except those needed by the run being resumed.
# Managed Disks from previous runs are only listed here and are deleted at the end of a successful run.

if ($executeAzureCleanup) {
  $stepStart = Get-Date
  $currentTime = Get-Date -format "yyyy-MM-dd HH:mm"
  $emailBody += "${currentTime}: Cleaning up older snapshots and cloned disks `n"
  $azCtx = Set-AzContext -subscription $sourceSubscriptionId -ErrorAction Stop
  Write-Host "Subscription context: $($azCtx.Subscription.Name) ($sourceSubscriptionId)"

  if ($useRestorePoints) {
    # Clean up old restore points, except the restore point selected for this resume.
    # Individual snapshots only exist in restore point mode when the staging transfer is used.
    $rpCutoff = $date.AddDays(-$restorePointDaysToKeep)
    Write-Host "Looking for and cleaning up restore points older than: $rpCutoff" -foregroundcolor green

    try {
      $rpc = Get-AzRestorePointCollection -ResourceGroupName $sourceResourceGroup -Name $restorePointCollectionName -ErrorAction Stop
    } catch {
      Write-Host "  Restore Point Collection '$restorePointCollectionName' not found, skipping cleanup"
      $rpc = $null
    }

    if ($rpc) {
      try {
        $rpList = @(Get-CollectionRestorePoints)
      } catch {
        Write-Host "  WARNING: Could not list the collection's restore points, skipping restore point cleanup: $($_.Exception.Message)" -foregroundcolor yellow
        $rpList = @()
      }

      $rpDeletedCount = 0
      $rpKeptCount = 0
      foreach ($rp in $rpList) {
        if ($resuming -and $rp.name -eq "${restorePointNamePrefix}-${dateString}") {
          Write-Host "  Keeping the restore point for the run being resumed: $($rp.name)" -foregroundcolor green
          $rpKeptCount++
          continue
        }
        # Only touch restore points this script created: <restorePointNamePrefix>-<yyyy-MM-dd_HHmm>
        if ($rp.name -match ('^' + [regex]::Escape($restorePointNamePrefix) + '-(\d{4}-\d{2}-\d{2}_\d{4})$')) {
          $rpDate = [datetime]::ParseExact($matches[1], 'yyyy-MM-dd_HHmm', $null)
          if ($rpDate -lt $rpCutoff) {
            Write-Host "  Deleting restore point: $($rp.name) (created: $rpDate)"
            try {
              Remove-AzRestorePoint -ResourceGroupName $sourceResourceGroup `
                -RestorePointCollectionName $restorePointCollectionName `
                -Name $rp.name -ErrorAction Stop
              $rpDeletedCount++
            } catch {
              Write-Host "  WARNING: Failed to delete restore point $($rp.name) - $($_.Exception.Message)" -foregroundcolor red
            }
          } else {
            Write-Host "  Keeping restore point: $($rp.name) (created: $rpDate)"
            $rpKeptCount++
          }
        } else {
          Write-Host "  Skipping restore point not created by this script: $($rp.name)" -foregroundcolor yellow
        }
      }
      Write-Host "Restore point cleanup summary: $rpDeletedCount deleted, $rpKeptCount kept" -foregroundcolor green
    }

    # Age-clean staging snapshots except those selected for this resume, and inventory old restored disks.
    if ($restoreViaSnapshot) {
      $snapCutoff = $date.AddDays(-$snapDaysToKeep)
      Write-Host "Looking for and cleaning up staging snapshots older than: $snapCutoff" -foregroundcolor green
      $azSnapshots = Get-AzSnapshot -ResourceGroup $stagingResourceGroup -ErrorAction Stop
      Remove-ExpiredAzureResources -ResourceGroup $stagingResourceGroup -Resources $azSnapshots `
        -NameSuffix $sourceSnapshotSuffix -CutoffDate $snapCutoff -RetentionDays $snapDaysToKeep `
        -ResourceType 'snapshot' -BaseNames $diskBaseNames -ProtectedDateString $(if ($resuming) { $dateString } else { '' })

      # Restored staging disks from earlier runs are only listed here. They are deleted at the end of
      # a successful run, never while this run is in progress.
      $azRestoredDisks = Get-AzDisk -ResourceGroup $stagingResourceGroup -ErrorAction Stop
      $previousRestoredDisks = @(Get-PreviousAzureDisks -Resources $azRestoredDisks -DiskSuffix $restoredDiskSuffix `
        -BaseNames $diskBaseNames -CurrentDateString $dateString)
      Write-Host "Restored staging disks from previous runs ($($previousRestoredDisks.Count)), to be deleted at the end of a successful run:" -foregroundcolor green
      foreach ($d in $previousRestoredDisks) { Write-Host "    $($d.Name)" }
    }
  } else {
    # Clean up old individual snapshots (only when not using restore points)
    $snapCutoff = $date.AddDays(-$snapDaysToKeep)
    Write-Host "Looking for and cleaning up any snapshots older than: $snapCutoff" -foregroundcolor green
    $azSnapshots = Get-AzSnapshot -ResourceGroup $sourceResourceGroup -ErrorAction Stop
    Remove-ExpiredAzureResources -ResourceGroup $sourceResourceGroup -Resources $azSnapshots `
      -NameSuffix $sourceSnapshotSuffix -CutoffDate $snapCutoff -RetentionDays $snapDaysToKeep `
      -ResourceType 'snapshot' -BaseNames $diskBaseNames -ProtectedDateString $(if ($resuming) { $dateString } else { '' })
  }

  # List the Proxy VM's cloned Managed Disks from earlier runs (always runs regardless of restore point mode).
  # They are deleted at the end of a successful run, once the disks of this run are in place. Nothing
  # is deleted here, so the disks the Proxy VM is using and any background copy are not disturbed.
  Write-Host "Looking for cloned Managed Disks from previous runs in $targetResourceGroup..." -foregroundcolor green
  if ($sourceSubscriptionId -ne $targetSubscriptionId) {
    $azCtx = Set-AzContext -subscription $targetSubscriptionId -ErrorAction Stop
    Write-Host "Switched subscription context to: $($azCtx.Subscription.Name) ($targetSubscriptionId)"
  }
  $azDisks = Get-AzDisk -ResourceGroup $targetResourceGroup -ErrorAction Stop
  $previousCloneDisks = @(Get-PreviousAzureDisks -Resources $azDisks -DiskSuffix $targetDiskSuffix `
    -BaseNames $diskBaseNames -CurrentDateString $dateString)
  Write-Host "Cloned disks from previous runs ($($previousCloneDisks.Count)), to be deleted at the end of a successful run:" -foregroundcolor green
  foreach ($d in $previousCloneDisks) { Write-Host "    $($d.Name)" }

  if ($sourceSubscriptionId -ne $targetSubscriptionId) {
    $azCtx = Set-AzContext -subscription $sourceSubscriptionId -ErrorAction Stop
    Write-Host "Switched subscription context to: $($azCtx.Subscription.Name) ($sourceSubscriptionId)"
  }
  Write-Host "Cleanup completed in $([math]::Round(((Get-Date) - $stepStart).TotalSeconds))s" -foregroundcolor green
}  # if ($executeAzureCleanup)

#### Prepare everything the snapshot step needs BEFORE the Epic freeze ####
# Only the calls that create the restore point or the snapshots run while Epic is frozen. Looking up the
# disks, the restore point collection and building the configs happens here, so the freeze is as short
# as possible and a problem is found before Epic is touched.

if ($executeAzureSnapshot -and $useRestorePoints -and -not $resuming) {
  # Ensure the Restore Point Collection exists and belongs to the source VM
  $rpc = $null
  try {
    $rpc = Get-AzRestorePointCollection -ResourceGroupName $sourceResourceGroup -Name $restorePointCollectionName -ErrorAction Stop
    Write-Host "Using existing Restore Point Collection: $restorePointCollectionName" -foregroundcolor green
    if ($rpc.Source.Id -ne $sourceVMId) {
      Write-Error "Existing collection '$restorePointCollectionName' references VM '$($rpc.Source.Id)' but source disks belong to '$sourceVMId'"
      exit 6
    }
  } catch {
    Write-Host "Creating new Restore Point Collection: $restorePointCollectionName" -foregroundcolor green
    $firstDiskInfo = $sourceDiskInfo[$sourceDisks[0]]
    if (-not $firstDiskInfo) {
      $firstDiskInfo = Get-AzDisk -DiskName $sourceDisks[0] -ResourceGroupName $sourceResourceGroup -ErrorAction Stop
    }
    $rpcParams = @{
      ResourceGroupName = $sourceResourceGroup
      Name              = $restorePointCollectionName
      VmId              = $sourceVMId
      Location          = $firstDiskInfo.Location
    }
    if ($copyTagsFromSource) {
      if ($firstDiskInfo.Tags -and $firstDiskInfo.Tags.Count -gt 0) {
        $rpcParams.Tag = $firstDiskInfo.Tags
        Write-Host "  Applying $($firstDiskInfo.Tags.Count) tag(s) to collection"
      }
    }
    try {
      $rpc = New-AzRestorePointCollection @rpcParams -ErrorAction Stop
    } catch {
      Write-Error "Failed to find or create the Restore Point Collection '$restorePointCollectionName' - $($_.Exception.Message)"
      exit 17
    }
    Write-Host "  Collection created successfully"
  }

  $restorePointName = "${restorePointNamePrefix}-${dateString}"
  Write-Host ""
  Write-Host "Restore point to create: $restorePointName" -foregroundcolor green
  if ($excludeDiskIds.Count -gt 0) {
    Write-Host "  Excluding $($excludeDiskIds.Count) disk(s) not in source config"
  }
  $rpParams = @{
    ResourceGroupName          = $sourceResourceGroup
    RestorePointCollectionName = $restorePointCollectionName
    Name                       = $restorePointName
  }
  if ($excludeDiskIds.Count -gt 0) {
    $rpParams.DisksToExclude = $excludeDiskIds
  }
}

if ($executeAzureSnapshot -and -not $useRestorePoints -and -not $resuming) {
  # Read every source disk and build every snapshot config now
  $snapshotType = if ($useInstantSnapshots) { "instant access incremental" } else { "incremental" }
  $snapshotPlan = @()
  foreach ($snapshot in ($sourceDiskToSnapshot.getEnumerator() | Sort-Object Name)) {
    $diskName = $snapshot.name
    $snapshotName = $snapshot.value
    try {
      $diskInfo = Get-AzDisk -DiskName $diskName -ResourceGroupName $sourceResourceGroup -ErrorAction Stop
    } catch {
      Write-Error "Source disk not found: $diskName in RG $sourceResourceGroup - $($_.Exception.Message)"
      exit 10
    }
    $sourceDiskInfo.$diskName = $diskInfo
    $snapshotConfigParams = @{
      SourceUri = $diskInfo.Id
      Location = $diskInfo.Location
      CreateOption = "Copy"
      Incremental = $true
    }
    if ($copyTagsFromSource) {
      if ($diskInfo.Tags -and $diskInfo.Tags.Count -gt 0) {
        Write-Host "  $diskName has $($diskInfo.Tags.Count) tag(s), applying them to snapshot: $snapshotName"
        $snapshotConfigParams.Tag = $diskInfo.Tags
      } else {
        Write-Host "  $diskName has no tags" -foregroundcolor yellow
      }
    }
    if ($useInstantSnapshots) {
      $snapshotConfigParams.InstantAccessDurationMinutes = $instantAccessDurationMins
    }
    try {
      $snapshotConfig = New-AzSnapshotConfig @snapshotConfigParams -ErrorAction Stop
    } catch {
      Write-Error "Failed to build the snapshot config for $diskName - $($_.Exception.Message)"
      exit 10
    }
    $snapshotPlan += [pscustomobject]@{ DiskName = $diskName; SnapshotName = $snapshotName; Config = $snapshotConfig }
  }
  Write-Host "Prepared $($snapshotPlan.Count) $snapshotType snapshot(s) to create inside the freeze" -foregroundcolor green
}

#### Create snapshot of each source disk ####
# https://learn.microsoft.com/en-us/azure/virtual-machines/disks-incremental-snapshots?tabs=azure-powershell

# Send command to IRIS PRD server to freeze and set auto-thaw
# $epicFrozen is true from the freeze until a thaw succeeds. The try/finally below sends the thaw if
# anything fails or exits between the freeze and the normal thaw, so Epic is not left frozen.
$epicFrozen = $false
if ($executeEpicCommands -and -not $resuming) {
  $currentTime = Get-Date -format "yyyy-MM-dd HH:mm"
  $emailBody += "${currentTime}: Sending command to freeze IRIS ODB `n"
  Write-Host "Sending command to freeze & auto-thaw IRIS ODB..." -foregroundcolor cyan
  Write-Host "Freeze: ssh ${EPIC_PRD_USER}@${EPIC_PRD_SERVER} ${EPIC_FREEZE_CMD}"
  $epicFrozen = $true
  $epicFreezeStart = Get-Date
  $freezeResult = ssh ${EPIC_PRD_USER}@${EPIC_PRD_SERVER} ${EPIC_FREEZE_CMD} 2>&1
  Write-Host "Freeze result: $freezeResult"
  Write-Host "Auto-thaw: ssh ${EPIC_PRD_USER}@${EPIC_PRD_SERVER} ${EPIC_AUTOTHAW_CMD}"
  $autothawResult = ssh ${EPIC_PRD_USER}@${EPIC_PRD_SERVER} ${EPIC_AUTOTHAW_CMD} 2>&1
  Write-Host "Auto-thaw result: $autothawResult"

  # Epic commands on but no snapshot step: this run is a test of the freeze and thaw commands.
  # Thaw right away, since none of the snapshot blocks below will run to send the thaw.
  if (-not $executeAzureSnapshot) {
    Write-Host ""
    Write-Host "executeAzureSnapshot is off, so this is a test of the Epic freeze and thaw commands only." -foregroundcolor yellow
    Write-Host "Holding the freeze for 10 seconds, then thawing..." -foregroundcolor yellow
    Start-Sleep -Seconds 10
    Send-EpicThawCommand
  }
}

try {
$stepStart = Get-Date
if ($executeAzureSnapshot -and $useRestorePoints -and -not $resuming) {
  #### Create VM Restore Point (ApplicationConsistent, cross-disk consistency) ####
  $currentTime = Get-Date -format "yyyy-MM-dd HH:mm"
  $emailBody += "${currentTime}: Creating VM Restore Point (ApplicationConsistent) `n"

  # The collection, restore point name and parameters ($rpParams) were prepared before the freeze
  Write-Host ""
  Write-Host "Creating ApplicationConsistent Restore Point: $restorePointName" -foregroundcolor green

  # New-AzRestorePoint is synchronous - blocks until Azure responds with success or error
  Write-Host "Creating restore point (this call blocks until Azure completes)..." -foregroundcolor green

  try {
    $rpResult = New-AzRestorePoint @rpParams -ErrorAction Stop
  } catch {
    Send-EpicThawCommand
    $errMsg = $_.Exception.Message
    if ($errMsg -match '429' -or $errMsg -match 'throttle' -or $errMsg -match 'TooManyRequests' -or $errMsg -match 'RetryAfter') {
      Write-Error "Azure throttle limit hit (HTTP 429): max 3 restore points per VM per hour. Wait and retry. Details: $errMsg"
    } else {
      Write-Error "Failed to create restore point: $errMsg"
    }
    exit 10
  }

  Send-EpicThawCommand
  $currentTime = Get-Date -format "yyyy-MM-dd HH:mm:ss"
  Write-Host "${currentTime}: Restore point '$restorePointName' created (ProvisioningState: $($rpResult.ProvisioningState))" -foregroundcolor green
} # if ($executeAzureSnapshot -and $useRestorePoints -and -not $resuming)

if ($executeAzureSnapshot -and $useRestorePoints -and $restorePointExists) {
  #### Wait until the disk restore points are ready to restore from ####
  # Runs after a new restore point, and also when resuming a run, where the restore point already exists.
  $drpPollSecs = 60
  Write-Host ""
  Write-Host "Waiting for disk restore points to be ready (polling every ${drpPollSecs}s)..." -foregroundcolor green
  $allDiskRPsReady = $false
  $drpPollIteration = 0
  $drpMaxPollIterations = 60
  $drpStartTime = Get-Date

  while (-not $allDiskRPsReady) {
    if ($drpPollIteration -ge $drpMaxPollIterations) {
      Write-Error "Disk restore points timed out after $([math]::Round($drpPollIteration * $drpPollSecs / 60)) minutes"
      exit 12
    }
    $drpPollIteration++
    $drpStatus = Get-DiskRestorePointStatus -RestorePointName $restorePointName
    if (@($drpStatus.Missing).Count -gt 0) {
      Write-Error "Restore point $restorePointName has no disk restore point for: $(@($drpStatus.Missing) -join ', ')"
      exit 12
    }
    $currentTime = Get-Date -format "yyyy-MM-dd HH:mm:ss"
    $elapsed = [math]::Round(((Get-Date) - $drpStartTime).TotalSeconds)
    if (@($drpStatus.Pending).Count -eq 0) {
      Write-Host "${currentTime}: All disk restore points ready ($(@($drpStatus.Ready).Count) disks, ${elapsed}s elapsed)" -foregroundcolor green
      $allDiskRPsReady = $true
    } else {
      Write-PollStatus -Label "Disk restore points" -Done @($drpStatus.Ready).Count -Total (@($drpStatus.Ready).Count + @($drpStatus.Pending).Count) `
        -Pending $drpStatus.Pending -ElapsedSecs $elapsed -NextPollSecs $drpPollSecs
      Start-Sleep $drpPollSecs
    }
  }
  foreach ($disk in $sourceDisks) {
    Write-Host "  Disk restore point for '$disk': $($diskRestorePointMap[$disk])"
  }

  foreach ($disk in $sourceDisks) {
    $diskInfo = Get-AzDisk -DiskName $disk -ResourceGroupName $sourceResourceGroup -ErrorAction Stop
    $sourceDiskInfo[$disk] = $diskInfo
  }

  $stepElapsed = [math]::Round(((Get-Date) - $stepStart).TotalSeconds)
  Write-Host "Restore point step completed in ${stepElapsed}s" -foregroundcolor green
} # if ($executeAzureSnapshot -and $useRestorePoints -and $restorePointExists)

if ($executeAzureSnapshot -and $useRestorePoints -and $restoreViaSnapshot) {
  #### Restore the disks into the staging resource group, then take instant access snapshots ####
  # The Epic thaw already happened right after the restore point was created, so none of this is
  # inside the freeze window.
  # Azure can't restore a disk from a restore point into another subscription, so the disks are
  # restored in the source subscription. An instant access snapshot of each restored disk can then be
  # used to create the Proxy VM's disk in any subscription (same tenant and region) and zone.
  # https://learn.microsoft.com/en-us/azure/virtual-machines/disks-instant-access-snapshots
  $stepStart = Get-Date
  $currentTime = Get-Date -format "yyyy-MM-dd HH:mm"
  $emailBody += "${currentTime}: Restoring disks from the restore point into staging resource group $stagingResourceGroup `n"
  Write-Host ""
  Write-Host "Restoring $diskCount disk(s) from disk restore points into staging resource group '$stagingResourceGroup'..." -foregroundcolor green

  foreach ($disk in $sourceDisks) {
    $diskInfo = $sourceDiskInfo[$disk]
    $restoredName = $sourceDiskToRestored[$disk]
    $restoredZone = if ($diskInfo.Zones -and @($diskInfo.Zones).Count -gt 0) { @($diskInfo.Zones)[0] } else { $null }
    # An existing snapshot is sufficient to create the final disk; its temporary source disk may
    # already have been cleaned up. Do not restore and rehydrate it just to skip snapshot creation.
    if ($resuming -and (Get-OptionalResumeResource -ResourceType snapshot -ResourceGroup $stagingResourceGroup -Name $sourceDiskToSnapshot[$disk])) {
      Write-Host "  Snapshot $($sourceDiskToSnapshot[$disk]) already exists, skipping the restored disk" -foregroundcolor yellow
      continue
    }
    if ($resuming -and (Get-OptionalResumeResource -ResourceType disk -ResourceGroup $stagingResourceGroup -Name $restoredName)) {
      Write-Host "  Restored disk $restoredName already exists, skipping the restore" -foregroundcolor yellow
      continue
    }
    if (-not $diskRestorePointMap[$disk]) {
      Write-Error "No disk restore point is known for $disk, so $restoredName can't be restored. Is the restore point missing?"
      exit 22
    }
    Write-Host ""
    Write-Host "Restoring source disk: $disk" -foregroundcolor green
    Write-Host "  Restored disk name: $restoredName"
    Write-Host "  Disk restore point: $($diskRestorePointMap[$disk].Split('/')[-1])"
    $restoreParams = @{
      CreateOption     = "Restore"
      SourceResourceId = $diskRestorePointMap[$disk]
      DiskSizeGB       = $diskInfo.DiskSizeGB
      SkuName          = $diskInfo.sku.name
      Location         = $diskInfo.location
    }
    # Restore into the source disk's own zone, the same zone as the source VM
    if ($restoredZone) {
      $restoreParams.Zone = $restoredZone
    }
    # Use the source disk's own performance settings, which are valid for its size
    if ($diskInfo.DiskIOPSReadWrite) { $restoreParams.DiskIOPSReadWrite = $diskInfo.DiskIOPSReadWrite }
    if ($diskInfo.DiskMBpsReadWrite) { $restoreParams.DiskMBpsReadWrite = $diskInfo.DiskMBpsReadWrite }
    if ($copyTagsFromSource -and $diskInfo.Tags -and $diskInfo.Tags.Count -gt 0) {
      $restoreParams.Tag = $diskInfo.Tags
    }
    $restoreDiskConfig = New-AzDiskConfig @restoreParams -ErrorAction Stop
    try {
      $result = New-AzDisk -Disk $restoreDiskConfig -ResourceGroupName $stagingResourceGroup -DiskName $restoredName -ErrorAction Stop
    } catch {
      Write-Error "Failed to restore disk $restoredName from the disk restore point - $($_.Exception.Message)"
      exit 22
    }
    Write-Host "  Restored disk created (ProvisioningState: $($result.ProvisioningState), zone: $(if ($restoredZone) { $restoredZone } else { 'none' }))" -foregroundcolor green
  }

  # Azure does not allow an instant access snapshot of a Premium SSD v2 / Ultra disk that is still
  # hydrating (CompletionPercent below 100), so wait for the restored disks to finish.
  if ($waitForRestoredDiskHydration) {
    $hydrationPollSecs = $statusCheckSecs
    $hydrationMaxIterations = [math]::Ceiling(($hydrationTimeoutMins * 60) / $hydrationPollSecs)
    Write-Host ""
    Write-Host "Waiting for $diskCount restored disk(s) to finish hydrating (polling every ${hydrationPollSecs}s, timeout ${hydrationTimeoutMins} minutes)..." -foregroundcolor green
    Write-Host "  An instant access snapshot can't be taken of a disk that is still hydrating"
    $restoredComplete = @{}
    $hydrationIteration = 0
    $hydrationStart = Get-Date
    while ($restoredComplete.Count -lt $diskCount) {
      if ($hydrationIteration -ge $hydrationMaxIterations) {
        Write-Error "Restored disks did not finish hydrating within $hydrationTimeoutMins minutes, exiting..."
        exit 23
      }
      $hydrationIteration++
      $currentTime = Get-Date -format "yyyy-MM-dd HH:mm:ss"
      $elapsed = [math]::Round(((Get-Date) - $hydrationStart).TotalSeconds)
      $pendingRestored = @()
      foreach ($disk in $sourceDisks) {
        if ($restoredComplete.ContainsKey($disk)) { continue }
        # A resumed run may already have this disk's snapshot but not its temporary restored disk.
        if ($resuming -and (Get-OptionalResumeResource -ResourceType snapshot -ResourceGroup $stagingResourceGroup -Name $sourceDiskToSnapshot[$disk])) {
          $restoredComplete[$disk] = $true
          continue
        }
        $restoredDisk = Get-AzDisk -DiskName $sourceDiskToRestored[$disk] -ResourceGroupName $stagingResourceGroup -ErrorAction Stop
        if ($null -eq $restoredDisk.CompletionPercent -or $restoredDisk.CompletionPercent -ge 100) {
          Write-Host "${currentTime}: Restored disk hydrated: $($restoredDisk.Name) (100%)" -foregroundcolor green
          $restoredComplete[$disk] = $true
        } else {
          $pendingRestored += @{ Name = $restoredDisk.Name; Pct = $restoredDisk.CompletionPercent }
        }
      }
      if ($restoredComplete.Count -lt $diskCount) {
        Write-PollStatus -Label "Restored disks hydrating" -Done $restoredComplete.Count -Total $diskCount `
          -Pending $pendingRestored -ElapsedSecs $elapsed -NextPollSecs $hydrationPollSecs
        Start-Sleep $hydrationPollSecs
      }
    }
    $hydrationElapsed = [math]::Round(((Get-Date) - $hydrationStart).TotalSeconds)
    Write-Host "All $diskCount restored disk(s) finished hydrating (${hydrationElapsed}s)" -foregroundcolor green
  }

  $emailBody += "$(Get-Date -format 'yyyy-MM-dd HH:mm'): Creating instant access snapshots of the restored disks `n"
  Write-Host ""
  Write-Host "Creating instant access snapshots of the restored disks (duration $instantAccessDurationMins minutes)..." -foregroundcolor green
  foreach ($disk in $sourceDisks) {
    $restoredName = $sourceDiskToRestored[$disk]
    $snapshotName = $sourceDiskToSnapshot[$disk]
    if ($resuming -and (Get-OptionalResumeResource -ResourceType snapshot -ResourceGroup $stagingResourceGroup -Name $snapshotName)) {
      Write-Host "  Snapshot $snapshotName already exists, skipping" -foregroundcolor yellow
      continue
    }
    $restoredDisk = Get-AzDisk -DiskName $restoredName -ResourceGroupName $stagingResourceGroup -ErrorAction Stop
    Write-Host ""
    Write-Host "Creating instant access snapshot of: $restoredName" -foregroundcolor green
    Write-Host "  Snapshot name: $snapshotName"
    $snapshotConfigParams = @{
      SourceUri                    = $restoredDisk.Id
      Location                     = $restoredDisk.Location
      CreateOption                 = "Copy"
      Incremental                  = $true
      InstantAccessDurationMinutes = $instantAccessDurationMins
    }
    # Without snapshotStorageType Azure uses ZRS for incremental snapshots where the region supports it
    if ($snapshotStorageType) {
      $snapshotConfigParams.SkuName = $snapshotStorageType
      Write-Host "  Snapshot storage type: $snapshotStorageType"
    }
    $sourceTags = $sourceDiskInfo[$disk].Tags
    if ($copyTagsFromSource -and $sourceTags -and $sourceTags.Count -gt 0) {
      $snapshotConfigParams.Tag = $sourceTags
    }
    $snapshotConfig = New-AzSnapshotConfig @snapshotConfigParams -ErrorAction Stop
    try {
      $result = New-AzSnapshot -ResourceGroupName $stagingResourceGroup -SnapshotName $snapshotName -Snapshot $snapshotConfig -ErrorAction Stop
    } catch {
      Write-Error "Failed to create snapshot $snapshotName - $($_.Exception.Message)"
      exit 24
    }
    if ($result.ProvisioningState -notmatch 'Succeeded') {
      Write-Error "Snapshot failed for $snapshotName - ProvisioningState: $($result.ProvisioningState)"
      exit 24
    }
    Write-Host "  Snapshot created (ProvisioningState: $($result.ProvisioningState))" -foregroundcolor green
  }

  Write-Host ""
  Write-Host "Waiting for $diskCount snapshot(s) to reach InstantAccess state (polling every 10s)..." -foregroundcolor green
  $instantSnapComplete = @{}
  $instantIteration = 0
  # A snapshot found when resuming may still be copying, so allow as long as the hydration wait does
  $instantMaxIterations = if ($resuming) { [math]::Ceiling($hydrationTimeoutMins * 60 / 10) } else { 60 }
  while ($instantSnapComplete.Count -lt $diskCount) {
    if ($instantIteration -ge $instantMaxIterations) {
      Write-Error "Snapshots did not reach InstantAccess state within $([math]::Round($instantMaxIterations / 6)) minutes, exiting..."
      exit 25
    }
    $instantIteration++
    $currentTime = Get-Date -format "yyyy-MM-dd HH:mm:ss"
    foreach ($disk in $sourceDisks) {
      if ($instantSnapComplete.ContainsKey($disk)) { continue }
      $snapshotName = $sourceDiskToSnapshot[$disk]
      $snapshotInfo = Get-AzSnapshot -ResourceGroupName $stagingResourceGroup -SnapshotName $snapshotName -ErrorAction Stop
      $sourceSnapshotInfo[$snapshotName] = $snapshotInfo
      $accessState = $snapshotInfo.SnapshotAccessState
      if ($accessState -in @('InstantAccess', 'AvailableWithInstantAccess', 'Available')) {
        Write-Host "${currentTime}: Snapshot: $snapshotName, state: $accessState" -foregroundcolor green
        $instantSnapComplete[$disk] = $true
      } else {
        Write-Host "${currentTime}: Snapshot: $snapshotName, state: $accessState, waiting another 10s..."
      }
    }
    if ($instantSnapComplete.Count -lt $diskCount) {
      Start-Sleep 10
    }
  }
  $stepElapsed = [math]::Round(((Get-Date) - $stepStart).TotalSeconds)
  Write-Host "Restored disks snapshotted (instant access) in ${stepElapsed}s" -foregroundcolor green
  Write-Host "  The restored disks must stay until their snapshots finish the background copy; cleanup keeps them until then." -foregroundcolor yellow
} # if ($executeAzureSnapshot -and $useRestorePoints -and $restoreViaSnapshot)

if ($executeAzureSnapshot -and -not $useRestorePoints) {
  #### Create individual snapshot of each source disk ####
  $stepStart = Get-Date
  $currentTime = Get-Date -format "yyyy-MM-dd HH:mm"
  $snapshotMode = if ($useInstantSnapshots) { "instant access" } else { "standard" }
  $emailBody += "${currentTime}: Creating snapshots ($snapshotMode) `n"
  if (-not $resuming) {
  foreach ($plan in $snapshotPlan) {
    Write-Host ""
    Write-Host "Creating $snapshotType snapshot for disk: $($plan.DiskName)" -foregroundcolor green
    Write-Host "  Snapshot name: $($plan.SnapshotName)"
    if ($useInstantSnapshots) {
      Write-Host "  Instant access duration: $instantAccessDurationMins minutes"
    }
    try {
      $result = New-AzSnapshot -ResourceGroupName $sourceResourceGroup -SnapshotName $plan.SnapshotName -Snapshot $plan.Config -ErrorAction Stop
    } catch {
      Write-Error "Failed to create snapshot $($plan.SnapshotName) - $($_.Exception.Message)"
      Send-EpicThawCommand
      exit 10
    }
    $snapshotState = [string]$result.ProvisioningState
    if ($snapshotState.contains('Succeeded')) {
      Write-Host "Snapshot created successfully (ProvisioningState: $snapshotState)" -foregroundcolor green
    } else {
      Write-Error "Snapshot failed for $($plan.SnapshotName) - ProvisioningState: $snapshotState"
      Send-EpicThawCommand
      exit 11
    }
  } # foreach snapshot

  Send-EpicThawCommand
  } # if (-not $resuming)

  Write-Host ""
  $snapPollSecs = if ($useInstantSnapshots) { 10 } else { $statusCheckSecs }
  if ($useInstantSnapshots) {
    Write-Host "Waiting for $diskCount snapshot(s) to reach InstantAccess state (polling every ${snapPollSecs}s)..." -foregroundcolor green
    Write-Host "  Instant access snapshots are usable immediately once in InstantAccess state"
  } else {
    Write-Host "Waiting for $diskCount snapshot(s) to finish background copy (polling every ${snapPollSecs}s)..." -foregroundcolor green
    Write-Host "  Standard incremental snapshots require background copy to complete before disk creation"
  }
  Write-Host ""

  $snapshotComplete = @{}
  $pollIteration = 0
  $maxPollIterations = if ($useInstantSnapshots) { 60 } else { 120 }

  while ($snapshotComplete.count -lt $diskCount) {
    if ($pollIteration -ge $maxPollIterations) {
      Write-Error "Snapshot timed out after $([math]::Round($pollIteration * $snapPollSecs / 60)) minutes, exiting..."
      exit 12
    }
    $pollIteration++
    $currentTime = Get-Date -format "yyyy-MM-dd HH:mm:ss"
    foreach ($snapshot in $sourceDiskToSnapshot.getEnumerator()) {
      # Keyed by the source disk name, so a snapshot that is already done is not polled again
      if ($snapshotComplete.ContainsKey($snapshot.Key)) { continue }
      $snapshotName = $snapshot.value
      $snapshotInfo = Get-AzSnapshot -ResourceGroupName $sourceResourceGroup -SnapshotName $snapshotName
      $sourceSnapshotInfo.$snapshotName = $snapshotInfo
      if ($useInstantSnapshots) {
        $accessState = $snapshotInfo.SnapshotAccessState
        if ($accessState -in @('InstantAccess', 'AvailableWithInstantAccess', 'Available')) {
          Write-Host "${currentTime}: Snapshot: $($snapshotInfo.name), state: $accessState" -foregroundcolor green
          $snapshotComplete[$snapshot.Key] = $true
        } else {
          Write-Host "${currentTime}: Snapshot: $($snapshotInfo.name), state: $accessState, waiting another ${snapPollSecs}s..."
        }
      } else {
        if ($snapshotInfo.CompletionPercent -lt 100) {
          Write-Host "${currentTime}: Snapshot: $($snapshotInfo.name), completion: $($snapshotInfo.CompletionPercent), waiting another ${snapPollSecs}s..."
        } else {
          Write-Host "${currentTime}: Snapshot: $($snapshotInfo.name), completion: $($snapshotInfo.CompletionPercent)" -foregroundcolor green
          $snapshotComplete[$snapshot.Key] = $true
        }
      }
    }
    if ($snapshotComplete.count -lt $diskCount) {
      Start-Sleep $snapPollSecs
    }
  }
  $stepElapsed = [math]::Round(((Get-Date) - $stepStart).TotalSeconds)
  if ($useInstantSnapshots) {
    Write-Host "All $diskCount snapshots are in InstantAccess state (${stepElapsed}s)" -foregroundcolor green
  } else {
    Write-Host "All $diskCount snapshots have finished background copy (${stepElapsed}s)" -foregroundcolor green
  }
} # if ($executeAzureSnapshot -and -not $useRestorePoints)
} finally {
  # Safety net: if anything above failed or exited before the normal thaw, thaw now.
  # On the normal path the thaw was already sent and $epicFrozen is false, so this does nothing.
  if ($epicFrozen) {
    Write-Host ""
    Write-Host "Epic is still frozen, sending the thaw before leaving..." -foregroundcolor red
    Send-EpicThawCommand
  }
}

# When snapshot step is skipped, look up existing disk and snapshot/restore point info.
# Set $dateString at the top of the script to target a specific snapshot.
if ( $executeManagedDiskClone -and ($executeAzureSnapshot -eq $false) ) {
  if ($useRestorePoints -and -not $restoreViaSnapshot) {
    $restorePointName = "${restorePointNamePrefix}-${dateString}"
    Write-Host "Looking up existing restore point: $restorePointName" -foregroundcolor green
    $rpDetail = Get-AzRestorePoint -ResourceGroupName $sourceResourceGroup `
      -RestorePointCollectionName $restorePointCollectionName `
      -Name $restorePointName -InstanceView -ErrorAction Stop
    if (-not $rpDetail) {
      Write-Error "Restore point not found: $restorePointName (is dateString correct?)"
      exit 12
    }
    foreach ($dataDisk in $rpDetail.SourceMetadata.StorageProfile.DataDisks) {
      $diskName = $dataDisk.ManagedDisk.Id.Split('/')[-1]
      if ($sourceDisks -contains $diskName) {
        $diskRestorePointMap[$diskName] = $dataDisk.DiskRestorePoint.Id
      }
    }
    foreach ($disk in $sourceDisks) {
      $sourceDiskInfo[$disk] = Get-AzDisk -DiskName $disk -ResourceGroupName $sourceResourceGroup -ErrorAction Stop
    }
  } else {
    # The restore point + instant access snapshot path keeps its snapshots in the staging resource group
    $snapshotLookupRG = if ($restoreViaSnapshot) { $stagingResourceGroup } else { $sourceResourceGroup }
    foreach ($snapshot in $sourceDiskToSnapshot.getEnumerator()) {
      $diskName = $snapshot.name
      $diskInfo = Get-AzDisk -DiskName $diskName -ResourceGroupName $sourceResourceGroup -ErrorAction Stop
      if (-not $diskInfo) {
        Write-Error "Source disk not found: $diskName in RG $sourceResourceGroup"
        exit 10
      }
      $sourceDiskInfo.$diskName = $diskInfo
      $snapshotName = $snapshot.value
      $snapshotInfo = Get-AzSnapshot -ResourceGroupName $snapshotLookupRG -SnapshotName $snapshotName -ErrorAction Stop
      if (-not $snapshotInfo) {
        Write-Error "Snapshot not found: $snapshotName in RG $snapshotLookupRG (is dateString correct?)"
        exit 12
      }
      $sourceSnapshotInfo.$snapshotName = $snapshotInfo
    }
  }
}

#### Switch Subscription Context ####
# All remaining Azure commands target the Proxy VM's subscription
if ($executeConnectToAzure) {
  if ($sourceSubscriptionId -ne $targetSubscriptionId) {
    Write-Host ""
    $azCtx = Set-AzContext -Subscription $targetSubscriptionId -ErrorAction Stop
    Write-Host "Switched subscription context to target: $($azCtx.Subscription.Name) ($targetSubscriptionId)"
  }
}

#### Create a Managed Disk from the snapshot or disk restore point ####
# https://learn.microsoft.com/en-us/azure/virtual-machines/scripts/virtual-machines-powershell-sample-create-managed-disk-from-snapshot
# https://learn.microsoft.com/en-us/powershell/module/az.compute/new-azdiskconfig

if ($executeManagedDiskClone) {
  $stepStart = Get-Date
  $currentTime = Get-Date -format "yyyy-MM-dd HH:mm"
  # Disks are created from instant access snapshots with standard snapshot mode + instant access, or
  # when restore points are copied through instant access snapshots (restoreViaSnapshot)
  $instantClone = (($useInstantSnapshots -and -not $useRestorePoints) -or $restoreViaSnapshot)
  $anyNonZonalClone = $false
  if ($useRestorePoints -and -not $restoreViaSnapshot) {
    $emailBody += "${currentTime}: Creating cloned Managed Disks from disk restore points `n"
    Write-Host ""
    Write-Host "Creating Managed Disks from disk restore points (CreateOption: Restore)..." -foregroundcolor green
  } else {
    $snapshotMode = if ($instantClone) { "instant access" } else { "standard" }
    $emailBody += "${currentTime}: Creating cloned Managed Disks from snapshots ($snapshotMode) `n"
    Write-Host ""
    if ($instantClone) {
      # A zonal disk can be attached right away. A disk with no zone can't be attached to a non-zonal VM
      # until its background copy finishes (see the Premium SSD v2 limits for non-zonal disks).
      $anySourceZone = $false
      foreach ($disk in $sourceDisks) {
        $zonesOfDisk = $sourceDiskInfo[$disk].Zones
        if ($zonesOfDisk -and @($zonesOfDisk).Count -gt 0) { $anySourceZone = $true }
      }
      if ($proxyZone -or $anySourceZone) {
        Write-Host "Creating Managed Disks from instant access snapshots (zonal disks are usable immediately after creation)..." -foregroundcolor green
      } else {
        Write-Host "Creating Managed Disks from instant access snapshots (these disks have no zone, so the background copy must finish before they can be attached)..." -foregroundcolor yellow
      }
    } else {
      Write-Host "Creating Managed Disks from incremental snapshots (background copy required before use)..." -foregroundcolor green
    }
  }
  foreach ($disk in $sourceDisks) {
    $targetDiskName = $sourceDiskToTargetDisk[$disk]
    $diskInfo = $sourceDiskInfo[$disk]
    Write-Host ""
    Write-Host "Building disk config for source disk: $disk" -foregroundcolor green
    Write-Host "  Target disk name: $targetDiskName"
    # Clone into the Proxy VM's zone so the disk can be attached to it.
    # Disks and VMs that are not zonal have no zone, so the zone can be empty.
    $sourceDiskZone = if ($diskInfo.Zones -and @($diskInfo.Zones).Count -gt 0) { @($diskInfo.Zones)[0] } else { $null }
    $cloneZone = if ($proxyZone) { $proxyZone } else { $sourceDiskZone }
    if (-not $cloneZone) {
      $anyNonZonalClone = $true
    }
    if ($resuming -and (Get-OptionalResumeResource -ResourceType disk -ResourceGroup $targetResourceGroup -Name $targetDiskName)) {
      Write-Host "  Disk $targetDiskName already exists, skipping the create" -foregroundcolor yellow
      continue
    }
    if ($useRestorePoints -and -not $restoreViaSnapshot) {
      $drpName = $diskRestorePointMap[$disk].Split('/')[-1]
      Write-Host "  Source: disk restore point (CreateOption: Restore)"
      Write-Host "  Disk restore point: $drpName"
      $diskConfigParameters = @{
        CreateOption      = "Restore"
        SourceResourceId  = $diskRestorePointMap[$disk]
        DiskSizeGB        = $diskInfo.DiskSizeGB
        SkuName           = $diskInfo.sku.name
        Location          = $diskInfo.location
        DiskIOPSReadWrite = $diskIOPSReadWrite
        DiskIOPSReadOnly  = $diskIOPSReadOnly
        DiskMBpsReadWrite = $diskMBpsReadWrite
        DiskMBpsReadOnly  = $diskMBpsReadOnly
      }
    } else {
      $snapshotName = $sourceDiskToSnapshot[$disk]
      $snapshotInfo = $sourceSnapshotInfo[$snapshotName]
      Write-Host "  Source snapshot: $snapshotName"
      $diskConfigParameters = @{
        CreateOption      = "Copy"
        SourceResourceId  = $snapshotInfo.Id
        DiskSizeGB        = $diskInfo.DiskSizeGB
        SkuName           = $diskInfo.sku.name
        Location          = $diskInfo.location
        DiskIOPSReadWrite = $diskIOPSReadWrite
        DiskIOPSReadOnly  = $diskIOPSReadOnly
        DiskMBpsReadWrite = $diskMBpsReadWrite
        DiskMBpsReadOnly  = $diskMBpsReadOnly
      }
    }
    # Only set a zone when there is one (a non-zonal disk and proxy have none)
    if ($cloneZone) {
      $diskConfigParameters.Zone = $cloneZone
    }
    if ($copyTagsFromSource) {
      if ($diskInfo.Tags -and $diskInfo.Tags.Count -gt 0) {
        Write-Host "  Source disk has $($diskInfo.Tags.Count) tag(s):"
        foreach ($tag in $diskInfo.Tags.GetEnumerator()) {
          Write-Host "    $($tag.Key) = $($tag.Value)"
        }
        $diskConfigParameters.Tag = $diskInfo.Tags
        Write-Host "  Applying $($diskInfo.Tags.Count) tag(s) to cloned disk: $targetDiskName"
      } else {
        Write-Host "  Source disk has no tags" -foregroundcolor yellow
      }
    }
    $cloneZoneLabel = if ($cloneZone) { $cloneZone } else { 'none' }
    $sourceDiskZoneLabel = if ($sourceDiskZone) { $sourceDiskZone } else { 'none' }
    Write-Host "  SKU: $($diskInfo.sku.name), Size: $($diskInfo.DiskSizeGB)GB, Zone: $cloneZoneLabel (source disk zone: $sourceDiskZoneLabel), Location: $($diskInfo.location)"
    Write-Host "  IOPS R/W: $diskIOPSReadWrite, IOPS RO: $diskIOPSReadOnly, MBps R/W: $diskMBpsReadWrite, MBps RO: $diskMBpsReadOnly"
    $diskConfig = New-AzDiskConfig @diskConfigParameters -ErrorAction Stop
    # If MBps is out of range for the disk size, Azure returns the valid max in the error message.
    # Retry loop catches that error, extracts the max, adjusts the config, and retries.
    $regex = "disk\.(diskMBpsReadWrite|diskMBpsReadOnly).*between\s+(?:\d+\s+and\s+)?(\d+)"
    $retry = $true
    $retryCount = 0
    while ($retry -eq $true -and $retryCount -lt 4) {
      $retry = $false
      $retryCount++
      if ($retryCount -ge 4) {
        Write-Error "Too many retries in creating Managed Disk, exiting..."
        exit 20
      }
      try {
        Write-Host ""
        Write-Host "Creating new Managed Disk: $targetDiskName" -foregroundcolor green
        $result = New-AzDisk -Disk $diskConfig -ResourceGroupName $targetResourceGroup -DiskName $targetDiskName -ErrorAction Stop
      } catch {
        $errMsg = $_.Exception.Message
        Write-Error "Error creating Managed Disk $targetDiskName - $errMsg"
        if ($errMsg -match $regex) {
          Write-Host "Found an issue with: $($Matches[1]), setting it to max value of: $($Matches[2])" -foregroundcolor yellow
          $diskConfigParameters.$($Matches[1]) = [int]$Matches[2]
          Write-Host "Retrying creating new Managed Disk: $targetDiskName..." -foregroundcolor yellow
          $diskConfig = New-AzDiskConfig @diskConfigParameters -ErrorAction Stop
          $retry = $true
        } else {
          Write-Error "Unhandled error creating Managed Disk: $targetDiskName, exiting..."
          exit 30
        }
      }
    }
    Write-Host "Managed Disk created (ProvisioningState: $($result.ProvisioningState))" -foregroundcolor green
  } # foreach source disk

  # The snapshot wait recorded each source snapshot's access state. A resumed run can use the fast
  # path too when every snapshot is still InstantAccess or AvailableWithInstantAccess. If any state
  # is Available or unknown, wait for the cloned disks' background copy instead.
  $instantSnapshotsReady = $instantClone -and -not $anyNonZonalClone
  if ($instantSnapshotsReady) {
    foreach ($disk in $sourceDisks) {
      $snapshotName = $sourceDiskToSnapshot[$disk]
      $accessState = $sourceSnapshotInfo[$snapshotName].SnapshotAccessState
      if ($accessState -notin @('InstantAccess', 'AvailableWithInstantAccess')) {
        Write-Host "  Snapshot $snapshotName has access state '$accessState'; the cloned disks must finish background copy before attachment" -foregroundcolor yellow
        $instantSnapshotsReady = $false
        break
      }
    }
  }
  if ($instantSnapshotsReady) {
    # With instant access snapshots, the disk is backed by the instant access snapshot data.
    # Reads to any region are served directly from the snapshot, so the disk is usable
    # immediately after ProvisioningState = Succeeded. No need to wait for background copy.
    Write-Host ""
    Write-Host "All $diskCount Managed Disk(s) created from instant access snapshots" -foregroundcolor green
    Write-Host "  Skipping background copy wait - disks are immediately usable (reads served from instant access snapshot)" -foregroundcolor green
  } else {
    Write-Host ""
    $diskPollSecs = $statusCheckSecs
    $sourceLabel = if ($useRestorePoints -and -not $restoreViaSnapshot) { "disk restore points" } elseif ($instantClone) { "instant access snapshots" } else { "incremental snapshots" }
    Write-Host "Waiting for $diskCount Managed Disk(s) to finish background copy (polling every ${diskPollSecs}s)..." -foregroundcolor green
    if ($resuming -and $instantClone -and -not $anyNonZonalClone) {
      Write-Host "  Resume check: at least one snapshot's instant-access window expired or its state is unknown; verifying each cloned disk is fully hydrated" -foregroundcolor yellow
    } else {
      Write-Host "  Managed Disks created from $sourceLabel require the background copy to complete before the disk can be attached"
    }
    if ($anyNonZonalClone -and $instantClone) {
      # Premium SSD v2 disks without a zone are aligned to the VM's zone by a background copy that can
      # take up to 24 hours, and can't be attached to a non-zonal VM until it finishes.
      Write-Host "  A non-zonal disk created from a snapshot can't be attached to a non-zonal VM until the copy finishes (up to 24 hours)" -foregroundcolor yellow
    }
    Write-Host ""

    # Poll until all cloned disks finish background copy (standard snapshots and restore points)
    $diskComplete = @{}
    $pollIteration = 0
    $maxPollIterations = [math]::Ceiling(($hydrationTimeoutMins * 60) / $diskPollSecs)
    $diskCopyStartTime = Get-Date

    while ($diskComplete.count -lt $diskCount) {
      if ($pollIteration -ge $maxPollIterations) {
        Write-Error "Managed Disk background copy timed out after $([math]::Round($pollIteration * $diskPollSecs / 60)) minutes, exiting..."
        exit 21
      }
      $pollIteration++
      $currentTime = Get-Date -format "yyyy-MM-dd HH:mm:ss"
      $elapsed = [math]::Round(((Get-Date) - $diskCopyStartTime).TotalSeconds)
      $pendingCopyDisks = @()
      foreach ($disk in $sourceDisks) {
        if ($diskComplete.ContainsKey($disk)) { continue }
        $targetDiskName = $sourceDiskToTargetDisk[$disk]
        $diskInfo = Get-AzDisk -DiskName $targetDiskName -ResourceGroupName $targetResourceGroup -ErrorAction Stop
        if ($diskInfo.CompletionPercent -lt 100) {
          $pendingCopyDisks += @{ Name = $diskInfo.name; Pct = $diskInfo.CompletionPercent }
        } else {
          Write-Host "${currentTime}: Disk copy complete: $($diskInfo.name) (100%)" -foregroundcolor green
          $diskComplete.$disk = $true
        }
      }
      if ($diskComplete.count -lt $diskCount) {
        Write-PollStatus -Label "Cloned disks background copy" -Done $diskComplete.count -Total $diskCount `
          -Pending $pendingCopyDisks -ElapsedSecs $elapsed -NextPollSecs $diskPollSecs
        Start-Sleep $diskPollSecs
      }
    } # while disk copy polling
    $diskCopyElapsed = [math]::Round(((Get-Date) - $diskCopyStartTime).TotalSeconds)
    Write-Host "All $diskCount Managed Disk(s) have finished background copy (${diskCopyElapsed}s elapsed)" -foregroundcolor green
  }
  Write-Host "Managed Disk clone step completed in $([math]::Round(((Get-Date) - $stepStart).TotalMinutes, 1)) minutes" -foregroundcolor green
} # if ($executeManagedDiskClone)


#### Resume: skip the disk swap if this run's disks are already on the Proxy VM ####
# When resuming, the new disks may already be attached and the old ones gone. Unmounting then would
# unmount the new disks, so the unmount, detach and attach steps are skipped and only the mount is checked.
$resumeSkipSwap = $false
if ($resuming -and $executeAzureDiskAttach) {
  try {
    $vmNow = Get-AzVM -ResourceGroupName $targetResourceGroup -Name $proxyVM -ErrorAction Stop
  } catch {
    Write-Error "Could not read the Proxy VM '$proxyVM' to see which disks are attached: $($_.Exception.Message)"
    exit 50
  }
  $attachedNames = @($vmNow.StorageProfile.DataDisks | ForEach-Object { $_.Name })
  $newAttached = @($sourceDisks | Where-Object { $attachedNames -contains $sourceDiskToTargetDisk[$_] })
  $oldAttached = @(Get-PreviousAzureDisks -Resources @($attachedNames | ForEach-Object { [pscustomobject]@{ Name = $_ } }) `
    -DiskSuffix $targetDiskSuffix -BaseNames $diskBaseNames -CurrentDateString $dateString)
  if ($newAttached.Count -eq $sourceDisks.Count -and $oldAttached.Count -eq 0) {
    $resumeSkipSwap = $true
    Write-Host ""
    Write-Host "This run's disks are already attached to $proxyVM and no older disks are attached, skipping the unmount, detach and attach steps" -foregroundcolor yellow
  }
}

#### Detach Managed Disk from the Proxy VM ####
# Uses the attachDetachDataDisks REST API (only requires attachDetachDataDisks/action permission)
# https://learn.microsoft.com/en-us/rest/api/compute/virtual-machines/attach-detach-data-disks

# Unmount file systems and deactivate VGs before detaching disks
if ($executeProxyDiskUnmountCommands -and -not $resumeSkipSwap) { Invoke-ProxyUnmount }

# Detach matching script-owned managed disks and rescan devices
if ($executeAzureDiskDetach -and -not $resumeSkipSwap) { Invoke-ProxyDetachScriptDisks }

#### Attach Managed Disk to proxy VM ####
# Uses the attachDetachDataDisks REST API (only requires attachDetachDataDisks/action permission)
# https://learn.microsoft.com/en-us/rest/api/compute/virtual-machines/attach-detach-data-disks

if ($executeAzureDiskAttach -and -not $resumeSkipSwap) {
  $stepStart = Get-Date
  $currentTime = Get-Date -format "yyyy-MM-dd HH:mm"
  $emailBody += "${currentTime}: Attaching cloned disks to Proxy VM `n"
  Write-Host ""
  Write-Host "Attaching new Managed Disks to the Proxy VM" -foregroundcolor green
  Write-Host "  Proxy VM: $proxyVM (RG: $targetResourceGroup)"
  Write-Host "  Disks to attach: $($sourceDisks.Count)"

  # Get all currently used LUNs upfront to assign free slots locally
  try {
    $vm = Get-AzVM -ResourceGroupName $targetResourceGroup -Name $proxyVM -ErrorAction Stop
  } catch {
    Write-Error "Could not read the Proxy VM '$proxyVM' to assign LUNs for the new disks: $($_.Exception.Message)"
    exit 50
  }
  $usedLuns = [System.Collections.ArrayList]@($vm.StorageProfile.DataDisks.Lun)
  Write-Host "  Current data disks on VM: $($vm.StorageProfile.DataDisks.Count), used LUNs: $($usedLuns -join ', ')"
  $attachedNowNames = @($vm.StorageProfile.DataDisks | ForEach-Object { $_.Name })

  # Build the attach list with disk IDs and LUN assignments
  $attachList = @()
  foreach ($disk in $sourceDisks) {
    $targetDiskName = $sourceDiskToTargetDisk[$disk]
    if ($attachedNowNames -contains $targetDiskName) {
      Write-Host "  $targetDiskName is already attached, skipping" -foregroundcolor yellow
      continue
    }
    # Prefer LUN from disk name if present, otherwise start at 0
    if ($targetDiskName -match 'lun([0-9]+)') {
      [int]$lunNum = $matches[1]
    } else {
      $lunNum = 0
    }
    # Find the next free LUN slot
    while ($usedLuns -contains $lunNum) { $lunNum++ }
    # Track locally so subsequent disks won't collide
    $usedLuns.Add($lunNum) | Out-Null

    Write-Host "  Looking up disk resource: $targetDiskName (RG: $targetResourceGroup)..."
    $diskInfo = Get-AzDisk -DiskName $targetDiskName -ResourceGroupName $targetResourceGroup -ErrorAction Stop
    Write-Host "  Disk found: $($diskInfo.Name), ProvisioningState: $($diskInfo.ProvisioningState), DiskState: $($diskInfo.DiskState)"
    $attachList += @{ diskId = $diskInfo.Id; lun = $lunNum }
    Write-Host "  Will attach: $targetDiskName at LUN $lunNum"
  }

  # Attach all disks in a single REST API call
  if ($attachList.Count -gt 0) {
    $attachBody = @{ dataDisksToAttach = $attachList }
    Write-Host ""
    Write-Host "Attaching $($attachList.Count) disk(s) via attachDetachDataDisks API..." -foregroundcolor green
    $attachResult = Invoke-AttachDetachDataDisks `
      -SubscriptionId $targetSubscriptionId `
      -ResourceGroup $targetResourceGroup `
      -VMName $proxyVM `
      -Body $attachBody `
      -MaxRetries 4 `
      -Operation 'attach'
    if (-not $attachResult.Success) {
      Write-Error "Failed to attach disks: $($attachResult.Error)"
      exit 50
    }
    Write-Host "Successfully attached $($attachList.Count) disk(s)" -foregroundcolor green
  }
  Write-Host "Attach completed in $([math]::Round(((Get-Date) - $stepStart).TotalSeconds))s" -foregroundcolor green
} # if ($executeAzureDiskAttach)

# Reactivate VGs and mount the refreshed disks on the Proxy VM
if ($executeProxyMountCommands) {
  $currentTime = Get-Date -format "yyyy-MM-dd HH:mm"
  $emailBody += "${currentTime}: Mounting file systems on Proxy VM `n"
  Write-Host ""
  Write-Host "Sleeping 60s after disk attach..." -foregroundcolor yellow
  Start-Sleep -Seconds 60
  Write-Host ""
  Write-Host "Scanning SCSI hosts for newly attached disks..." -foregroundcolor green
  bash -c 'for host in /sys/class/scsi_host/host*/scan; do echo "- - -" > "$host"; done'
  Write-Host "Waiting for device nodes to settle..."
  udevadm settle
  Write-Host ""
  Write-Host "Block devices after SCSI scan (lsblk):"
  lsblk
  Write-Host ""
  Write-Host "Scanning for new PVs and activating VGs" -foregroundcolor green
  Write-Host "Running pvscan --cache..."
  pvscan --cache 2>$null
  Write-Host "Running vgscan --mknodes..."
  vgscan --mknodes 2>$null
  Write-Host ""

  # Stop if two devices carry the same LVM physical volume UUID. That means an old and a new copy of the
  # same disks are both attached, and LVM would activate one of them, possibly the old one, with no error.
  # lsblk is used because LVM hides one of two duplicate PVs and only prints a warning.
  $pvDevices = @(lsblk -rno NAME,FSTYPE,UUID 2>$null | ForEach-Object {
    $parts = ([string]$_) -split ' '
    if ($parts.Count -ge 3 -and $parts[1] -eq 'LVM2_member') { [pscustomobject]@{ Name = $parts[0]; Uuid = $parts[2] } }
  })
  $duplicatePvs = @($pvDevices | Group-Object Uuid | Where-Object { $_.Count -gt 1 })
  if ($duplicatePvs.Count -gt 0) {
    foreach ($dup in $duplicatePvs) {
      Write-Host "  Duplicate LVM physical volume UUID $($dup.Name) on devices: $((@($dup.Group) | ForEach-Object { $_.Name }) -join ', ')" -foregroundcolor red
    }
    Write-Error "Two devices carry the same LVM physical volume UUID, so an old copy of the disks is probably still attached to the Proxy VM. Not activating the volume group. Detach the old disks and run again."
    exit 62
  }
  Write-Host "PV check: $($pvDevices.Count) LVM physical volume(s) found, no duplicates" -foregroundcolor green
  Write-Host ""
  $mountCount = $MOUNT_LIST.count
  for ($mount = 0; $mount -lt $mountCount; $mount++) {
    $vg_name = $VG_LIST[$mount]
    $lv_name = $LV_LIST[$mount]
    $path = $MOUNT_LIST[$mount]
    $devPath = $DEVMAPPER_LIST[$mount]
    $dmName = "${vg_name}-${lv_name}"
    if ($resuming) {
      mountpoint -q "${MOUNT_BASE}${path}" 2>$null
      if ($LASTEXITCODE -eq 0) {
        Write-Host "${MOUNT_BASE}${path} is already mounted, skipping" -foregroundcolor yellow
        continue
      }
    }
    Write-Host "Cycling LVM for VG: $vg_name" -foregroundcolor green
    Write-Host "  vgchange -an $vg_name..."
    vgchange -an $vg_name 2>$null
    Write-Host "  vgchange -ay $vg_name..."
    vgchange -ay $vg_name
    if ($LASTEXITCODE -ne 0) {
      Write-Error "Failed to activate VG $vg_name (exit code: $LASTEXITCODE), exiting..."
      exit 61
    }
    Write-Host "  VG $vg_name activated" -foregroundcolor green
    Write-Host "  Waiting for device nodes to settle..."
    udevadm settle
    Write-Host "  Sleeping 60s after VG activation..." -foregroundcolor yellow
    Start-Sleep -Seconds 60
    Write-Host ""
    Write-Host "Block devices after VG activation (lsblk):"
    lsblk
    Write-Host ""
    Write-Host "  Mounting $devPath to ${MOUNT_BASE}${path}..."
    mount $devPath ${MOUNT_BASE}${path}
    if ($LASTEXITCODE -ne 0) {
      Write-Error "Failed to mount $devPath to ${MOUNT_BASE}${path} (exit code: $LASTEXITCODE), exiting..."
      exit 63
    }
    Write-Host "  Successfully mounted $devPath to ${MOUNT_BASE}${path}" -foregroundcolor green
    Write-Host "  Sleeping 15s after mount..." -foregroundcolor yellow
    Start-Sleep -Seconds 15
    Write-Host ""
    Write-Host "Block devices after mount (lsblk):"
    lsblk
    Write-Host ""
    # Check if the dev-mapper device is still visible after mount
    $lsblkOutput = lsblk -l -o NAME 2>$null
    if (-not ($lsblkOutput | Where-Object { $_ -match $dmName })) {
      Write-Host "  WARNING: $dmName disappeared after mount, waiting 30s and retrying..." -foregroundcolor yellow
      umount ${MOUNT_BASE}${path} 2>$null
      Start-Sleep -Seconds 30
      Write-Host "  Retrying vgchange -an $vg_name..."
      vgchange -an $vg_name 2>$null
      Write-Host "  Retrying vgchange -ay $vg_name..."
      vgchange -ay $vg_name
      udevadm settle
      Write-Host ""
      Write-Host "Block devices after retry (lsblk):"
      lsblk
      Write-Host ""
      Write-Host "  Retrying mount $devPath to ${MOUNT_BASE}${path}..."
      mount $devPath ${MOUNT_BASE}${path}
      if ($LASTEXITCODE -ne 0) {
        Write-Error "Failed to mount $devPath on retry (exit code: $LASTEXITCODE), exiting..."
        exit 64
      }
      Write-Host "  Successfully mounted on retry" -foregroundcolor green
      Write-Host ""
      Write-Host "Block devices after retry mount (lsblk):"
      lsblk
    }
  }
  Write-Host ""
  Write-Host "Verifying all mount points (df -h):" -foregroundcolor green
  df -h
}

#### Delete the Managed Disks from previous runs ####
# This is the last step, so it only runs after a successful run (every failure above exits first) and
# the disks of this run, which may still be copying in the background, are never touched. The list was
# built at the start of the run from the disk names, and never includes this run's datestamp.
# Only disks named exactly <base name>-<suffix>-<datestamp> are ever deleted (checked again per disk).
$diskDeleted = @()
$diskKept = @()
try {
if (-not $executeAzureCleanup) {
  Write-Host ""
  Write-Host "Managed Disk cleanup was not run (executeAzureCleanup is off)" -foregroundcolor yellow
} else {
  $currentTime = Get-Date -format "yyyy-MM-dd HH:mm"
  $emailBody += "${currentTime}: Deleting Managed Disks from previous runs `n"
  Write-Host ""
  Write-Host "Deleting Managed Disks from previous runs..." -foregroundcolor green
  $safeToDelete = $true
  $skipReason = ''

  # Only delete the old disks if this run's cloned disks exist, and are attached if this run attached them.
  # Otherwise the old disks could be the only usable copy.
  if (-not $executeManagedDiskClone) {
    $skipReason = "this run did not create new cloned disks (executeManagedDiskClone is off)"
    $safeToDelete = $false
  } else {
    if ($executeConnectToAzure -and $sourceSubscriptionId -ne $targetSubscriptionId) {
      $azCtx = Set-AzContext -subscription $targetSubscriptionId -ErrorAction Stop
    }
    foreach ($disk in $sourceDisks) {
      $currentCloneName = $sourceDiskToTargetDisk[$disk]
      $currentClone = Get-AzDisk -DiskName $currentCloneName -ResourceGroupName $targetResourceGroup -ErrorAction SilentlyContinue
      if (-not $currentClone) {
        $skipReason = "this run's cloned disk $currentCloneName was not found"
        $safeToDelete = $false
      }
    }
    if ($safeToDelete -and $executeAzureDiskAttach) {
      $proxyNow = Get-AzVM -ResourceGroupName $targetResourceGroup -Name $proxyVM -ErrorAction Stop
      $attachedNames = @($proxyNow.StorageProfile.DataDisks | ForEach-Object { $_.Name })
      foreach ($disk in $sourceDisks) {
        $currentCloneName = $sourceDiskToTargetDisk[$disk]
        if ($attachedNames -notcontains $currentCloneName) {
          $skipReason = "this run's cloned disk $currentCloneName is not attached to $proxyVM"
          $safeToDelete = $false
        }
      }
    }
  }

  if ($safeToDelete) {
    if ($previousCloneDisks.Count -gt 0) {
      Write-Host "Deleting $($previousCloneDisks.Count) cloned disk(s) from previous runs in ${targetResourceGroup}:" -foregroundcolor green
      $cloneResult = Remove-AzureDiskList -ResourceGroup $targetResourceGroup -Disks $previousCloneDisks `
        -DiskSuffix $targetDiskSuffix -CurrentDateString $dateString -ProtectedNames $sourceDisks
      foreach ($name in $cloneResult.Deleted) { $diskDeleted += "${targetResourceGroup}/${name}" }
      foreach ($k in $cloneResult.Kept) { $diskKept += [pscustomobject]@{ Name = "${targetResourceGroup}/$($k.Name)"; Reason = $k.Reason } }
    }
    if ($previousRestoredDisks.Count -gt 0) {
      if ($executeConnectToAzure -and $sourceSubscriptionId -ne $targetSubscriptionId) {
        $azCtx = Set-AzContext -subscription $sourceSubscriptionId -ErrorAction Stop
      }
      Write-Host "Deleting $($previousRestoredDisks.Count) restored staging disk(s) from previous runs in ${stagingResourceGroup}:" -foregroundcolor green
      $restoredResult = Remove-AzureDiskList -ResourceGroup $stagingResourceGroup -Disks $previousRestoredDisks `
        -DiskSuffix $restoredDiskSuffix -CurrentDateString $dateString -ProtectedNames $sourceDisks `
        -SnapshotSuffix $sourceSnapshotSuffix -SnapshotResourceGroup $stagingResourceGroup
      foreach ($name in $restoredResult.Deleted) { $diskDeleted += "${stagingResourceGroup}/${name}" }
      foreach ($k in $restoredResult.Kept) { $diskKept += [pscustomobject]@{ Name = "${stagingResourceGroup}/$($k.Name)"; Reason = $k.Reason } }
    }
  } else {
    Write-Host "  Skipping the delete: $skipReason, so the previous disks are kept" -foregroundcolor yellow
    foreach ($d in $previousCloneDisks) {
      $diskKept += [pscustomobject]@{ Name = "${targetResourceGroup}/$($d.Name)"; Reason = "cleanup skipped: $skipReason" }
    }
    foreach ($d in $previousRestoredDisks) {
      $diskKept += [pscustomobject]@{ Name = "${stagingResourceGroup}/$($d.Name)"; Reason = "cleanup skipped: $skipReason" }
    }
  }

  # The disks of this run are always kept. They may still be copying in the background, so report
  # the real status of each one instead of assuming it.
  if ($executeConnectToAzure -and $sourceSubscriptionId -ne $targetSubscriptionId) {
    $azCtx = Set-AzContext -subscription $targetSubscriptionId -ErrorAction Stop
  }
  foreach ($disk in $sourceDisks) {
    $cloneName = $sourceDiskToTargetDisk[$disk]
    $cloneNow = Get-AzDisk -DiskName $cloneName -ResourceGroupName $targetResourceGroup -ErrorAction SilentlyContinue
    $cloneStatus = if (-not $cloneNow) { "not found" }
      elseif ($null -ne $cloneNow.CompletionPercent -and $cloneNow.CompletionPercent -lt 100) { "background copy $($cloneNow.CompletionPercent)%" }
      else { "copy complete" }
    $diskKept += [pscustomobject]@{ Name = "${targetResourceGroup}/${cloneName}"; Reason = "this run's cloned disk, in use by the Proxy VM ($cloneStatus)" }
  }
  if ($restoreViaSnapshot -and $executeAzureSnapshot) {
    if ($executeConnectToAzure -and $sourceSubscriptionId -ne $targetSubscriptionId) {
      $azCtx = Set-AzContext -subscription $sourceSubscriptionId -ErrorAction Stop
    }
    foreach ($disk in $sourceDisks) {
      $restoredName = $sourceDiskToRestored[$disk]
      $restoredNow = Get-AzDisk -DiskName $restoredName -ResourceGroupName $stagingResourceGroup -ErrorAction SilentlyContinue
      $restoredStatus = if (-not $restoredNow) { "disk not found" }
        elseif ($null -ne $restoredNow.CompletionPercent -and $restoredNow.CompletionPercent -lt 100) { "disk copy $($restoredNow.CompletionPercent)%" }
        else { "disk copy complete" }
      $snapNow = Get-AzSnapshot -ResourceGroupName $stagingResourceGroup -SnapshotName $sourceDiskToSnapshot[$disk] -ErrorAction SilentlyContinue
      $snapStatus = if (-not $snapNow) { "snapshot not found" }
        elseif ($null -ne $snapNow.CompletionPercent -and $snapNow.CompletionPercent -lt 100) { "snapshot copy $($snapNow.CompletionPercent)%" }
        else { "snapshot copy complete" }
      $diskKept += [pscustomobject]@{ Name = "${stagingResourceGroup}/${restoredName}"; Reason = "this run's restored disk, kept until its snapshot finishes copying ($restoredStatus, $snapStatus)" }
    }
  }

  # Summary of what happened to the Managed Disks (snapshots and restore points are not listed here)
  Write-Host ""
  Write-Host "Managed Disk cleanup summary:" -foregroundcolor green
  Write-Host "  Deleted ($($diskDeleted.Count)):" -foregroundcolor green
  if ($diskDeleted.Count -eq 0) { Write-Host "    (none)" }
  foreach ($name in $diskDeleted) { Write-Host "    $name" }
  Write-Host "  Kept ($($diskKept.Count)):" -foregroundcolor green
  foreach ($k in $diskKept) { Write-Host "    $($k.Name) - $($k.Reason)" }
}
} catch {
  # Deleting the old disks is best effort. The run itself already succeeded and the new disks are mounted,
  # so report what happened and carry on. The disks are picked up again by the next run.
  Write-Host ""
  Write-Host "WARNING: the cleanup of Managed Disks from previous runs stopped early: $($_.Exception.Message)" -foregroundcolor red
  Write-Host "  This does not affect the backup. The remaining disks will be handled by the next run." -foregroundcolor yellow
  if ($diskDeleted.Count -gt 0) {
    Write-Host "  Deleted before the problem ($($diskDeleted.Count)):"
    foreach ($name in $diskDeleted) { Write-Host "    $name" }
  }
  try {
    if ($executeConnectToAzure) { $azCtx = Set-AzContext -subscription $sourceSubscriptionId -ErrorAction Stop }
  } catch {
    Write-Host "  Could not switch back to the source subscription context: $($_.Exception.Message)" -foregroundcolor yellow
  }
}

$endTime = Get-Date
$elapsed = $endTime - $date
$elapsedMins = [math]::Round($elapsed.TotalMinutes, 1)
Write-Host ""
Write-Host "Script completed successfully in $elapsedMins minutes" -foregroundcolor green

Stop-Transcript

# Build email body with summary header and full transcript
$snapshotModeLabel = if ($useRestorePoints -and $restoreViaSnapshot) { "Restore Points (ApplicationConsistent) via instant access snapshots" } elseif ($useRestorePoints) { "Restore Points (ApplicationConsistent)" } elseif ($useInstantSnapshots) { "Instant Access" } else { "Standard" }
$emailBody += "Completed in $elapsedMins minutes | Snapshot mode: $snapshotModeLabel | Disks: $($sourceDisks.count) `n`n"
$emailBody += Get-Content -Path $logPath -Raw
$emailBodyHtml = "<pre>$emailBody</pre>"

if ($sendMail) {
  Send-MailMessage -From $emailFrom -To $emailTo -Subject "$emailSubject ($snapshotModeLabel)" -Body $emailBodyHtml -SmtpServer $SMTPServer -BodyAsHtml $true
}

exit 0

} finally {
  # Release the run lock on every way out of the script: success, error and exit N
  Remove-Item -Path $lockPath -Force -ErrorAction SilentlyContinue
}
