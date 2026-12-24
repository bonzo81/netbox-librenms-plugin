# Validation & Configuration

After searching, the import table displays devices with action buttons that reflect their validation status.

## Validation States

Import Button (Green)
: Device is ready to import. All required fields are matched or configured.

Disabled Import Button + Details Button (Gray/Red)
: Device has missing required fields. Click Details to configure.

Link to Existing Device
: Device already exists in NetBox. Link navigates to the existing device.

## Required Fields

NetBox requires three fields before importing a device: **Site**, **Device Type**, and **Device Role**. The plugin attempts to match Site and Device Type automatically by comparing LibreNMS data to existing NetBox objects. Device Role must always be selected manually.

Click the validation details button to review what is missing. The validation status updates immediately when you select a Device Role or a Rack in the import table. The details dialog previews the Region, Location, Rack, and Tenant values that will be used during import; a manually selected rack takes precedence over the parsed rack. The Site row displays the LibreNMS sysLocation; the other placement rows display `-` in the LibreNMS value column.

Region is inherited from the resolved Site because NetBox does not assign a region directly to a device. When a Location resolves, its table value displays the parent-to-child NetBox Location hierarchy. A **Mapped** badge identifies Location and Tenant values resolved through a Location Mapping instead of a direct name match. Tenant is shown as a separate value because NetBox assigns it directly to the device rather than placing it within the physical-location hierarchy. Location, Rack, and Tenant are optional, so an unresolved value is displayed as `-` and does not prevent import.

### Import as Device

- **Site** (required) - Auto-matched from LibreNMS location. See [Location Parsing](../configuration/import_settings.md#location-parsing) for splitting the location string into site, location, rack, and tenant.
- **Device Type** (required) - Auto-matched from LibreNMS hardware string, or via [Device Type Mapping](../configuration/mappings.md#device-type-mappings)
- **Device Role** (required) - Must be selected manually
- **Platform** (optional) - Auto-matched from LibreNMS OS via [Platform Mapping](../configuration/mappings.md#platform-mappings). If no mapping exists and the platform is not found, a **Create Platform** button opens a modal to create a new NetBox Platform (or use an existing one with that name) and optionally add its mapping in one step. See [Platform Version Tracking](../configuration/import_settings.md#platform-version-tracking) for the rules.
- **Region, Location, Rack, and Tenant** (optional) - Previewed in the validation comparison table. Region is inherited from the matched Site; Location, Rack, and Tenant are applied from parsed location tokens when they resolve uniquely. Location displays its NetBox hierarchy when it has parent locations. Rack selection is available when the site has racks, and an explicit selection takes precedence over the parsed rack. See [Location Parsing](../configuration/import_settings.md#location-parsing) and [Location Mappings](../configuration/mappings.md#location-mappings).

### Import as Virtual Machine

- **Placement** (required) - Use the Site matched from the LibreNMS location, select a Cluster, or select a host Device. A host that belongs to a cluster also assigns that cluster to the virtual machine, as required by NetBox.
- **Device Role** (optional) - Can be selected manually
- **Platform** (optional) - Auto-matched from LibreNMS OS via [Platform Mapping](../configuration/mappings.md#platform-mappings). The same **Create Platform** modal is available if needed.

## Virtual Chassis Detection

When Virtual Chassis Detection is enabled during search, the validation details show detected stack members with their positions, serials, and suggested names. The plugin automatically creates the Virtual Chassis object during import. See [Virtual Chassis](../device_sync/virtual_chassis.md) for details.

## Duplicate Detection

The plugin checks for existing devices using:

1. **LibreNMS ID custom field** (most reliable) - If set, device is marked "Already Exists"
2. **Hostname match** - Exact name match against Devices and VMs
3. **Primary IP address** (weak match) - If IP is already assigned to a device

If both a VM and Device with the same hostname exist, the plugin cannot determine which to match and allows import. Set the `librenms_id` custom field on the correct existing object to clarify the match.

## Replacing a LibreNMS Identity

**Link to LibreNMS**, **Update & Link**, and **Update Serial & Link** store the LibreNMS host ID for the active server. When the object already holds a *different* host ID for that same server, the action is blocked and nothing is written.

The plugin then shows a separate confirmation that names the active server, the stored host ID, and the proposed host ID. Confirming replaces only that server's host ID. The server's out-of-band link, every other server mapping, and the preferred server are kept.

The confirmation applies to that one object, server, action, and pair of host IDs, and it expires after 10 minutes. If the stored mapping changes before you confirm, the plugin refuses the replacement and asks you to run the action again. This also blocks a confirmation that is submitted twice.

## Out-of-Band (OOB) Detection

When an incoming LibreNMS device looks like an out-of-band controller (iDRAC, iLO, BMC, …) and matches an existing NetBox device, the validation details show an **OOB Detected** panel instead of a plain import button. Rather than creating a duplicate device, the plugin offers the appropriate reconciliation action — **Add as OOB**, **Promote to host**, or **Merge NetBox devices**. See [Out-of-Band (OOB) Management](oob_management.md) for the full flow.

### Import a controller as its own device

A controller that matches no NetBox object can be imported as a new Device or Virtual Machine. The import is available only when NetBox models the new object as a controller: its platform, a parent of that platform or its device type must have one of these words in its name: `idrac`, `ilo`, `ipmi`, `bmc`, `drac`, `cimc`. A Virtual Machine has no device type, so it needs the platform.

If the validation details show that the import is withheld, use **Create Platform** with such a name, for example `Dell iDRAC`, or map the LibreNMS OS to a platform with such a name. The details then offer the import. A platform without one of these words does not change the result.

The import is also withheld when the device answers at the out-of-band IP address of another NetBox device.

### Import a device without an IP address

When LibreNMS reports no IP address for a device, the plugin cannot tell a host from an out-of-band controller. If the row is not linked to a NetBox object yet, the import row shows a choice. The import confirmation shows it for a new object, and the validation details show it for a row that matches a NetBox object:

- **Host** (preselected): the import continues. A device that has the operating system or the hardware of a controller is still withheld.
- **Out-of-band controller**: the import needs a controller platform or device type, as [above](#import-a-controller-as-its-own-device).

For a row that matches a NetBox object, the choice decides which actions the validation details offer. A **Host** can be linked to the object or promoted to its host. An **Out-of-band controller** can be added as the controller of the object. The choice answers only for the missing address: every other rule still applies. When you change the choice in the validation details, the details show the actions for the new choice.

A device with an IP address has no such choice.

## Next Steps

- [Import Settings](../configuration/import_settings.md) - Configure device naming and import options
- [Out-of-Band Management](oob_management.md) - Reconcile OOB controllers with their host devices
