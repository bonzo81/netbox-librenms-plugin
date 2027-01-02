# Out-of-Band (OOB) Management

Many servers expose a dedicated **out-of-band management controller** — iDRAC, iLO, BMC, IPMI, CIMC, and similar. LibreNMS usually polls that controller as its **own device**, separate from the host it lives in. NetBox models the same relationship differently: the controller is not a separate Device — its address is the host Device's **OOB IP** (`oob_ip`).

This plugin bridges the two models. During import it detects when an incoming LibreNMS device is really the OOB side of a host you already have, and offers the right action to reconcile them instead of creating a duplicate device.

A controller that has no host in NetBox can be [imported as its own device](validation_and_configuration.md#import-a-controller-as-its-own-device).

## How the link is stored

OOB linkage is recorded in the `librenms_id` [custom field](../configuration/custom_field.md) alongside the host's own LibreNMS ID. The per-server value is promoted from a bare integer to a small object:

```json
{
  "production": {
    "id": 42,
    "oob": { "id": 99, "type": "drac" }
  }
}
```

- `id` — the LibreNMS device ID of the **host**.
- `oob.id` — the LibreNMS device ID of the **OOB controller**.
- `oob.type` — a short label for the controller (`idrac`, `drac`, `ilo`, `bmc`, `ipmi`, `cimc`, …), or the generic `oob` when the specific type can't be determined.

Only these identity essentials are stored. The controller's IP and firmware version are intentionally **not** persisted here — the IP's source of truth is the host Device's interface-assigned `oob_ip`, and the version lives in LibreNMS and can be read back any time from `oob.id`.

## OOB detection during import

When a searched LibreNMS device looks like an OOB controller (by its OS/hardware strings, e.g. an iDRAC) and matches an existing NetBox device, the validation details show an **OOB Detected** panel instead of a plain import button. From there one of three resolution flows is offered, depending on what already exists.

![OOB Detected validation panel, showing the OOB attach effect and the Add-as-OOB action](../img/oob/oob-detected-validation.png)

!!! tip "Not seeing the panel?"
    For a hostname match, look for the **Hostname match** badge. The dialog can still show the OOB action and its effect. The plugin checks for an OOB controller when the incoming LibreNMS device matches one NetBox device by **hostname**, **serial** or **management IP**, and one of these shows that it is an OOB controller: its `os`/`hardware` names an OOB type (`idrac`, `ilo`, `ipmi`, `bmc`, `drac`, `cimc`), one of its names has such a token and is not the name of the NetBox device, or its address is the OOB IP of the NetBox device or of a member of its Virtual Chassis. An OOB IP that is also the primary IP of the same device does not identify a controller on its own. A serial match also offers the OOB role when the NetBox device, or another member of its Virtual Chassis, is linked to another LibreNMS ID. An incoming device that is already linked gets no OOB action. (Device identifiers are blurred in these screenshots.)

### Add as OOB

Use when the existing NetBox device is the **host** and the incoming LibreNMS device is its OOB controller.

The **Add as OOB to *device*** action links the controller's LibreNMS ID into the host's `oob.id` slot. NetBox requires `oob_ip` to be assigned to one of the device's interfaces, so the form includes an **OOB IP interface** picker:

- A sensible interface is **pre-selected** (matched by name — `idrac`/`ilo`/`bmc`-style). Because the OOB IP is frequently *not* physically on that interface, the selection is **overridable**.
- The list has only the interfaces that you may view or change.
- Choose **+ Create new interface…** to create one (default name suggested) to hang the OOB IP on. The form offers this only when you have permission to add an interface.

![OOB IP interface picker with "+ Create new interface" selected and a suggested name](../img/oob/oob-create-new-interface.png)

The OOB IP is then created (or re-homed) assigned to the chosen interface and set as the device's `oob_ip`. If you make no interface selection, the link is still recorded and the OOB IP is left for you to set later.

In a Virtual Chassis, the link and the OOB IP go to the member that has the LibreNMS link of the chassis. The panel and the button name that member.

The form has no interface picker when the action sets no OOB IP. It shows the reason instead, and the link is still recorded:

- LibreNMS reports no valid IP address, or an IP mapping ignores the address.
- The device already has an OOB IP, which stays.
- The address belongs to an interface of another device, also of another member of the same Virtual Chassis. The primary or OOB IP of another device also counts.
- NetBox has more than one IP address in the global table for the host address.
- You do not have the permissions for the IP address or for an interface.

The action creates no interface when it cannot set the OOB IP.

!!! note "Permissions"
    Setting the OOB IP can create an Interface, create an IPAddress, or re-home an existing one. The action requires the matching NetBox `add`/`change` permissions for those models; if you lack them the link is still recorded and the IP step is skipped with a warning. See [Permissions & Access](../configuration/permissions.md).

### Promote to host

Use when the existing NetBox device is currently linked to the **OOB controller** (its `librenms_id` points at the controller) and the incoming LibreNMS device is the **host** side.

**Promote to host of *device*** re-points the linkage: the incoming host's LibreNMS ID becomes the device's `id`, and the previously-linked controller ID is demoted into the `oob` slot. No new device is created. A pre-promote modal lets you optionally override the device's **name**, **device type**, and **platform**. Each field defaults to **Keep current**. Choose **Use new** to replace that value.

### Merge NetBox devices

Use when **two different NetBox devices** turn out to represent one physical box — typically one created from the LibreNMS hostname and another from the chassis serial, where at least one already carries a LibreNMS link.

The validation modal lists both candidates (hostname-matched and serial-matched) with their current linkage, and which LibreNMS ID each choice moves. A Virtual Chassis member shows the link of its chassis and the member that has it. You pick which one to **keep** (the *winner*) and which to absorb (the *donor*). Merging consolidates the donor's LibreNMS link state under the active server key into the winner, clears the donor's active link, and writes a `_migrated_to` marker on the donor pointing at the winner. Interfaces, cables, and primary/OOB IPs are **not** moved automatically — you re-home those incrementally (see below).

A merge loses no LibreNMS ID of the donor. The host ID goes to the free host slot of the winner, or to its free OOB slot. The OOB ID goes to the free OOB slot. An ID that the winner already has stays there. When an ID has no free slot, the merge is refused and the reason names the link to remove first. An OOB entry without an ID is not a free slot.

You need permission to view or change both devices. When you may not see one of them, the validation details say so without its name, and offer no action for the other one.

### When an action is refused

The validation details read the LibreNMS device when you open them. The search table keeps its cached data. The validation details show only the actions that can write. An action that LibreNMS or NetBox data does not allow shows its reason in place of its button. In a promotion, the modal shows the reason for a combination of values that cannot be saved together. In a merge, a device that you cannot keep is disabled and shows its reason.

Each action, and each **Link** action, reads the LibreNMS device again when you submit it. The action writes nothing and shows the reason when one of these is true:

- The LibreNMS device no longer matches the NetBox device by its name, serial number or IP address.
- The match is not certain. More than one NetBox object has the LibreNMS ID, the name, the serial number or the IP address, or a NetBox lookup failed. The plugin first looks for the name that your naming options give the device. When a NetBox object has that name, the plugin uses it and does not compare the other LibreNMS name. When no object has that name, a hostname and sysName that identify different objects can prevent a match. The plugin ignores this disagreement if the OS or hardware identifies an OOB controller or the management IP identifies a NetBox Device or VM. It still checks the resolved name.
- The LibreNMS device answers at the out-of-band IP address of a different NetBox device. The address of a member of the same Virtual Chassis, or of a device that was merged into this one, is not a different device.
- The LibreNMS device would become the host, but it looks like a controller. The rule applies to the NetBox device before the action and with the device type and the platform that the action writes.
- Another NetBox object already has the LibreNMS ID.
- Another member of the same Virtual Chassis already has a link to that server. **Add as OOB** stores the controller on the member that has the link.
- A Virtual Chassis of the action has LibreNMS links on more than one member for that server. In a merge, this applies to the chassis of both devices.
- The NetBox device, or a member of its Virtual Chassis, was merged into another device for that server. In a merge, this applies to both devices.
- In a merge, another device was merged into the donor before. The earlier merge marker names the donor or any member of its Virtual Chassis. Keep the donor instead.
- LibreNMS reports no IP address for a device that has no link yet, and your selection of [host or controller](validation_and_configuration.md#import-a-device-without-an-ip-address) does not fit the action. A link that an action moves needs no address.
- The data changed since you opened the validation details: the hostname, sysName, hardware, OS, version, serial number, IP address or location in LibreNMS, or the NetBox objects that match the device. For **Add as OOB**, a change of what the action does with the OOB IP is also a change, for example a new IP mapping that ignores the address. A new name that the action would write is also a change: the name of the device, or of the platform. An edit of the matched object, of a device of a merge, or of the Virtual Chassis member that has the LibreNMS link is a change. This rule applies to each form of the validation details, and to the platform window. Open the validation details again.
- The NetBox device has a legacy LibreNMS ID. Convert it first, as described in [Custom Field Setup](../configuration/custom_field.md).

**Promote to host** and **Merge** also read each LibreNMS device whose link they move, and apply the same rules to it.

### When a stored link is wrong

The page of a Device or a Virtual Machine shows a banner for each stored LibreNMS link that these rules refuse, for the host and for its controller. A Virtual Chassis with links on more than one member for the same server has one banner, on the page of each member. The LibreNMS Sync page shows the same banner for its server. The banner has a link to that page when the page can show the server for this object. Correct the link in the [custom field](../configuration/custom_field.md) of the object. You see the banner only when you may view the plugin and the object.

## Migrating a donor device after a merge

A donor device (one with a `_migrated_to` marker) shows a banner on its LibreNMS sync page with **Move to winner** actions, so you can move resources over at your own pace:

- **Move interface to winner** — reassigns an interface (and the cables, IPs, and MACs that hang off it) to the winner. Fails if the winner already has an interface with the same name — rename or remove that one first.
- **Move IP address to winner** — re-homes an interface-assigned IP to the winner's same-named interface (move the interface first if it doesn't exist on the winner yet).
- **Transfer primary IPv4 / IPv6 / OOB IP** — points the winner's `primary_ip4` / `primary_ip6` / `oob_ip` foreign key at the donor's value and clears it on the donor. Refuses to overwrite a value already set on the winner — clear it there first.

Each action runs under a row lock and verifies the `_migrated_to` marker before touching anything. Once the donor has nothing left to migrate you can delete it.

## Setting Primary and OOB IPs in general

Outside the OOB import flows, both `primary_ip` and `oob_ip` are driven from interface-assigned addresses:

- **Primary IP** is set on the device's **IP Addresses** sync tab: with **Set Primary IP** enabled, a synced IP that matches the LibreNMS management IP and is interface-assigned becomes the device's primary.
- **OOB IP** is set through the **Add as OOB** flow above.

This keeps every IP relationship valid against NetBox's requirement that primary/OOB IPs be assigned to one of the device's own interfaces.

## See also

- [Custom Field Setup](../configuration/custom_field.md) — the `librenms_id` field that stores the linkage.
- [Validation & Configuration](validation_and_configuration.md) — where OOB is detected during import.
- [Permissions & Access](../configuration/permissions.md) — permissions required for the OOB/IP actions.
