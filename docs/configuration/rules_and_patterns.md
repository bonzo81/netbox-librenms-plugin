# Rules & Patterns

Rules and patterns transform or filter LibreNMS data when a direct mapping is not enough. Open **LibreNMS → Rules & Patterns** and use the tabs at the top of the page to switch between rule types.

Each tab supports creating, editing, deleting, filtering, bulk importing, and exporting rules or patterns.

## Inventory Rules

Inventory Rules control which ENTITY-MIB inventory items appear in Module Sync and how their children are handled.

The available actions are:

- **Skip** removes the matched item from the sync table. Use this for phantom EEPROM or IDPROM entities that duplicate a parent component.
- **Transparent** hides the matched row and promotes its children to device-level bay matching. Use this for a fixed-chassis system board whose children should match device-level bays.
- **Include** admits the inventory rows of one `entPhysicalClass` to Module Sync. This action must be paired with the **Class is** match type. See [Inventory classes](#inventory-classes).

Name-based rules can use **Ends with**, **Starts with**, **Contains**, or a Python regular expression against `entPhysicalName`. These comparisons are case-insensitive except for regular expressions, whose behavior is controlled by the expression. **Serial matches device** compares `entPhysicalSerialNum` with the NetBox device serial, after the serial normalization rules apply to both. **Model matches device type** compares `entPhysicalModelName` case-insensitively with the model and the part number of the NetBox device type. **Class is** compares `entPhysicalClass` case-insensitively. The Include action needs it, and a Skip or Transparent rule can use it too. An Include rule ignores **Require serial match parent**.

For name-based rules and for Skip or Transparent **Class is** rules, **Require serial match parent** adds a safety check: the rule applies only when the item's serial also matches an ancestor entity's serial. A row without a serial never passes this check, so clear the flag on a rule that must match such rows.

Every rule can also carry the optional filters that [Filters](#filters) describes. A rule then applies only when its match type and every non-blank filter match.

**Serial matches device** and **Model matches device type** need no pattern, and they ignore **Require serial match parent**. Both match only a chassis-level item: an item with no parent, or an item whose direct parent is the `chassis` entity. **Model matches device type** also matches an item that reaches the chassis through `container` entities, such as a slot container, and through other built-in units: entities that report the model or the part number of the device type themselves. It never matches the chassis entity itself. In a virtual chassis, each item is compared with the member that it targets.

Fixed Cisco IOS XE platforms, such as the C8500L-8S4X, report their built-in units as `module` entities directly below the chassis: `module 0` (SPA Interface Processor), `module R0` (route processor) and `module F0` (ESP). These entities report the chassis PID as their model. `module R0` has its own serial, so **Serial matches device** does not match it. A name rule is not safe either, because on a modular platform such as the ASR 1000 the same names are field-replaceable units with their own PIDs. A **Model matches device type** rule with the **Transparent** action hides the three rows and matches their subslots and transceivers against device-level bays.

Fixed Cisco NX-OS platforms, such as the Nexus 93180YC-FX, report their built-in line card as a `module` with the chassis PID inside a `LinecardSlot-1` container. The same rule hides that row. **Serial matches device** does not match it, because that rule only accepts a direct child of the chassis: on a modular chassis, a line card that shares the device serial is a real FRU.

A Nokia 7250 IXR-X reports its system board as `Slot 1` (`ioModule`), `MDA 1/1` (`mdaModule`, below `Slot 1`) and `Slot A` (`cpmModule`). All three report the chassis part number, for example `3HE15789AARF01`. When the device type holds that part number, a copy of the same rule scoped to the Nokia manufacturer hides the three rows, and the transceivers below `MDA 1/1` match device-level bays.

Migration 0026 creates the **Fixed-platform built-in units** rule below once for each Cisco manufacturer (slug `cisco` or `cisco-systems`), scoped to that manufacturer. It skips a manufacturer that already has a rule with the same match type and action and no name, description or model filter, scoped to it or unscoped, enabled or disabled. A NetBox without a Cisco manufacturer gets no rule. To add the rule later, import it from `contrib/inventory_ignore_rules.yaml` and set `manufacturer` to the name of your Cisco manufacturer. Migration 0026 cannot be reversed.

```yaml
- name: "Cisco IOS-XR IDPROM phantom"
  match_type: ends_with
  pattern: IDPROM
  action: skip
  require_serial_match_parent: true
  enabled: true
  description: "Remove duplicate IDPROM inventory entries"

- name: "Fixed-platform built-in units"
  match_type: model_matches_device_type
  pattern: ""
  action: transparent
  manufacturer: "Cisco"
  require_serial_match_parent: false
  enabled: true
  description: "Hide built-in units that report the chassis PID"

- name: "Routing engines reported as class other"
  match_type: class_is
  pattern: other
  action: include
  manufacturer: "Juniper"
  prefer_description: true
  require_serial_match_parent: false
  enabled: true
  description: "Include Juniper Routing Engine rows"
```

![Inventory Rule List](../img/inventory_ignore_rules/list.png)

### Filters

A rule of every action and match type can narrow what it matches with three optional filters:

- **Name pattern** is searched in `entPhysicalName`.
- **Description pattern** is searched in `entPhysicalDescr`.
- **Model pattern** is searched in `entPhysicalModelName`.

Each filter is a Python regular expression, applied with `re.search`. It is case-sensitive unless the expression enables case-insensitive matching, for example with `(?i)`. The plugin stores the expression as typed and does not trim it, so a CSV import that carries a filter column is refused: import these rules as YAML or JSON. A missing value is compared as an empty string. Within one rule, the match type and every non-blank filter must match.

Cisco IOS XE ISR 4000 and Catalyst 8300 routers report their built-in front-panel ports as a `module` entity, `NIM subslot 0/0`, below the built-in `module 0`. It has no serial, and its description starts with `Front Panel`, for example `Front Panel 6 ports Gigabitethernet Module`. A real network interface module or service module in another subslot reports its own description, such as `16 ports Async Serial NIM`, and its own serial. A Transparent **Class is** rule with a description filter hides the built-in module and matches its transceivers against device-level bays. The module has no serial, so the rule clears **Require serial match parent**. `contrib/inventory_ignore_rules.yaml` carries it:

```yaml
- name: "Cisco IOS XE built-in front-panel modules"
  match_type: class_is
  pattern: module
  action: transparent
  description_pattern: "^Front Panel"
  require_serial_match_parent: false
  manufacturer: "Cisco"
  enabled: true
```

When **Model matches device type** also makes `module 0` transparent, the transceivers are at the top level of the table. Without that rule they stay below `module 0`.

A stored filter that does not compile stops the Modules tab with an error that names the rule, and the install actions refuse until the rule is fixed or disabled. This applies to an enabled rule of every action. The rule form and the API reject an invalid expression, so such a filter can only come from a direct database edit.

### Inventory classes

Module Sync shows an ENTITY-MIB row at the top level only when an enabled Include rule admits it. A row below an admitted row shows as its sub-component, also when no Include rule admits its class. Holders get no row, and Skip and Transparent rules still apply to these rows. Migration 0025 seeds one editable rule for each class that earlier releases admitted from a fixed list: `module`, `powerSupply`, `fan`, `port`, `container`, `ioModule`, `cpmModule`, `mdaModule`, `fabricModule` and `xioModule`. Each rule is named `Inventory class: <class>`. To hide a class, disable or delete its rule and every other enabled Include rule that admits it: one matching Include rule is enough to admit a row. When no Include rule applies to a device, or to a virtual chassis member that owns inventory rows, the Modules tab shows a warning that names it, so an empty table does not look like a device without hardware. Rows from the transceivers API do not need a rule.

The migration keeps the existing Include rules working. A rule for a class outside that list gets **Prefer description**, so its rows keep `entPhysicalDescr` as their name. The migration adds a class rule only when no enabled, unscoped Include rule without filters already admits the class.

An Include rule can narrow its class with the [filters](#filters). Between Include rules, one matching rule is enough to admit the row.

**Prefer description** names the row by `entPhysicalDescr` instead of `entPhysicalName`. Use it when the name repeats the model, as on Juniper Routing Engines. It applies to the rows at the top level of the table.

Juniper MX480 and MX960 routers report each Switch Control Board as class `backplane`, with the SKU as the name and the slot as the description, for example `SCBE2-MX-S` and `CB 0`. Other Juniper platforms report `backplane` rows that are not separate boards, such as `JNP10008-CHAS` / `Backplane` or `JNP304-CHAS` / `CB 0`, so the class alone admits too much, and the description does not separate them either. Migration 0025 seeds this rule for each Juniper manufacturer, or unscoped when NetBox has none:

```yaml
- name: "Juniper MX switch control boards"
  match_type: class_is
  pattern: backplane
  action: include
  name_pattern: "^SCB"
  manufacturer: "Juniper"
  prefer_description: true
  require_serial_match_parent: false
  enabled: true
```

The rows are named `CB 0` and `CB 1`. A Module Bay Mapping from `^CB (\d+)$` to `CB\1` for class `backplane` places them in the NetBox module bays `CB0` and `CB1`. `contrib/module_bay_mappings.yaml` carries it.

Migration 0025 cannot be reversed. To go back to an earlier release, restore a database backup taken before the upgrade.

## Normalization Rules

Normalization Rules apply regular expressions before a value is matched or stored. The rules of the manufacturer run first, then the global rules. In each of these two chains, rules run in priority order, from the lowest number to the highest, and each rule receives the output of the previous rule. So a manufacturer rule with priority 100 runs before a global rule with priority 1. A `serial` rule extracts part of a value instead of substituting it; see [Serials](#serials).

The available scopes are:

- `module_type` normalizes `entPhysicalModelName` before Module Type Mapping lookup.
- `device_type` normalizes the LibreNMS hardware string before Device Type Mapping, part-number, or model lookup.
- `module_bay` adds the normalized `entPhysicalName` to the module bay lookup. The lookup tries the exact Module Bay Mappings, then the regex Module Bay Mappings, then a bay with that name. Each of these steps tries the reported names first and the normalized names after them. So when the reported name and the normalized name each have a mapping of the same kind to a bay that can take the module, the mapping of the reported name places the row. An exact mapping of the normalized name comes before a regex mapping of the reported name. The mapping steps stop the lookup: a mapping target that names two bays makes the row Ambiguous Bay, and a mapping whose bay cannot take the module, with no later mapping that places the row, leaves the row without a bay. When no step finds a bay, the plugin falls back to the slot of the item: it matches the number of the container slot that the item takes against the names and the NetBox `position` of the bays that can take the module, and for a port item it also tries the numbers in the port names (`ifName`, `ifDescr`, and the ENTITY-MIB name and description). A manufacturer rule applies only to the bays of a device of that manufacturer.
- `serial` extracts the part of a serial number that identifies the hardware, for each comparison. See [Serials](#serials).
- `vlan_name` changes the VLAN name that the VLANs tab compares with NetBox and saves.

Rules can optionally be limited to a manufacturer. Regular-expression matching is case-sensitive unless the pattern enables case-insensitive matching, for example with `(?i)`.

The following example removes a Nokia revision suffix so that one Module Type Mapping can cover several hardware revisions:

```yaml
- scope: module_type
  manufacturer: Nokia
  match_pattern: "^(3HE\\w{5}[A-Z]{2})[A-Z]{2}\\d{2}$"
  replacement: "\\1"
  priority: 10
  description: "Strip Nokia revision suffix"
```

For this rule, `3HE16474AARA01` becomes `3HE16474AA`.

### Serials

A `serial` rule decides which part of a serial identifies the hardware. When its match pattern matches the whole serial, the serial becomes one capture group of the match; otherwise the serial does not change. The replacement must be exactly one reference to a group that the pattern defines: `\1` to `\99`, `\g<1>` or `\g<name>`. The plugin refuses any other replacement for a serial rule, such as `X\1`. The rules of the manufacturer run first, then the global rules, each in priority order. The result is the serial key.

A serial key never identifies hardware when:

- LibreNMS reports a value that is not text or a number, such as JSON `true` or a list
- the serial is a placeholder, such as `-`, `N/A` or `unknown`, before or after the rules
- a rule extracts a group that is empty or that does not take part in the match
- the key has no three ASCII letters or digits in a row, for example `0`, `AB-1` or `A++`

The plugin stores each Device and Module serial as LibreNMS reports it, with the spaces at the start and end removed, and does not store a placeholder. Each comparison applies the current rules to both serials: the serial that NetBox stores and the serial that LibreNMS reports. A virtual chassis member uses the rules of the manufacturer of its chassis master, and a module uses the rules of the manufacturer of its device. So a rule change applies on the next request. A module action that the Modules tab signed for its inventory rows, such as an install, a serial update or a replace, is refused when the tab rendered it before the change; refresh the tab and try again. A **Move** form signs the same rules, so a rule change refuses it too. Its token also binds the module to move, the destination bay, the modules that the move deletes from that bay and the LibreNMS serial that the offer compared.

To find a device or a module by serial, the plugin keys the LibreNMS serial with the global rules and with the rules of each manufacturer that has serial rules. It then reads every row whose stored serial contains one of these keys, through a trigram index, and keys each stored serial with its own rules. When two or more rows match, the plugin binds none of them, also when you cannot see one of them. A conflict on the primary device stops its import. A Device serial update also stops on a conflict. A device that stores a serial that can be the same hardware is a conflict too: for example, an earlier rule output that the current rule changes again. A Module serial update counts only the Modules on the same device, so a Module on another device does not stop it (see [Module Sync](../device_sync/module_sync.md)). If the plugin can check all candidates and confirms that one device holds a non-master member's serial, it skips that member and continues the import. Check the plugin server log for a warning about the skipped member. If more than one device holds the serial, if a device stores a serial that can be the same member, or if the plugin cannot check a candidate, the import refuses the stack and creates no device and no virtual chassis. See [Member Serials](../device_sync/virtual_chassis.md#member-serials).

A device type selects the rules for the serials of the device's modules. It also selects the rules for the serial of the device itself, when the device is not in a virtual chassis, or is the master or a member of a chassis without a master. For a virtual chassis master, it also selects the rules for the serial of each member. A member of a chassis with a master uses the rules of the master for its own serial, so a device type change of that member changes only the rules of its modules. When the plugin changes a device type, for example with **Update Device Type** or an import action, it refuses the change if the new rules give one identity to two of these serials that the old rules kept apart, or if another device holds the serial of one of these devices under the new rules. When the new device type uses the same serial rules and the change writes no Device serial, the plugin does not look for other holders: such a change keeps every identity, so a duplicate serial that existed before stays. A device type change is therefore no audit of duplicate serials. A change that also sets a serial that another device holds is refused. A Module on another device does not refuse the change. A serial write of the plugin to a member or to a module waits for a device type change that has not committed, and then uses the new rules. A module move to another device is refused when the rules of the destination give one identity to two modules of that device. After a serial rule change, the plugin does not use the cached data that the old rules decided. A new import search uses the current rules, and virtual chassis detection runs again. When you open the results of a completed import search job, the plugin validates the LibreNMS rows of that job again with the current rules. It does not read the device list from LibreNMS again. When virtual chassis detection is on and a rule change made the cached stack detection of a row obsolete, the page does not read the inventory of that device from LibreNMS again. The row then shows **Stack Error** and cannot be imported. Apply the filters again to run a new search, which detects the stack under the current rules. When the rows of the job have expired, the page that the finished job opens runs the search of the filters in its URL again, as a new search does, and shows no notice. Only a job link without search filters tells you that the job results have expired. Apply the filters again to run the search. The Modules tab does not compute its inventory again. When the serial rules of the chassis change, through a rule change or a device type change, the tab shows no table until you click **Refresh Modules**.

The plugin seeds a global rule that removes Juniper's `S/N ` mark: `^S/N\s+(.+)$` with the replacement `\1`. With this rule, a stored `BCFB9793` matches a LibreNMS serial `S/N BCFB9793`, and the reverse.

An earlier plugin version stored the serial after the rules for Modules, and for virtual chassis members for a while. Such a row keeps its match under the seeded rule. When the plugin writes the serial of such a row, it stores the LibreNMS text. The LibreNMS Sync page and the Modules tab show **stored form differs** for such a row and offer the update of the serial. Three cases can make such a row stop matching until you update its serial: a doubled mark, such as `S/N S/N ABC` stored as `S/N ABC`; a rule that matches its own output again, such as `^0(.+)$`; and a deleted rule that produced the stored serial. A Module that stores the rule output of an incoming serial, such as `S/N ABC` for `S/N S/N ABC`, can be the same part. A Module install beside that row, or a serial update of another Module on the same device, refuses that serial until you reconcile the two rows. The serial update of that row itself writes the LibreNMS text. The update works only when the LibreNMS serial fits the NetBox serial field, which holds at most 50 characters. The plugin refuses a longer serial, so another update does not fix the row. In that case, check the LibreNMS value and the rule before you update the serial again. To list the rows whose stored serial the current rules change, run:

```bash
python manage.py librenms_serial_report
```

The report also lists a stored serial with spaces at the start or end, and a stored placeholder such as `N/A`, because the plugin stores neither. The report lists a row whose serial rules do not work, such as a rule with the replacement `X\1`, with the rule error instead of a key, and then scans the other rows. Correct the rule, then run the report again.

The report checks only the rules that the scanned rows use. It does not check the rules of a manufacturer that has no Devices or Modules. A lookup by serial uses the rules of all manufacturers. So a broken rule of such a manufacturer stops each import lookup with a serial, also for a device of another manufacturer. When you upgrade, examine all serial rules, also the rules of manufacturers that have no devices or modules. Correct each replacement that is not one group reference. An empty report does not show that these rules work.

The report cannot find a row that a deleted rule produced. For example, a deleted rule turned `ID-ABC123` into `ABC123`: NetBox stores `ABC123`, LibreNMS reports `ID-ABC123`, and the current rules do not change `ABC123`. An empty report does not show that no such row exists. After you delete a serial rule, compare the serials in NetBox with LibreNMS.

When you upgrade, check rules that matched only part of a serial. A rule with a valid group reference can still stop matching. For example, the pattern `^ID-([A-Z0-9]+)` with the replacement `\1` used to turn `ID-ABC123-REV` into `ABC123-REV`. To keep that result for this serial format, use the full-match pattern `^ID-([A-Z0-9]+-REV)$` with the replacement `\1`.

Before you correct that rule, the report omits the stored `ABC123-REV` because the rule leaves it unchanged. After you upgrade, compare the serials in NetBox with LibreNMS to confirm they match, even when the report is empty.

The report keys Module serials with the same full-match rules that the Modules tab uses, so the upgrade check of rules that matched only part of a serial applies to Modules too. For example, with the pattern `^ID-([A-Z0-9]+)` and the replacement `\1`, the Modules tab leaves a Module serial `ID-ABC123-REV` unchanged, and the report omits that Module.

The plugin does not coordinate a serial rule change with serial writes that run at the same time. A rule change that commits during an import or a serial update can let two rows store serials that the new rules key to one value. A later lookup whose serial matches both rows then reports a conflict and binds neither. The plugin also does not check a device type change or a serial change that is made outside the plugin, for example in the NetBox UI.

### VLAN names

A `vlan_name` rule changes the name of a VLAN that LibreNMS reports. The VLANs tab compares the changed name with NetBox, and the sync saves it. In the match pattern of a `vlan_name` rule, `{vid}` stands for the VLAN ID of the row. Other scopes cannot use `{vid}`. When a rule changes a name, the VLANs tab shows the LibreNMS name in a note next to the new name.

On Junos devices, LibreNMS reports a VLAN name with the VLAN ID added after a `+`, for example `users+100` for VLAN 100. The following rule removes the suffix only when it is the VLAN ID of the row:

```yaml
- scope: vlan_name
  manufacturer: Juniper
  match_pattern: "^(.+)\\+{vid}$"
  replacement: "\\1"
  priority: 100
  description: "Remove the VLAN ID that LibreNMS adds to Junos VLAN names"
```

For VLAN 100, `users+100` becomes `users`, and `users+200` does not change. To remove any numeric suffix, type `^(.+)\+\d+$` as the match pattern in the rule form. In a YAML import, write it as `"^(.+)\\+\\d+$"`.

The plugin does not create this rule. Before you add it, look at the names of your NetBox VLANs: a VLAN whose NetBox name still has the suffix shows a name change, which you must confirm before the sync renames it. NetBox requires a unique VLAN name in a VLAN group, so two VLANs that get the same name cannot both be in one group.

![Normalization Rule List](../img/normalization_rules/list.png)

## Carrier Auto-Install Rules

Some chassis report child components without reporting the carrier module that must exist in NetBox before those components can be installed. A Carrier Auto-Install Rule suggests a suitable carrier Module Type and empty module bay when Module Sync finds a matching orphan component.

Rules are suggestion-only. The plugin does not install a carrier automatically; the operator must select **Install Carrier** in the Module Sync table.

A rule can use:

- An optional manufacturer.
- An optional Python regular expression matched against the Device Type model name.
- An exact LibreNMS child class, such as `cpmModule`.
- A Python regular expression matched against the child's `entPhysicalName`.
- A Python regular expression matched against empty chassis-level module bay names.
- The carrier Module Type to suggest.

The three regular-expression fields use full-match behavior, so their expressions must match the complete value.

```yaml
- manufacturer: Nokia
  device_type_pattern: ".*SR-s.*"
  librenms_child_class: cpmModule
  librenms_child_name_pattern: "^Slot [AB]$"
  netbox_bay_name_pattern: "^CMA$"
  carrier_module_type: "Nokia CMA Carrier"
  description: "Suggest a CMA carrier for Nokia 7750 SR-s devices"
```

![Carrier Auto-Install Rule List](../img/carrier_auto_install_rules/list.png)

## VC Member Numbering Rules

A VC Member Numbering Rule decides the NetBox position (`vc_position`) of each stack member that an import creates. Port names name the member by this number, so a Cisco port `Gi2/0/1` belongs to the member at position 2.

A rule has:

- An optional manufacturer, matched against the manufacturer of the device type that the device imports as. A manufacturer with a rule cannot be deleted.
- An optional Python regular expression, full-matched against the device type model. The match is case-sensitive. The plugin stores the expression as typed and does not trim it, so a CSV import that carries a `device_type_pattern` column is refused: import these rules as YAML or JSON. An expression that contains only spaces is stored as blank.
- A numbering mode. **Number from 1** adds 1 to every member number when the stack is numbered from 0 (`0, 1, 2` gives `1, 2, 3`). A stack that is numbered from another number keeps its numbers. **Reported numbers** keeps the numbers that LibreNMS reports.

Without a matching rule, the import keeps the numbers that LibreNMS reports. When several rules match, the rule with a manufacturer and a pattern wins, then a rule with a pattern only, then a rule with a manufacturer only, then a rule without either. When two rules of one group match, the rule with the lowest ID wins. The list shows the ID. Two rules cannot have the same manufacturer and pattern. A stored pattern that does not compile stops the import of every stack that the rule can apply to, also when another rule would match. A rule with a manufacturer stops the stacks of that manufacturer. A rule without a manufacturer stops the stacks of every manufacturer, so check the rules without a manufacturer first when stack imports fail for more than one manufacturer.

The migration adds a **Number from 1** rule for each manufacturer with the slug `cisco` or `cisco-systems`. A rule change does not renumber existing members. The Modules tab gives a row to a member only by the member serials, and uses the rule only as a check: when a member row's serial names a member at another position than the current rule gives, the tab shows no rows; see [Module Sync](../device_sync/module_sync.md#virtual-chassis-support).

```yaml
- manufacturer: Cisco
  device_type_pattern: ""
  numbering_mode: one_based
  description: "LibreNMS reports Cisco stack members from 0; Cisco numbers switches from 1."
```

### Cisco stacks numbered from 0 before the upgrade

The migration does not renumber existing members. A Cisco stack is affected when its members have the positions `0, 1, 2` in NetBox, because a version without this rule imported it with the numbers that LibreNMS reports. Version 0.4.8 numbers such a stack from 1, so the Cisco stacks that it imported are correct. When the members of an affected stack have serials, the Modules tab shows an alert and no rows directly after the upgrade, although nobody changed a rule.

To find the affected stacks, open the NetBox device list with the filter `?manufacturer=cisco&vc_position=0` (use the slug of your Cisco manufacturer). For each virtual chassis in the list:

1. Edit the virtual chassis in NetBox.
2. Add 1 to the position of every member, and save the form one time. NetBox accepts the new positions together.
3. Refresh the Modules tab.

If you change the members one at a time, for example through the API, start with the member at the highest position. Two members of a virtual chassis cannot have the same position. A new position does not change the name of a member, so rename a member if its name contains the old position.

Do not set the Cisco rule to **Reported numbers** to remove the alert. The alert goes away, but the next Cisco stack that you import is then numbered from 0 and its port names do not agree with its member positions.

Version 0.4.8 also numbers the stacks of other manufacturers from 1 when LibreNMS reports them from 0. If the Modules tab shows this alert for such a stack, add a **Number from 1** rule for its manufacturer, or renumber its members as LibreNMS reports them.

## Port Stack LAG Patterns

Port Stack LAG Patterns help the plugin interpret LibreNMS port-stack relationships for a particular LibreNMS operating system identifier.

Normally, a LAG aggregate is identified by the LibreNMS `ifType` value `ieee8023adLag`. Some platforms report another type, so **LAG Name Pattern** provides a Python regular expression that recognizes aggregate interface names instead. For example, Cisco IOS can report port channels as `propVirtual`, while names such as `Po1` match `^Po\d+$`.

A bridge has no equivalent `ifType`: LibreNMS reports a Linux bridge as `ethernetCsmacd`, the same as its members. **Bridge Name Pattern** is therefore the only way to identify the bridge side of a port-stack pair. The side whose name matches is the bridge; the other side is its member. A pattern that matches *both* sides identifies neither, so it must not accept a member name. Ships pre-seeded for `linux`, covering `vmbr0`, `vmbr0v5`, `br0`, `br-lan`, `bridge0`, `virbr0`, `docker0`, `pnet0` and `nat0`.

Some LibreNMS port-stack rows describe a service access point rather than a relationship between NetBox interfaces. The optional **SAP Name Pattern** identifies those names so the rows are skipped. For example, Nokia SR OS can report service access points such as `lag-1:10`.

Patterns are scoped by `librenms_os`, which is matched case-insensitively. The LAG, bridge and SAP expressions use Python regular expressions. All three search within the name. Add `^` and `$` when the pattern must match the whole name.

```yaml
- librenms_os: ios
  lag_name_pattern: "^Po\\d+$"
  sap_name_pattern: ""
  description: "Recognize Cisco IOS port channels"

- librenms_os: timos
  lag_name_pattern: "^lag-\\d+$"
  sap_name_pattern: ":"
  description: "Recognize Nokia LAGs and skip SAP rows"

- librenms_os: linux
  lag_name_pattern: "^bond\\d+$"
  bridge_name_pattern: "^(?:vmbr\\d+(?:v\\d+)?|br\\d+|br-[\\w.-]+|bridge\\d+|virbr\\d+|docker\\d+|pnet\\d+|nat\\d+)$"
  description: "Linux bond and bridge interface names"
```

### When no pattern matches

LibreNMS reports only that two ports are stacked. It does not say what kind of relationship it is, and its row order does not say which side is the composite: a sub-unit sits on the low side on Junos, and a LAG aggregate on either side on Nokia SR OS. A pair that matches none of the rules above is therefore shown untyped, as a **stacked port** count on both rows, rather than dropped.

The Interfaces tab reports what the device's port stack contained under **Relationship data** above the table. It gives the number of rows LibreNMS returned, how many were dropped (an end naming a port LibreNMS does not poll, or a SAP row), how many each rule claimed, the pairs no rule classified, and the patterns in effect. That tells "this OS's name pattern rejects the bridge" apart from "LibreNMS holds no port-stack data for this device", which otherwise look identical.

## Serial Sensor Types

Console servers expose their serial lines as LibreNMS **state sensors**, not interface-table rows. A Serial Sensor Type entry makes one vendor's `sensor_type` recognized by the Cables tab's serial console-port sync and names the matching local ConsoleServerPorts (`{N}` = the sensor's port number).

Ships pre-seeded with Avocent ACS (`acsSerialPortTable` → `ttyS{N}`) and Cisco IOS async lines (`OLD-CISCO-TS-MIB::ltsLineTable` → `Line {N}`). Matching is exact, including case; deleting a row stops recognizing that vendor (there is no hidden fallback). See [Cable Sync](../device_sync/cable_sync.md) for the full serial-ports flow.

**Fields:**
- `sensor_type` — the LibreNMS sensor_type, matched exactly (case-sensitive), case-insensitively unique
- `port_name_pattern` — local ConsoleServerPort name template; must contain `{N}`
- `description` — optional free text; included in the YAML export

**YAML format:**

```yaml
- sensor_type: acsSerialPortTable
  port_name_pattern: "ttyS{N}"
  description: "Avocent ACS serial lines"
```

---

## Importing and Exporting Rules

All Rules & Patterns tabs support NetBox's standard CSV, JSON, and YAML bulk import. Select **Import** on the relevant list and provide records using that rule type's field names.

To back up or move rules between NetBox installations, select records in a list and use the YAML export action. Example files for Normalization, Inventory, and Carrier Auto-Install rules are available in the repository's [`contrib/`](../../contrib/) directory.

For the complete module synchronization workflow, see the [Module Sync guide](../device_sync/module_sync.md).
