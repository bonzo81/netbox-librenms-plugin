# Module Sync

The Module Sync tab lets you reconcile LibreNMS physical inventory (ENTITY-MIB, plus a transceiver API source for vendors that don't expose SFPs via ENTITY-MIB) with the installed modules recorded in NetBox. It appears as a **Modules** tab on the LibreNMS Sync page for every Device and Virtual Chassis.

## How It Works

When you open the Modules tab, the plugin fetches the ENTITY-MIB inventory tree from LibreNMS, merges in transceiver data from the LibreNMS transceiver API (used for vendors that don't expose SFPs via ENTITY-MIB), and compares each line-card, transceiver, fan, power supply, and other physical component against the NetBox module bays and installed modules for that device. A transceiver links to an inventory row only when one row matches it: the row that already carries its serial, the row at its index, or the one row that reports its port ifIndex. When the data of one transceiver is ambiguous, the plugin merges no transceiver data for the device, gives no inventory row a LibreNMS port, and the tab says so. Records that report the same serial, port and index are one transceiver. The data is ambiguous when two rows match one transceiver, when the row that carries its serial reports another ifIndex than its port, when two transceivers match one row, when transceivers with two serials report one port, when the LibreNMS records of its port disagree or another port reports the same ifIndex, or when two inventory rows report its index. When two transceivers report one serial, only those two link to no row. An index that two inventory rows report is also no parent.

Slots and cages that only hold hardware get no row of their own. The hardware inside them gets the row. An entity is a holder when its model is `builtin`, `default` or `n/a`, when its model is empty and it has no serial, or when it is a `container` or `port` entity without a serial that is not identified as a transceiver. An entity with an empty model and a serial is hardware and keeps its row. For example, NX-OS reports its fan bays, power supply bays and port cages with a label as the model but with no serial. A container with a serial, such as a Junos FPC, is hardware and keeps its row.

Each row in the table shows:

- **LibreNMS Name** — the `entPhysicalName` value reported by the device
- **LibreNMS Model** — the `entPhysicalModelName` value (used for type matching)
- **Serial** — `entPhysicalSerialNum`
- **Status** — the result of matching (see below)
- **NetBox Bay** — the module bay the component was matched to
- **NetBox Module** — the installed module in that bay (if any)
- **Actions** — buttons to install, update, or map the component

## Match Statuses

| Status | Meaning |
|--------|---------|
| **Matched** | LibreNMS component matches an installed NetBox module (same bay, same or mapped type) |
| **No Bay** | A bay mapping was found but no matching module bay exists on this device |
| **Ambiguous Bay** | More than one bay in the row's scope has the bay name or the bay position that the row matches, for example two installed modules, or the device and a module, so no install places it and no carrier or device type fix is offered. A bay mapping whose target names a bay decides the name, and the row takes no other name |
| **No Type** | The bay was found but no ModuleTypeMapping exists for the LibreNMS model |
| **Name Conflict** | The resolved bay name conflicts with an existing module in another bay |
| **Not Installed** | A matching bay exists but no module is installed yet |

An installed module also shows an **Interface Type** badge when the type of one or more of its interfaces differs from its module template. Hover the badge to see the interface names.

## Missing Parent Rows

Some Juniper MX optics report a parent index that no inventory row has. The description of each optic ends with an `@ fpc/pic/port` locator, for example `@ 1/0/2`. When exactly one PIC row (`PIC: ... @ 1/0/*`) inside the FPC container of the same slot (`FPC: ... @ 1/*/*`) matches, the plugin uses that PIC as the parent. An information icon beside the status names the reported index.

When no single PIC matches, the row keeps the reported parent and shows a **Parent Missing** badge. Hover the badge to see the reported index. The row still gets a bay guess and the install actions, so check the bay before you install it.

Junos EVO reports each PIC row (`PIC: ... @ 0/0/*`) with its slot number as parent, so when a PIC row is not below an FPC row of its slot and exactly one FPC row of that slot exists, the plugin puts the PIC and its optics below that FPC row, with no badge.

## Taking Action

Only an install action (**Install**, **Install Carrier**) shows its label in the Actions column. Every other action is an icon button: hover it for a tooltip, and a screen reader announces its name.

- **Install**: installs a new module into the matched bay using the mapped ModuleType
- **Install Branch**: installs the module and all its installable children
- **Update Serial** / **Update Interface**: updates the serial of an installed module, or links a matching NetBox interface to it
- **Replace** / **Move**: replaces a mismatched module, or moves a module with the same serial from another bay
- **Review Interface Types**: on an installed module whose interface types differ from its module template (you need the view permission for devices, modules and interfaces, and the change permission for interfaces), opens a preview of the differing interfaces and applies the template types you select
- **Add Bay Mapping** / **Add Type Mapping** / **Map Existing Bay** / **Add Module Type**: resolve "No Bay" or "No Type" statuses without leaving the page
- **Add Bay Template**: if the device type is missing a module bay template, this button creates it inline
- **Mark Built-in**: on a unit that is part of the chassis, such as the system board of a fixed platform. The table offers it on a row of a module class (`module`, `ioModule`, `cpmModule`, `mdaModule`, `fabricModule` or `xioModule`) that matched no bay, sits at chassis level as **Model matches device type** walks, and reports a model. When the model is not the model or part number of the device type and the device type has no part number, a confirm dialog records the model as the part number. When the device type already holds the model, the dialog changes nothing on the device type. In both cases the action makes sure that a **Model matches device type** rule with the **Transparent** action covers the manufacturer: it uses an enabled rule without filters for the manufacturer or for all manufacturers, or it creates the **Fixed-platform built-in units** rule for the manufacturer. You need the add permission for Inventory Rules, or the change permission when an existing rule is used, and the change permission for device types when the action records the part number. A permission with constraints must also allow the saved device type and the saved rule, or nothing is changed. When the device type already has another part number, the action keeps it and opens the Inventory Rule form, pre-filled with a **Transparent** **Class is** rule for the class of the row and a model filter that matches only this model. The table shows this link only when you may view or change the manufacturer, because the manufacturer limits the rule.

The inventory actions (**Install**, **Install Branch**, **Install Selected**, the serial and interface updates, **Replace** and **Move**) are valid only for the state the table was rendered from: the same cached inventory, the same Inventory Rules, the same serial, module type and module bay Normalization Rules, the same Module Type Mappings, Module Bay Mappings and carrier rules, and the same Virtual Chassis devices (serial, position and device type). When one of these changes before the last check of the action, the action changes nothing and tells you to refresh the table. A change after that check does not stop an action that is in progress: for example, **Install Branch** and **Install Selected** then install the module types and use the bays that the rules gave before the check. **Replace** also changes nothing when the installed module has another type, bay or serial than the comparison dialog showed, or when the LibreNMS model now resolves to another module type. The serial and interface updates change nothing when the module is no longer in the bay that the row showed. A change to any of these rules or mappings refuses open pages, also when it does not touch their rows. When an enabled rule stores a regex or a replacement that does not work, the tab shows no table, and no module action runs until you fix the rule. **Add Bay Template** and **Map Existing Bay** write no module, so a broken rule does not stop them. The tab names the rule only when you have the view permission for that rule; otherwise it shows a general message, and you must ask an administrator to find and fix the rule. A complete refresh still caches the LibreNMS inventory when the broken rule is not a serial rule of the chassis, so after you fix the rule the next page load shows the table again. Otherwise the refresh caches no new inventory. A broken serial rule of the chassis keeps the earlier cached inventory. A failed port, transceiver or OOB fetch keeps it while a rule is broken, and deletes it when all rules work. A failed inventory fetch deletes it. In these cases, click **Refresh Modules** again after you fix the rule. A change to the serial rules of the chassis is the exception: the tab then shows no table until you click **Refresh Modules**. When LibreNMS reports one entPhysicalIndex for two rows, the table offers none of these inventory actions. On a virtual chassis page the tab then shows no table and offers no action at all; see [Virtual Chassis Support](#virtual-chassis-support). **Install Carrier** and **Review Interface Types** do not read the cached inventory, so an inventory change does not refuse them, and on a device outside a virtual chassis the table offers them also when LibreNMS reports an index twice. A rule change that keeps every rule working does not refuse **Install Carrier** or **Review Interface Types**; a broken rule refuses them as it refuses every module action. **Move** also changes nothing when the moved module, or a module that it removes from the target bay, has another serial than the offer showed.

The table and the comparison dialog offer an action only when you hold every object permission that its writer needs:

- **Install**, **Install Branch**, **Install Selected** and **Install Carrier**: view devices, module bays and module types, add modules, and add, change and delete interfaces
- **Update Serial**: view devices and change modules
- **Replace**: view devices and module types, add, change and delete modules, and add, change and delete interfaces
- **Move**: view devices and module bays, and change and delete modules. Move also needs NetBox 4.7.0 or later: an earlier NetBox moves only the module row and not its interfaces, bays and child modules, so the plugin offers no Move there

The table also offers an install only of a module type that you can view. The **Replace** button opens the comparison dialog when you hold the view permission for devices and modules, and you may run one of its actions (**Replace**, **Move** or **Update Serial Only**). Without the view permission for modules, the table shows no **Replace** button, also when you hold every permission of the writers above. The dialog shows why it offers no **Replace** or no **Update Serial Only**. Serial identity is device-scoped: a module on another device that holds the serial does not block an install or a serial update, and the dialog can then also offer **Move**. A module on the same device that can be the same part refuses an install. Of the modules that hold a serial, only another module on the same device that can be the same part refuses a serial update. The update can also refuse for other reasons, for example a LibreNMS serial that is longer than the NetBox serial field. **Update Serial** can write the LibreNMS text to the module that it updates when a serial rule gives the stored text and the LibreNMS text one identity (for example `HEAL-SN1` and `S/N HEAL-SN1`).

**Install Selected** installs nothing when one of the selected rows has no valid action: for example, a row that the table no longer shows. Otherwise it installs each selected row and reports each row that it skips or that fails. Each row installs on the member that the table shows for it. To install a row on another member, select that member in the row: the plugin checks the row for that member, and the row actions and **Install Selected** wait until the check is complete. **Install Branch** installs the rows that the table shows below the module. **Install Selected** and **Install Branch** put each row only where the table placed it: the module bay that the row shows, or, for a row whose bay comes with a module above it, a bay of the module that the same install adds for the row directly above it. The same install must also add the module whose empty bay the table matched above the row, and the module directly above the row must be that module or sit below it. The table offers neither install for a row that it cannot place. A row whose bay a module above it must add changes nothing when that module is not in the same install. A row whose bay already exists, for example a cage of an installed card, installs alone.

## Module Interfaces

When a module type defines interface templates, installing the module also reconciles the device's interfaces with those templates. The plugin works out the names the module's interfaces should have (instantiating each interface template against the device, and rewriting names for Virtual Chassis members where needed), then adopts any existing standalone interfaces on the device that match those names into the newly installed module. This keeps interfaces that were created by a previous interface sync from being duplicated, and links them to the module that physically provides them.

For vendors whose naming conventions cannot be derived from templates alone, the predicted names can be adjusted by another plugin through a signal hook — see [Extension Points](../development/extension_points.md) for details.

When the predicted names expand the templates into more interfaces (for example a breakout optic with a parent interface and its channels), the plugin moves only the interfaces with the template names into the module. The other interfaces of the family stay where they are, so that the naming plugin can take them over. The install still binds the LibreNMS port to the matched interface, also when that interface is a channel that stays outside the module.

## Carrier Modules

Some chassis (e.g. Nokia 7750 SR-s) report child components (CPMs, MDAs) without the intermediate carrier/holder module that must first be installed in NetBox before the children become visible. When a CarrierAutoInstallRule matches, an **Install Carrier** button appears — clicking it installs the carrier module into the appropriate empty bay, after which the children can be synced normally.

## Virtual Chassis Support

For Virtual Chassis devices, the Modules tab distributes inventory rows across the VC members by the member serials in the ENTITY-MIB tree. Each row shows the member hostname to make it clear which physical switch a component belongs to.

A row of the main device inventory whose own serial names one member always belongs to that member (an out-of-band controller row stays on the open page), and the rules below apply only to the other rows. A member row of a stack that import detection recognizes (for example a stack chassis or a Junos FPC) names a member only by its own serial. Its position never names a member: after a numbering rule change, after an import that skipped a member, or when the inventory leaves out a member, a position can name the wrong switch. Rows below a member row belong to the member that its serial names, unless a nearer serial names another member. A member row with no serial, or with a serial that no member owns, is unattributed, and so are the rows below it, except a row whose own serial, or the serial of a nearer parent row, names one member. The stack root, and the rows whose parent rows lead up to it with no member row between, belong to the device whose page is open. Any other row that no serial gives a member is unattributed: a row at the top level beside the stack root, a row with no parent or an invalid parent, and a row whose parent row is not in the inventory (that parent can be a member row). A row in a parent loop gets no member either, and the table does not show it. A transceiver that only the transceiver API reports, and that the plugin cannot place below an inventory row, is such a top-level row. The plugin places it only below the one row whose name its port name names; when two rows carry that name, as two stack members of one model do, it places the transceiver nowhere. A transceiver API row is never the parent row of an inventory row, because its index does not come from ENTITY-MIB. A row is also unattributed when the plugin finds no member for it, the row would otherwise belong to the open page device, and it or a parent row reports a serial without an identity. A row below a member row keeps that member, also when its own serial has no identity. An unattributed row shows "Select a member" and offers no write to a device until you select a member. Links that create a rule or a type from LibreNMS text, such as Add Type Mapping, stay available.

The tab shows an alert in place of the table, with no rows and no module action, when:

- The inventory of a virtual chassis describes no stack members, for example when LibreNMS reports only one member chassis, the stack root or a member row has no ENTITY index or index 0, or two rows report the same ENTITY index. Refresh Modules when LibreNMS reports the stack.
- A member row's serial names a member at another position. The position of a member row is the number LibreNMS reports, under the [VC member numbering rule](../configuration/rules_and_patterns.md#vc-member-numbering-rules) of the master's device type, as import numbers it. When one member row reports no usable position, or two member rows report the same position, the position is the row order. This alert shows after a numbering rule change, because a rule change does not renumber the members that an import created.
- The virtual chassis has no master among its members.

A device that is not in a virtual chassis keeps every row on its own page.

On a Junos Virtual Chassis, all members hang under one root. A row such as "FPC 1 Power Supply 0" belongs to the member that the serial of the FPC that reports slot 1 names, and a row below an FPC belongs to that FPC's member. The plugin reads this link only from the description of the row, with the surrounding spaces removed. A row directly under the Junos root that names an FPC slot is unattributed if no FPC or more than one FPC reports the slot, or if the serial of that FPC names no member. The stack holds only when each FPC reports its own serial, so an FPC with a blank serial or a serial without an identity gives no stack, and the tab shows no rows. Routing Engine numbers are not member numbers.

## Screenshot

![Module Sync Tab](../img/Netbox-librenms-plugin-module-sync-tab.png)

## Related Configuration

Before using Module Sync you will typically need to configure one or more [mappings](../configuration/mappings.md) or [rules and patterns](../configuration/rules_and_patterns.md):

- **ModuleTypeMapping** — maps LibreNMS model strings (e.g. `SFP-1G-T`) to NetBox ModuleType objects
- **ModuleBayMapping** — maps LibreNMS bay names (e.g. `Power Supply 1`) to NetBox bay names (e.g. `PSU1`), with optional regex and manufacturer scoping
- **NormalizationRule** — strips vendor suffixes from model strings before matching (e.g. `3HE16474AARA01` → `3HE16474AA`)
- **InventoryIgnoreRule** — admits the inventory classes the tab shows (one seeded rule per class, optionally narrowed by name, description or model), and skips or makes transparent phantom EEPROM/IDPROM entities that some vendors (Cisco IOS-XR) report, and the built-in units of fixed platforms (Cisco IOS XE)
- **CarrierAutoInstallRule** — suggests installing carrier modules for vendors that omit them from SNMP reporting
