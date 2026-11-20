# Background Jobs & Caching

The Device Import feature uses background job processing and intelligent caching for both searching and importing devices. Background jobs are enabled by default for both operations to handle large device sets efficiently.

## Background Jobs

Background jobs run asynchronously in NetBox's job system for both device searches and import operations.

### Background Job Processing

Both device searches and import operations can run as background jobs (default) or synchronously. Background jobs are recommended for:

- Large device sets (especially searches with more than 50 devices)
- Operations with Virtual Chassis detection enabled
- Import operations of any size

**Benefits of background jobs:**
- Avoid browser timeouts on long-running operations
- Cancel operations in progress if needed
- Continue using NetBox while the job runs
- Review detailed logs and results after completion


### Viewing Job Status

All background jobs appear in NetBox's **Jobs** interface, where you can view status, start time, duration, and results.

### Search Job Results

When a background search completes, the import page shows the devices that the job found. The plugin keeps these LibreNMS rows in the cache, not in the job data, because a LibreNMS device row contains SNMP credentials. A later search does not change the rows of a job.

The page matches each row against NetBox again, as a search does. When the hardware of a row matches no device type, the page uses the chassis models that the job read from LibreNMS, and does not read them again. When the job has no chassis models of a row and the page needs them, for example after a device type mapping was deleted or after the read of the job failed, the page reads them from LibreNMS. When the job used **Exclude Existing Devices**, the page removes each row that now matches a NetBox device.

The page of a job runs no search of its own, also when **Clear Cache** was selected. The page that the finished job opens keeps the search filters in its address, so the filter form shows them. When you open a job page with only the job number, the filter form is empty. The cache countdown shows when the rows of the job expire.

The rows stay in the cache only as long as the LibreNMS device list that the job read. After that time, or while the job is not completed, the page runs the search of its filters, as a search without a job. A job page with only the job number then shows that the job results have expired. Apply your filters again to run a new search. When the LibreNMS server of the job is no longer configured, a job page whose rows are still in the cache, or a job page with only the job number, runs no search and shows a server error: select a configured server, then apply your filters again. When the rows have expired and the address holds search filters, the page runs that search on the server of the address.

## Caching

The import table caches data for the configured cache timeout to reduce load times and minimize API calls to LibreNMS. Cache keys are unique per LibreNMS server and filter combination.

### What Gets Cached

The cache includes both LibreNMS device data AND NetBox reference data used in the import table:

**From LibreNMS:**
- Device lists matching your search filters
- Device details (hostname, sysName, location, hardware, etc.)
- Virtual chassis detection results
- Chassis inventory used to match a device type when the hardware string matches none

**From NetBox:**
- Available device roles (for the role dropdown in each row)
- Available VM clusters (for cluster placement)
- Available racks for each site (filtered by the device's matched site)

Every search matches each row against NetBox again. A device that you add, rename, link or delete in NetBox shows in the next search without a cache clear.

The import and the device details dialog use the newest device details that the plugin read from LibreNMS, also when you open an older cached search. For example, a search reads a new serial after an earlier cached search shows the old serial. An import from the earlier search then stores the new serial. A background import uses the device details that the plugin held when you submitted the import. A search that reads newer details after you submit a background import does not change that import. When the plugin holds no details of a selected device at submission, for example because they expired, the background job reads that device from LibreNMS when it runs. Such an import can store details that changed after you submitted it.

This means if you add a new role, create a new rack, or add a new cluster in NetBox, those changes won't appear in the import table dropdowns until you clear the cache or wait for it to expire (the configured cache timeout). Host Device choices use NetBox's live selector instead of this cached reference data.

### Controlling Cache

The search form includes a "Clear cache before search" checkbox:

| Setting | Behavior |
|---------|----------|
| Unchecked (default) | Uses cached data if available. Fastest results. |
| Checked | Forces fresh data retrieval from both LibreNMS and NetBox. |

**When to clear cache:**
- After adding or updating devices in LibreNMS
- After adding new roles, racks, or clusters in NetBox that should appear in import dropdowns
- When troubleshooting import issues
- When you need to verify current state

**When to keep cache enabled:**
- Normal operations and when refining search filters
- When repeatedly working with the same set of devices
- When NetBox reference data hasn't changed

### Active Cached Searches

The import page displays active searches from every configured LibreNMS server at the top. Each cached search shows its server, filters, device count, and time remaining before expiration. Searches with identical filters remain separate when they belong to different servers.

Click a cached search to activate its server and reload its results without re-running filters or Virtual Chassis detection. The link restores the filters, naming options, and Virtual Chassis detection state that created the search.

Cached searches expire after the configured cache timeout. The countdown timer shows how long each search remains available. Searches for removed servers do not appear.

The **Clear** action removes the current filters and results. It keeps the active server and does not remove cached searches. The **Clear cache before search** option refreshes only the active server and filter combination. Cached searches from other servers remain available.
