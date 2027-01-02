# Device Sync

The **LibreNMS Sync** page is available from a NetBox Device or Virtual Machine. It compares the object with LibreNMS and lets you apply selected changes to NetBox.

The page shows whether the object was found in LibreNMS and which LibreNMS server is active. For Devices, it can also compare the name, device type, serial number, platform, and location. For Virtual Machines, it compares the platform. If the object is not found, the page can add it to LibreNMS.

The name, device type and serial rows show **Sync to NetBox** only when the sync can write the value. Otherwise the row shows the reason that the sync would give: for example LibreNMS reports no name, another device holds the serial, or the new device type would give one serial to two devices. A check mark shows that NetBox already has the LibreNMS value. For a device in a virtual chassis, only the page of the sync device shows these rows; the page of another member shows the reason instead. Open the page of the sync device. When LibreNMS reports member serials that the dialog can use, the serial row there shows **VC Serials** instead. Use it to assign the serial of each member; see [Member Serials](virtual_chassis.md#member-serials).

The available sync tabs depend on the NetBox object:

| Tab | Device | Virtual Machine |
|---|---:|---:|
| Interfaces | Yes | Yes |
| Cables | Yes | No |
| IP Addresses | Yes | Yes |
| VLANs | Yes | No |
| Modules | Yes | No |

See [Sync Tabs](sync_tabs.md) for the purpose and key behavior of each tab. [Module Sync](module_sync.md) has a separate guide because physical inventory matching needs additional configuration. [Virtual Chassis](virtual_chassis.md) explains how the page handles multi-member devices.
