# Virtual Chassis Support

## Overview

The plugin automatically detects Virtual Chassis configurations and displays all VC interfaces on the LibreNMS Sync page of the designated sync device.

**LibreNMS Sync Device Selection Priority:**
1. Member with `librenms_id` custom field (highest priority)
2. Master device with primary IP
3. Any member with primary IP
4. Member with lowest VC position

> **Note:** LibreNMS treats a Virtual Chassis as a single logical device. Only one member (the sync device) should have the `librenms_id` custom field set.

Only the LibreNMS Sync page of the sync device shows the name, device type, serial and platform rows. The page of another member shows the reason instead. Start these syncs from the page of the sync device. A name, device type or serial sync for another member changes nothing and tells you to use the page of the sync device. A platform sync gives every member of the chassis the platform.

## Stack Detection

On import, the plugin reads the ENTITY-MIB inventory root and its direct children. It detects a stack from one of two shapes:

- **Chassis members:** two or more `chassis` rows directly under the stack (or chassis) root, for example Cisco StackWise. The member whose serial matches the LibreNMS device serial is the master.
- **Junos Virtual Chassis:** one `chassis` root whose description contains "Virtual Chassis", with two or more `container` rows directly under it whose description starts with "FPC". A container whose description names an FPC slot and then more text, for example `FPC 1 Power Supply Bay`, is not an FPC and does not count. This is also true when tabs or more than one space separate the words, for example `FPC 1  Power Supply Bay`. Each FPC must have its own serial, and the root serial must match exactly one FPC. Detection compares these serials with the global serial normalization rules, and then with the rules of each manufacturer that has serial rules, until one set of rules meets every condition. If the plugin can read every set of rules and no set meets every condition, the inventory is not a Junos Virtual Chassis: the device is imported as a single device, and no warning shows. If detection must read a serial rule that does not work (for example, a rule whose replacement is not one group reference), detection fails: the import preview shows "Stack detection failed" and the import refuses the row. Fix or delete the rule, and then import the row again. The member model is the FPC name (for example `EX4400-24X-S`).

The master is the one member whose serial matches the device serial. Both serials go through the serial normalization rules first: the global rules and the rules of the manufacturer of the DeviceType that the device imports as. That DeviceType comes from a DeviceType mapping or the hardware string, then from the chassis model in the inventory. So a decorated serial such as Juniper's `S/N BCFB9793` still matches. A Junos Virtual Chassis must also meet the FPC serial conditions again under these rules. If the plugin detects a stack, but no member or more than one member matches, the import creates the device without a virtual chassis and shows a warning. The Virtual Chassis details dialog and the import confirmation say so before the import. If the inventory matches neither shape, the device is imported as a single device. The **VC Serials** dialog on the LibreNMS Sync page lists the same members.

The import creates the device, its virtual chassis and the member devices in one transaction. If the virtual chassis cannot be created, the row fails and the import creates nothing for it. Import the row again to create all of them.

## Member Positions

