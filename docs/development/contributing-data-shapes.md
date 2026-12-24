# Contributing LibreNMS data shapes

The plugin's sync logic (Virtual Chassis detection, LAG / sub-interface resolution, …) is
validated by **outcome tests** that replay real LibreNMS API responses through the real client
and assert the result. The maintainer can't generate every vendor/topology without the hardware,
so the project accepts **community-contributed, anonymized data shapes** that become tests
automatically.

A *recording* is one device scenario: the LibreNMS response shape with anonymized values plus an
`expected` block describing the outcome. Recordings live in
`netbox_librenms_plugin/data_shapes/recordings/*.json`; `netbox_librenms_plugin/tests/test_recordings.py`
parametrizes over them, so **a new JSON with an `expected` block is a new passing test, no code required**.

A deliberately scaffolded development scenario must set `meta.synthetic` to `true`. Use only
reserved addresses and placeholder values. Captured recordings remain the preferred source.

The development container also replays a selected set of these recordings through its
`librenms-stub` service. A promoted recording can therefore become an interactive development
scenario as well as an automated outcome test.

## Capturing a shape (contributors)

1. Open a device's **LibreNMS** sync tab in NetBox.
2. Click **Capture data shape** (top of the page, in the *LibreNMS Connections* card).
3. The modal shows:
   - a **novelty verdict** (is this shape likely new, or already covered?),
   - the **anonymized recording JSON** (Copy / Download),
   - a **residual-PII warning** if the safety-net found anything to review,
   - a **serial-port warning** if LibreNMS did not return its instance-wide sensor table. The
     capture still completes, and the recording carries `"serial_sensors": "unavailable"` in `meta`.
     When the serial-port shape decides the novelty verdict, the verdict is *undetermined*,
   - an **Open prefilled issue** link.
4. **Review the JSON.** Then open the issue and paste the JSON into the *Anonymized recording*
   field of the data-shape issue form. Above 60,000 JSON characters, use **Download** and attach
   the file to that field instead. This leaves room for the other fields within the
   65,536-character issue-body limit.

The plugin never submits on your behalf — you stay in control of what leaves your browser.

## What gets anonymized

`netbox_librenms_plugin/data_shapes/anonymize.py` applies field-aware rules so the shape stays
test-useful while losing identifying detail:

- **Preserved verbatim:** the logic-bearing fields the tests read: `ifType`, `ifIndex`,
  `entPhysicalClass` / `entPhysicalIndex` / `entPhysicalContainedIn` /
  `entPhysicalParentRelPos`, VLANs, and transceiver optics.
- **Pseudonymized deterministically:** serials, hostnames, all model SKUs,
  and the `os` become `SN-…` / `device-…` / `MODEL-…` / `os-…` tokens. The mapping is stable,
  so cross-references (a device serial that equals a stack member's serial, which identifies
  the master) still match. A placeholder serial such as `BUILTIN`, `-` or `N/A` stays unchanged,
  because VC detection ignores it. `hardware`, `remote_platform`, `entPhysicalModelName`, and
  transceiver `model` share one model map per recording. Whitespace and case variants
  yield one token. Generic and absent-model placeholders stay unchanged. Tests can
  key ModuleType and ModuleTypeMapping rows to these tokens. `ifName` gets *pattern-aware* anonymization: structured interface names (slots,
  sub-units, channels) keep their shape while custom/free-form names become `iface-…` tokens.
- **Database IDs:** device, port, sensor, inventory, VRF, and other database IDs map to
  distinct synthetic integers. One mapping covers response bodies, recorded URLs, metadata,
  and expected port relationships. Device parent and dependency IDs use the device mapping.
  Integer and string references still join. Each UI capture
  uses a fresh salt, so IDs change between captures. Zero and null sentinels stay unchanged.
  Bare row `id` fields use their containing table, so a nested location ID still matches
  `location_id`. Capture fails if a bare ID has no recognized table context.
  SNMP indexes, containment indexes, member positions, and VLAN numbers keep their values.
  Bundled recordings use the same ID remapping rules.
- **Scrubbed:** IPs → documentation ranges, MACs → a synthetic `02:00:00` block, lat/lng →
  null, location → `Lab`, free-text (`ifAlias`, `sysContact`, `sysDescr`, …) → empty.
  Device display labels, including `display_template`, use the hostname token rule.
  Hardware revisions use version tokens. Sensor groups are cleared.
  Response messages keep fixed phrases that identify empty resources. Other text is cleared.

