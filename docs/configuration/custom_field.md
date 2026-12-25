# Using the `librenms_id` Custom Field

## Overview

To enhance device identification and synchronization between NetBox and LibreNMS, this plugin supports using a custom field `librenms_id` on Device, Virtual Machine, Interface, and VM Interface objects. While the plugin works without it, using this custom field is recommended for LibreNMS API lookups, and to assist with matching the remote device and remote interfaces for cable creation in Netbox. It can also be entered manually if no primary IP or FQDN is available.

!!! info "Automatic Creation"
    The plugin **automatically creates** the `librenms_id` custom field when migrations run. The field is created for Device, Virtual Machine, Interface, and VM Interface objects with JSON type for per-server device tracking.

For Device and Virtual Machine objects without a LibreNMS ID, the LibreNMS Sync page and the status lists look the object up in LibreNMS by its primary IP address, the DNS name of that address, and its name. The plugin stores the ID that it finds only when all of these are true:

- You have the **Change** permission on LibreNMS Settings and on the object. Without them, the plugin stores nothing. The Sync page then says that the object is not linked and shows no sync tabs. If the object has a stored out-of-band controller, the cable tab stays, with only the cables of that controller. The status lists show whether LibreNMS has the device.
- No other NetBox object has the ID on the same LibreNMS server, and no other member of the same Virtual Chassis has a link to that server. An old ID without a server name counts for every server.
- LibreNMS reports an IP address for the device, or finds the device by the primary IP address of the object.
- The LibreNMS device is the object itself, and not an out-of-band controller. The plugin refuses a device that answers at an out-of-band IP address, or that looks like a controller when the NetBox object is not modeled as one. The exception is an out-of-band IP address that is also the primary IP address of its device, when that device belongs to the object. The object itself, the members of its Virtual Chassis, the devices that are merged into it, and the Virtual Chassis of a merged device belong to the object. The out-of-band IP address of any other device is always refused.

A refused device is not stored. The plugin then tries the next lookup value, and the page shows the reason only when no lookup finds an allowed device. The plugin does not look up a name or a DNS name that has only digits, because LibreNMS reads such a value as a device ID.

The plugin also checks a stored ID before each write of a name, serial number, device type, platform or location. If the LibreNMS device is not the object, the plugin writes nothing, and the Sync page shows a banner with the reason. A missing IP address in LibreNMS does not stop these writes.

For Interface and VM Interface objects, the plugin will automatically populate the LibreNMS ID custom field when the interface data is synced from LibreNMS.

## Benefits of Using `librenms_id`

- **Improved Device Matching:** Ensures accurate matching between NetBox and LibreNMS devices.
- **Fallback Identification:** Useful when devices lack a primary IP or FQDN.
- **Efficient Synchronization:** Enhances the reliability of API lookups.
- **Cable creation:** Allows better device identification for the creation of cables between NetBox devices.

## Manual Custom Field Setup

!!! note
    On 0.4.4+, rerun migrations first (`manage.py migrate`). If you need to recreate the field manually on current releases, use the JSON schema below. Pre-0.4.4 releases used an Integer field — do not use Integer for new entries.

If the field was not created automatically (fallback): follow these steps to create the `librenms_id` custom field in NetBox:

1. **Navigate to Custom Fields:**

    - Go to **Customization** in the NetBox sidebar.
    - Click on **Custom Fields**.

2. **Add a New Custom Field:**

    - Click the **Add a custom field** button.

3. **Configure the Custom Field:**

    - **Object Types:**
        - Check **dcim > device**
        - Check **virtualization > virtual machine**
        - Check **dcim > interface**
        - Check **virtualization > interface**
    - **Name:** `librenms_id`
    - **Label:** `LibreNMS ID`
    - **Description:** (Optional) Add a description like "LibreNMS Device ID for synchronization".
    - **Type:** JSON (object) — stores a per-server mapping.
      - Multi-server example:
        ```json
        {"production": 42, "staging": 17}
        ```
      - Out-of-band (OOB) form — when a device is linked to its OOB controller, the per-server value is an object holding the host id and the controller's id/type:

        ```json
        {"production": {"id": 42, "oob": {"id": 99, "type": "drac"}}}
        ```

        This shape is written automatically by the OOB flows — see [Out-of-Band Management](../device_import/oob_management.md). You don't normally edit it by hand.
      - Legacy single-server example (integer) — read-only/deprecated; do not use for new entries:
        ```
        42
        ```
        To convert a legacy value, open the device's LibreNMS Sync page and click **Convert ID**. Conversion is available only when the NetBox and LibreNMS serial numbers match. To create new entries manually, use the JSON format shown above.
    - **Required:** Leave unchecked (optional).
    - **Default Value:** Leave blank.


4. **Save the Custom Field:**

    - Click **Create** to save the custom field.



### Manually assign a value to `librenms_id`

You can manually assign a value to the `librenms_id` custom field for a device using the following steps:

1. **Edit the Device:**

    - Navigate to the device in NetBox.
    - Click the **Edit** button.

2. **Set the LibreNMS ID:**

    - Scroll to the **Custom Fields** section.
    - Enter the `librenms_id` value as a JSON object with your server key(s):
      ```json
      {"production": 42}
      ```
      For multiple servers: `{"production": 42, "staging": 17}`

      An object with multiple usable mappings can also store its preferred server:

      ```json
      {"production": 42, "staging": 17, "_preferred_server": "production"}
      ```

      Use the star control on the object sync page to manage this value. Do not use `_preferred_server` as a server identity key.

3. **Save Changes:**

    - Click **Update** to save the device.




## Notes

- If `librenms_id` is set, the plugin will prioritize it over other identification methods.
- Ensure the `librenms_id` corresponds to the correct device ID in LibreNMS to prevent mismatches.
- The custom field is optional but recommended for optimal plugin performance.
- Using the custom field on interfaces will greatly improve the interface matching required for cable synchronization.
