# PSD1 config file for Rubrik-New-v2-Ultra-Snapshot.ps1

@{
    ### Proxy VM Commands & Disk Names ###

    # If irisName is provided, mount points, VGs, LVs, freeze/thaw commands,
    # log path, and email subject are all derived from it.
    # Otherwise, define them explicitly below via MOUNTS, VGS, LVS, EPIC_FREEZE, EPIC_THAW.
    irisName = ''

    # Mount point sub-paths appended to MOUNT_BASE (used when irisName is empty)
    # e.g. MOUNT_BASE + '/ply01' = '/epic/ply01'
    MOUNTS = @('/ply01', '/relbld01')

    # Volume group names (used when irisName is empty)
    VGS = @('plyvg', 'relbldvg')

    # Logical volume names (used when irisName is empty)
    LVS = @('lv_ply', 'lv_relbld')

    # Choose ONE way to select the source disks.

    # Option 1: disk name prefix. Every data disk on sourceVM (in sourceResourceGroup) whose
    # name starts with sourceDiskPrefix is snapshotted. Use this when the disk names carry a
    # datestamp that changes. If sourceDiskPrefix is set, sourceDisks below is ignored.
    sourceVM = ''
    sourceDiskPrefix = ''
    # Snapshot and cloned disk names are built from the disk name with everything after the
    # prefix cut at the first occurrence of this string. e.g. '_' turns
    # '<prefix>01_20260924082825' into '<prefix>01'. Leave empty to use the full disk name.
    diskNameStripAfter = ''

    # Option 2: Azure Managed Disk names to snapshot (must match exact disk resource names)
    sourceDisks = @('iris-data-lun01', 'iris-data-lun02')

    # Use Azure VM Restore Points instead of individual disk snapshots.
    # Recommended when 2+ source disks are configured for cross-disk write-order consistency.
    # All source disks must belong to the same Azure VM.
    # If not set, defaults to $false. Script will recommend enabling when 2+ disks detected.
    useRestorePoints = $false

    # Restore Point Collection suffix. Collection is named: <sourceVM>-<suffix>
    # The collection is a persistent container that holds all restore points for the VM.
    restorePointCollectionSuffix = 'rubrik-rpc'

    # Restore points will be named: <restorePointNamePrefix>-<dateString>
    # Cleanup only deletes restore points matching this exact name pattern.
    restorePointNamePrefix = 'rubrik-rp'

    # How restore point data gets to the Proxy VM:
    #   'auto'     - restore directly into the target when the subscription AND zone match the source,
    #                otherwise use the staging path below (default)
    #   'direct'   - always restore directly into the target (Azure fails this across subscriptions)
    #   'snapshot' - always use the staging path: restore the disks into stagingResourceGroup, take
    #                instant access snapshots of them, and create the Proxy VM's disks from the snapshots
    restorePointTransfer = 'auto'

    # Staging path settings (only used when the staging path is in use)
    # Resource group in the SOURCE subscription for the restored disks and their snapshots.
    # Empty = sourceResourceGroup. A dedicated resource group is recommended so nothing is created
    # in the source VM's resource group. The Managed Identity needs disk and snapshot write/delete there.
    stagingResourceGroup = ''
    # Restored disks are named: <base name>-<restoredDiskSuffix>-<dateString>
    restoredDiskSuffix = 'rubrik-rst'
    # Restored staging disks from previous runs are deleted at the end of a successful run, but only
    # once their snapshot has finished copying (an instant access snapshot depends on its source disk).
    # Snapshot storage type: 'Standard_ZRS', 'Standard_LRS' or '' for the Azure default
    # (incremental snapshots use ZRS automatically where the region supports it)
    snapshotStorageType = ''
    # An instant access snapshot can't be taken of a Premium SSD v2 / Ultra disk that is still hydrating,
    # so wait for the restored disks to reach 100% first. Also the timeout for disk hydration waits.
    waitForRestoredDiskHydration = $true
    hydrationTimeoutMins = 480

    # Base directory where all mount points live under
    MOUNT_BASE = '/epic'

    ### General ###

    # Number of days to keep snapshots
    snapDaysToKeep = 7
    # Managed Disks are not kept by age. At the end of a successful run, the Proxy VM's cloned disks
    # and the restored staging disks from previous runs are deleted, and only this run's disks are kept.

    ### Azure ###

    # Client ID of the user-assigned Managed Identity attached to the Proxy VM.
    # Leave empty ('') to use a system-assigned Managed Identity.
    managedIdentityClientId = ''

    # Source Disks - Subscription & Resource Group of the source disks
    sourceSubscriptionId = 'abcdefg-7820-42f8-b1cb-12345678'
    sourceResourceGroup = 'rg-source'

    # Target Proxy VM - Subscription & Resource Group where the Proxy VM is
    targetSubscriptionId = 'abcdefg-7820-42f8-b1cb-12345678'
    targetResourceGroup = 'rg-target'

    # Azure VM resource name of the Proxy VM
    proxyVM = 'iris-proxy-vm'

    # Snapshots will be named: <base name>-<sourceSnapshotSuffix>-<dateString>
    # <base name> is the source disk name, or the name cut at diskNameStripAfter when sourceDiskPrefix is used.
    sourceSnapshotSuffix = 'rubrik-snap'

    # Cloned disks will be named: <base name>-<targetDiskSuffix>-<dateString>
    # Cleanup only touches resources whose full names match the configured base name and suffix.
    # -cleanupUnusedResources keeps attached Proxy VM disks and active dependencies, but ignores
    # snapshot/restore-point retention for unused resources. -cleanupAllResources also unmounts,
    # deactivates VGs and detaches this script's disks from the configured Proxy VM.
    # Both switches first list exactly what they found and require interactive y/N confirmation.
    # They leave the restore point collection itself and any disk attached to another VM.
    targetDiskSuffix = 'rubrik-disk'

    ### IRIS ODB ###

    # SSH freeze / thaw commands (used when irisName is empty)
    EPIC_FREEZE = 'sudo /epic/bin/instfreeze'
    EPIC_THAW = 'sudo /epic/bin/instthaw'

    # IRIS ODB Prod server hostname and SSH user
    EPIC_PRD_SERVER = 'AZIRISODB01'
    EPIC_PRD_USER = 'rbrkbkp'

    ### Execution Flags ###
    # Set to $false to skip individual steps (useful for debugging)

    executeEpicCommands = $true
    executeConnectToAzure = $true
    executeAzureCleanup = $true
    executeAzureSnapshot = $true
    executeManagedDiskClone = $true
    executeProxyDiskUnmountCommands = $true
    executeAzureDiskDetach = $true
    executeAzureDiskAttach = $true
    executeProxyMountCommands = $true

    ### Disk Performance ###
    # Performance config for v2 / Ultra cloned Managed Disks.
    # Acceptable values depend on the size of the Managed Disk.
    # Script has error handling if out of bounds to set to the max discovered value.

    DiskMBpsReadWrite = 800
    DiskMBpsReadOnly = 800
    DiskIOPSReadWrite = 10000
    DiskIOPSReadOnly = 10000

    ### Tags ###
    # Copy tags from source managed disk to snapshots and cloned disks.
    # Enable this if Azure policies require mandatory tags on resources.

    copyTagsFromSource = $false

    ### Restore Points ###
    # Additional settings when useRestorePoints is enabled.
    # Restore points use ApplicationConsistent mode (required for Premium SSD v2 / Ultra disks).
    # CrashConsistent mode is not supported for these disk types.
    # Requires the Azure VM Agent running in the guest OS.
    # Azure throttle limit: max 3 restore points per VM per hour (HTTP 429).
    #
    # Notes from the Microsoft docs (checked 12/26):
    # - Instant Access for restore points (restore disks without waiting for full hydration) is now
    #   documented for all public regions, but needs API version 2025-04-01 or later and is not in the
    #   portal. This script does not enable it on the restore point collection yet.
    # - Multi-disk crash-consistent restore points for Premium SSD v2 are in preview and NOT available
    #   in East US 2, so ApplicationConsistent mode is used.
    # - Application consistent restore points have a documented minimum frequency of 3 hours.
    # See: https://learn.microsoft.com/en-us/azure/virtual-machines/virtual-machines-create-restore-points
    # See: https://learn.microsoft.com/en-us/azure/virtual-machines/concepts-restore-points

    # Number of days to keep restore points (uses same cleanup pattern as snapshots)
    restorePointDaysToKeep = 7

    ### Instant Access Snapshots ###
    # Enables instant access snapshots for Ultra / v2 disks.
    # Snapshots are immediately usable and Managed Disks created from them can be attached
    # without waiting for background copy (reads served from snapshot tier).
    # See: https://learn.microsoft.com/en-us/azure/virtual-machines/disks-instant-access-snapshots

    # Set to $true to enable instant access snapshots
    # Only applies when useRestorePoints is $false. It is ignored when restore points are used.
    useInstantSnapshots = $false
    # Duration in minutes the snapshot stays in InstantAccess state (60-300)
    # Also used for the instant access snapshots on the restore point staging path.
    instantAccessDurationMins = 60

    ### Status Check ###

    # Seconds between polling checks for snapshot and disk copy background completion
    statusCheckSecs = 120

    ### Logging ###

    # Directory for log files and the run lock file (created if it does not exist)
    logDir = './logs'
    # Log filename prefix (irisName and date are appended automatically)
    logFilename = 'rubrik_azure_snap_script'

    ### Email ###
    # Sends script log output as an HTML email on completion

    # Set to $true to enable email notification
    sendMail = $false
    # Recipient email addresses
    emailTo = @()
    # Sender email address
    emailFrom = ''
    # SMTP server hostname
    SMTPServer = ''
    # Email subject line prefix (irisName and date are appended automatically)
    emailSubject = 'Rubrik Azure Script'
}
