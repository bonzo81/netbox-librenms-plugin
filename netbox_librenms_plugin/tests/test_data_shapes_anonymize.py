"""Tests for data-shape anonymization: PII scrubbed, logic fields preserved, deterministic, replayable."""

from copy import deepcopy
from ipaddress import ip_address, ip_network
from itertools import islice, product
import json
import re

import pytest

from netbox_librenms_plugin.data_shapes.anonymize import anonymize_recording, find_pii, pseudonymize_os
from netbox_librenms_plugin.serial_utils import map_sensors_to_serial_links
from netbox_librenms_plugin.tests.recordings import load_recording


# The allocator draws from every IPv4 documentation range (see _DOC_IPV4_PREFIXES), so a test
# asserts "this is a documentation address", never one particular range.
_DOC_NETWORKS = tuple(ip_network(n) for n in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24", "2001:db8::/32"))


_STACK_RECORDING_ID = load_recording("cisco-stackwise-3member")["device_id"]


def _is_doc_address(value):
    return any(ip_address(value.split("/")[0]) in network for network in _DOC_NETWORKS)


def _ports(*port_dicts):
    return {
        "schema_version": 1,
        "name": "synthetic",
        "device_id": 1,
        "responses": {"GET /api/v0/devices/1/ports": {"status": "ok", "ports": list(port_dicts)}},
    }


def _response(recording, route):
    """Read a host response through the recording's current device ID."""
    route = re.sub(r"(/(?:devices|inventory)/)[0-9]+", rf"\g<1>{recording['device_id']}", route)
    return recording["responses"][route]


def test_anonymization_normalizes_unstructured_meta():
    recording = _ports({"port_id": 1, "ifName": "eth0", "ifType": "ethernetCsmacd"})
    recording["meta"] = "unstructured"

    anonymized = anonymize_recording(recording)

    assert anonymized["meta"] == {}
    assert recording["meta"] == "unstructured"


def test_snmp_engine_identifier_is_scrubbed_and_rejected_before_anonymization():
    recording = _ports(
        {
            "port_id": 1,
            "ifName": "eth0",
            "ifType": "ethernetCsmacd",
            "snmpEngineID": "80 00 00 00 02 00 00 00 00 01",
        }
    )
    path = "GET /api/v0/devices/1/ports"

    findings = find_pii(recording)
    anonymized = anonymize_recording(recording)

    assert any(finding["path"].endswith("snmpEngineID") for finding in findings)
    assert _response(anonymized, path)["ports"][0]["snmpEngineID"] == ""
    assert find_pii(anonymized) == []


def test_logic_bearing_fields_preserved():
    """Interface names/types and ENTITY-MIB class/index/position survive verbatim."""
    rec = load_recording("cisco-stackwise-3member")
    anon = anonymize_recording(rec)

    root = _response(anon, f"GET /api/v0/inventory/{_STACK_RECORDING_ID}?entPhysicalContainedIn=0")["inventory"][0]
    assert root["entPhysicalClass"] == "stack"
    assert root["entPhysicalIndex"] == 1

    members = _response(anon, f"GET /api/v0/inventory/{_STACK_RECORDING_ID}?entPhysicalContainedIn=1")["inventory"]
    # Positions and indices (drive VC member ordering) are untouched.
    assert [m["entPhysicalParentRelPos"] for m in members] == [0, 1, 2]
    assert [m["entPhysicalIndex"] for m in members] == [100, 200, 300]
    assert all(m["entPhysicalClass"] == "chassis" for m in members)


def test_serials_pseudonymized_and_deterministic():
    """Serials become SN-<hash>, the same input maps to the same fake, distinct inputs differ."""
    rec = load_recording("cisco-stackwise-3member")
    a1 = anonymize_recording(rec)
    a2 = anonymize_recording(rec)

    key = f"GET /api/v0/inventory/{_STACK_RECORDING_ID}?entPhysicalContainedIn=1"
    serials1 = [m["entPhysicalSerialNum"] for m in _response(a1, key)["inventory"]]
    serials2 = [m["entPhysicalSerialNum"] for m in _response(a2, key)["inventory"]]

    assert all(s.startswith("SN-") for s in serials1)
    original_serials = [m["entPhysicalSerialNum"] for m in _response(rec, key)["inventory"]]
    assert set(serials1).isdisjoint(original_serials)
    assert serials1 == serials2  # deterministic
    assert len(set(serials1)) == 3  # distinct originals stay distinct


@pytest.mark.parametrize("serial", ["12", 12, "A-1"])
def test_offline_anonymization_does_not_give_identity_to_an_unadmitted_serial(serial):
    from netbox_librenms_plugin.serial_identity import display, is_identity, plain_context

    recording = _ports({"entPhysicalSerialNum": serial})

    anonymized = anonymize_recording(recording)

    stored = _response(anonymized, "GET /api/v0/devices/1/ports")["ports"][0]["entPhysicalSerialNum"]
    assert not is_identity(serial, plain_context())
    # The serial stays reported, so a reader still tells it apart from a blank one.
    assert display(stored) and display(stored) != display(serial)
    assert not is_identity(stored, plain_context())


def test_cross_reference_serial_preserved():
    """A device serial that equals a stack-member serial must map to the SAME pseudonym."""
    rec = load_recording("cisco-stackwise-3member")
    # Sanity: the fixture's device serial equals member #100's serial.
    dev_serial = rec["responses"][f"GET /api/v0/devices/{_STACK_RECORDING_ID}"]["devices"][0]["serial"]
    key = f"GET /api/v0/inventory/{_STACK_RECORDING_ID}?entPhysicalContainedIn=1"
    member_serial = rec["responses"][key]["inventory"][0]["entPhysicalSerialNum"]
    assert dev_serial == member_serial

    anon = anonymize_recording(rec)
    anon_dev = _response(anon, f"GET /api/v0/devices/{_STACK_RECORDING_ID}")["devices"][0]["serial"]
    anon_member = _response(anon, key)["inventory"][0]["entPhysicalSerialNum"]
    assert anon_dev != dev_serial
    assert anon_dev == anon_member  # cross-reference intact → master detection still works


def test_numeric_serials_are_masked_and_share_string_identity():
    from netbox_librenms_plugin.serial_identity import display, is_identity, plain_context

    recording = {
        "schema_version": 1,
        "name": "numeric-serials",
        "device_id": 1,
        "responses": {
            "GET /api/v0/devices/1": {"devices": [{"serial": 12345678}]},
            "GET /api/v0/inventory/1/all": {"inventory": [{"entPhysicalSerialNum": "12345678"}]},
            "GET /api/v0/devices/1/transceivers": {"transceivers": [{"serial": 0}]},
        },
        "expected": {"virtual_chassis": {"member_serials": [12345678, "12345678", 0, "0", None, "-"]}},
    }

    anon = anonymize_recording(recording)

    device_serial = _response(anon, "GET /api/v0/devices/1")["devices"][0]["serial"]
    inventory_serial = _response(anon, "GET /api/v0/inventory/1/all")["inventory"][0]["entPhysicalSerialNum"]
    transceiver_serial = _response(anon, "GET /api/v0/devices/1/transceivers")["transceivers"][0]["serial"]
    expected_serials = anon["expected"]["virtual_chassis"]["member_serials"]
    assert device_serial == inventory_serial == expected_serials[0] == expected_serials[1]
    assert transceiver_serial == expected_serials[2] == expected_serials[3]
    assert device_serial.startswith("SN-")
    assert isinstance(transceiver_serial, str) and transceiver_serial != "0"
    assert display(transceiver_serial) and not is_identity(transceiver_serial, plain_context())
    assert device_serial != transceiver_serial
    assert expected_serials[4:] == [None, "-"]
    assert find_pii(anon) == []


def test_expected_member_serials_follow_anonymized_inventory():
    rec = load_recording("juniper-vc-2member")
    original = rec["expected"]["virtual_chassis"]["member_serials"]

    anon = anonymize_recording(rec)

    key = "GET /api/v0/inventory/1001?entPhysicalContainedIn=10"
    inventory_serials = [row["entPhysicalSerialNum"] for row in _response(anon, key)["inventory"]]
    expected_serials = anon["expected"]["virtual_chassis"]["member_serials"]
    assert expected_serials == inventory_serials
    assert expected_serials != original
    assert rec["expected"]["virtual_chassis"]["member_serials"] == original


@pytest.mark.parametrize(
    "serial",
    [
        ["ASSET123"],
        [["ASSET123"]],
        {"value": "ASSET123"},
        [{"value": "ASSET123"}],
        {"ASSET123": True},
        [{"ASSET123": None}],
        {"id": "ASSET123"},
    ],
)
def test_a_malformed_serial_value_is_pseudonymized_and_reads_the_serial_context(serial):
    from netbox_librenms_plugin.data_shapes.anonymize import has_serial_input

    recording = _ports({"entPhysicalSerialNum": serial})
    recording["expected"] = {"virtual_chassis": {"member_serials": [serial]}}

    anonymized = anonymize_recording(recording)

    assert has_serial_input(recording)
    assert "ASSET123" not in json.dumps(anonymized)
    stored = _response(anonymized, "GET /api/v0/devices/1/ports")["ports"][0]["entPhysicalSerialNum"]
    assert stored == anonymized["expected"]["virtual_chassis"]["member_serials"][0]
    assert type(stored) is type(serial)


def test_a_serial_object_keeps_every_entry_without_its_keys():
    serial = {"A": 1, "B": 2, "ASSET123": 3, " ASSET123 ": 4}
    recording = _ports({"entPhysicalSerialNum": serial})

    first = anonymize_recording(recording, salt="keys")
    second = anonymize_recording(recording, salt="keys")

    stored = _response(first, "GET /api/v0/devices/1/ports")["ports"][0]["entPhysicalSerialNum"]
    assert len(stored) == len(serial)
    assert not set(stored) & set(serial)
    assert "ASSET123" not in json.dumps(first)
    assert first["responses"] == second["responses"]


@pytest.mark.parametrize(("field", "prefix"), [("hostname", "device-"), ("ifName", "iface-")])
def test_a_scalar_in_a_list_takes_the_rule_of_the_lists_field(field, prefix):
    recording = _ports({field: ["core-rtr01"]})

    anonymized = anonymize_recording(recording, salt="s")

    port = _response(anonymized, "GET /api/v0/devices/1/ports")["ports"][0]
    assert "core-rtr01" not in json.dumps(anonymized)
    assert port[field][0].startswith(prefix)


def test_hostname_and_model_pseudonymized():
    """hostname/sysName → device-<hash>; hardware/model SKU → MODEL-<hash>."""
    rec = load_recording("cisco-stackwise-3member")
    anon = anonymize_recording(rec)
    dev = _response(anon, f"GET /api/v0/devices/{_STACK_RECORDING_ID}")["devices"][0]

    assert dev["hostname"].startswith("device-")
    assert dev["sysName"].startswith("device-")
    assert dev["hardware"].startswith("MODEL-")
    assert "WS-C3750X" not in dev["hardware"]


def test_features_field_pseudonymized_like_version():
    """Verify that features uses an fw-<hash> pseudonym to hide the exact platform and version."""
    rec = {
        "schema_version": 1,
        "name": "synthetic",
        "device_id": 1,
        "responses": {
            "GET /api/v0/devices/1": {
                "status": "ok",
                "devices": [{"device_id": 1, "hostname": "h", "os": "linux", "features": "Ubuntu 22.04"}],
            }
        },
    }
    anon = anonymize_recording(rec)
    feat = _response(anon, "GET /api/v0/devices/1")["devices"][0]["features"]
    assert feat.startswith("fw-")
    assert "Ubuntu" not in feat


def test_inventory_model_name_is_pseudonymized():
    """Inventory model names use the same token format as device hardware."""
    rec = load_recording("cisco-stackwise-3member")
    anon = anonymize_recording(rec)

    members = _response(anon, f"GET /api/v0/inventory/{_STACK_RECORDING_ID}?entPhysicalContainedIn=1")["inventory"]
    model_names = [m.get("entPhysicalModelName") for m in members if m.get("entPhysicalModelName")]
    assert model_names
    assert all(re.fullmatch(r"MODEL-[0-9a-f]{6}", name) for name in model_names)


def test_model_skus_share_one_token_across_fields_and_case_variants():
    recording = {
        "device_id": 1,
        "responses": {
            "GET /api/v0/devices/1": {"devices": [{"hardware": "  SKU-48P  "}]},
            "GET /api/v0/inventory/1/all": {"inventory": [{"entPhysicalModelName": "sku-48p"}]},
            "GET /api/v0/devices/1/transceivers": {"transceivers": [{"model": "Sku-48P"}]},
            "GET /api/v0/devices/1/links": {"links": [{"remote_platform": "SKU-48P"}]},
        },
    }

    anonymized = anonymize_recording(recording, salt="model-identity")
    token = _response(anonymized, "GET /api/v0/devices/1")["devices"][0]["hardware"]

    assert re.fullmatch(r"MODEL-[0-9a-f]{6}", token)
    assert _response(anonymized, "GET /api/v0/inventory/1/all")["inventory"][0]["entPhysicalModelName"] == token
    assert _response(anonymized, "GET /api/v0/devices/1/transceivers")["transceivers"][0]["model"] == token
    assert _response(anonymized, "GET /api/v0/devices/1/links")["links"][0]["remote_platform"] == token
    assert anonymized == anonymize_recording(recording, salt="model-identity")
    assert (
        token
        != _response(anonymize_recording(recording, salt="other-models"), "GET /api/v0/devices/1")["devices"][0][
            "hardware"
        ]
    )


def test_distinct_model_skus_get_distinct_tokens():
    recording = _ports({"entPhysicalModelName": "SKU-48P"}, {"model": "SKU-24T"})

    rows = _response(anonymize_recording(recording), "GET /api/v0/devices/1/ports")["ports"]
    tokens = [rows[0]["entPhysicalModelName"], rows[1]["model"]]

    assert all(re.fullmatch(r"MODEL-[0-9a-f]{6}", token) for token in tokens)
    assert len(set(tokens)) == 2


def test_ip_mac_geo_location_freetext_scrubbed():
    """IP→doc range, MAC→synthetic, lat/lng→null, location→Lab, ifAlias→empty."""
    rec = _ports(
        {
            "port_id": 1,
            "ifName": "Gi0/1",
            "ifType": "ethernetCsmacd",
            "ifPhysAddress": "aa:bb:cc:dd:ee:ff",
            "ifAlias": "uplink to corp-core in rack 4",
        }
    )
    rec["responses"]["GET /api/v0/devices/1"] = {
        "status": "ok",
        "devices": [{"device_id": 1, "ip": "10.1.2.3", "lat": 51.5, "lng": -0.12, "location": "London DC, Floor 3"}],
    }
    anon = anonymize_recording(rec)

    dev = _response(anon, "GET /api/v0/devices/1")["devices"][0]
    assert _is_doc_address(dev["ip"]) and dev["ip"] != "10.1.2.3"
    assert dev["lat"] is None and dev["lng"] is None
    assert dev["location"] == "Lab"

    port = _response(anon, "GET /api/v0/devices/1/ports")["ports"][0]
    assert port["ifPhysAddress"].startswith("02:00:00:")
    assert port["ifAlias"] == ""
    # Logic fields on the same row preserved.
    assert port["ifName"] == "Gi0/1"
    assert port["ifType"] == "ethernetCsmacd"


def test_ipv4_with_prefix_keeps_prefix_length():
    """An address carrying a /prefix keeps the prefix after the host part is anonymized."""
    rec = _ports()
    rec["responses"]["GET /api/v0/devices/1"] = {"status": "ok", "devices": [{"device_id": 1, "ip": "10.9.9.9/24"}]}
    anon = anonymize_recording(rec)
    ip = _response(anon, "GET /api/v0/devices/1")["devices"][0]["ip"]
    assert _is_doc_address(ip) and ip.endswith("/24")


def _vrf_recording():
    """A recording carrying the VRF, IP and links rows the new capture records."""
    return {
        "schema_version": 1,
        "name": "vrf-synthetic",
        "device_id": 5,
        "responses": {
            "GET /api/v0/devices/5/ports": {
                "status": "ok",
                "ports": [{"port_id": 485, "ifName": "1/1/c1/1", "ifVrf": 7}],
            },
            "GET /api/v0/routing/vrf": {
                "status": "ok",
                "vrfs": [
                    {
                        "vrf_id": 7,
                        "vrf_oid": "8.77.103.109.116.45.118.114.102",
                        "vrf_name": "Mgmt-vrf",
                        "bgpLocalAs": 64512,
                        "mplsVpnVrfRouteDistinguisher": "64513:42",
                        "mplsVpnVrfDescription": "Customer A handover, contact jane@corp.example",
                        "device_id": 5,
                    },
                    {
                        "vrf_id": 5,
                        "vrf_oid": "1",
                        "vrf_name": "Base",
                        "bgpLocalAs": 64512,
                        "mplsVpnVrfRouteDistinguisher": None,
                        "mplsVpnVrfDescription": "",
                        "device_id": 5,
                    },
                ],
            },
            "GET /api/v0/devices/5/ip": {
                "status": "ok",
                "addresses": [
                    {
                        "ipv4_address_id": 64,
                        "ipv4_address": "192.0.2.34",
                        "ipv4_prefixlen": 31,
                        "ipv4_network_id": 54,
                        "port_id": 485,
                        "context_name": "CUSTOMER-A-VRF",
                    }
                ],
            },
            "GET /api/v0/devices/5/links": {
                "status": "ok",
                "links": [
                    {
                        "id": 23,
                        "local_port_id": 485,
                        "local_device_id": 5,
                        "remote_port_id": 6917,
                        "remote_device_id": 1,
                        "active": 1,
                        "protocol": "lldp",
                        "remote_hostname": "edge.example.test",
                        "remote_port": "swp7",
                        "remote_platform": "x86-64-ufispace-s9610-36d-r0",
                        "remote_version": "Arrcus Operating System (ArcOS) 4.2.1",
                    }
                ],
            },
        },
    }


def test_vrf_join_keys_remapped_and_name_pseudonymized():
    """ifVrf/vrf_id join the IP row to its VRF; the NAME is customer data and must not survive."""
    anon = anonymize_recording(_vrf_recording())

    port = _response(anon, "GET /api/v0/devices/5/ports")["ports"][0]

    vrfs = _response(anon, "GET /api/v0/routing/vrf")["vrfs"]
    assert port["ifVrf"] == vrfs[0]["vrf_id"]
    assert len({row["vrf_id"] for row in vrfs}) == 2
    assert {row["vrf_id"] for row in vrfs}.isdisjoint({7, 5})
    assert vrfs[0]["vrf_name"] != "Mgmt-vrf"
    assert vrfs[0]["vrf_name"]


def test_nokia_base_vrf_name_preserved_verbatim():
    """The rule that "Base" is the global instance and not a VRF is a logic rule a fixture has to express."""
    anon = anonymize_recording(_vrf_recording())

    vrfs = _response(anon, "GET /api/v0/routing/vrf")["vrfs"]
    assert vrfs[1]["vrf_name"] == "Base"


def test_vrf_oid_does_not_leak_the_vrf_name():
    """The SNMP index encodes the name in ASCII: 8.77.103.109… decodes to "Mgmt-vrf"."""
    anon = anonymize_recording(_vrf_recording())

    vrf_oid = _response(anon, "GET /api/v0/routing/vrf")["vrfs"][0]["vrf_oid"]
    decoded = "".join(chr(int(part)) for part in vrf_oid.split(".")[1:] if part.isdigit())
    assert "Mgmt-vrf" not in decoded


def test_route_distinguisher_remapped_and_description_scrubbed():
    """The RD carries an ASN or an IP; the description is free text read by nothing."""
    anon = anonymize_recording(_vrf_recording())

    vrfs = _response(anon, "GET /api/v0/routing/vrf")["vrfs"]
    assert vrfs[0]["mplsVpnVrfRouteDistinguisher"] != "64513:42"
    assert ":" in vrfs[0]["mplsVpnVrfRouteDistinguisher"]
    assert vrfs[1]["mplsVpnVrfRouteDistinguisher"] is None
    assert vrfs[0]["mplsVpnVrfDescription"] == ""


def test_vrf_local_asn_pseudonymized_like_every_other_asn():
    anon = anonymize_recording(_vrf_recording())

    assert _response(anon, "GET /api/v0/routing/vrf")["vrfs"][0]["bgpLocalAs"] != 64512


def test_ip_rows_are_documentation_addresses_with_their_prefix_kept():
    """ipv4_address is the real routable address; ipv4_prefixlen is what the reader parses."""
    anon = anonymize_recording(_vrf_recording())

    row = _response(anon, "GET /api/v0/devices/5/ip")["addresses"][0]
    assert row["ipv4_address"] != "192.0.2.34"
    assert _is_doc_address(row["ipv4_address"])
    assert row["ipv4_prefixlen"] == 31
    assert row["port_id"] == _response(anon, "GET /api/v0/devices/5/ports")["ports"][0]["port_id"]
    assert row["context_name"] == ""


def test_link_rows_keep_their_join_keys_and_lose_the_neighbour_identity():
    """The cables tab keys on the port ids and the protocol; the rest names a real neighbour."""
    anon = anonymize_recording(_vrf_recording())

    link = _response(anon, "GET /api/v0/devices/5/links")["links"][0]
    assert link["local_port_id"] == _response(anon, "GET /api/v0/devices/5/ports")["ports"][0]["port_id"]
    assert link["remote_port_id"] != 6917
    assert link["local_device_id"] == anon["device_id"]
    assert link["remote_device_id"] != 1
    assert link["protocol"] == "lldp"
    assert link["remote_hostname"] != "edge.example.test"
    assert link["remote_platform"] != "x86-64-ufispace-s9610-36d-r0"
    assert "ArcOS" not in link["remote_version"]


def test_find_pii_clean_on_an_anonymized_vrf_recording():
    """The whole new surface must pass the residual-PII sweep."""
    assert find_pii(anonymize_recording(_vrf_recording())) == []


def test_vrf_anonymization_is_deterministic():
    """A recording re-anonymized with the same salt must produce identical output."""
    first = anonymize_recording(_vrf_recording())
    second = anonymize_recording(_vrf_recording())

    assert first["responses"] == second["responses"]


def test_documentation_addresses_are_unique_within_a_recording():
    """Two real addresses colliding onto one would make a fixture claim a duplicate that is not there."""
    addresses = [{"port_id": index, "ipv4_address": f"10.{index // 256}.{index % 256}.1"} for index in range(300)]
    recording = {
        "schema_version": 1,
        "name": "many-addresses",
        "device_id": 1,
        "responses": {"GET /api/v0/devices/1/ip": {"status": "ok", "addresses": addresses}},
    }

    anon = anonymize_recording(recording)

    mapped = [row["ipv4_address"] for row in _response(anon, "GET /api/v0/devices/1/ip")["addresses"]]
    assert len(set(mapped)) == len(addresses)


def test_the_same_address_still_maps_to_one_pseudonym():
    """
    Uniqueness must not break the join: equal inputs stay equal.

    A real device does repeat an address — one fe80:: link-local sits on hundreds of sub-interfaces
    — so the allocator deduplicates by input, never by output position.
    """
    recording = {
        "schema_version": 1,
        "name": "repeated-address",
        "device_id": 1,
        "responses": {
            "GET /api/v0/devices/1/ip": {
                "status": "ok",
                "addresses": [
                    {"port_id": 1, "ipv4_address": "10.0.0.1"},
                    {"port_id": 2, "ipv4_address": "10.0.0.1"},
                    {"port_id": 3, "ipv4_address": "10.0.0.2"},
                ],
            }
        },
    }

    rows = _response(anonymize_recording(recording), "GET /api/v0/devices/1/ip")["addresses"]

    assert rows[0]["ipv4_address"] == rows[1]["ipv4_address"]
    assert rows[2]["ipv4_address"] != rows[0]["ipv4_address"]


def test_equivalent_ipv6_spellings_share_one_pseudonym():
    recording = {
        "schema_version": 1,
        "name": "equivalent-ipv6",
        "device_id": 1,
        "responses": {
            "GET /api/v0/devices/1/ip": {
                "status": "ok",
                "addresses": [
                    {"port_id": 1, "ipv6_address": "2001:db8::abcd"},
                    {"port_id": 2, "ipv6_compressed": "2001:0DB8:0000:0000:0000:0000:0000:ABCD"},
                    {"port_id": 3, "ip_address": " 2001:db8::abcd ", "prefix_length": 64},
                ],
            }
        },
    }

    rows = _response(anonymize_recording(recording), "GET /api/v0/devices/1/ip")["addresses"]

    assert rows[0]["ipv6_address"] == rows[1]["ipv6_compressed"]
    assert rows[0]["ipv6_address"] == rows[2]["ip_address"]


def test_documentation_addresses_do_not_use_the_stubs_oob_block():
    """The replay stub gives its synthesized OOB controllers 198.51.100.x; a clash is a duplicate alias."""
    addresses = [{"port_id": index, "ipv4_address": f"10.1.{index}.1"} for index in range(120)]
    recording = {
        "schema_version": 1,
        "name": "oob-block",
        "device_id": 1,
        "responses": {"GET /api/v0/devices/1/ip": {"status": "ok", "addresses": addresses}},
    }

    anon = anonymize_recording(recording)

    mapped = [row["ipv4_address"] for row in _response(anon, "GET /api/v0/devices/1/ip")["addresses"]]
    assert not any(address.startswith("198.51.100.") for address in mapped)


def test_find_pii_passes_clean_anonymized_recording():
    """A field-rule-anonymized recording carries no residual IP/MAC/email."""
    rec = load_recording("cisco-lag-and-subinterface")
    anon = anonymize_recording(rec)
    assert find_pii(anon) == []


def test_entity_name_rule_removes_residual_pii():
    """ENTITY-MIB display text must be scrubbed before the residual PII scan."""
    rec = _ports({"port_id": 1, "ifName": "Gi0/1", "ifType": "ethernetCsmacd", "entPhysicalName": "mgmt 10.4.5.6"})
    rec["responses"]["GET /api/v0/devices/1"] = {
        "status": "ok",
        "devices": [{"device_id": 1, "sysContact": "noc@example.com"}],
    }
    anon = anonymize_recording(rec)

    kinds = {(f["kind"], f["value"]) for f in find_pii(anon)}
    assert ("ipv4", "10.4.5.6") not in kinds
    assert not any(f["kind"] == "email" for f in find_pii(anon))


def test_find_pii_flags_ip_and_fqdn_in_sysdescr():
    """Residual IP/FQDN in a scrubbed-free-text sysDescr is a real leak: it must NOT be IP-exempt."""
    rec = {
        "name": "r",
        "responses": {
            "GET /api/v0/devices/1": {
                "status": "ok",
                "devices": [{"device_id": 1, "sysDescr": "Cisco IOS at 10.4.5.6, mgmt router.corp.example.net"}],
            }
        },
    }
    kinds = {(f["kind"], f["value"]) for f in find_pii(rec)}
    assert ("ipv4", "10.4.5.6") in kinds
    assert ("fqdn", "router.corp.example.net") in kinds


def test_entity_name_rule_removes_dotless_domain_email():
    """An ENTITY-MIB display name must not retain a dotless-domain email."""
    rec = _ports({"port_id": 1, "ifName": "Gi0/1", "entPhysicalName": "maintained by netops@corp"})
    anon = anonymize_recording(rec)

    emails = {f["value"] for f in find_pii(anon) if f["kind"] == "email"}
    assert "netops@corp" not in emails


def test_email_regex_is_not_redos_prone():
    """The dotless-email relaxation must stay linear (no exponential domain-label or quadratic local backtracking)."""
    import time

    from netbox_librenms_plugin.data_shapes import anonymize

    # (1) The exponential domain-label shape CodeQL flagged (py/redos): the label class must not
    # overlap the '.' separator. (2) A long no-'@' run must not blow up the local part quadratically.
    for evil in ("a@b" + "-." * 26, "a." * 15000 + " "):
        t0 = time.time()
        anonymize._EMAIL_RE.search(evil)
        elapsed = time.time() - t0
        assert elapsed < 1.0, f"_EMAIL_RE took {elapsed:.2f}s on {evil[:6]}...-style input (ReDoS)"


def test_find_pii_does_not_echo_secret_value_after_redaction():
    """A secret-keyed value that also looks like PII must be redacted once, never re-reported with the raw secret echoed."""
    rec = _ports()
    rec["responses"]["GET /api/v0/devices/1"] = {
        "status": "ok",
        # 'authkey' is a secret-key hint; the value also matches the email regex.
        "devices": [{"device_id": 1, "snmp_authkey": "admin@corp.example.com"}],
    }

    findings = find_pii(rec)

    secret_findings = [f for f in findings if f["path"].endswith("snmp_authkey")]
    # The secret key is reported exactly once, redacted — never recursed into and re-flagged.
    assert len(secret_findings) == 1, findings
    assert secret_findings[0]["kind"] == "credential"
    assert secret_findings[0]["value"] == "<redacted>"
    assert secret_findings[0]["path"].endswith("snmp_authkey")
    # The raw secret value is never echoed (neither verbatim nor as an "email" finding).
    assert not any(f["value"] == "admin@corp.example.com" for f in findings)
    assert not any(f["kind"] == "email" for f in findings)


def test_find_pii_redacts_nested_secret_container_without_echoing_children():
    """A secret-keyed dict/list value is redacted once and not recursed into, so its child PII never surfaces."""
    rec = _ports()
    rec["responses"]["GET /api/v0/devices/1"] = {
        "status": "ok",
        # 'community' is a secret-key hint; here the value is a nested container whose children look
        # like PII (email + public IP). Pre-fix, scan() recursed into the dict and re-reported those
        # children, echoing the secret's contents.
        "devices": [{"device_id": 1, "snmp_community": {"primary": "admin@corp.example.com", "host": "8.8.8.8"}}],
    }

    findings = find_pii(rec)

    secret_findings = [f for f in findings if "snmp_community" in f["path"]]
    # The secret container is reported exactly once, redacted — never recursed into.
    assert len(secret_findings) == 1, findings
    assert secret_findings[0]["kind"] == "credential"
    assert secret_findings[0]["value"] == "<redacted>"
    assert "snmp_community" in secret_findings[0]["path"]
    # No child PII leaks out of the redacted secret.
    assert not any(f["value"] == "admin@corp.example.com" for f in findings)
    assert not any(f["kind"] == "email" for f in findings)
    assert not any(f["value"] == "8.8.8.8" for f in findings)


def test_find_pii_flags_snake_case_secret_keys():
    """Snake_case secret-key variants (api_key, private_key, auth_key) must be caught by the find_pii denylist."""
    rec = _ports()
    rec["responses"]["GET /api/v0/devices/1"] = {
        "status": "ok",
        "devices": [
            {
                "device_id": 1,
                # Opaque secrets that match no IP/MAC/email pattern — only the key-name denylist
                # can catch them. The substring hints (apikey/authkey/privkey) miss the
                # underscored forms, so pre-fix these slip through entirely.
                "api_key": "AKIAOPAQUESECRET123",
                "private_key": "PRIVATEKEYBLOBxyz",
                "auth_key": "s3cr3tauthvalue",
            }
        ],
    }

    findings = find_pii(rec)

    for key in ("api_key", "private_key", "auth_key"):
        assert any(key in f["path"] and f["kind"] == "credential" and f["value"] == "<redacted>" for f in findings), (
            f"{key} secret value was not flagged"
        )
    # The raw secret values must never be echoed.
    for value in ("AKIAOPAQUESECRET123", "PRIVATEKEYBLOBxyz", "s3cr3tauthvalue"):
        assert not any(f["value"] == value for f in findings)


def test_find_pii_scans_top_level_fields_not_just_responses():
    """find_pii must scan the whole recording — residual PII in a top-level field (name/description/meta) is missed if only `responses` is scanned."""
    rec = _ports()
    rec["description"] = "captured from noc@example.com"  # top-level free text with a residual email
    rec["meta"] = {"note": "mgmt 10.4.5.6"}  # top-level meta with a residual IP

    kinds = {(f["kind"], f["value"]) for f in find_pii(rec)}
    assert ("email", "noc@example.com") in kinds
    assert ("ipv4", "10.4.5.6") in kinds


def test_find_pii_flags_compressed_ipv6():
    """find_pii must catch compressed IPv6 literals (e.g. 2001:4860::1), not only fully-expanded forms — the old regex missed them and they slipped past --validate."""
    rec = _ports({"port_id": 1, "ifName": "Gi0/1", "entPhysicalName": "uplink to 2001:4860::1"})
    kinds = {(f["kind"], f["value"]) for f in find_pii(rec)}
    assert ("ipv6", "2001:4860::1") in kinds


def test_find_pii_ipv6_no_false_positive_on_time_or_doc_range():
    """A plain colon time (12:34:56) is not IPv6, and the documentation range (2001:db8::) is exempt — neither must be flagged."""
    rec = _ports({"port_id": 1, "ifName": "Gi0/1", "entPhysicalName": "boot 12:34:56 doc 2001:DB8::1"})
    assert not any(f["kind"] == "ipv6" for f in find_pii(rec))


def test_find_pii_ipv6_ignores_a_mib_qualified_sensor_type():
    """A "<NAME>-MIB::<table>" sensor type is not an IPv6 address."""
    rec = _ports()
    rec["responses"]["GET /api/v0/resources/sensors"] = {
        "status": "ok",
        "sensors": [
            {"sensor_id": 1, "sensor_type": "OLD-CISCO-TS-MIB::tsLineTable"},
            {"sensor_id": 2, "sensor_type": "CISCO-FAB-MIB::cDead"},
        ],
    }

    assert not any(f["kind"] == "ipv6" for f in find_pii(rec))


@pytest.mark.parametrize(
    ("text", "address"),
    [
        ("uplink to 2001:4860::1", "2001:4860::1"),
        ("full 2001:4860:0:0:0:0:0:8888 end", "2001:4860:0:0:0:0:0:8888"),
        ("::1", "::1"),
        ("peer=2001:4860::2", "2001:4860::2"),
        ("next hop (2001:4860::3)", "2001:4860::3"),
        ("addr 2001:4860:ABCD::FE", "2001:4860:ABCD::FE"),
    ],
)
def test_find_pii_ipv6_still_flags_a_real_address(text, address):
    """Real addresses after a space, "=", "(" or at the start of a value are reported."""
    rec = _ports({"port_id": 1, "ifName": "Gi0/1", "entPhysicalName": text})

    assert ("ipv6", address) in {(f["kind"], f["value"]) for f in find_pii(rec)}


def test_find_pii_ipv6_flags_an_address_glued_to_a_word():
    """An address directly after a word and a colon is still reported, so the check stays fail closed."""
    rec = _ports({"port_id": 1, "ifName": "Gi0/1", "entPhysicalName": "ipv6:2001:4860::1"})

    assert any(f["kind"] == "ipv6" for f in find_pii(rec))


def test_find_pii_ipv6_documentation_exemption_has_a_network_boundary():
    """Only 2001:db8::/32 is documentation space, not adjacent db80 or db8f networks."""
    rec = _ports(
        {
            "port_id": 1,
            "ifName": "Gi0/1",
            "unexpected_address": "safe 2001:0db8::1 unsafe 2001:db80::1 and 2001:db8f::1",
        }
    )

    ipv6_values = {finding["value"].lower() for finding in find_pii(rec) if finding["kind"] == "ipv6"}

    assert "2001:0db8::1" not in ipv6_values
    assert ipv6_values == {"2001:db80::1", "2001:db8f::1"}


def test_find_pii_ignores_oid_and_version_dotted_decimals():
    """SNMP object IDs and version strings are dotted-decimal but not IPs — the safety-net must not flag them."""
    rec = _ports()
    rec["responses"]["GET /api/v0/devices/1"] = {
        "status": "ok",
        "devices": [{"device_id": 1, "sysObjectID": "1.3.6.1.4.1.9.1.2068", "version": "24.4.1.41I-ULH_800ZR"}],
    }
    anon = anonymize_recording(rec)
    assert find_pii(anon) == []


def test_vendor_oids_pseudonymized_under_example_enterprise():
    """sysObjectID/sensor_oid/entPhysicalVendorType lose the vendor enterprise arc, keeping OID shape."""
    rec = _ports()
    rec["responses"]["GET /api/v0/devices/1"] = {
        "status": "ok",
        "devices": [
            {
                "device_id": 1,
                "sysObjectID": ".1.3.6.1.4.1.6527.1.3.17",  # Nokia
                "entPhysicalVendorType": "1.3.6.1.4.1.9.12.3.1.3.1234",  # Cisco (no leading dot)
            }
        ],
    }
    rec["responses"]["GET /api/v0/resources/sensors"] = {
        "status": "ok",
        "sensors": [
            {"sensor_id": 1, "device_id": 1, "sensor_type": "acsSerialPortTable", "sensor_oid": ".1.3.6.1.4.1.10418.1"}
        ],
    }
    anon = anonymize_recording(rec)
    dev = _response(anon, "GET /api/v0/devices/1")["devices"][0]
    sensor = _response(anon, "GET /api/v0/resources/sensors")["sensors"][0]

    # The example-enterprise arc (32473) replaces the real vendor numbers (6527, 9, 10418).
    assert dev["sysObjectID"].startswith(".1.3.6.1.4.1.32473.") and "6527" not in dev["sysObjectID"]
    assert dev["entPhysicalVendorType"].startswith("1.3.6.1.4.1.32473.")  # leading-dot convention preserved
    assert ".9.12." not in dev["entPhysicalVendorType"]
    assert sensor["sensor_oid"].startswith(".1.3.6.1.4.1.32473.") and "10418" not in sensor["sensor_oid"]
    # Deterministic, and find_pii stays clean (the pseudonym is a well-formed OID).
    assert (
        _response(anonymize_recording(rec), "GET /api/v0/devices/1")["devices"][0]["sysObjectID"] == dev["sysObjectID"]
    )
    assert find_pii(anon) == []


def test_asset_id_and_alias_scrubbed():
    """Operator-configurable entPhysicalAssetID / entPhysicalAlias are scrubbed to empty."""
    rec = _ports(
        {
            "port_id": 1,
            "ifName": "Gi0/1",
            "ifType": "ethernetCsmacd",
            "entPhysicalAssetID": "ASSET-2024-1337",
            "entPhysicalAlias": "rackA3-U12-core-rtr",
        }
    )
    port = _response(anonymize_recording(rec), "GET /api/v0/devices/1/ports")["ports"][0]
    assert port["entPhysicalAssetID"] == ""
    assert port["entPhysicalAlias"] == ""


def test_find_pii_still_flags_a_real_ip_next_to_text():
    """A genuine IPv4 embedded in free-form text is still caught."""
    rec = _ports({"port_id": 1, "ifName": "Gi0/1", "ifType": "ethernetCsmacd", "custom_note": "host 10.7.8.9"})
    anon = anonymize_recording(rec)
    assert any(f["kind"] == "ipv4" and f["value"] == "10.7.8.9" for f in find_pii(anon))


def test_entphysical_mfg_name_and_date_anonymized():
    """Vendor entPhysicalMfgName is pseudonymized (hides the platform the os hash masks) and the identifying entPhysicalMfgDate is scrubbed; neither is read by sync logic."""
    rec = _ports()
    rec["responses"]["GET /api/v0/inventory/1?entPhysicalContainedIn=0"] = {
        "status": "ok",
        "inventory": [
            {
                "entPhysicalIndex": 1,
                "entPhysicalClass": "chassis",
                "entPhysicalMfgName": "Cisco Systems Inc.",
                "entPhysicalMfgDate": "2021-03-15,12:00:00.0",
            }
        ],
    }
    key = "GET /api/v0/inventory/1?entPhysicalContainedIn=0"
    item = _response(anonymize_recording(rec), key)["inventory"][0]
    assert item["entPhysicalMfgName"] != "Cisco Systems Inc."  # vendor name no longer verbatim
    assert item["entPhysicalMfgName"].startswith("MFG-")
    assert item["entPhysicalMfgDate"] == ""  # identifying mfg date scrubbed
    # Deterministic, and the safety net stays clean (the pseudonym carries no PII).
    assert _response(anonymize_recording(rec), key)["inventory"][0]["entPhysicalMfgName"] == item["entPhysicalMfgName"]
    assert find_pii(anonymize_recording(rec)) == []


def test_entphysical_name_and_descr_are_pseudonymized():
    """ENTITY-MIB display text is identifying data, not a public catalog key."""
    rec = _ports()
    rec["responses"]["GET /api/v0/inventory/1?entPhysicalContainedIn=0"] = {
        "status": "ok",
        "inventory": [{"entPhysicalIndex": 1, "entPhysicalName": "FPC 1", "entPhysicalDescr": "10GBASE-LR SFP+"}],
    }
    key = "GET /api/v0/inventory/1?entPhysicalContainedIn=0"
    item = _response(anonymize_recording(rec), key)["inventory"][0]
    assert item["entPhysicalName"].startswith("entity-")
    assert item["entPhysicalDescr"].startswith("entity-")
    assert item["entPhysicalName"] != item["entPhysicalDescr"]


def test_a_switch_control_board_name_keeps_only_the_scb_prefix():
    """An inventory include rule matches ^SCB, so the prefix survives; the SKU after it never does."""
    key = "GET /api/v0/inventory/1/all"
    rec = _ports()
    rec["responses"][key] = {
        "status": "ok",
        "inventory": [
            {
                "entPhysicalIndex": 114,
                "entPhysicalClass": "backplane",
                "entPhysicalName": "SCBE2-MX-S",
                "entPhysicalDescr": "SCBE2-MX-S",
                "entPhysicalModelName": "750-062572",
            },
            {"entPhysicalIndex": 115, "entPhysicalClass": "backplane", "entPhysicalName": "SCBE-MX-S"},
            {"entPhysicalIndex": 116, "entPhysicalClass": "backplane", "entPhysicalName": "JNP10K-RE1"},
            {"entPhysicalIndex": 117, "entPhysicalClass": "backplane", "entPhysicalName": "scbe2-mx-s"},
        ],
    }

    first = anonymize_recording(rec, salt="scb")
    second = anonymize_recording(first, salt="scb")

    rows = _response(first, key)["inventory"]
    names = [row["entPhysicalName"] for row in rows]
    assert re.fullmatch(r"SCB entity-[0-9a-f]{6}", names[0])
    assert re.fullmatch(r"SCB entity-[0-9a-f]{6}", names[1])
    assert names[0] != names[1]
    # Only the literal, case-sensitive prefix is kept, and only in the name.
    assert re.fullmatch(r"entity-[0-9a-f]{6}", names[2])
    assert re.fullmatch(r"entity-[0-9a-f]{6}", names[3])
    assert re.fullmatch(r"entity-[0-9a-f]{6}", rows[0]["entPhysicalDescr"])
    # The model goes through the shared MODEL-<hash> map like every other model field.
    assert re.fullmatch(r"MODEL-[0-9a-f]{6}", rows[0]["entPhysicalModelName"])
    assert not any(sku in str(first) for sku in ("SCBE2", "SCBE-", "MX-S", "750-062572", "JNP10K"))
    assert [row["entPhysicalName"] for row in _response(second, key)["inventory"]] == names
    assert find_pii(first) == []


def test_entity_descr_keeps_only_the_junos_virtual_chassis_markers():
    """VC detection reads these description markers, so they survive while the rest is replaced."""
    import re

    key = "GET /api/v0/inventory/1/all"
    rec = _ports()
    rec["responses"][key] = {
        "status": "ok",
        "inventory": [
            {"entPhysicalIndex": 1, "entPhysicalDescr": "Juniper Virtual Chassis Switch"},
            {"entPhysicalIndex": 4, "entPhysicalDescr": "FPC 1 Power Supply 0", "entPhysicalName": "FPC 1 PSU"},
            {"entPhysicalIndex": 121, "entPhysicalDescr": "FPC: EX4400-24X @ 1/*/*", "entPhysicalName": "EX4400-24X-S"},
            {"entPhysicalIndex": 271, "entPhysicalDescr": "Routing Engine 1"},
        ],
    }

    first = anonymize_recording(rec)
    second = anonymize_recording(first)

    rows = _response(first, key)["inventory"]
    token = "entity-[0-9a-f]{6}"
    assert re.fullmatch(f"{token} Virtual Chassis", rows[0]["entPhysicalDescr"])
    assert re.fullmatch(f"FPC 1 {token}", rows[1]["entPhysicalDescr"])
    assert re.fullmatch(rf"FPC: {token} @ 1/\*/\*", rows[2]["entPhysicalDescr"])
    assert re.fullmatch(token, rows[3]["entPhysicalDescr"])
    # The markers are read from the description only; names stay fully replaced.
    assert all(re.fullmatch(token, row["entPhysicalName"]) for row in rows if "entPhysicalName" in row)
    assert not any(word in str(rows) for word in ("Juniper", "EX4400", "Power Supply", "Routing"))
    assert _response(second, key)["inventory"] == rows
    assert find_pii(first) == []


def test_entity_descr_keeps_a_terminal_locator_after_the_junos_markers():
    """A Junos description keeps its terminal locator, as the generic ENTITY text does."""
    import re

    key = "GET /api/v0/inventory/1/all"
    rec = _ports()
    rec["responses"][key] = {
        "status": "ok",
        "inventory": [
            {"entPhysicalIndex": 4, "entPhysicalDescr": "FPC 1 Port 1/2/3"},
            {"entPhysicalIndex": 5, "entPhysicalDescr": "FPC slot 2/1"},
            {"entPhysicalIndex": 6, "entPhysicalDescr": "FPC 2 "},
            {"entPhysicalIndex": 7, "entPhysicalDescr": "FPC 3"},
        ],
    }

    first = anonymize_recording(rec)
    rows = _response(first, key)["inventory"]
    token = "entity-[0-9a-f]{6}"
    assert re.fullmatch(f"FPC 1 {token} 1/2/3", rows[0]["entPhysicalDescr"])
    assert re.fullmatch(f"FPC {token} 2/1", rows[1]["entPhysicalDescr"])
    # A description that is only the FPC slot keeps it, as module sync reads it.
    assert [row["entPhysicalDescr"] for row in rows[2:]] == ["FPC 2", "FPC 3"]
    assert _response(anonymize_recording(first), key)["inventory"] == rows
    assert find_pii(first) == []


def _junos_mx_rows():
    """Return Juniper MX rows: an FPC, a PIC and an optic with the locators, plus free text and a malformed locator."""

    def row(index, entity_class, descr, contained_in, name):
        return {
            "entPhysicalIndex": index,
            "entPhysicalClass": entity_class,
            "entPhysicalDescr": descr,
            "entPhysicalName": name,
            "entPhysicalModelName": f"750-00{index}",
            "entPhysicalSerialNum": f"CANARY-SERIAL-{index}",
            "entPhysicalContainedIn": contained_in,
        }

    return [
        row(22, "container", "FPC: MPC7E 3D MRATE-12xQSFPP-XGE-XLGE-CGE @ 1/*/*", 1, "MPC7E-MRATE"),
        row(67, "module", "PIC: MRATE-6xQSFPP-XGE-XLGE-CGE @ 1/0/*", 22, ""),
        row(889, "port", "QSFP-100GBASE-LR4 @ 1/0/2", 71, "QSFP-100GBASE-LR4"),
        row(890, "port", "QSFP-100GBASE-LR4 @ 1/0", 71, "QSFP-100GBASE-LR4"),
        row(891, "port", "core-router-7 uplink @ 1/0/3 spare", 71, "core-router-7"),
    ]


def _anonymized_inventory(rows, salt=""):
    rec = _ports()
    rec["responses"]["GET /api/v0/inventory/1/all"] = {"status": "ok", "inventory": rows}
    anonymized = anonymize_recording(rec, salt=salt)
    return anonymized, _response(anonymized, "GET /api/v0/inventory/1/all")["inventory"]


def test_entity_descr_keeps_the_junos_mx_locators_and_hashes_the_rest():
    """The dangling-parent repair reads the "@ F/P/N" locators, so they survive and the free text does not."""
    first, rows = _anonymized_inventory(_junos_mx_rows(), salt="mx-locators")
    second, again = _anonymized_inventory(rows, salt="mx-locators")

    token = "entity-[0-9a-f]{6}"
    assert re.fullmatch(rf"FPC: {token} @ 1/\*/\*", rows[0]["entPhysicalDescr"])
    assert re.fullmatch(rf"PIC: {token} @ 1/0/\*", rows[1]["entPhysicalDescr"])
    assert re.fullmatch(rf"{token} @ 1/0/2", rows[2]["entPhysicalDescr"])
    # A malformed locator gets the generic slash rule, and a non-terminal one keeps nothing.
    assert re.fullmatch(rf"{token} 1/0", rows[3]["entPhysicalDescr"])
    assert re.fullmatch(token, rows[4]["entPhysicalDescr"])
    text = str(rows)
    assert not any(word in text for word in ("MPC7E", "MRATE", "QSFP", "core-router", "uplink", "CANARY-SERIAL"))
    text_fields = [(row["entPhysicalDescr"], row["entPhysicalName"]) for row in rows]
    assert [(row["entPhysicalDescr"], row["entPhysicalName"]) for row in again] == text_fields
    assert find_pii(first) == []
    assert find_pii(second) == []


# Each raw description and whether the IOS XE front-panel rule pattern finds it.
_FRONT_PANEL_DESCRS = [
    "Front Panel 6 ports Gigabitethernet Module",
    "  Front Panel 3 ports Gigabitethernet Module",
    "front panel 3 ports",
    "Front Panelboard rev 2",
    "Front Panel",
    "Front Panel uplink card @ 1/0/2",
    "16 ports Async Serial NIM",
    "NIM with a Front Panel",
]


def test_entity_descr_keeps_a_leading_front_panel_as_typed_and_hashes_the_rest():
    """A description rule on "^Front Panel" finds the same rows before and after anonymization."""
    rows = [
        {"entPhysicalIndex": index, "entPhysicalName": descr, "entPhysicalDescr": descr}
        for index, descr in enumerate(_FRONT_PANEL_DESCRS, start=1)
    ]
    first, anonymized = _anonymized_inventory(deepcopy(rows), salt="front-panel")
    second, again = _anonymized_inventory(deepcopy(anonymized), salt="front-panel")

    token = "entity-[0-9a-f]{6}"
    descrs = [row["entPhysicalDescr"] for row in anonymized]
    assert re.fullmatch(rf"Front Panel {token}", descrs[0])
    assert re.fullmatch(rf"  Front Panel {token}", descrs[1])
    assert re.fullmatch(rf"front panel {token}", descrs[2])
    assert re.fullmatch(rf"Front Panel{token}", descrs[3])
    assert descrs[4] == "Front Panel"
    assert re.fullmatch(rf"Front Panel {token} @ 1/0/2", descrs[5])
    assert re.fullmatch(token, descrs[6])
    assert re.fullmatch(token, descrs[7])
    # Only the description keeps the prefix.
    assert all(
        re.fullmatch(rf"{token}(?: 1/0/2)?", row["entPhysicalName"]) for row in anonymized if row["entPhysicalName"]
    )
    for pattern in (r"^Front Panel", r"^Front Panel\b", r"(?i)^front panel", r"^\s*Front Panel "):
        assert [bool(re.search(pattern, descr)) for descr in descrs] == [
            bool(re.search(pattern, descr)) for descr in _FRONT_PANEL_DESCRS
        ], pattern
    assert [row["entPhysicalDescr"] for row in again] == descrs
    assert "Gigabitethernet" not in str(anonymized)
    assert find_pii(first) == []
    assert find_pii(second) == []


def test_a_junos_vc_marker_before_a_locator_keeps_its_member_attribution(db):
    """The locator is parsed first and the VC marker rule then reads the prefix, so "FPC 1 " survives."""
    from netbox_librenms_plugin.import_utils.virtual_chassis import attribute_inventory
    from netbox_librenms_plugin.serial_identity import SerialRules
    from netbox_librenms_plugin.tests.conftest import junos_vc_inventory, make_junos_vc_members

    inventory = junos_vc_inventory()
    inventory.append({**inventory[2], "entPhysicalIndex": 5, "entPhysicalDescr": "FPC 1 Power Supply 1 @ 1/0/0"})
    _first, rows = _anonymized_inventory(inventory, salt="vc-locator")
    _second, again = _anonymized_inventory(rows, salt="vc-locator")
    # Serials are hashed on purpose; put them back so only the description decides the result.
    for anonymized, raw in zip(rows, inventory, strict=True):
        anonymized["entPhysicalSerialNum"] = raw["entPhysicalSerialNum"]
    master, member = make_junos_vc_members("vc-locator")

    raw_owners = attribute_inventory(inventory, [master, member], SerialRules.load().for_device(master), "reported")
    anonymized_owners = attribute_inventory(rows, [master, member], SerialRules.load().for_device(master), "reported")

    assert re.fullmatch(r"FPC 1 entity-[0-9a-f]{6} @ 1/0/0", rows[-1]["entPhysicalDescr"])
    assert anonymized_owners == raw_owners
    assert anonymized_owners[-1][0] == member
    assert [row["entPhysicalDescr"] for row in again] == [row["entPhysicalDescr"] for row in rows]


def test_entity_text_preserves_only_supported_terminal_locators():
    """Entity text keeps hierarchy locators but not hostname-like slash labels."""
    rec = _ports()
    rec["responses"]["GET /api/v0/inventory/1/all"] = {
        "status": "ok",
        "inventory": [
            {"entPhysicalIndex": 1, "entPhysicalName": "MDA 1/1 "},
            {"entPhysicalIndex": 2, "entPhysicalName": "XIOM 2/x1\t"},
            {"entPhysicalIndex": 3, "entPhysicalName": "rack12/server3"},
            {"entPhysicalIndex": 4, "entPhysicalName": "1/1/c1"},
        ],
    }

    key = "GET /api/v0/inventory/1/all"
    names = [item["entPhysicalName"] for item in _response(anonymize_recording(rec), key)["inventory"]]

    assert names[0].startswith("entity-") and names[0].endswith(" 1/1")
    assert names[1].startswith("entity-") and names[1].endswith(" 2/x1")
    assert names[2].startswith("entity-") and "rack12/server3" not in names[2]
    assert names[3] == "1/1/c1"


def test_entity_locator_anonymization_preserves_transceiver_nesting_and_is_idempotent():
    """Opaque entity labels must keep the hierarchy used by the real nesting consumer."""
    from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

    inventory = [
        {"entPhysicalIndex": 10, "entPhysicalName": "MDA 1/1 ", "entPhysicalContainedIn": 0},
        {"entPhysicalIndex": 20, "entPhysicalName": "XIOM 2/x1\t", "entPhysicalContainedIn": 0},
        {
            "entPhysicalIndex": 30,
            "entPhysicalName": "1/1/c1",
            "entPhysicalContainedIn": 0,
            "_from_transceiver_api": True,
        },
        {
            "entPhysicalIndex": 40,
            "entPhysicalName": "2/x1/1/c2",
            "entPhysicalContainedIn": 0,
            "_from_transceiver_api": True,
        },
    ]
    rec = _ports()
    rec["responses"]["GET /api/v0/inventory/1/all"] = {"status": "ok", "inventory": inventory}

    first = anonymize_recording(rec)
    second = anonymize_recording(first)
    anonymized_inventory = _response(first, "GET /api/v0/inventory/1/all")["inventory"]
    second_inventory = _response(second, "GET /api/v0/inventory/1/all")["inventory"]
    assert [item["entPhysicalName"] for item in second_inventory] == [
        item["entPhysicalName"] for item in anonymized_inventory
    ]

    BaseModuleTableView._nest_synthetic_transceivers(anonymized_inventory)

    assert anonymized_inventory[2]["entPhysicalContainedIn"] == 10
    assert anonymized_inventory[3]["entPhysicalContainedIn"] == 20


def test_entity_names_are_pseudonymized_with_cross_field_correlation():
    """ENTITY-MIB display text must not expose an internal label."""
    rec = _ports()
    rec["responses"]["GET /api/v0/inventory/1?entPhysicalContainedIn=0"] = {
        "status": "ok",
        "inventory": [
            {
                "entPhysicalIndex": 1,
                "entPhysicalName": "internal-device-01",
                "entPhysicalDescr": "internal-device-01",
            }
        ],
    }

    item = _response(anonymize_recording(rec, salt="test-salt"), "GET /api/v0/inventory/1?entPhysicalContainedIn=0")[
        "inventory"
    ][0]

    assert item["entPhysicalName"] != "internal-device-01"
    assert item["entPhysicalName"].startswith("entity-")
    assert item["entPhysicalDescr"] == item["entPhysicalName"]


def test_entphysical_descr_removes_an_embedded_address():
    """ENTITY-MIB descriptions must remove addresses before a recording is shared."""
    rec = _ports()
    rec["responses"]["GET /api/v0/inventory/1?entPhysicalContainedIn=0"] = {
        "status": "ok",
        "inventory": [
            {"entPhysicalIndex": 1, "entPhysicalName": "FPC 1", "entPhysicalDescr": "uplink to host 10.7.8.9"}
        ],
    }
    anon = anonymize_recording(rec)
    item = _response(anon, "GET /api/v0/inventory/1?entPhysicalContainedIn=0")["inventory"][0]
    assert item["entPhysicalDescr"].startswith("entity-")
    assert not any(f["kind"] == "ipv4" and f["value"] == "10.7.8.9" for f in find_pii(anon))


def test_snmp_credentials_scrubbed():
    """SNMP community / v3 auth+priv secrets in the device row are scrubbed to empty, not leaked."""
    rec = _ports()
    rec["responses"]["GET /api/v0/devices/1"] = {
        "status": "ok",
        "devices": [
            {
                "device_id": 1,
                "community": "s3cr3t-community",
                "authname": "snmpuser",
                "authpass": "authPassw0rd",
                "cryptopass": "privKey12345",
                "authalgo": "SHA",
                "cryptoalgo": "AES",
                "snmpver": "v3",
            }
        ],
    }
    dev = _response(anonymize_recording(rec), "GET /api/v0/devices/1")["devices"][0]
    for field in ("community", "authname", "authpass", "cryptopass", "authalgo", "cryptoalgo", "snmpver"):
        assert dev[field] == "", f"{field} must be scrubbed"


def test_display_name_pseudonymized():
    """The device `display` field (often a real FQDN) is pseudonymized like hostname/sysName."""
    rec = _ports()
    rec["responses"]["GET /api/v0/devices/1"] = {
        "status": "ok",
        "devices": [{"device_id": 1, "display": "core-sw-01.nyc.corp.example.com"}],
    }
    dev = _response(anonymize_recording(rec), "GET /api/v0/devices/1")["devices"][0]
    assert dev["display"].startswith("device-")
    assert "example.com" not in dev["display"]


def test_find_pii_flags_nonempty_value_under_secret_looking_key():
    """A secret under an unexpected key the rules don't scrub is still flagged (value redacted)."""
    rec = _ports()
    rec["responses"]["GET /api/v0/devices/1"] = {
        "status": "ok",
        "devices": [{"device_id": 1, "api_token": "abc123def456"}],
    }
    anon = anonymize_recording(rec)  # api_token isn't in any rule set → survives
    findings = find_pii(anon)
    token_findings = [f for f in findings if f["kind"] == "credential" and f["path"].endswith("api_token")]
    assert token_findings, "an unexpected secret-keyed value must be flagged"
    assert token_findings[0]["value"] == "<redacted>"  # the secret itself is never echoed


def test_salt_changes_pseudonyms():
    """Different salts produce different pseudonyms for the same input."""
    rec = load_recording("cisco-stackwise-3member")
    key = f"GET /api/v0/inventory/{_STACK_RECORDING_ID}?entPhysicalContainedIn=1"
    s_a = _response(anonymize_recording(rec, salt="alpha"), key)["inventory"][0]["entPhysicalSerialNum"]
    s_b = _response(anonymize_recording(rec, salt="beta"), key)["inventory"][0]["entPhysicalSerialNum"]
    assert s_a != s_b


def test_anonymized_recording_still_detects_vc(recording_server, db):
    """An anonymized recording replays to the same VC outcome (member count + position order)."""
    from netbox_librenms_plugin.import_utils.virtual_chassis import detect_virtual_chassis_from_inventory
    from netbox_librenms_plugin.models import LibreNMSSettings

    LibreNMSSettings.objects.update_or_create(pk=1, defaults={"vc_member_name_pattern": "-M{position}"})
    anon = anonymize_recording(load_recording("cisco-stackwise-3member"))
    _server, api = recording_server(anon)
    result = detect_virtual_chassis_from_inventory(api, anon["device_id"])

    assert result is not None
    assert result["member_count"] == 3
    assert [m["position"] for m in result["members"]] == [0, 1, 2]
    # The master is still identified by the (now pseudonymized) device serial matching a member:
    # compare member serials against the anonymized DEVICE endpoint's serial — comparing against
    # members[0] is a tautology (members[0] always equals itself), which would stay green even if
    # anonymization broke the device-serial ↔ member-serial correlation.
    device_serial = _response(anon, f"GET /api/v0/devices/{_STACK_RECORDING_ID}")["devices"][0]["serial"]
    assert any(m["serial"] == device_serial for m in result["members"])


# ── ifName / ifDescr pattern-aware anonymization ──────────────────────────────

import pytest  # noqa: E402


@pytest.mark.parametrize("field", ["display_template", "display_name", "label"])
def test_device_labels_share_the_hostname_pseudonym(field):
    recording = {
        "device_id": 1,
        "responses": {
            "GET /api/v0/devices/1": {
                "devices": [{"hostname": "example-device", "display": "example-device", field: "example-device"}]
            }
        },
    }

    anonymized = anonymize_recording(recording, salt="device-label")
    device = _response(anonymized, "GET /api/v0/devices/1")["devices"][0]

    assert re.fullmatch(r"device-[0-9a-f]{6}", device[field])
    assert device[field] == device["hostname"] == device["display"]
    assert "example-device" not in str(anonymized)
    assert find_pii(anonymized) == []


@pytest.mark.parametrize("field", ["group", "message"])
def test_response_free_text_is_scrubbed(field):
    recording = _ports({field: "example-device"})

    anonymized = anonymize_recording(recording)

    assert _response(anonymized, "GET /api/v0/devices/1/ports")["ports"][0][field] == ""
    assert find_pii(anonymized) == []


@pytest.mark.parametrize(
    "route,method,message",
    [
        ("devices/1/links", "get_device_links", "Device does not have any links"),
        ("devices/1/links", "get_device_links", "Links do not exist"),
        ("devices/1/ip", "get_device_ips", "Device does not have any ip addresses"),
        ("routing/vrf", "get_device_vrfs", "VRFs do not exist"),
        ("resources/sensors", "get_serial_port_sensors", "Sensors do not exist"),
    ],
)
@pytest.mark.parametrize("include_device_name", [False, True])
def test_anonymization_preserves_empty_response_replay(recording_server, route, method, message, include_device_name):
    from netbox_librenms_plugin.data_shapes.envelope import wrap_response

    if include_device_name:
        message = f"device.example.invalid: {message.upper()}"
    recording = {
        "device_id": 1,
        "responses": {f"GET /api/v0/{route}": wrap_response(404, {"status": "error", "message": message})},
    }
    for replay in (recording, anonymize_recording(recording)):
        _server, api = recording_server(replay)
        kwargs = {"sensor_types": {"serial": "Port {N}"}} if method == "get_serial_port_sensors" else {}
        success, result = getattr(api, method)(replay["device_id"], **kwargs)
        assert success, result
        assert (result["links"] if method == "get_device_links" else result) == []
    assert "device.example.invalid" not in str(replay)
    assert find_pii(replay) == []


@pytest.mark.parametrize("field", ["entPhysicalHardwareRev", "revision"])
def test_hardware_revision_text_is_pseudonymized(field):
    recording = _ports({field: "EXAMPLE-SKU-REV-1"})

    anonymized = anonymize_recording(recording)
    revision = _response(anonymized, "GET /api/v0/devices/1/ports")["ports"][0][field]

    assert re.fullmatch(r"fw-[0-9a-f]{6}", revision)
    assert "EXAMPLE-SKU-REV-1" not in str(anonymized)
    assert find_pii(anonymized) == []


@pytest.mark.parametrize("field", ["hardware", "remote_platform", "entPhysicalModelName", "model"])
@pytest.mark.parametrize("value", [0, 123456, 123456.25])
def test_numeric_model_fields_share_the_string_token(field, value):
    recording = _ports({field: value, "entPhysicalModelName": str(value)})
    if field == "entPhysicalModelName":
        recording = _ports({field: value, "model": str(value)})

    row = _response(anonymize_recording(recording), "GET /api/v0/devices/1/ports")["ports"][0]
    token = row["model"] if field == "entPhysicalModelName" else row["entPhysicalModelName"]

    assert row[field] == token
    assert re.fullmatch(r"MODEL-[0-9a-f]{6}", token)


@pytest.mark.parametrize("field", ["entPhysicalModelName", "entPhysicalSerialNum"])
@pytest.mark.parametrize("value", [100, 123456, 123456.25])
@pytest.mark.parametrize("numeric_parent", [True, False])
def test_anonymization_preserves_mixed_numeric_inventory_identity(recording_server, field, value, numeric_parent):
    from netbox_librenms_plugin.serial_identity import SerialRules, plain_context
    from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

    parent = {
        "entPhysicalIndex": 100,
        "entPhysicalName": "Carrier 1",
        "entPhysicalClass": "xioModule",
        "entPhysicalContainedIn": 0,
        "entPhysicalSerialNum": "EXAMPLE-SERIAL",
        "entPhysicalModelName": "EXAMPLE-SKU",
        field: value if numeric_parent else str(value),
    }
    child = {
        **parent,
        "entPhysicalIndex": 200,
        "entPhysicalName": "Card 1",
        "entPhysicalClass": "mdaModule",
        "entPhysicalContainedIn": 100,
        field: str(value) if numeric_parent else value,
    }
    recording = {
        "device_id": 1,
        "responses": {"GET /api/v0/inventory/1": {"status": "ok", "inventory": [parent, child]}},
    }

    for replay in (recording, anonymize_recording(recording, salt="numeric-inventory")):
        _server, api = recording_server(replay)
        ok, inventory = api.get_inventory_filtered(replay["device_id"])
        assert ok
        replay_parent, replay_child = inventory
        index_map = {item["entPhysicalIndex"]: item for item in inventory}
        assert BaseModuleTableView._find_integrating_ancestor(replay_child, index_map, plain_context()) is replay_parent
        view = object.__new__(BaseModuleTableView)
        view._serial_rules = SerialRules(())
        row = view._build_row(replay_child, index_map, {}, {})
        assert row["status"] == "Integrated"
        assert row["integrated_in_index"] == 100
        assert row["can_install"] is False


@pytest.mark.parametrize("field", ["hardware", "remote_platform", "entPhysicalModelName", "model"])
@pytest.mark.parametrize("value", [None, "", "BuIlTiN", "DeFaUlT", "N/A", "Na", "-", "UnKnOwN", "  N/A  "])
def test_model_placeholders_pass_through_unchanged(field, value):
    recording = _ports({field: value})

    anonymized = anonymize_recording(recording)

    assert _response(anonymized, "GET /api/v0/devices/1/ports")["ports"][0][field] == value


@pytest.mark.parametrize("field", ["hardware", "remote_platform", "entPhysicalModelName", "model"])
def test_model_fields_are_exempt_from_address_and_hostname_scans(field):
    recording = _ports({field: "3.9.0.4 optic.example"})

    assert find_pii(recording) == []


_PORT_PATTERNS = [
    "ge-0/0/0.100",
    "xe-4/2/2",
    "ae42",
    "ae10.2221",
    "lag-1",
    "Po12",
    "Po10.100",
    "Bundle-Ether1",
    "GigabitEthernet0/0/0",
    "Te1/5",
    "HundredGigE0/0/0/18",
    "1/1/c31/3",
    "2/x1/1/c1/1",
    "A/1",
    "swp15.3",
    "bond1",
    "eth0",
    "lo0",
    # systemd "predictable" Linux names: the n<phys_port>/f<function> suffix is logic-bearing and
    # must survive in full so sibling NIC ports don't collapse to one truncated token.
    "eno17395np0",
    "ens3f1",
    "enp2s0f1np0",
    "eno1np0.100",
    # Junos digit-less pseudo-interfaces and their sub-units: the base/sub-unit names must both
    # survive so the resolver's name-based pairing (jsrv.1 -> jsrv) is preserved after anonymization.
    "jsrv",
    "jsrv.1",
    "irb",
    "irb.100",
    "gre",
    "ipip",
    "esi",
    "mif",
    "rbeb",
    "vtep",
    "demux0",
    # Linux tunnel devices: the "ip" prefix matches first and the trailing run stops at "t", so
    # without a dedicated rule ip6tnl0 truncates to "ip6" and siblings collapse onto each other.
    "ip6tnl0",
    "ip6gre0",
    "sit0",
    "tunl0",
    "gretap0",
    "erspan0",
]


@pytest.mark.parametrize("name", _PORT_PATTERNS)
def test_port_pattern_ifname_preserved_verbatim(name):
    """A real port-name (slot notation or known vendor prefix) survives anonymization unchanged."""
    rec = _ports({"port_id": 1, "ifName": name, "ifType": "ethernetCsmacd"})
    port = _response(anonymize_recording(rec), "GET /api/v0/devices/1/ports")["ports"][0]
    assert port["ifName"] == name


def test_linux_tunnel_sibling_ports_stay_distinct():
    """
    ip6tnl0 and ip6tnl1 must not both collapse to the truncated ip6 token.

    A collapse makes _build_name_index mark the token ambiguous and drop it, which loses
    name-based retention and pairing for every tunnel on the device.
    """
    rec = _ports(
        {"port_id": 1, "ifName": "ip6tnl0", "ifType": "tunnel"},
        {"port_id": 2, "ifName": "ip6tnl1", "ifType": "tunnel"},
    )
    ports = _response(anonymize_recording(rec), "GET /api/v0/devices/1/ports")["ports"]
    assert ports[0]["ifName"] == "ip6tnl0"
    assert ports[1]["ifName"] == "ip6tnl1"
    assert ports[0]["ifName"] != ports[1]["ifName"]


def test_linux_predictable_sibling_ports_stay_distinct():
    """eno…np0 and eno…np1 must not both collapse to the truncated eno… token after anonymization."""
    rec = _ports(
        {"port_id": 1, "ifName": "eno17395np0", "ifType": "ethernetCsmacd"},
        {"port_id": 2, "ifName": "eno17395np1", "ifType": "ethernetCsmacd"},
    )
    ports = _response(anonymize_recording(rec), "GET /api/v0/devices/1/ports")["ports"]
    assert ports[0]["ifName"] == "eno17395np0"
    assert ports[1]["ifName"] == "eno17395np1"
    assert ports[0]["ifName"] != ports[1]["ifName"]


@pytest.mark.parametrize(
    "custom",
    [
        "AORTA-SSP-CUSTOMER-1",
        "to_prod-lab03c-ra2",
        "IXIA",
        "OpenXR-100G-Testing",
        # Free text that merely STARTS with a digit-less interface name must still be scrubbed — the
        # word-bounded rule keeps "jsrv"/"irb" from preserving (leaking) a customer/host annotation.
        "jsrv-customer-rtr",
        "irbridge-core01",
    ],
)
def test_custom_ifname_pseudonymized(custom):
    """A custom (non-port-pattern) ifName is replaced by a stable iface-<hash> pseudonym, leaking nothing."""
    rec = _ports({"port_id": 1, "ifName": custom, "ifType": "ethernetCsmacd"})
    out = _response(anonymize_recording(rec), "GET /api/v0/devices/1/ports")["ports"][0]["ifName"]
    assert out.startswith("iface-")
    assert custom not in out
    # Deterministic.
    assert out == _response(anonymize_recording(rec), "GET /api/v0/devices/1/ports")["ports"][0]["ifName"]


@pytest.mark.parametrize(
    "raw, token",
    [
        ("eth0_customerA", "eth0"),
        ("ae42_lab03", "ae42"),
        ("xe-0/0/0.100_tenantX", "xe-0/0/0.100"),
        ("GigabitEthernet0/0/0_core-rtr", "GigabitEthernet0/0/0"),
    ],
)
def test_port_token_underscore_annotation_is_dropped(raw, token):
    """A port token with an underscore-joined annotation keeps only the token — the trailing annotation (which can carry customer/tenant/host names) must not survive verbatim."""
    rec = _ports({"port_id": 1, "ifName": raw, "ifType": "ethernetCsmacd"})
    out = _response(anonymize_recording(rec), "GET /api/v0/devices/1/ports")["ports"][0]["ifName"]
    assert out == token
    assert raw.split("_", 1)[1] not in out  # the annotation tail is gone


_VENDOR_DEFAULT_PORT_NAMES = [
    # RouterOS default interface names.
    "ether1",
    "ether24",
    "sfp1",
    "sfp-sfpplus1",
    "sfpplus1",
    "sfp28-1",
    "qsfpplus1-1",
    "qsfp28-1-1",
    "qsfp56-dd-1-1",
    "combo1",
    "wlan1",
    "wlan60-1",
    "wifi1",
    "lte1",
    # Extreme XOS: slot:port on a stack or chassis, a bare port number on a standalone switch.
    "1:1",
    "2:48",
    "1",
    "48",
    "Mgmt",
]


@pytest.mark.parametrize("name", _VENDOR_DEFAULT_PORT_NAMES)
def test_vendor_default_port_name_preserved_verbatim(name):
    """A RouterOS or XOS default port name identifies nobody, so it survives anonymization unchanged."""
    rec = _ports({"port_id": 1, "ifName": name, "ifDescr": name, "ifType": "ethernetCsmacd"})
    port = _response(anonymize_recording(rec), "GET /api/v0/devices/1/ports")["ports"][0]
    assert port["ifName"] == name
    assert port["ifDescr"] == name


@pytest.mark.parametrize(
    "custom",
    [
        "ether-uplink-to-acme",
        "bridge-customerX",
        "vlan-acme",
        "sfp-uplink-acme",
        "wlan-guest-acme",
        "lte-backup-acme",
        "combo-office",
        "Mgmt-acme",
        "Mgmtacme",
        "Mgmt.100",
        "1:1:1",
        "1-acme",
        "1:1-acme",
        # Long or zero-led numbers can be circuit IDs or MAC/IPv6 parts, not port numbers.
        "4471",
        "0011",
        "00:11:22:33:44:55",
        "2620:0:2d0:200::7",
        "200:1::7",
    ],
)
def test_vendor_default_near_miss_pseudonymized(custom):
    """Free text that only starts like a RouterOS or XOS port name is still hashed."""
    rec = _ports({"port_id": 1, "ifName": custom, "ifType": "ethernetCsmacd"})
    out = _response(anonymize_recording(rec), "GET /api/v0/devices/1/ports")["ports"][0]["ifName"]
    assert out.startswith("iface-")
    assert custom not in out


@pytest.mark.parametrize(
    "raw, token",
    [
        ("ether1_customerA", "ether1"),
        ("sfp-sfpplus1_isp-acme", "sfp-sfpplus1"),
        ("1:1 to core-rtr01", "1:1"),
        ("1 to core-rtr01", "1"),
        ("Mgmt to oob-sw01", "Mgmt"),
        ("ether1.100", "ether1.100"),
        ("ether1-customer", "ether1"),
        ("qsfpplus1-1-uplink", "qsfpplus1-1"),
        ("eth1-customer", "eth1"),
        ("ge-0/0/0-uplink", "ge-0/0/0"),
    ],
)
def test_vendor_default_port_token_keeps_only_the_token(raw, token):
    """A RouterOS or XOS port name with a free-text tail keeps only the port name."""
    rec = _ports({"port_id": 1, "ifName": raw, "ifType": "ethernetCsmacd"})
    out = _response(anonymize_recording(rec), "GET /api/v0/devices/1/ports")["ports"][0]["ifName"]
    assert out == token


@pytest.mark.parametrize(
    "value",
    [
        "10.20",
        "192.168",
        "1.5",
        "192.168.1",
        "10.20.30",
        "172.16.5",
        "1.2.3.4.5",
        "10.20.30.40.50",
        "192.168.1.0.100",
        "10.0.0.",
        "172.16.5/24",
        "172.16.5.1/24",
        # XOS has no ".N" sub-unit, and an XOS slot:port base can carry IPv4 octets.
        "2:48.100",
        "1:10.20.30",
        "192:168.1.10",
        "1:192.168",
        "2:48.100 to core-rtr01",
    ],
)
def test_dotted_number_fragment_is_hashed_whole(value):
    """A dotted-number value can hold part of an IPv4 address, so no part of it survives."""
    rec = _ports({"port_id": 1, "ifName": value, "ifType": "ethernetCsmacd"})
    out = _response(anonymize_recording(rec), "GET /api/v0/devices/1/ports")["ports"][0]["ifName"]
    assert re.fullmatch(r"iface-[0-9a-f]{6}", out)


def _anonymized_if_names(names):
    """Anonymize *names* as ifName values of one recording and map each raw name to its output."""
    ports = [{"port_id": i, "ifName": name, "ifType": "ethernetCsmacd"} for i, name in enumerate(names, 1)]
    out = _response(anonymize_recording(_ports(*ports)), "GET /api/v0/devices/1/ports")["ports"]
    return dict(zip(names, (port["ifName"] for port in out), strict=True))


@pytest.mark.parametrize("prefix", ["gre", "ip6tnl", "ens", "enp1s", "eno1np", "ens3f", "eno1d", "swp1s"])
def test_a_linux_name_keeps_no_long_number(prefix):
    """A long number can be a serial or an account number; ten digits still fit an ifIndex."""
    kept, hashed = f"{prefix}1234567890", f"{prefix}12345678901234567890"

    names = _anonymized_if_names([kept, hashed])

    assert names[kept] == kept
    assert re.fullmatch(r"iface-[0-9a-f]{6}", names[hashed])


def test_a_sub_unit_of_a_name_with_a_line_break_keeps_its_port():
    names = _anonymized_if_names(["tenant\nuplink", "tenant\nuplink.100", "ge.10\nx.20"])

    port = names["tenant\nuplink"]
    assert re.fullmatch(r"iface-[0-9a-f]{6}", port)
    assert names["tenant\nuplink.100"] == f"{port}.100"
    # Two ".N" parts are hashed whole, also across a line break.
    assert re.fullmatch(r"iface-[0-9a-f]{6}", names["ge.10\nx.20"])


def test_no_kept_name_carries_two_sub_units_or_dotted_numbers():
    """A kept name has at most one ".N" part, and a kept number token has none."""
    numbers = ["1", "9", "10", "48", "100", "192", "999", "1000"]
    number_bases = numbers + [f"{a}:{b}" for a in numbers for b in numbers]
    token_only_bases = [*number_bases, "Mgmt"]  # XOS names take no ".N" part
    named_bases = ["ge-0/0/0", "Gi0/0/0", "ether1", "eth0", "1/1", "1/1/1", "A/1", "irb", "xyz"]
    tails = ("", ".100", ".20.30", ".168.1.10", ".1.2.3.4")
    # One recording for each name, because a port with the base name makes ".N" a sub-unit.
    names = [f"{base}{tail}" for base in token_only_bases + named_bases for tail in tails]
    anonymized = {name: _anonymized_if_names([name])[name] for name in names}
    kept = {base for base in token_only_bases + named_bases if anonymized[base] == base}
    # "1000" is not an XOS port number, and "xyz" has no known prefix.
    assert kept == {base for base in token_only_bases if "1000" not in base} | set(named_bases) - {"xyz"}
    whole = re.compile(r"iface-[0-9a-f]{6}")
    leaked = {
        name: value
        for name, value in anonymized.items()
        if (name.count(".") >= 2 or (name.count(".") == 1 and name.split(".")[0] in token_only_bases))
        and not whole.fullmatch(value)
    }
    assert leaked == {}
    sub_units = {base: anonymized[f"{base}.100"] for base in kept - set(token_only_bases)}
    assert sub_units == {base: f"{base}.100" for base in kept - set(token_only_bases)}


@pytest.mark.parametrize(
    "value",
    [
        "ge-0/0/0.10.20.30.40",
        "1/1.10.20",
        "xyz.10.20",
        "Gi0/0/0.1.2",
        "ge-0/0/0.10.20 to core-rtr01",
        "iface-abc123.10.20",
    ],
)
def test_name_with_two_sub_unit_parts_is_hashed_whole(value):
    """Two or more ".N" parts can hold IPv4 octets, so no part of the name survives."""
    assert re.fullmatch(r"iface-[0-9a-f]{6}", _anonymized_if_names([value])[value])


@pytest.mark.parametrize(
    "value",
    [
        "sfp-00:11:22:33:44:55",
        "sfp-2001:4860:4860::8888",
        "ge-00:11:22:33:44:55",
        "eth0-00-11-22-33-44-55",
        "ether1:2001:db8:1",
        "ether1-00:11:22 to core-rtr01",
        # A hex letter at the end of the prefix must not hide the address text after it.
        "lte2001:4860:4860::8888",
        "lte00:11:22:33:44:55",
        "lte00-11-22-33-44-55",
    ],
)
def test_name_with_mac_or_ipv6_text_is_hashed_whole(value):
    """A port prefix followed by MAC or IPv6 text keeps no part of it."""
    assert re.fullmatch(r"iface-[0-9a-f]{6}", _anonymized_if_names([value])[value])


@pytest.mark.parametrize(
    "name", ["ge-0/0/0.100", "Gi0/0/0.100", "ether1.100", "1:1", "1", "sfp-1", "xe-0/0/0:1", "qsfp28-1-1", "lte1"]
)
def test_name_with_one_sub_unit_part_or_none_is_kept(name):
    """A port name with at most one ".N" sub-unit part survives unchanged."""
    assert _anonymized_if_names([name])[name] == name


@pytest.mark.parametrize(
    "value",
    [
        # Two dotted parts with another separator between them.
        "ether1.10-20.30",
        "ether1.10/20.30",
        "eth1.10:20.30",
        "ether1.10/24",
        # A dash or a colon before a dotted number.
        "ether1-192.168",
        "ether1:192.168",
        "eth1-192.168 to core-rtr01",
        # Address text that continues after the last digit of the token.
        "lte00-11-22-33-44-aa",
        "lte00-11-aa-bb-cc-dd",
        "lte0011.22aa.bbcc",
        "lte001122aabbcc",
        "sfp-2001:db8::1",
        "sfp-2001:db8::1 to core-rtr01",
        "ge-2001:db8::1",
        # Address text that has digits only.
        "lte001122334455",
        "lte00-11-22-33-44",
        "sfp-2001:4860",
        # A hex letter that touches the last digit, also when other text follows the hex letters.
        "lte0011223344aaz",
        "lte0011.22aaz",
        "ge001122aabbccz",
        "eth0backup",
        # A customer name in a slot path.
        "1/acme5",
    ],
)
def test_token_outside_the_port_name_forms_is_hashed_whole(value):
    """A token that is not a listed port-name form can hold address text, so no part of it survives."""
    assert re.fullmatch(r"iface-[0-9a-f]{6}", _anonymized_if_names([value])[value])


@pytest.mark.parametrize(
    "name",
    [
        "irb.100",
        "swp1s1.10",
        "ip6tnl0",
        "eno17395np0",
        "eth1-03",
        "eth1-01.100",  # Check Point Gaia VLAN interface
        "eth0:1",
        "eth0.100:1",
        "lag-1:10.100",
        "ge100-0/0/38",
        "esa-2/1/",
        "gr-0/0/0.1234",
        "xe-1/1/3:2.2213",
        "Serial0/0/0:1.100",
        "TenGigE0/0/0/7",
        "Ethernet1/19",
        "1/1/c31/3",
        "2/x1/1/c10/1",
        "2/g1",
        "A/1",
        "Loopback2147483647",
    ],
)
def test_each_port_name_form_is_kept(name):
    """A name in a listed port-name form survives unchanged, also before a free-text tail."""
    for value in (name, f"{name} to core-rtr01"):
        assert _anonymized_if_names([value]) == {value: name}


@pytest.mark.parametrize("value", ["ether1-10.20", "eth1-08.10.20", "eth1-10.100", "eth1-01-1.100"])
def test_only_a_zero_padded_port_part_takes_a_sub_unit(value):
    """A dash part without a leading zero can be an IPv4 octet, so it takes no ".N" part."""
    assert re.fullmatch(r"iface-[0-9a-f]{6}", _anonymized_if_names([value])[value])


def test_hashed_base_keeps_its_one_sub_unit_part():
    """A hashed base followed by one ".N" part keeps that part, also when the hash hex ends in digits."""
    names = [f"custom-{i}.5" for i in range(200)]
    outputs = list(_anonymized_if_names(names).values())
    assert all(re.fullmatch(r"iface-[0-9a-f]{6}\.5", out) for out in outputs)
    assert any(out[-3].isdigit() for out in outputs)  # some hash hex ends in a digit


def test_ifdescr_keeps_port_token_drops_freetext_annotation():
    """An ifDescr with a leading port token + free-text annotation keeps only the token (no infra leak)."""
    rec = _ports(
        {
            "port_id": 1,
            "ifName": "lag2",
            "ifType": "ipForward",
            "ifDescr": "lag2, IP interface, ** prod-lab03d-rc1 ae42 PCE testing jdoe **",
        },
        {"port_id": 2, "ifName": "AORTA-CUST-9", "ifType": "other", "ifDescr": "AORTA-CUST-9, customer Microsoft"},
    )
    ports = _response(anonymize_recording(rec), "GET /api/v0/devices/1/ports")["ports"]
    assert ports[0]["ifDescr"] == "lag2"  # token kept, annotation dropped
    assert ports[1]["ifDescr"].startswith("iface-")  # no port token → pseudonym
    blob = str(ports)
    for infra in ("prod-lab03d-rc1", "Microsoft", "jdoe", "PCE testing"):
        assert infra not in blob


def test_bgp_local_as_anonymized_to_private_asn():
    """The bgpLocalAs int is mapped to a deterministic private ASN, not passed through."""
    rec = {
        "schema_version": 1,
        "name": "x",
        "device_id": 1,
        "responses": {"GET /api/v0/devices/1": {"devices": [{"device_id": 1, "bgpLocalAs": 6730}]}},
    }
    dev = _response(anonymize_recording(rec), "GET /api/v0/devices/1")["devices"][0]
    assert dev["bgpLocalAs"] != 6730
    assert 64512 <= dev["bgpLocalAs"] <= 65534


def test_name_and_description_are_scrubbed_of_hostname():
    """The capture auto-fills name/description from the device name; anonymization neutralizes them."""
    rec = {
        "schema_version": 1,
        "name": "core-rtr01.dc1.example.net-shape",
        "description": "Captured from core-rtr01.dc1.example.net.",
        "meta": {"os": "junos"},
        "device_id": 1,
        "responses": {},
    }
    anon = anonymize_recording(rec)
    assert "core-rtr01" not in anon["name"] and "core-rtr01" not in anon["description"]
    # The name keys off the pseudonymized OS token, not the raw OS.
    assert anon["name"].startswith(f"{pseudonymize_os('junos')}-shape-")
    assert anon["description"] == "Anonymized LibreNMS data-shape capture."


def test_version_pseudonymized_to_fw_hash():
    """A device firmware version is pseudonymized to a deterministic fw-<hash> (no raw build leaks)."""
    rec = _ports()
    rec["responses"]["GET /api/v0/devices/1"] = {
        "status": "ok",
        "devices": [{"device_id": 1, "version": "21.2R3-S4.8", "entPhysicalSoftwareRev": "21.2R3-S4.8"}],
    }
    a1 = anonymize_recording(rec)
    a2 = anonymize_recording(rec)
    dev1 = _response(a1, "GET /api/v0/devices/1")["devices"][0]
    dev2 = _response(a2, "GET /api/v0/devices/1")["devices"][0]

    assert dev1["version"].startswith("fw-")
    assert "21.2R3" not in dev1["version"]
    assert dev1["entPhysicalSoftwareRev"].startswith("fw-")
    assert dev1["version"] == dev2["version"]  # deterministic
    assert find_pii(a1) == []


def test_sap_patterns_keys_are_pseudonymized_like_lag_patterns():
    """The SAP rule is keyed by OS name, so its key has to follow meta.os or replay reads it under a name that no longer matches."""
    rec = _ports()
    rec["meta"] = {**rec.get("meta", {}), "os": "timos"}
    rec["lag_patterns"] = {"timos": r"^lag-\d+$"}
    rec["sap_patterns"] = {"timos": ":"}

    anon = anonymize_recording(rec, salt="contributor-x")

    assert anon["sap_patterns"] == {pseudonymize_os("timos"): ":"}
    assert list(anon["sap_patterns"]) == list(anon["lag_patterns"])


def test_serial_type_patterns_pass_through_anonymization_verbatim():
    """The serial recognition map survives anonymize untouched (keys AND values, salt or not)."""
    # Unlike lag_patterns (whose OS-name keys are pseudonymized), these keys are vendor
    # sensor-table identifiers that replay feeds back through the exact-match sensor_types
    # injection points — a pseudonymized key would recognize nothing.
    rec = _ports()
    rec["serial_type_patterns"] = {"acsSerialPortTable": "ttyS{N}", "fooSerialTable": "foo{N}"}

    anon = anonymize_recording(rec, salt="contributor-x")

    assert anon["serial_type_patterns"] == {"acsSerialPortTable": "ttyS{N}", "fooSerialTable": "foo{N}"}


def test_os_pseudonymized_to_stable_unsalted_token():
    """Every OS (even common ones) becomes a stable os-<hash>; meta.os and the name follow, salt-independent."""
    rec = _ports()
    rec["meta"] = {"os": "weirdos9000"}
    rec["responses"]["GET /api/v0/devices/1"] = {"status": "ok", "devices": [{"device_id": 1, "os": "weirdos9000"}]}
    anon = anonymize_recording(rec)

    body_os = _response(anon, "GET /api/v0/devices/1")["devices"][0]["os"]
    assert body_os == pseudonymize_os("weirdos9000")
    assert "weirdos9000" not in body_os
    # meta.os (outside `responses`) is pseudonymized too, and the neutral name keys off it.
    assert anon["meta"]["os"] == body_os
    assert anon["name"].startswith(f"{body_os}-shape-")
    # Unsalted: a per-contributor salt must NOT change the OS token, or cross-contributor novelty
    # comparison would break.
    assert anonymize_recording(rec, salt="contributor-x")["meta"]["os"] == body_os
    # Common OSes are hashed the same way (treated equal) — junos doesn't pass through verbatim.
    common = _ports()
    common["responses"]["GET /api/v0/devices/1"] = {"status": "ok", "devices": [{"device_id": 1, "os": "junos"}]}
    out = _response(anonymize_recording(common), "GET /api/v0/devices/1")["devices"][0]["os"]
    assert out == pseudonymize_os("junos") and out != "junos"


def test_find_pii_flags_residual_fqdn_but_not_icon_or_version():
    """find_pii catches a leaked FQDN in free text, but not static asset paths or firmware versions."""
    rec = {
        "schema_version": 1,
        "name": "x",
        "device_id": 1,
        "responses": {
            "GET /api/v0/devices/1": {
                "devices": [
                    {
                        "device_id": 1,
                        "icon": "images/os/nokia.svg",
                        "version": "3.9.0.4",
                        "sysDescr": "core-rtr01.dc1.example.net leaked here",
                    }
                ]
            }
        },
    }
    # sysDescr is scrubbed to "" by the field rules, so plant the FQDN in an unclassified field
    # to exercise the safety net directly.
    rec["responses"]["GET /api/v0/devices/1"]["devices"][0]["custom_note"] = "see rtr.dc1.example.net"
    anon = anonymize_recording(rec)
    findings = find_pii(anon)
    kinds = {(f["kind"], f["value"]) for f in findings}
    assert ("fqdn", "rtr.dc1.example.net") in kinds
    assert not any(f["value"] == "3.9.0.4" for f in findings)  # version pseudonymized to fw-<hash>
    # The icon names the OS/vendor, so it's genericized (and not flagged).
    assert _response(anon, "GET /api/v0/devices/1")["devices"][0]["icon"] == "images/os/generic.svg"
    assert not any(f["value"] == "nokia.svg" for f in findings)


@pytest.mark.parametrize(
    ("recording_name", "expect_lag"),
    [("cisco-lag-and-subinterface", True), ("junos-subinterfaces", False)],
)
def test_anonymization_preserves_port_relationships(recording_server, recording_name, expect_lag):
    """The LAG/sub-interface maps resolve identically before and after anonymization (logic intact)."""
    rec = load_recording(recording_name)

    def _resolve(recording):
        _server, api = recording_server(recording)
        _ok, ports = api.get_ports(recording["device_id"])
        _ok2, stack = api.get_port_stack(recording["device_id"])
        rel = api.resolve_port_relationships(
            ports["ports"],
            stack,
            lag_patterns=recording.get("lag_patterns", {}),
            device_os=recording.get("meta", {}).get("os"),
        )
        return (
            {str(k): str(v) for k, v in rel["lag_members"].items()},
            {str(k): str(v) for k, v in rel["sub_interfaces"].items()},
        )

    raw_lag, raw_sub = _resolve(rec)
    anonymized = anonymize_recording(rec)
    anon_lag, anon_sub = _resolve(anonymized)
    raw_ports = rec["responses"][f"GET /api/v0/devices/{rec['device_id']}/ports"]["ports"]
    anon_ports = anonymized["responses"][f"GET /api/v0/devices/{anonymized['device_id']}/ports"]["ports"]
    original_ids = {str(port["port_id"]): index for index, port in enumerate(raw_ports)}
    anonymous_ids = {str(port["port_id"]): index for index, port in enumerate(anon_ports)}
    for before, after in ((raw_lag, anon_lag), (raw_sub, anon_sub)):
        assert {(original_ids[child], original_ids[parent]) for child, parent in before.items()} == {
            (anonymous_ids[child], anonymous_ids[parent]) for child, parent in after.items()
        }
    # Non-vacuous: the recording really exercises the sub-interface relationship (the Junos fixture's
    # jsrv/irb digit-less base <-> .unit pairing is exactly what the anonymizer must keep intact).
    assert raw_sub
    if expect_lag:
        assert raw_lag  # LAG coverage when the fixture includes a LAG aggregate


def test_anonymization_preserves_a_custom_base_subinterface_relationship(recording_server):
    """A private custom base and its numeric sub-unit must receive correlated pseudonyms."""
    rec = _ports(
        {"port_id": 1, "ifName": "tenantlink", "ifType": "ethernetCsmacd"},
        {"port_id": 2, "ifName": "tenantlink.100", "ifType": "l2vlan"},
    )
    rec["responses"]["GET /api/v0/devices/1/port_stack"] = {"status": "ok", "mappings": []}

    def resolve(recording):
        _server, api = recording_server(recording)
        _ports_ok, ports = api.get_ports(recording["device_id"])
        _stack_ok, stack = api.get_port_stack(recording["device_id"])
        return api.resolve_port_relationships(ports["ports"], stack, lag_patterns={})["sub_interfaces"]

    anonymized = anonymize_recording(rec)
    names = [port["ifName"] for port in _response(anonymized, "GET /api/v0/devices/1/ports")["ports"]]

    assert resolve(rec) == {2: 1}
    ports = _response(anonymized, "GET /api/v0/devices/1/ports")["ports"]
    assert resolve(anonymized) == {ports[1]["port_id"]: ports[0]["port_id"]}
    assert names[0].startswith("iface-") and names[1] == f"{names[0]}.100"
    assert "tenantlink" not in str(anonymized)


@pytest.mark.parametrize("field", ["ifName", "ifDescr"])
@pytest.mark.parametrize("base", ["ether1", "eth1"])
@pytest.mark.parametrize("tail", ["-vlan200", "_customer", " to core-rtr01"])
def test_annotated_name_does_not_take_the_name_of_another_port(recording_server, field, base, tail):
    """A shortened name that another port holds is hashed, so a sub-unit still finds its parent."""
    names = (base, f"{base}{tail}", f"{base}.100")
    rec = _ports(*({"port_id": i, field: name, "ifType": "ethernetCsmacd"} for i, name in enumerate(names, 1)))
    rec["responses"]["GET /api/v0/devices/1/port_stack"] = {"status": "ok", "mappings": []}

    def resolve(recording):
        _server, api = recording_server(recording)
        _ports_ok, ports = api.get_ports(recording["device_id"])
        _stack_ok, stack = api.get_port_stack(recording["device_id"])
        return api.resolve_port_relationships(ports["ports"], stack, lag_patterns={})["sub_interfaces"]

    anonymized = anonymize_recording(rec)
    parent, annotated, child = _response(anonymized, "GET /api/v0/devices/1/ports")["ports"]

    assert resolve(rec) == {3: 1}
    assert resolve(anonymized) == {child["port_id"]: parent["port_id"]}
    assert (parent[field], child[field]) == (base, f"{base}.100")
    assert re.fullmatch(r"iface-[0-9a-f]{6}", annotated[field])


@pytest.mark.parametrize("field", ["ifName", "ifDescr"])
@pytest.mark.parametrize(
    "names",
    [
        ("wlan60-station-1", "wlan60-station-2"),  # RouterOS 60 GHz stations
        ("MgmtEth0/RSP0/CPU0/0", "MgmtEth0/RSP0/CPU0/1"),  # IOS-XR management ports
        ("ether1-red", "ether1-blue"),
    ],
)
def test_names_with_the_same_token_stay_distinct(field, names):
    """Two names that shorten to one token are both hashed, also when no port has the token as its name."""
    rec = _ports(*({"port_id": i, field: name, "ifType": "ethernetCsmacd"} for i, name in enumerate(names, 1)))
    first, second = (
        port[field] for port in _response(anonymize_recording(rec), "GET /api/v0/devices/1/ports")["ports"]
    )
    assert first != second
    assert all(re.fullmatch(r"iface-[0-9a-f]{6}", name) for name in (first, second))


@pytest.mark.parametrize("field", ["ifName", "ifDescr"])
@pytest.mark.parametrize(
    "base",
    [
        "ether1-customer",
        "ether1_customer",
        "ether1-cafe",
        "5",  # Prisma SD-WAN port with a VLAN sub-interface
        "wlan-1-1",  # Zyxel SSID interface
    ],
)
def test_sub_unit_stays_paired_when_its_name_is_not_kept(recording_server, field, base):
    """A port and its sub-unit take one pseudonym when the recording cannot keep both names."""
    rec = _ports(
        *({"port_id": i, field: name, "ifType": "ethernetCsmacd"} for i, name in ((1, base), (2, f"{base}.100")))
    )
    rec["responses"]["GET /api/v0/devices/1/port_stack"] = {"status": "ok", "mappings": []}

    def resolve(recording):
        _server, api = recording_server(recording)
        _ports_ok, ports = api.get_ports(recording["device_id"])
        _stack_ok, stack = api.get_port_stack(recording["device_id"])
        return api.resolve_port_relationships(ports["ports"], stack, lag_patterns={})["sub_interfaces"]

    anonymized = anonymize_recording(rec)
    parent, child = _response(anonymized, "GET /api/v0/devices/1/ports")["ports"]

    assert resolve(rec) == {2: 1}
    assert resolve(anonymized) == {child["port_id"]: parent["port_id"]}
    assert re.fullmatch(r"iface-[0-9a-f]{6}", parent[field])
    assert child[field] == f"{parent[field]}.100"


@pytest.mark.parametrize(
    ("base", "name"),
    [
        ("10.20", "10.20.30"),
        ("ge-0/0/0.10", "ge-0/0/0.10.30"),
        ("ether1-customer.10", "ether1-customer.10.30"),
        ("ether1.10-20", "ether1.10-20.30"),
        ("ether1", "ether1.001122334455"),
        ("", "4471"),
        ("tenantlink", "tenantlink.001122334455"),
        ("tenantlink.10-20", "tenantlink.10-20.30"),
    ],
)
def test_number_that_is_no_sub_unit_is_hashed_whole_next_to_its_base(base, name):
    """A port with the text before the number does not make address or circuit text a sub-unit."""
    assert re.fullmatch(r"iface-[0-9a-f]{6}", _anonymized_if_names([base, name])[name])


@pytest.mark.parametrize(
    ("names", "advertised", "port_index"),
    [
        ([("ether1-red", "ether1-red"), ("ether1-blue", "ether1-blue")], "ether1-red", 0),
        ([("ether1-acme", "ether1-acme"), ("ether1", "ether1")], "ether1-acme", 0),
        # The ifDescr of the other port has the text that a shortened ifName would take.
        ([("ether1-red", "eth2"), ("ether2", "ether1")], "ether1-red", 0),
        # Two ports hold the name, so it finds no port.
        ([("5", "eth1"), ("5.100", "5")], "5", None),
        # No port holds the name, so it must not find the port that has the shortened name.
        ([("ether1", "ether1"), ("ether2", "ether2")], "ether1-acme", None),
        # The cables tab ignores case.
        ([("eth1-red", "eth1-red"), ("eth1-blue", "eth1-blue")], "Eth1-red", 0),
        ([("eth1-red", "eth1-red")], "eth1-RED", 0),
        ([("customer", "customer"), ("customer.100", "customer.100")], "Customer.100", 1),
        ([("GigabitEthernet0/1", "uplink")], "gigabitethernet0/1", 0),
        ([("Loopback", "eth1"), ("loopback", "eth2")], "loopback", None),
        # U+FB06 folds to "st", so the two spellings have different lengths.
        ([("FastEthernet1private", "FastEthernet1private")], "Fa\ufb06Ethernet1private", 0),
    ],
)
def test_remote_port_of_a_recorded_device_finds_the_same_port(recording_server, names, advertised, port_index):
    """A link back to the recorded device, without a remote port ID, finds by name what the raw link finds."""
    from netbox_librenms_plugin.views.base.cables_view import BaseCableTableView

    ports = [
        {"port_id": i, "ifName": if_name, "ifDescr": if_descr, "ifType": "other"}
        for i, (if_name, if_descr) in enumerate(names, 1)
    ]
    rec = _ports(*ports)
    link = {"id": 1, "local_port_id": 2, "remote_device_id": 1, "remote_port_id": None, "remote_port": advertised}
    rec["responses"]["GET /api/v0/devices/1/links"] = {"status": "ok", "links": [link]}

    def matched_port(recording):
        view = BaseCableTableView()
        _server, view._librenms_api = recording_server(recording)
        rows = [dict(_response(recording, "GET /api/v0/devices/1/links")["links"][0])]
        view._attach_remote_port_aliases(rows)
        return rows[0].get("remote_port_key")

    def expected_port(recording):
        rows = _response(recording, "GET /api/v0/devices/1/ports")["ports"]
        return None if port_index is None else rows[port_index]["port_id"]

    for recording in (rec, anonymize_recording(rec)):
        assert matched_port(recording) == expected_port(recording)


@pytest.mark.parametrize("remote_device_id", [1, 9, 0])
@pytest.mark.parametrize("local_is_base", [False, True])
@pytest.mark.parametrize("base", ["5", "wlan-1-1", "ether1-customer"])
def test_remote_sub_unit_is_still_masked_by_its_port(recording_server, base, local_is_base, remote_device_id):
    """A neighbour that reports a port and its sub-unit on one link still gives one cable row."""
    from netbox_librenms_plugin.views.base.cables_view import BaseCableTableView

    rec = _ports({"port_id": 1, "ifName": base if local_is_base else "ether9", "ifType": "ethernetCsmacd"})
    rec["responses"]["GET /api/v0/devices/1/links"] = {
        "status": "ok",
        "links": [
            {
                "id": i,
                "local_port_id": 1,
                "remote_device_id": remote_device_id,
                "remote_hostname": "neighbour",
                "remote_port_id": None,
                "remote_port": name,
            }
            for i, name in enumerate((base, f"{base}.100"), 1)
        ],
    }

    def remote_ports(recording):
        _server, api = recording_server(recording)
        _links_ok, links = api.get_device_links(recording["device_id"])
        return [row["remote_port"] for row in BaseCableTableView._collect_cable_links(links["links"], {}, {}, "main")]

    assert remote_ports(rec) == [base]
    assert len(remote_ports(anonymize_recording(rec))) == 1


@pytest.mark.parametrize("other_name", ["ether1", "ether1-blue", "ether1-red.100"])
def test_names_of_a_neighbour_do_not_change_the_names_of_a_port(other_name):
    """Only the ports of one device can have a name conflict or a sub-unit relation."""
    rec = _ports({"port_id": 1, "ifName": "ether1-red", "ifDescr": "ether1-red", "ifType": "ethernetCsmacd"})
    link = {"id": 1, "local_port_id": 1, "remote_device_id": 9, "remote_port": other_name}
    rec["responses"]["GET /api/v0/devices/1/links"] = {"status": "ok", "links": [link]}

    port = _response(anonymize_recording(rec), "GET /api/v0/devices/1/ports")["ports"][0]

    assert (port["ifName"], port["ifDescr"]) == ("ether1", "ether1")


def test_a_controller_port_does_not_take_the_name_of_a_host_port():
    """The interfaces tab puts the ports of a host and its OOB controller on one NetBox device."""
    rec = _ports({"port_id": 1, "ifName": "eth0-red", "ifType": "ethernetCsmacd"})
    controller_port = {"port_id": 2, "ifName": "eth0", "ifType": "ethernetCsmacd"}
    rec["responses"]["GET /api/v0/devices/2/ports"] = {"status": "ok", "ports": [controller_port]}
    rec["meta"] = {"oob_id": 2}
    link = {"id": 1, "local_port_id": 1, "remote_device_id": 2, "remote_port": "eth0-red"}
    rec["responses"]["GET /api/v0/devices/1/links"] = {"status": "ok", "links": [link]}

    anonymized = anonymize_recording(rec)
    responses = anonymized["responses"]
    host = _response(anonymized, "GET /api/v0/devices/1/ports")["ports"][0]
    controller = responses[f"GET /api/v0/devices/{anonymized['meta']['oob_id']}/ports"]["ports"][0]

    assert controller["ifName"] == "eth0"
    assert re.fullmatch(r"iface-[0-9a-f]{6}", host["ifName"])
    # A link to a recorded device reads the same name map.
    assert _response(anonymized, "GET /api/v0/devices/1/links")["links"][0]["remote_port"] == host["ifName"]


def test_two_ports_with_the_same_two_names_keep_the_names_apart(recording_server):
    """Two names that the same two ports hold still conflict, so a sub-unit still finds its parent."""
    names = [("ether1", "ether1-red"), ("ether1-red", "ether1"), ("ether1.100", "ether9")]
    rec = _ports(
        *(
            {"port_id": i, "ifName": if_name, "ifDescr": if_descr, "ifType": "ethernetCsmacd"}
            for i, (if_name, if_descr) in enumerate(names, 1)
        )
    )
    rec["responses"]["GET /api/v0/devices/1/port_stack"] = {"status": "ok", "mappings": []}

    def resolve(recording):
        _server, api = recording_server(recording)
        _ports_ok, ports = api.get_ports(recording["device_id"])
        _stack_ok, stack = api.get_port_stack(recording["device_id"])
        relationships = api.resolve_port_relationships(ports["ports"], stack, lag_patterns={})
        index = {port["port_id"]: i for i, port in enumerate(ports["ports"])}
        return {index[child]: index[parent] for child, parent in relationships["sub_interfaces"].items()}

    assert resolve(rec) == resolve(anonymize_recording(rec)) == {2: 0}


def test_anonymization_keeps_each_name_relation_of_two_ports(recording_server):
    """For each pair of names, the sub-interface edges and the ports a name finds stay the same."""
    names = [
        *("ether1", "ether1-red", "ether1_blue", "ether1.100", "ether1.100 to core", "ether1-red.100"),
        *("eth1", "Eth1-red", "Eth1.100", "5", "5.100", "wlan-1-1", "wlan-1-1.100", "custom", "custom.100"),
        *("eth1-red", "ETH1-Red.100", "Custom", "CUSTOM.100", "WLAN-1-1"),
    ]
    ports = [
        {"port_id": i, "ifName": if_name, "ifDescr": if_descr, "ifType": "ethernetCsmacd"}
        for i, (if_name, if_descr) in enumerate(((a, b) for a in names for b in names), 1)
    ]
    _server, api = recording_server(_ports())

    def relations(rows):
        index = {row["port_id"]: i for i, row in enumerate(rows)}
        fields, found = ("ifName", "ifDescr"), {}
        for field in fields:
            resolved = api.resolve_port_relationships(rows, [], lag_patterns={}, interface_name_field=field)
            found[field] = {index[child]: index[parent] for child, parent in resolved["sub_interfaces"].items()}
        pairs = [(rows[0][a], rows[1][b]) for a in fields for b in fields]
        found["same name"] = [(a == b, a.casefold() == b.casefold()) for a, b in pairs]
        return found

    changed = []
    for name in names:
        for port in ports:
            rows = [port, {"port_id": 1000, "ifName": name, "ifDescr": name, "ifType": "ethernetCsmacd"}]
            out = _response(anonymize_recording(_ports(*rows)), "GET /api/v0/devices/1/ports")["ports"]
            if relations(rows) != relations(out):
                changed.append((port["ifName"], port["ifDescr"], name))
    assert changed == []


@pytest.mark.parametrize("remote_device_id", [1, 9, 0])
def test_a_shortened_remote_port_does_not_mask_a_sub_unit(recording_server, remote_device_id):
    """Two links stay two cable rows when the raw names are not a port and its sub-unit."""
    from netbox_librenms_plugin.views.base.cables_view import BaseCableTableView

    rec = _ports({"port_id": 1, "ifName": "ether9", "ifType": "ethernetCsmacd"})
    link = {"local_port_id": 1, "remote_device_id": remote_device_id, "remote_hostname": "neighbour"}
    names = ("ether1-red", "ether1.100")
    links = [{**link, "id": i, "remote_port_id": None, "remote_port": name} for i, name in enumerate(names, 1)]
    rec["responses"]["GET /api/v0/devices/1/links"] = {"status": "ok", "links": links}

    for recording in (rec, anonymize_recording(rec)):
        _server, api = recording_server(recording)
        _links_ok, found = api.get_device_links(recording["device_id"])
        assert len(BaseCableTableView._collect_cable_links(found["links"], {}, {}, "main")) == 2


def test_a_port_name_is_kept_when_a_link_spells_it_in_another_case():
    """The other spelling shows nothing more than the kept name, so the port does not lose its name."""
    rec = _ports({"port_id": 1, "ifName": "Port-channel1", "ifType": "propVirtual"})
    link = {"id": 1, "local_port_id": 1, "remote_device_id": 1, "remote_port": "PORT-CHANNEL1"}
    rec["responses"]["GET /api/v0/devices/1/links"] = {"status": "ok", "links": [link]}

    anonymized = anonymize_recording(rec)

    assert _response(anonymized, "GET /api/v0/devices/1/ports")["ports"][0]["ifName"] == "Port-channel1"
    assert _response(anonymized, "GET /api/v0/devices/1/links")["links"][0]["remote_port"] == "PORT-CHANNEL1"


def test_a_port_name_is_kept_when_a_sub_unit_spells_it_in_another_case():
    """Nokia SR OS reports both "lag-11.100" and "LAG-11.111" on one LAG "lag-11"."""
    names = ["lag-11", "lag-11.100", "LAG-11.111"]
    assert _anonymized_if_names(names) == {name: name for name in names}


def test_the_other_case_of_a_name_does_not_cut_it():
    """The longest token of the spellings is kept, because the predictable Linux names are lower case."""
    port = {"port_id": 1, "ifName": "eno1np0.100", "ifDescr": "eno1NP0.100", "ifType": "l2vlan"}
    out = _response(anonymize_recording(_ports(port)), "GET /api/v0/devices/1/ports")["ports"][0]
    assert (out["ifName"], out["ifDescr"]) == ("eno1np0.100", "eno1NP0.100")


def test_sub_units_that_differ_only_in_case_keep_their_number():
    """Two ports with such names are already different, so no name needs a hash of the whole value."""
    names = _anonymized_if_names(["Custom.100", "custom.100", "eth1-red", "Eth1-red"])
    first, second = names["Custom.100"], names["custom.100"]
    assert first != second and first.casefold() == second.casefold()
    assert re.fullmatch(r"(?i:iface)-[0-9a-f]{6}\.100", first)
    assert (names["eth1-red"], names["Eth1-red"]) == ("eth1", "Eth1")


@pytest.mark.parametrize(
    "name",
    [
        "Mgmt.100",  # XOS has no ".N"
        "lte0aabb.0011",
        "eth1-cafe.0011",
        "sfp-192.168.1.10",
        "sfp-00:11:22:33:44:55",
        "lte0011.2233.4455",
        "lte2001:db8::1",
    ],
)
def test_a_name_that_is_hashed_whole_in_one_spelling_shows_no_part_in_another(name):
    """The prefixes are case-sensitive, so the rules can find address text in only one of the spellings."""
    names = _anonymized_if_names([name.upper(), name])
    assert len(set(names.values())) == 2 and len({out.casefold() for out in names.values()}) == 1
    assert all(re.fullmatch(r"(?i:iface)-[0-9A-Fa-f]{6}", out) for out in names.values())


def _case_variants(name, count):
    """Return *count* spellings of *name* that differ only in case."""
    return ["".join(letters) for letters in islice(product(*((char, char.upper()) for char in name)), count)]


def test_each_spelling_of_one_name_stays_different():
    """The hyphen of a pseudonym has no upper case, so it cannot tell two spellings apart."""
    names = _anonymized_if_names(_case_variants("custom", 64))
    assert len(set(names.values())) == 64
    assert len({name.casefold() for name in names.values()}) == 1


def test_more_spellings_than_a_pseudonym_can_have_are_refused():
    """No two ports get one name when the letters of the pseudonym are used up."""
    # The pseudonym "iface-025006" of this name has five letters, so it has 32 spellings.
    names = _case_variants("storage", 33)
    with pytest.raises(RuntimeError, match="too many"):
        _anonymized_if_names(names)


def test_names_that_differ_only_in_case_stay_the_same_when_anonymized_again():
    """A recording is anonymized again when it is submitted, so each pseudonym form must stay."""
    ports = [{"port_id": i, "ifName": name, "ifType": "other"} for i, name in enumerate(("Custom", "custom"), 1)]
    once = anonymize_recording(_ports(*ports))
    names = [port["ifName"] for port in _response(once, "GET /api/v0/devices/1/ports")["ports"]]

    assert names[0] != names[1] and names[0].casefold() == names[1].casefold()
    again = _response(anonymize_recording(once), "GET /api/v0/devices/1/ports")["ports"]
    assert [port["ifName"] for port in again] == names


def test_a_neighbour_keeps_its_own_name_map():
    """Two neighbours can advertise names with one token, because their ports are not the same port."""
    rec = _ports({"port_id": 1, "ifName": "ether9", "ifType": "ethernetCsmacd"})
    names = [(7, "", "ether1-red"), (8, "", "ether1-blue"), (0, "a", "ether2-red"), (0, "b", "ether2-blue")]
    # A row without an ID and without a hostname names no known neighbour.
    names += [(0, "", "ether3-red"), (0, "", "ether3-blue")]
    rec["responses"]["GET /api/v0/devices/1/links"] = {
        "status": "ok",
        "links": [
            {
                "id": i,
                "local_port_id": 1,
                "remote_device_id": device,
                "remote_hostname": hostname,
                "remote_port": name,
            }
            for i, (device, hostname, name) in enumerate(names, 1)
        ],
    }

    links = _response(anonymize_recording(rec), "GET /api/v0/devices/1/links")["links"]

    assert [link["remote_port"] for link in links] == ["ether1", "ether1", "ether2", "ether2", "ether3", "ether3"]


def test_one_annotated_name_in_two_responses_keeps_its_token():
    """The same name in the port list and in the port detail is one name, not a conflict."""
    port = {"port_id": 1, "ifName": "ether1-customer", "ifType": "ethernetCsmacd"}
    rec = _ports(dict(port))
    rec["responses"]["GET /api/v0/ports/1"] = {"status": "ok", "port": [dict(port)]}
    responses = anonymize_recording(rec)["responses"].values()
    assert [p["ifName"] for body in responses for p in body.get("ports", body.get("port"))] == ["ether1", "ether1"]


def test_annotated_description_keeps_the_token_of_its_own_port():
    """The ifName of a port does not make the shortened ifDescr of the same port a conflict."""
    rec = _ports({"port_id": 1, "ifName": "ether1", "ifDescr": "ether1-customer", "ifType": "ethernetCsmacd"})
    port = _response(anonymize_recording(rec), "GET /api/v0/devices/1/ports")["ports"][0]
    assert (port["ifName"], port["ifDescr"]) == ("ether1", "ether1")


def test_transceiver_serial_and_model_pseudonymized_optics_preserved():
    """Transceiver serials and models use tokens, and optics keep their shape."""
    rec = {
        "schema_version": 1,
        "name": "optics",
        "device_id": 1,
        "responses": {
            "GET /api/v0/devices/1/transceivers": {
                "status": "ok",
                "transceivers": [
                    {
                        "port_id": 519,
                        "entity_physical_index": 1610899520,
                        "type": "CFP2/QSFP28",
                        "model": "3HE10550AARA01",
                        "serial": "X42AU0D",
                        "channels": 4,
                        "connector": "LC",
                        "wavelength": 1301,
                    }
                ],
            }
        },
    }
    t = _response(anonymize_recording(rec), "GET /api/v0/devices/1/transceivers")["transceivers"][0]
    # Serial is a per-unit identifier (not a match key) → pseudonymized.
    assert t["serial"].startswith("SN-") and "X42AU0D" not in t["serial"]
    assert re.fullmatch(r"MODEL-[0-9a-f]{6}", t["model"])
    # Logic-bearing optics shape (what an outcome test asserts) is untouched.
    assert isinstance(t["port_id"], int) and t["port_id"] != 519
    assert t["type"] == "CFP2/QSFP28"
    assert t["channels"] == 4
    assert t["connector"] == "LC"
    assert t["wavelength"] == 1301
    assert find_pii(anonymize_recording(rec)) == []


@pytest.mark.django_db  # map_sensors_to_serial_links reads the SerialSensorTypePattern rows
def test_serial_sensor_label_anonymized_preserving_is_configured():
    """sensor_descr hostnames are pseudonymized but generic port labels stay, so is_configured is unchanged."""
    sensors = [
        {
            "sensor_id": 1,
            "device_id": 1,
            "sensor_type": "acsSerialPortTable",
            "sensor_index": "acsSerialPortTableStatus.7",
            "sensor_descr": "ttyS7 Status",
            "sensor_oid": ".1.3.6.1.4.1.10418.16.2.5.1.5.7",
        },
        {
            "sensor_id": 2,
            "device_id": 1,
            "sensor_type": "acsSerialPortTable",
            "sensor_index": "acsSerialPortTableStatus.8",
            "sensor_descr": "PROD-LAB03A-RA1 Status",
            "sensor_oid": ".1.3.6.1.4.1.10418.16.2.5.1.5.8",
        },
    ]
    rec = {
        "schema_version": 1,
        "name": "serial",
        "device_id": 1,
        "responses": {"GET /api/v0/resources/sensors": {"status": "ok", "sensors": sensors}},
    }
    anon = anonymize_recording(rec)
    asens = _response(anon, "GET /api/v0/resources/sensors")["sensors"]

    # Default port label kept verbatim (no PII); customised hostname label pseudonymized.
    assert asens[0]["sensor_descr"] == "ttyS7 Status"
    assert asens[1]["sensor_descr"].startswith("device-")
    assert "PROD-LAB03A-RA1" not in asens[1]["sensor_descr"]
    # Logic-bearing fields preserved so the mapping still resolves.
    assert asens[0]["sensor_index"] == "acsSerialPortTableStatus.7"
    assert asens[0]["sensor_type"] == "acsSerialPortTable"

    # The is_configured OUTCOME resolves identically before and after anonymization.
    raw_flags = [r["is_configured"] for r in map_sensors_to_serial_links(sensors, device_id=1)]
    anon_flags = [r["is_configured"] for r in map_sensors_to_serial_links(asens, device_id=anon["device_id"])]
    assert raw_flags == anon_flags == [False, True]  # default ttyS7 vs custom label — both states exercised
    # find_pii is clean — incl. no false-positive on the dotted SNMP sensor_oid.
    assert find_pii(anon) == []


def test_serial_sensor_short_hostname_label_is_pseudonymized():
    """A short hostname label (e.g. "core1") looks like a port name but must be pseudonymized, not kept."""
    rec = {
        "schema_version": 1,
        "name": "serial",
        "device_id": 1,
        "responses": {
            "GET /api/v0/resources/sensors": {
                "status": "ok",
                "sensors": [
                    {
                        "sensor_id": 1,
                        "device_id": 1,
                        "sensor_type": "acsSerialPortTable",
                        "sensor_index": "acsSerialPortTableStatus.3",
                        "sensor_descr": "core1 Status",  # a device shorthand, not a generic port label
                    }
                ],
            }
        },
    }
    descr = _response(anonymize_recording(rec), "GET /api/v0/resources/sensors")["sensors"][0]["sensor_descr"]
    assert descr.startswith("device-")
    assert "core1" not in descr


def _sensors(*sensor_dicts, serial_type_patterns=None):
    rec = {
        "schema_version": 1,
        "name": "serial",
        "device_id": 1,
        "responses": {"GET /api/v0/resources/sensors": {"status": "ok", "sensors": list(sensor_dicts)}},
    }
    if serial_type_patterns is not None:
        rec["serial_type_patterns"] = serial_type_patterns
    return rec


def test_lag_name_matched_by_the_recordings_own_pattern_survives():
    """A name the recording's OWN captured lag_patterns recognize stays verbatim — hashing it would leave the pattern matching nothing, so replay stops seeing the aggregate."""
    rec = _ports({"port_id": 1, "ifName": "agg7", "ifType": "propVirtual"})
    rec["lag_patterns"] = {"myos": r"^agg\d+$"}

    anon = anonymize_recording(rec)

    assert _response(anon, "GET /api/v0/devices/1/ports")["ports"][0]["ifName"] == "agg7"


def test_lag_pattern_cannot_preserve_free_text():
    """The captured patterns are operator-authored, so a sloppy catch-all must NOT turn the preserve rule into a leak of every annotated interface name."""
    rec = _ports({"port_id": 1, "ifName": "to_core-rtr Customer A", "ifType": "propVirtual"})
    rec["lag_patterns"] = {"myos": "^.+$"}

    name = _response(anonymize_recording(rec), "GET /api/v0/devices/1/ports")["ports"][0]["ifName"]

    assert name.startswith("iface-")
    assert "core-rtr" not in name


@pytest.mark.parametrize("template, label", [("Line {N}", "Line 3"), ("Line {N} / Port {N}", "Line 3 / Port 3")])
def test_serial_default_label_from_the_recordings_own_patterns_is_preserved(template, label):
    """The recording's serial_type_patterns define the default label (the seeded Cisco map is "Line {N}", which no built-in prefix rule knows), and hashing such a label would flip is_configured False -> True on replay."""
    rec = _sensors(
        {
            "sensor_id": 1,
            "device_id": 1,
            "sensor_type": "ciscoAsyncLine",
            "sensor_index": "ciscoAsyncLine.3",
            "sensor_descr": label,
        },
        serial_type_patterns={"ciscoAsyncLine": template},
    )

    anon = anonymize_recording(rec)
    sensors = _response(anon, "GET /api/v0/resources/sensors")["sensors"]

    assert sensors[0]["sensor_descr"] == label
    # The outcome the label feeds resolves identically before and after anonymization.
    types = {"ciscoAsyncLine": template}
    raw_sensors = rec["responses"]["GET /api/v0/resources/sensors"]["sensors"]
    raw = map_sensors_to_serial_links(raw_sensors, device_id=1, sensor_types=types)
    anonymized = map_sensors_to_serial_links(sensors, device_id=anon["device_id"], sensor_types=types)
    assert [r["is_configured"] for r in raw] == [r["is_configured"] for r in anonymized] == [False]


def test_serial_custom_label_still_pseudonymized_under_a_captured_pattern():
    """The default-label rule must not become a blanket keep: a customised label is a hostname."""
    rec = _sensors(
        {
            "sensor_id": 1,
            "device_id": 1,
            "sensor_type": "ciscoAsyncLine",
            "sensor_index": "ciscoAsyncLine.3",
            "sensor_descr": "core-rtr01",
        },
        serial_type_patterns={"ciscoAsyncLine": "Line {N}"},
    )

    descr = _response(anonymize_recording(rec), "GET /api/v0/resources/sensors")["sensors"][0]["sensor_descr"]

    assert descr.startswith("device-")
    assert "core-rtr01" not in descr


def test_transceiver_vendor_is_pseudonymized():
    """The /transceivers vendor names the manufacturer the os hash masks, and nothing reads it."""
    rec = _ports()
    key = "GET /api/v0/devices/1/transceivers"
    rec["responses"][key] = {
        "status": "ok",
        "transceivers": [{"port_id": 1, "vendor": "Finisar", "oui": 36965, "model": "FTLX8574D3BCL"}],
    }

    item = _response(anonymize_recording(rec), key)["transceivers"][0]

    assert item["vendor"] != "Finisar"
    assert item["vendor"].startswith("MFG-")


def test_transceiver_oui_is_masked():
    """
    36965 is 0x009065, Finisar's registered OUI, and it identifies the vendor on its own.

    Where the row's vendor is null the OUI is the only vendor field, so masking the name alone
    would leave the manufacturer readable.
    """
    rec = _ports()
    key = "GET /api/v0/devices/1/transceivers"
    rec["responses"][key] = {
        "status": "ok",
        "transceivers": [
            {"port_id": 1, "vendor": None, "oui": 36965},
            {"port_id": 2, "vendor": None, "oui": 9098},
            {"port_id": 3, "vendor": None, "oui": 0},
        ],
    }

    rows = _response(anonymize_recording(rec), key)["transceivers"]

    assert rows[0]["oui"] != 36965
    assert isinstance(rows[0]["oui"], int), "the recorded shape must keep its integer type"
    assert 0 <= rows[0]["oui"] <= 0xFFFFFF
    # Distinct vendors stay distinct: the recording exists to preserve that cardinality.
    assert rows[0]["oui"] != rows[1]["oui"]
    # 0 means "no OUI" in LibreNMS, so masking it would invent a vendor where there was none.
    assert rows[2]["oui"] == 0


def test_breakout_names_remain_distinct_after_anonymization():
    recording = _ports(
        {"port_id": 1, "ifName": "swp1s0", "ifDescr": "swp1s0"},
        {"port_id": 2, "ifName": "swp1s1", "ifDescr": "swp1s1"},
    )

    anonymized = anonymize_recording(recording)

    ports = _response(anonymized, "GET /api/v0/devices/1/ports")["ports"]
    assert [(port["ifName"], port["ifDescr"]) for port in ports] == [("swp1s0", "swp1s0"), ("swp1s1", "swp1s1")]


@pytest.mark.parametrize("name", ["tun-198.18.1.2", "tun198.18.1.2", "198.18.1.2-tunnel"])
def test_dotted_address_names_are_pseudonymized_as_a_whole(name):
    import re

    recording = _ports({"port_id": 1, "ifName": name, "ifDescr": name})
    recording["responses"]["GET /api/v0/devices/1/links"] = {"links": [{"remote_port": name}]}

    anonymized = anonymize_recording(recording)

    port = _response(anonymized, "GET /api/v0/devices/1/ports")["ports"][0]
    remote = _response(anonymized, "GET /api/v0/devices/1/links")["links"][0]["remote_port"]
    assert re.fullmatch(r"iface-[0-9a-f]{6}", port["ifName"])
    assert port["ifName"] == port["ifDescr"] == remote


def test_anonymization_accepts_a_hostname_device_target():
    recording = _ports({"port_id": 1, "ifName": "eth0"})
    recording["responses"]["GET /api/v0/devices/1"] = {"devices": [{"overwrite_ip": "target.example.invalid"}]}

    anonymized = anonymize_recording(recording)

    target = _response(anonymized, "GET /api/v0/devices/1")["devices"][0]["overwrite_ip"]
    assert target != "target.example.invalid"
    assert _is_doc_address(target)
    assert find_pii(anonymized) == []


def test_database_ids_are_remapped_consistently_across_recording_references():
    from copy import deepcopy

    recording = {
        "schema_version": 1,
        "name": "id-references",
        "device_id": 41,
        "meta": {"oob_id": 42},
        "responses": {
            "GET /api/v0/devices/41": {"devices": [{"device_id": "41", "location_id": 91}]},
            "GET /api/v0/devices/41/ports": {
                "ports": [
                    {"port_id": 71, "device_id": 41, "ifVrf": "81", "ifIndex": 71, "ifVlan": 81},
                    {"port_id": "72", "device_id": 41, "ifVrf": 0},
                ]
            },
            "GET /api/v0/devices/41/port_stack": {
                "mappings": [
                    {"high_port_id": "71", "low_port_id": 72},
                ]
            },
            "GET /api/v0/devices/41/ip": {
                "addresses": [
                    {"ipv4_address_id": 101, "ipv4_network_id": 102, "port_id": "71"},
                ]
            },
            "GET /api/v0/devices/41/links": {
                "links": [
                    {
                        "link_id": 103,
                        "local_device_id": 41,
                        "remote_device_id": "42",
                        "local_port_id": 71,
                        "remote_port_id": "73",
                    },
                    {"local_device_id": 41, "remote_device_id": 0, "local_port_id": 72, "remote_port_id": None},
                ]
            },
            "GET /api/v0/devices/41/transceivers": {"transceivers": [{"port_id": 71}]},
            "GET /api/v0/devices/42/ports": {"ports": [{"port_id": 73, "device_id": 42}]},
            "GET /api/v0/inventory/41?entPhysicalContainedIn=71": {
                "inventory": [
                    {
                        "entPhysical_id": 104,
                        "device_id": 41,
                        "entPhysicalIndex": 72,
                        "entPhysicalContainedIn": 71,
                        "entPhysicalParentRelPos": 1,
                    },
                ]
            },
            "GET /api/v0/routing/vrf": {"vrfs": [{"vrf_id": 81, "device_id": 41}]},
            "GET /api/v0/resources/sensors": {
                "sensors": [
                    {"sensor_id": 105, "device_id": 41, "sensor_index": "1.2"},
                ]
            },
        },
        "expected": {"lag_members": {"72": "71"}, "sub_interfaces": {"72": 71}},
    }
    original = deepcopy(recording)

    anonymized = anonymize_recording(recording, salt="capture-one")

    device_id = anonymized["device_id"]
    oob_id = anonymized["meta"]["oob_id"]
    assert device_id != 41 and oob_id != 42 and device_id != oob_id
    responses = anonymized["responses"]
    assert f"GET /api/v0/devices/{device_id}" in responses
    device = responses[f"GET /api/v0/devices/{device_id}"]["devices"][0]
    assert device["device_id"] == str(device_id)
    assert device["location_id"] != 91
    ports = responses[f"GET /api/v0/devices/{device_id}/ports"]["ports"]
    first, second = ports
    assert first["port_id"] != 71 and second["port_id"] != "72"
    assert str(first["port_id"]) != second["port_id"]
    assert first["device_id"] == second["device_id"] == device_id
    stack = responses[f"GET /api/v0/devices/{device_id}/port_stack"]["mappings"][0]
    assert stack["high_port_id"] == str(first["port_id"])
    assert stack["low_port_id"] == int(second["port_id"])
    address = responses[f"GET /api/v0/devices/{device_id}/ip"]["addresses"][0]
    assert address["port_id"] == str(first["port_id"])
    assert address["ipv4_address_id"] != 101 and address["ipv4_network_id"] != 102
    link, unresolved = responses[f"GET /api/v0/devices/{device_id}/links"]["links"]
    oob_port = responses[f"GET /api/v0/devices/{oob_id}/ports"]["ports"][0]
    assert link["local_device_id"] == device_id
    assert link["remote_device_id"] == str(oob_id)
    assert link["local_port_id"] == first["port_id"]
    assert link["remote_port_id"] == str(oob_port["port_id"])
    assert link["link_id"] != 103
    assert unresolved["remote_device_id"] == 0 and unresolved["remote_port_id"] is None
    assert responses[f"GET /api/v0/devices/{device_id}/transceivers"]["transceivers"][0]["port_id"] == first["port_id"]
    inventory = responses[f"GET /api/v0/inventory/{device_id}?entPhysicalContainedIn=71"]["inventory"][0]
    assert inventory["entPhysical_id"] != 104
    assert inventory["entPhysicalIndex"] == 72 and inventory["entPhysicalContainedIn"] == 71
    assert inventory["entPhysicalParentRelPos"] == 1
    assert first["ifIndex"] == 71 and first["ifVlan"] == 81 and second["ifVrf"] == 0
    assert first["ifVrf"] == str(responses["GET /api/v0/routing/vrf"]["vrfs"][0]["vrf_id"])
    sensor = responses["GET /api/v0/resources/sensors"]["sensors"][0]
    assert sensor["sensor_id"] != 105 and sensor["device_id"] == device_id and sensor["sensor_index"] == "1.2"
    assert anonymized["expected"]["lag_members"] == {second["port_id"]: str(first["port_id"])}
    assert anonymized["expected"]["sub_interfaces"] == {second["port_id"]: first["port_id"]}
    assert recording == original
    assert anonymize_recording(recording, salt="capture-one") == anonymized
    other = anonymize_recording(recording, salt="capture-two")
    assert other["device_id"] != device_id
    assert other["meta"]["oob_id"] != oob_id


def test_database_id_namespaces_keep_overlapping_table_ids_distinct():
    recording = _ports(
        {
            "device_id": 1,
            "port_id": 1,
            "local_port_id": "1",
            "ifVrf": "1",
            "vrf_id": 1,
            "sensor_id": 1,
            "entPhysical_id": 1,
            "location_id": 1,
            "vlan_id": 1,
            "port_vlan_id": 1,
            "ifVlan": 1,
            "vlan": 1,
            "vlan_vlan": 1,
        }
    )

    anonymized = anonymize_recording(recording, salt="table-ids")
    port = _response(anonymized, "GET /api/v0/devices/1/ports")["ports"][0]

    identifiers = [
        port[key]
        for key in (
            "device_id",
            "port_id",
            "vrf_id",
            "sensor_id",
            "entPhysical_id",
            "location_id",
            "vlan_id",
            "port_vlan_id",
        )
    ]
    assert len(set(identifiers)) == len(identifiers)
    assert all(isinstance(value, int) and 1 < value <= 2147483647 for value in identifiers)
    assert port["device_id"] == anonymized["device_id"]
    assert port["local_port_id"] == str(port["port_id"])
    assert port["ifVrf"] == str(port["vrf_id"])
    assert port["ifVlan"] == port["vlan"] == port["vlan_vlan"] == 1


@pytest.mark.parametrize("field", ["port_id", "poller_group"])
@pytest.mark.parametrize("value", [None, 0, "0", -1, "-1", "", "-"])
def test_database_id_absence_sentinels_survive_anonymization(field, value):
    anonymized = anonymize_recording(_ports({field: value}), salt="absent-id")

    assert _response(anonymized, "GET /api/v0/devices/1/ports")["ports"][0][field] == value


@pytest.mark.parametrize("value", [True, False, 1.5, "invalid", {}, [], "9" * 5000])
def test_anonymization_rejects_invalid_database_ids(value):
    from netbox_librenms_plugin.data_shapes.anonymize import MalformedRecordingError

    with pytest.raises(MalformedRecordingError, match="Database IDs"):
        anonymize_recording(_ports({"port_id": value}), salt="invalid-id")


def test_anonymization_rejects_an_oversized_device_id_in_a_route():
    from netbox_librenms_plugin.data_shapes.anonymize import MalformedRecordingError

    recording = _ports({"port_id": 1})
    recording["responses"]["GET /api/v0/devices/" + "9" * 5000] = {"devices": []}

    with pytest.raises(MalformedRecordingError, match="Database IDs"):
        anonymize_recording(recording, salt="invalid-id")


def test_bare_database_ids_share_their_containing_table_mapping():
    recording = _ports({"port_id": 71})
    recording["responses"].update(
        {
            "GET /api/v0/devices/1": {
                "devices": [
                    {"device_id": 1, "location_id": 91, "location": {"id": "91", "location": "Lab"}},
                ]
            },
            "GET /api/v0/devices/1/port_stack": {
                "mappings": [
                    {"id": 92, "port_stack_id": "92", "high_port_id": 71, "low_port_id": 0},
                ]
            },
            "GET /api/v0/devices/1/links": {"links": [{"id": 92, "link_id": "92", "local_port_id": 71}]},
            "GET /api/v0/devices/1/transceivers": {"transceivers": [{"id": 92, "transceiver_id": "92", "port_id": 71}]},
        }
    )

    first = anonymize_recording(recording, salt="bare-ids-one")
    second = anonymize_recording(recording, salt="bare-ids-two")

    device = _response(first, "GET /api/v0/devices/1")["devices"][0]
    assert device["location"]["id"] != "91"
    assert device["location"]["id"] == str(device["location_id"])
    assert device["location"]["id"] != _response(second, "GET /api/v0/devices/1")["devices"][0]["location"]["id"]
    identifiers = []
    for route, collection, field in (
        ("port_stack", "mappings", "port_stack_id"),
        ("links", "links", "link_id"),
        ("transceivers", "transceivers", "transceiver_id"),
    ):
        row = _response(first, f"GET /api/v0/devices/1/{route}")[collection][0]
        other = _response(second, f"GET /api/v0/devices/1/{route}")[collection][0]
        assert isinstance(row["id"], int) and row["id"] != 92
        assert str(row["id"]) == row[field]
        assert row["id"] != other["id"]
        identifiers.append(row["id"])
    assert len(set(identifiers)) == 3
    assert recording["responses"]["GET /api/v0/devices/1"]["devices"][0]["location"]["id"] == "91"


def test_anonymization_rejects_a_bare_id_without_a_known_table():
    recording = _ports({"port_id": 1, "unknown_table": {"id": 91}})

    with pytest.raises(ValueError, match="Database ID has no recognized table context"):
        anonymize_recording(recording)


@pytest.mark.parametrize("value", [7, "7"])
def test_poller_group_database_id_changes_between_recordings(value):
    recording = _ports({"port_id": 71})
    recording["responses"]["GET /api/v0/devices/1"] = {
        "devices": [{"device_id": 1, "poller_group": value, "poller_group_id": 7}]
    }

    first = anonymize_recording(recording, salt="poller-group-one")
    second = anonymize_recording(recording, salt="poller-group-two")
    device = _response(first, "GET /api/v0/devices/1")["devices"][0]
    other = _response(second, "GET /api/v0/devices/1")["devices"][0]

    assert device["poller_group"] != value
    assert type(device["poller_group"]) is type(value)
    assert str(device["poller_group"]) == str(device["poller_group_id"])
    assert device["poller_group"] != other["poller_group"]
    assert recording["responses"]["GET /api/v0/devices/1"]["devices"][0]["poller_group"] == value


def test_device_parent_id_matches_the_referenced_device():
    recording = _ports({"port_id": 71})
    recording["responses"].update(
        {
            "GET /api/v0/devices/1": {"devices": [{"device_id": 1, "parent_id": "42"}]},
            "GET /api/v0/devices/42": {"devices": [{"device_id": 42, "parent_id": 0}]},
            "GET /api/v0/devices/1/links": {"links": [{"remote_device_id": 42}]},
        }
    )

    anonymized = anonymize_recording(recording, salt="device-parent")
    device = _response(anonymized, "GET /api/v0/devices/1")["devices"][0]
    parent_id = _response(anonymized, "GET /api/v0/devices/1/links")["links"][0]["remote_device_id"]

    assert device["parent_id"] == str(parent_id)
    assert parent_id != 42
    assert anonymized["responses"][f"GET /api/v0/devices/{parent_id}"]["devices"][0] == {
        "device_id": parent_id,
        "parent_id": 0,
    }
    assert recording["responses"]["GET /api/v0/devices/1"]["devices"][0]["parent_id"] == "42"


@pytest.mark.parametrize("references", ["42", "42,43"])
def test_device_dependency_ids_match_device_references(references):
    recording = _ports({"port_id": 71})
    recording["responses"].update(
        {
            "GET /api/v0/devices/1": {"devices": [{"device_id": 1, "dependency_parent_id": references}]},
            "GET /api/v0/devices/1/links": {
                "links": [{"remote_device_id": int(value)} for value in references.split(",")]
            },
        }
    )

    anonymized = anonymize_recording(recording, salt="device-dependencies")
    device = _response(anonymized, "GET /api/v0/devices/1")["devices"][0]
    links = _response(anonymized, "GET /api/v0/devices/1/links")["links"]

    assert device["dependency_parent_id"] == ",".join(str(link["remote_device_id"]) for link in links)
    assert device["dependency_parent_id"] != references


@pytest.mark.parametrize("value", [None, "", 0, "0"])
def test_device_dependency_absence_survives_anonymization(value):
    recording = _ports({"port_id": 71})
    recording["responses"]["GET /api/v0/devices/1"] = {"devices": [{"device_id": 1, "dependency_parent_id": value}]}

    anonymized = anonymize_recording(recording, salt="absent-dependency")
    assert _response(anonymized, "GET /api/v0/devices/1")["devices"][0]["dependency_parent_id"] == value


@pytest.mark.parametrize("address", ["fd12:3456::1", "fe80::1", "::1"])
def test_find_pii_ipv6_flags_an_address_after_a_mib_prefix(address):
    """A MIB separator must not hide an address suffix from the recording check."""
    rec = _ports({"port_id": 1, "ifName": "Gi0/1", "entPhysicalName": f"EXAMPLE-MIB::{address}"})

    assert ("ipv6", address) in {(finding["kind"], finding["value"]) for finding in find_pii(rec)}