`find_pii()` is a regex safety-net that flags any IP/MAC/email the field rules missed. The capture
modal surfaces its findings; **review them before submitting.**

### ENTITY-MIB text boundary

Schema version 1 treats `entPhysicalName` and `entPhysicalDescr` as private display text. It
replaces the text with a deterministic `entity-...` token. It preserves only a bounded terminal
slash locator, such as `1/1` or `2/x1`, when the module hierarchy reader needs that locator. This
keeps synthetic transceivers nested without publishing the surrounding label. Model tokens
stay in the separate `entPhysicalModelName` field. An `entPhysicalDescr` also keeps the
Junos Virtual Chassis markers that VC detection reads: `Virtual Chassis` on the root, and a
leading `FPC` or `FPC <n>` on member rows (for example `FPC 1 entity-...`). It also keeps the
Juniper MX `@ fpc/pic/port` locators that the dangling-parent repair reads: `entity-... @ 1/0/2`
on an optic, `PIC: entity-... @ 1/0/*` and `FPC: entity-... @ 1/*/*`.

Schema version 1 does not capture operator-specific inventory-ignore rules or module-bay mappings.
It therefore does not promise to replay arbitrary name-based rules. A future schema that declares
those outcomes must store typed, safe interpretation results and use one interpreter for live and
recorded data. It must not publish or rewrite private labels and regular expressions.

## Promoting a submission to a recording (maintainers)

1. Save the anonymized JSON to `netbox_librenms_plugin/data_shapes/recordings/<name>.json`.
2. Add an `expected` block describing the outcome to assert, e.g.:

   ```json
   "expected": {
     "virtual_chassis": {"is_stack": true, "member_count": 2, "member_serials": ["SN-…", "SN-…"]},
     "lag_members": {"<member_port_id>": "<aggregate_port_id>"},
     "sub_interfaces": {"<child_port_id>": "<parent_port_id>"},
     "vlans": {"modes": {"access": 2, "tagged": 1}, "untagged": {"1": 2}, "tagged": {"20": 1}}
   }
   ```

   `vlans` counts the ports per NetBox 802.1Q mode, and the ports per untagged and tagged VLAN
   number, as the interface sync reads them from the ports response. A bundled recording whose
   ports carry VLAN data must declare it.

   Supported keys are `virtual_chassis`, `lag_members`, `sub_interfaces`, `transceivers`,
   `serial_ports`, `oob`, and `vlans`. Include only what the shape exercises. The validator rejects
   unknown keys so a typo cannot silently skip the outcome assertion. Capture submissions can
   omit `expected`; every recording promoted into the bundled test set must include it.
3. Validate and refresh the novelty manifest:

   ```console
   python manage.py librenms_recordings --validate netbox_librenms_plugin/data_shapes/recordings/<name>.json
   python manage.py librenms_recordings --rebuild-manifest
   ```

4. Run the suite — the new recording is now a test:

   ```console
   pytest netbox_librenms_plugin/tests/test_recordings.py
   ```

## The `librenms_recordings` command

- `--validate PATH` — schema-check a recording, re-run the PII safety-net, and report novelty.
  Exits non-zero on a schema or PII failure (suitable for CI/pre-commit).
- `--rebuild-manifest` — regenerate `netbox_librenms_plugin/data_shapes/recordings/manifest.json` (the
  novelty reference the capture view reads).
- `--list` — print each bundled recording with its computed signature.

## CI guards

The standard test run (`.github/workflows/test.yaml`) covers data shapes: every recording's
schema and outcomes are asserted, every bundled recording is checked to carry no residual PII,
and `manifest.json` is checked to be in sync with the recordings (so it never goes stale).

## Recording regular expressions

Recording LAG and SAP patterns use RE2 for signature generation, compression,
anonymization and replay. Lookaround and backreferences are not supported. Invalid
patterns are excluded. RE2 treats `\d` as ASCII digits and `$` as the end of the
text, including when it ends in a newline.

Use at most 100 patterns per map and 200 characters per pattern. Each compiled
program has a 1 MiB RE2 memory budget. Malformed Unicode patterns are excluded.
For a name with malformed Unicode (for example, a lone surrogate),
`name_matches_lag_pattern()` returns `False`. A direct `search()` on a compiled pattern raises
`UnicodeEncodeError` for that name, so match names through the helper.