On import, each member gets the position number that LibreNMS reports for it, under the [VC member numbering rule](../configuration/rules_and_patterns.md#vc-member-numbering-rules) of the device type that the device imports as. Junos numbers its members from 0 (`ge-0/0/0` is on member 0), so without a rule a Junos Virtual Chassis gets positions 0, 1, and so on. LibreNMS reports Cisco stack members from 0, but Cisco numbers its switches from 1 (`Gi1/0/1` is on switch 1). The migration adds a **Number from 1** rule for each manufacturer with the slug `cisco` or `cisco-systems`, so a Cisco stack gets positions 1, 2, and so on. If you add a Cisco manufacturer later, or it has another slug, add the rule yourself. When two of the inventory rows that detection reads report one ENTITY index, for example two member rows or a member row and a module row, the import refuses the stack and creates no device and no virtual chassis, because the index names no single row. The import also refuses a stack whose stack root row or member row reports no valid ENTITY index, or whose stack root row reports no parent index. A stack root row is a row of class `stack`, or a Junos chassis row whose description names a Virtual Chassis. The Modules tab refuses the same inventory. The LibreNMS Sync page then shows why in place of the **VC Serials** dialog, and assigns no serial.

If any member reports no position, a negative position, or the same position as another member, the plugin numbers all members in inventory order, starting at 1, so that no two members share a position. A numbering rule does not change these numbers. This order does not identify the hardware: without serials, a changed inventory order gives other members the same numbers.

The import table, the Virtual Chassis details dialog and the import confirmation show the positions and names that the import writes. Without a matched device type, they show no numbers. When a position is outside the range of the NetBox field, or a numbering rule does not work, the row cannot be imported, and no device is created. A rule change does not renumber the members of an existing virtual chassis.

## Member Serials

Each member stores its serial as LibreNMS reports it, with the spaces at the start and end removed. A Juniper member shows `S/N BCFB9751`, for example. A placeholder such as `-`, `N/A` or `unknown` is not stored. A serial without three letters or digits in a row, such as `0`, is stored but identifies no member.

The plugin does not store the output of the serial normalization rules. It applies the rules to both serials each time it compares them: the stored serial and the LibreNMS serial. The rules of the manufacturer of the virtual chassis master apply, and the global rules. So a rule change applies to both sides at once, and a member name with `{serial}` is the same on import, on the LibreNMS Sync page and after a name sync. If the name pattern uses `{serial}` and a member reports no serial or a serial without an identity, the pattern gives that member no name. This refusal applies when the importer identifies the stack master, and only to the master and to the members that the import creates. A member that the import skips, because one existing device holds its serial, does not refuse the stack. The import preview then shows the stack as not importable and names the member position, and the import creates no device and no virtual chassis. A stack without an identified master imports as one device and creates no member, so the pattern names no member. A serial that is a placeholder before or after the rules matches nothing.

The **VC Serials** dialog shows each member serial as LibreNMS reports it, and **Sync All** stores that text for selected members. If the stored text differs, select that member in **Assign To** even when the rules match the two serials. **Sync All** skips rows with no selection. **Sync All** refuses a serial that another device holds in any form under the rules. If **Sync All** refuses the serial of one member, it changes no member. Resolve or deselect the refused assignment, and then click **Sync All** again to submit the other assignments. The dialog does not list a member whose LibreNMS serial has no identity, such as `0`, or is a placeholder. **Sync All** does not change such a member and shows no error for it. If a submitted serial has no identity, **Sync All** refuses it and shows an error for that member. When a member already stores the LibreNMS serial, **Sync All** does not change that member and does not look for other devices that hold the serial. So a duplicate that exists before the sync stays. A lookup by that serial finds two devices and binds neither; see [Serials](../configuration/rules_and_patterns.md#serials). If the dialog does not send the LibreNMS serial of each member, **Sync All** writes nothing and asks you to reload the page.

If the plugin can check all candidates and confirms that one device holds a non-master member's serial, it skips that member and continues the import. Check the plugin server log for a warning about the skipped member. The import creates every other member, or it refuses the stack. It refuses the stack when a NetBox device already has the name that the import gives a member that it creates (not the master), in any letter case, or when two members report serials that name the same hardware, also when one existing device holds that serial. The master is different: if another device already has the name that the pattern gives the master (for example `edge-M1` with the default pattern `-M{position}`), the import keeps the current name of the master (`edge`), creates the virtual chassis and the other members, and logs a warning in the plugin server log. If more than one device holds the serial, if a device stores a serial that can be the same member, or if the plugin cannot check a candidate, the import refuses the stack: it creates no device and no virtual chassis. The import preview shows the stack as not importable and names the member position. The bulk import confirmation shows the refusal as an error and does not submit the stack. Resolve the conflict, and then import the stack again. The plugin finds a device that stores the serial in another form too: a member that an earlier import stored as `S/N ABC` is found when LibreNMS reports `ABC`, and the reverse. It also finds a device whose own rules give the serial an identity when the rules of the chassis master do not.

A device can also store the value that the rules make of the LibreNMS serial, while the rules change that stored value again. For example, the rule `^0(.+)$` makes `0ABC12` of `00ABC12`, and `ABC12` of `0ABC12`. The two serials do not match, but the device can be a member that an earlier plugin version stored. The plugin cannot tell whether such a device is the member, so the import refuses the stack, also when another device matches the serial. The refusal names the LibreNMS serial and asks you to check the serials manually. It does not name the device or its stored serial. When only a device with a matching serial exists, the import skips that member and logs the "already exists" warning. The new stack master is not such a device: it stores its own LibreNMS serial.

Members that an earlier plugin version created store the serial after the rules. They keep their match while the rules give the same value for a value that they already changed, which is true for the seeded Juniper `S/N` rule. If a rule changes its own output again, the dialog cannot match the stored serial, so **Assign To** is empty for that row and **Sync All** skips it. Compare the member with the inventory, select it in **Assign To**, and then click **Sync All** to store the LibreNMS serial. The NetBox Device serial field holds at most 50 characters. If the LibreNMS serial is longer, the dialog shows a length warning instead of **Assign To**, and **Sync All** cannot store that serial. Resolve the length warning before you do these steps. `python manage.py librenms_serial_report` lists the rows whose stored serial the current rules change; see [Serials](../configuration/rules_and_patterns.md#serials).

## How It Works

### Member Selection

When viewing a device that is part of a virtual chassis, the plugin will:

1. Detects if the device is part of a virtual chassis and displays 'Virtual Chassis Member' column.
2. Automatically select the VC member by matching the device VC position to the first number in the interface name.
3. Allows selection of specific members if the auto select is not correct.

> Selecting a new member will trigger a new interface details comparison against the newly selected NetBox VC member.

Interfaces data is then synced to the selected VC member in Netbox.

#### Virtual Chassis Member Select

![Virtual Chassis Member Selection](../img/Netbox-librenms-plugin-virtualchassis.gif)
