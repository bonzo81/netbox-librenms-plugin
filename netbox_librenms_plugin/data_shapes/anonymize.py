"""
Apply deterministic anonymization to LibreNMS data-shape recordings.

Preserve structural interface, ENTITY-MIB, VLAN, and transceiver optics fields.
Map all model SKUs to MODEL tokens with one map per recording. Strip whitespace
and normalize case for model identity. Keep model placeholders unchanged.
Serials, hostnames, ENTITY-MIB display text, versions, and database IDs use
stable tokens within each recording, so equal values and references still join.
OS tokens remain stable across recordings for novelty comparisons.
Vendor OIDs use the example-enterprise arc.

Replace IPs with documentation addresses and MACs with synthetic addresses.
Clear private free text and credentials. Remove coordinates.
Use find_pii to check the result for residual identifying data.
"""

import hashlib
import ipaddress
import re
from collections import defaultdict
from collections.abc import Mapping
from types import MappingProxyType
from typing import NamedTuple

from netbox_librenms_plugin.constants import (
    GENERIC_CONTAINER_MODELS,
    JUNOS_FPC_DESCR_PREFIX,
    JUNOS_FPC_LOCATOR_RE,
    JUNOS_PIC_LOCATOR_RE,
    JUNOS_PORT_LOCATOR_RE,
    JUNOS_VC_ROOT_DESCR_MARKER,
    LIBRENMS_EMPTY_MESSAGES,
    LIBRENMS_GLOBAL_ROUTING_INSTANCE,
    LIBRENMS_PLACEHOLDER_VALUES,
    is_librenms_placeholder,
)
from netbox_librenms_plugin.data_shapes.ports import (
    ANON_INTERFACE_NAME_PREFIX,
    ANON_INTERFACE_NAME_RE,
    compile_lag_patterns,
    name_matches_lag_pattern,
)
from netbox_librenms_plugin.data_shapes.recordings_store import recording_meta
from netbox_librenms_plugin.import_utils.virtual_chassis import junos_fpc_slot
from netbox_librenms_plugin.serial_identity import SerialContext, anonymize_input, plain_context

# Preserve structural fields. Model SKUs use shared tokens.
PRESERVE_KEYS = frozenset(
    {
        "ifType",
        "ifIndex",
        "ifSpeed",
        "ifMtu",
        "ifAdminStatus",
        "ifOperStatus",
        "ifVlan",
        "ifTrunk",
        # Address prefix lengths: parse_librenms_ip_entry reads them alongside the address, so a
        # scrubbed one makes the row unparseable.
        "prefix_length",
        "ipv4_prefixlen",
        "ipv6_prefixlen",
        # Keep the protocol to distinguish the same neighbour reported by CDP and LLDP.
        "protocol",
        "entPhysicalClass",
        "entPhysicalIndex",
        "entPhysicalContainedIn",
        "entPhysicalParentRelPos",
        # NOTE: `os` is NOT preserved — it's pseudonymized to a stable os-<hash> (see
        # pseudonymize_os) so a recording never advertises the exact platform.
        "status",
        # serial-port sensor logic-bearing fields (Avocent console servers). parse_port_number
        # reads the trailing int from sensor_index; sensor_type gates the AVOCENT filter.
        "sensor_index",
        "sensor_type",
        "vlan",
        "vlan_vlan",
        "untagged",
        "tagged",
        # transceiver optics shape
        "type",
        "channels",
        "connector",
        "wavelength",
    }
)
# Interface-name fields: pattern-aware (see _anon_interface_name). The logic-bearing port-name
# token is preserved; custom names and free-text annotations are dropped/pseudonymized.
# ``remote_port`` is the same kind of value on the far end of a link, matched against NetBox
# interface names by the cables tab, so it gets the same pattern-aware treatment.
INTERFACE_NAME_KEYS = frozenset({"ifName", "ifDescr", "remote_port"})
# Serial-port sensor label (Avocent). A default/uncustomised label is a generic port name
# (no PII); a customised one is the attached device's hostname. Pattern-aware (see
# _anon_serial_label) so the is_configured outcome (label vs port name) is preserved.
SERIAL_LABEL_KEYS = frozenset({"sensor_descr"})
# BGP ASN — identifying, not read by the sync logic. Mapped to a deterministic private ASN.
BGP_KEYS = frozenset({"bgpLocalAs", "bgpLocalas", "bgp_local_as"})
# Stable VRF tokens preserve joins. Keep the global-instance literal.
VRF_NAME_KEYS = frozenset({"vrf_name"})
# The SNMP table index of the VRF row. On Nokia it is a plain ordinal ("1"), but the ENTITY form
# other platforms report is the name length followed by its ASCII codes — 8.77.103.109.116.45.118
# .114.102 spells "Mgmt-vrf" — so copying it through would publish the name the rule above hides.
# Read by nothing, so it is mapped to a stable dotted-decimal token of the same shape.
VRF_INDEX_KEYS = frozenset({"vrf_oid"})
# The route distinguisher holds an ASN or an IP, then the assigned number. Identifying, read by
# nothing, and find_pii trips on the IP form, so it is remapped with its shape kept.
ROUTE_DISTINGUISHER_KEYS = frozenset({"mplsVpnVrfRouteDistinguisher"})
SERIAL_KEYS = frozenset({"serial", "entPhysicalSerialNum"})
# Use one hostname token for device names and operator display labels.
HOSTNAME_KEYS = frozenset(
    {"hostname", "sysName", "remote_hostname", "display", "display_template", "display_name", "label"}
)
# Use one model identity across device, inventory, transceiver, and link rows.
MODEL_KEYS = frozenset({"hardware", "remote_platform", "entPhysicalModelName", "model"})
_MODEL_PLACEHOLDERS = GENERIC_CONTAINER_MODELS | LIBRENMS_PLACEHOLDER_VALUES
# entPhysicalMfgName is the ENTITY-MIB manufacturer name (e.g. "Cisco Systems Inc."). It names the
# vendor the os-hash deliberately masks and is read by no sync logic, so it's pseudonymized to a
# deterministic MFG-<hash> — the field shape (present, non-empty) survives without the vendor.
# "vendor" is the transceiver vendor LibreNMS reports on /transceivers. Same shape and same
# reasoning: it names the vendor the os-hash masks, and no sync logic reads it.
MFG_KEYS = frozenset({"entPhysicalMfgName", "vendor"})
# Replace private ENTITY display text. Structural fields and model tokens keep joins.
# A description keeps only the Junos Virtual Chassis markers that VC detection reads and a leading "Front Panel".
ENTITY_TEXT_KEYS = frozenset({"entPhysicalName", "entPhysicalDescr"})
# The transceiver OUI is the IEEE-registered manufacturer prefix as an integer: 36965 is 0x009065,
# Finisar. Where "vendor" is null it is the only vendor identifier on the row, so masking the name
# alone would leave the vendor readable. Mapped to a deterministic 24-bit value, which keeps the
# integer type and the row-to-row cardinality the recording exists to preserve. Read by no sync
# logic. 0 means "no OUI" in LibreNMS and is left alone so it stays distinguishable from a mask.
OUI_KEYS = frozenset({"oui"})
# Version and revision text can identify the vendor or build.
VERSION_KEYS = frozenset(
    {
        "version",
        "features",
        "entPhysicalFirmwareRev",
        "entPhysicalHardwareRev",
        "entPhysicalSoftwareRev",
        "remote_version",
        "revision",
    }
)
# ``ipv4_address`` / ``ipv6_address`` / ``ipv6_compressed`` are the /devices/{id}/ip row forms
# parse_librenms_ip_entry accepts. They are real routable addresses, so they map to the
# documentation ranges like every other address.
IP_KEYS = frozenset(
    {
        "ip",
        "ipv4",
        "ipv6",
        "inet",
        "ip_address",
        "overwrite_ip",
        "ipv4_address",
        "ipv6_address",
        "ipv6_compressed",
    }
)
MAC_KEYS = frozenset({"ifPhysAddress", "mac", "mac_address"})
GEO_KEYS = frozenset({"lat", "lng", "latitude", "longitude"})
LOCATION_KEYS = frozenset({"location", "sysLocation"})
# Operator-configurable free text → scrubbed to "". entPhysicalAssetID (RFC 2737 asset-tracking id)
# and entPhysicalAlias (manager-assigned alias) can carry internal asset tags / rack codes; neither
# is read by the sync logic.
FREETEXT_KEYS = frozenset(
    {
        "ifAlias",
        "sysContact",
        "sysDescr",
        "purpose",
        "notes",
        "group",
        "entPhysicalAssetID",
        "entPhysicalAlias",
        # ENTITY-MIB manufacture date (e.g. "2021-03-15,12:00:00.0") — an identifying build date read
        # by no sync logic, scrubbed to empty.
        "entPhysicalMfgDate",
        # VRF description is operator free text read by nothing; the SNMPv3 context name on an IP
        # row is often the VRF name again, which is exactly the value pseudonymized below.
        "mplsVpnVrfDescription",
        "context_name",
        "snmpEngineID",
    }
)
# OID-valued fields whose enterprise arc (1.3.6.1.4.1.<N>) names the vendor — e.g. sysObjectID
# 1.3.6.1.4.1.6527… (Nokia), sensor_oid …10418… (Avocent). They re-reveal the platform that
# pseudonymize_os hides, and no sync logic reads them, so map each to a well-formed OID under the
# IANA example-enterprise number (32473, RFC 5612) so the shape is kept but the vendor is not.
OID_KEYS = frozenset({"sysObjectID", "sensor_oid", "entPhysicalVendorType"})
# SNMP credentials/config from the device row — secrets, scrubbed to empty. A LibreNMS
# /api/v0/devices/{id} response is a full DB row that carries these in plaintext; none are read
# by the sync logic, so blanking them all is safe and conservative.
SNMP_CREDENTIAL_KEYS = frozenset(
    {
        "community",
        "authname",
        "authpass",
        "authalgo",
        "cryptopass",
        "cryptoalgo",
        "authlevel",
        "snmpver",
        "snmp_community",
    }
)
# Safety-net (find_pii) key denylist: any non-empty string under a key whose name suggests a
# secret is flagged for review, even if it's a field the rules above don't explicitly cover.
_SECRET_KEY_HINTS = (
    "pass",
    "community",
    "secret",
    "token",
    "cryptopass",
    "privkey",
    "priv_key",
    "private_key",
    "authkey",
    "auth_key",
    "apikey",
    "api_key",
)

# Documentation/synthetic ranges this module emits — find_pii() allows them.
_DOC_IP_NETWORKS = tuple(
    ipaddress.ip_network(network) for network in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24", "2001:db8::/32")
)
_SYNTH_MAC_PREFIX = "02:00:00"

# Octet-validated (0-255) and bounded so dotted-decimal SNMP OIDs (1.3.6.1.4.1.9.1…) and
# letter-suffixed version strings (24.4.1.41I-ULH) don't read as IPs. A genuine IP — preceded
# and followed by a non-word, non-dot boundary — still matches.
_OCTET = r"(?:25[0-5]|2[0-4]\d|1?\d?\d)"
_IPV4_RE = re.compile(rf"(?<![\w.]){_OCTET}(?:\.{_OCTET}){{3}}(?![\w.])")
_INTERFACE_IPV4_RE = re.compile(rf"(?<![\d.]){_OCTET}(?:\.{_OCTET}){{3}}(?![\d.])")
# Match full AND compressed (::) IPv6 — the old "3+ groups, all present" form missed compressed
# literals like 2001:4860::1, which then slipped past the residual-PII safety net. This is the
# standard comprehensive grammar: it requires either 8 groups or a "::" compression marker, so a
# plain colon-separated decimal sequence (e.g. a "12:34:56" timestamp) is NOT matched.
_H16 = r"[0-9A-Fa-f]{1,4}"
_IPV6_RE = re.compile(
    r"(?<![0-9A-Fa-f:])(?:"
    rf"(?:{_H16}:){{7}}{_H16}"  # 1:2:3:4:5:6:7:8
    rf"|(?:{_H16}:){{1,7}}:"  # 1::            1:2:3:4:5:6:7::
    rf"|(?:{_H16}:){{1,6}}:{_H16}"  # 1::8          1:2:3:4:5:6::8
    rf"|(?:{_H16}:){{1,5}}(?::{_H16}){{1,2}}"  # 1::7:8        1:2:3:4:5::7:8
    rf"|(?:{_H16}:){{1,4}}(?::{_H16}){{1,3}}"
    rf"|(?:{_H16}:){{1,3}}(?::{_H16}){{1,4}}"
    rf"|(?:{_H16}:){{1,2}}(?::{_H16}){{1,5}}"
    rf"|{_H16}:(?::{_H16}){{1,6}}"  # 1::3:4:5:6:7:8
    rf"|:(?:(?::{_H16}){{1,7}}|:)"  # ::2:3:4:5:6:7:8  ::
    r")(?![0-9A-Fa-f:])"
)
# SNMP module-qualified names are not addresses. Keep address-shaped suffixes for the IPv6 scan.
_MIB_QUALIFIED_NAME_RE = re.compile(r"\b[A-Za-z][\w-]*-MIB::(?P<suffix>[\w:]+)")
_MAC_RE = re.compile(r"\b(?:[0-9a-fA-F]{2}[:-]){5}[0-9a-fA-F]{2}\b")
# Match a full email AND the dotless internal-domain form (``user@host``): internal mail domains and
# short-hostname contacts (e.g. ``netops@corp``) carry no dot, so requiring one let a real leak slip
# through a preserved free-text field. Two ReDoS-safety details keep this linear: each domain label is
# ``[\w-]+`` (NO ``.``), so ``.`` is an unambiguous separator — a ``[\w.-]`` label would overlap the
# ``\.`` and backtrack exponentially (CodeQL py/redos); and the local part is bounded to the RFC 5321
# max of 64, so a long no-``@`` run can't backtrack quadratically across word boundaries. A local part
# is still required, so a bare ``@handle`` or a spaced ``x @ y`` does not match.
_EMAIL_RE = re.compile(r"\b[\w.+-]{1,64}@[\w-]+(?:\.[\w-]+)*\b")
# Free-text FQDN safety-net (dotted labels + an alphabetic TLD). Anonymized hostnames are
# single-label ("device-xxxx") and versions/OIDs lack an alpha TLD, so they don't match.
_FQDN_RE = re.compile(r"\b(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)+[a-zA-Z]{2,}\b")
# find_pii: keys whose values are identifiers (firmware/model/version) that can look like a
# dotted IP (e.g. version "3.9.0.4") but are NOT addresses — exempt them from IP/FQDN flagging.
_IP_EXEMPT_KEYS = (
    frozenset(
        {
            "version",
            "features",
            # ENTITY display text stays subject to the address and hostname scan.
            "entPhysicalFirmwareRev",
            "entPhysicalHardwareRev",
            "entPhysicalSoftwareRev",
            "entPhysicalVendorType",
            "entPhysicalMfgName",
            "sysObjectID",
            "icon",  # static asset path, e.g. "images/os/nokia.svg" (looks like an FQDN, isn't)
        }
    )
    | MODEL_KEYS
)

# Known interface-name prefixes (junos / cisco ios-xe-xr / nokia / cumulus-arcos / linux / routeros). A name
# is a "real port" iff it's slot notation (1/1/c31/3, A/1) or one of these prefixes immediately
# followed by an optional '-' and a digit. Anything else (custom names like "AORTA-SSP-CUSTOMER-1",
# "to_core-rtr", "IXIA") is pseudonymized. Alternation backtracks, so prefix order doesn't matter.
_IF_PREFIXES = (
    "GigabitEthernet|TenGigabitEthernet|TenGigE|FortyGigabitEthernet|FortyGigE|HundredGigE|"
    "TwentyFiveGigE|FastEthernet|Ethernet|Port-channel|Bundle-Ether|MgmtEth|Management|Loopback|"
    "Tunnel|Serial|Vlan|"
    "ge|xe|et|fe|ae|irb|lo|em|fxp|gr|ip|lt|mt|pp|st|vcp|vme|fab|gre|ipip|pime|pimd|cbp|pip|esi|"
    "fti|sp|dsc|lsi|mtun|vt|esa|lag|demux|"
    "swp|bond|eth|ens|eno|enp|veth|mgmt|vni|br|"
    "Gi|Te|Fa|Hu|Fo|Twe|Eth|Po|BE|Lo|Tu|Se|nve|BVI|Null|"
    "ether|sfp|sfp-sfpplus|sfpplus|qsfpplus|qsfp28|qsfp56-dd|combo|wlan|wifi|lte"
)
# Junos pseudo-interfaces whose base name carries no slot/digit. Without a
# dedicated rule the general "prefix + digit" shape below never matches them, so a base/sub-unit
# pair like jsrv <-> jsrv.1 anonymizes to two unrelated iface-<hash> values and the resolver's
# name-based sub-unit pairing (low_name startswith high_name + '.') is lost. Match the bare base
# (optionally + '.unit') as a COMPLETE token, word-bounded, so the relationship survives while free
# text like "jsrv-customer" is still pseudonymized rather than preserved verbatim (which would leak
# it. Making the trailing digit optional would also preserve any value that starts with a short
# prefix such as "ip" or "lo".
_DIGITLESS_IF_NAMES = "jsrv|irb|dsc|lsi|mtun|pimd|pime|tap|gre|ipip|esi|mif|rbeb|vtep"
# systemd "predictable" Linux names (eno1np0, ens3f1, enp2s0f1np0): the n<phys_port> / f<function>
# segments are letters+digits that the general "stop at the first letter" run below would truncate,
# collapsing siblings like …np0 / …np1 onto one preserved token and breaking name-based correlation
# in captured recordings. Match the full systemd grammar as a leading token so the distinguishing
# suffix survives. enx<MAC> is intentionally NOT matched here — it's MAC-derived, so it falls through
# to the iface-<hash> pseudonym rather than leaking a MAC.
_LINUX_PREDICTABLE_IF_RE = r"(?:eno\d+|ens\d+(?:f\d+)?|enp\d+s\d+(?:f\d+)?)(?:np\d+)?(?:d\d+)?"
# A logic-bearing port-name token at the START of the string. Three shapes: a digit-less Junos
# special (above), slot notation (optional leading letter, then digit groups separated by '/'), or a
# known prefix + '-?' + digit. The trailing run is restricted to slot-path characters — digits and
# the separators '/', '.', ':', '-' — so it captures the rest of the slot/sub-unit but STOPS at the
# first letter or '_' that begins a free-text annotation (e.g. "eth0_customerA" -> "eth0"). Any
# letters that are legitimately part of a port name live in the prefix or in a '/'-delimited slot
# component (matched above), never in the bare trailing run.
# Linux tunnel devices. Some start with a prefix that is itself in _IF_PREFIXES ("ip", "gre"), so
# the generic "prefix + digit" shape below matches only the leading "ip6" and the trailing run
# stops at the first letter: ip6tnl0 and ip6tnl1 both reduced to "ip6", and _build_name_index then
# dropped the ambiguous token. The rest (sit0, tunl0, erspan0) matched no rule at all and were
# hashed, losing the pairing a tunnel name carries. Matched first so the full name survives.
_LINUX_TUNNEL_IF_RE = r"(?:ip6gretap|ip6gre|ip6tnl|gretap|erspan|tunl|sit|ipip|gre)\d+"
# XOS port number, slot:port or Mgmt as a complete token; the bounds keep circuit IDs, MACs and IPv6 out.
_XOS_PORT_RE = r"(?:[1-9]\d{0,2}(?::[1-9]\d{0,2})?|Mgmt)(?![\w/.:-])"

_PORT_TOKEN_RE = re.compile(
    rf"^(?:(?:{_DIGITLESS_IF_NAMES})(?:\.\d+)?(?![\w/.:-])"
    rf"|(?:swp\d+s\d+)[\d/.:-]*"
    rf"|(?:{_LINUX_TUNNEL_IF_RE})[\d/.:-]*"
    rf"|(?:{_LINUX_PREDICTABLE_IF_RE})[\d/.:-]*"
    rf"|(?:[A-Za-z]?\d+(?:/[A-Za-z]*\d+)+|[A-Za-z]/\d+|(?:{_IF_PREFIXES})-?\d)[\d/.:-]*"
    rf"|{_XOS_PORT_RE})"
)
_XOS_PORT_TOKEN_RE = re.compile(_XOS_PORT_RE)

# The complete list of token forms that a recording keeps; _PORT_TOKEN_RE only finds where a token ends.
# The 10-digit limit fits an ifIndex and excludes a MAC without separators.
_NUM = r"\d{1,10}"
_BOUNDED_LINUX_IF_RE = rf"(?:swp\d+s\d+|{_LINUX_TUNNEL_IF_RE}|{_LINUX_PREDICTABLE_IF_RE})".replace(r"\d+", _NUM)
_PREFIXED = rf"(?:{_IF_PREFIXES})-?{_NUM}"
_KEPT_PORT_FORM_RE = re.compile(
    rf"(?:{_DIGITLESS_IF_NAMES})(?:\.{_NUM})?"
    rf"|{_XOS_PORT_RE}"
    # Port and lane: sfp28-1, qsfp28-1-1.
    rf"|{_PREFIXED}-\d{{1,2}}(?:-[1-8])?"
    # Check Point slot and port with a VLAN: eth1-01.100. The leading zero excludes an IPv4 octet.
    rf"|{_PREFIXED}-0[1-9]\.{_NUM}"
    # A name without a slot path, with one sub-unit, one channel, or an alias of a sub-unit.
    rf"|(?:{_BOUNDED_LINUX_IF_RE}|{_PREFIXED})"
    rf"(?:\.{_NUM})?(?::\d{{1,3}})?[/.:]?"
    # Nokia LAG SAP: lag-1:10.100.
    rf"|lag-?{_NUM}:{_NUM}(?:\.{_NUM})?"
    # A slot path, with one channel and one sub-unit: xe-0/0/0:1.100, ge100-0/0/38, 1/1/c31/3, A/1.
    rf"|(?:[A-Za-z]?{_NUM}|[A-Za-z]|{_PREFIXED}(?:-{_NUM})?)(?:/[A-Za-z]?{_NUM})+(?::{_NUM})?(?:\.{_NUM})?[/.:]?"
)
# Text that continues an address that the token cut: a hex letter that touches the last digit
# ("lte0011" + "aaz"), or a whole hex group after a separator ("lte00-11-" + "aa").
_HEX_CONTINUATION_RE = re.compile(r"(?<=\d)[0-9A-Fa-f]|[0-9A-Fa-f]+(?![0-9A-Za-z])")


def _anon_oui(value, salt):
    """Return a deterministic 24-bit stand-in for an IEEE OUI, keeping the original's type."""
    if value in (None, "", 0, "0"):
        return value  # LibreNMS reports no OUI; masking it would invent one
    masked = int(_hash(str(value), salt, length=6), 16) & 0xFFFFFF
    return str(masked) if isinstance(value, str) else masked


def _hash(value, salt, length=6):
    """Return a stable short hex digest of *value* (salted), for deterministic pseudonyms."""
    # Preserve lone surrogates in the hash input without exposing them in the output.
    return hashlib.sha256(f"{salt}::{value}".encode("utf-8", errors="surrogatepass")).hexdigest()[:length]


# A pseudonymized OS token, e.g. "os-1a2b3c". Used to recognize an already-anonymized value.
_OS_TOKEN_RE = re.compile(r"^os-[0-9a-f]{6}$")
_ENTITY_LOCATOR = r"\d+(?:/(?:\d+|[xc]\d+))+"
_ENTITY_LOCATOR_RE = re.compile(rf"^{_ENTITY_LOCATOR}$")
_ENTITY_LOCATOR_SUFFIX_RE = re.compile(rf"(?<![A-Za-z0-9])(?P<locator>{_ENTITY_LOCATOR})$")
_ENTITY_TOKEN_RE = re.compile(rf"^entity-[0-9a-f]{{6}}(?: {_ENTITY_LOCATOR})?$")
# Juniper names a Switch Control Board by its SKU ("SCBE2-MX-S"); an include rule matches the prefix.
_SCB_NAME_PREFIX = "SCB"
_SCB_NAME_TOKEN_RE = re.compile(r"^SCB entity-[0-9a-f]{6}$")
# An IOS XE built-in front-panel module is matched by a description rule on this prefix.
_FRONT_PANEL_DESCR_RE = re.compile(r"^\s*front panel(?P<separator>\s*)", re.IGNORECASE)


def pseudonymize_os(os_name):
    """
    Map a LibreNMS OS string to a stable, salt-independent ``os-<hash>`` token (idempotent).

    Every OS is hashed — even common ones — so a recording never advertises the exact platform a
    contributor runs. The hash is deliberately *unsalted* so the same OS always yields the same
    token across recordings and contributors, which lets the novelty matcher still compare and
    relate them (see :mod:`~netbox_librenms_plugin.data_shapes.signature`). Case-insensitive, and a
    value that is already an ``os-<hash>`` token is returned unchanged so re-anonymizing is a no-op.

    Args:
        os_name: The raw LibreNMS OS string (or an already-pseudonymized token).

    Returns:
        The ``os-<hash>`` token, or the input unchanged when it is empty/non-string/already hashed.

    """
    if not isinstance(os_name, str) or not os_name:
        return os_name
    if _OS_TOKEN_RE.match(os_name):
        return os_name
    return f"os-{_hash(os_name.lower(), '')}"


# IPv4 documentation ranges the allocator draws from. 198.51.100.0/24 is deliberately left out:
# the replay stub hands its synthesized OOB controllers addresses in that block, and a clash there
# is a duplicate device lookup alias, not just a duplicate address.
_DOC_IPV4_PREFIXES = ("192.0.2", "203.0.113")
# Probes before giving up on placing one address. Far more than a recording can need: the bound
# exists so a pathological input fails loudly instead of looping.
_DOC_IP_MAX_PROBES = 64


def _doc_ip_candidate(addr, salt, attempt):
    """Return the *attempt*-th deterministic documentation address for *addr*."""
    keyed = f"{addr}#{attempt}"
    if ":" in addr:
        return f"2001:db8::{_hash(keyed, salt, 4)}"
    digest = int(_hash(keyed, salt, 6), 16)
    prefix = _DOC_IPV4_PREFIXES[digest % len(_DOC_IPV4_PREFIXES)]
    return f"{prefix}.{digest // len(_DOC_IPV4_PREFIXES) % 254 + 1}"


def _doc_ip(value, rules):
    """
    Map an IP (optionally with a /prefix) to a documentation address, unique within the recording.

    Uniqueness is the point, not just pseudonymity. A recording used to carry a single address
    (the device row), so a hash collision was theoretical; it now carries every
    ``/devices/{id}/ip`` row, and two real addresses landing on one documentation address would
    make the fixture claim a duplicate address the device never reported — which is a shape the IP
    tab treats specially. Equal inputs still map to one output, so the join survives.

    Args:
        value (str): The address, optionally with a ``/prefix`` suffix.
        rules (_Rules): The per-recording rules carrying the allocation table.

    Returns:
        str: The documentation address, with the original prefix suffix when there was one.

    """
    raw_addr, sep, prefix = value.partition("/")
    try:
        addr = str(ipaddress.ip_address(raw_addr.strip()))
    except ValueError:
        # LibreNMS also accepts a hostname as the device target.
        addr = raw_addr.strip().lower()
    assigned = rules.doc_ips if rules.doc_ips is not None else {}
    if addr not in assigned:
        taken = set(assigned.values())
        for attempt in range(_DOC_IP_MAX_PROBES):
            candidate = _doc_ip_candidate(addr, rules.salt, attempt)
            if candidate not in taken:
                assigned[addr] = candidate
                break
        else:
            raise RuntimeError(
                f"Cannot place {len(assigned) + 1} distinct addresses in the documentation ranges "
                "without repeating one; compress the recording further"
            )
    anon = assigned[addr]
    return f"{anon}{sep}{prefix}" if sep else anon


def _synthetic_mac(value, salt):
    """Map a MAC to a deterministic address in the locally-administered 02:00:00 block."""
    digest = _hash(value, salt, 6)
    return f"{_SYNTH_MAC_PREFIX}:{digest[0:2]}:{digest[2:4]}:{digest[4:6]}"


# A name preserved only because the recording's own LAG patterns match it must still LOOK like a
# machine port name: those patterns are operator-authored (and, in a downloaded recording,
# untrusted), so a sloppy one like "^.+$" would otherwise preserve every free-text label verbatim.
# Aggregate-numbered, no spaces and no '_' (both mark free text like "to_core-rtr Customer A").
_LAG_NAME_SHAPE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9./:-]{0,30}\d$")
# Dotted numbers, alone or after an XOS slot:port, can hold IPv4 octets: the ".N" split must keep no part.
_DOTTED_NUMBER_RE = re.compile(r"(?:\d+:)?\d+(?:\.\d+)+")
# A name keeps at most one ".N" sub-unit part: two or more trailing parts can hold IPv4 octets.
_TWO_SUB_UNITS_RE = re.compile(r"\.\d+\.\d+\Z")
# Final check: no kept name may hold two or more ".N" parts, or MAC or IPv6 text, anywhere.
_TWO_DOTTED_PARTS_RE = re.compile(r"\.\d.*\.\d", re.DOTALL)
_SUB_UNIT_RE = re.compile(rf"(.+)\.({_NUM})", re.DOTALL)
# No start boundary: a prefix such as "lte" ends in a hex letter, so a boundary would hide "lte2001:...".
_COLON_RUN_RE = re.compile(r"[0-9A-Fa-f]{1,4}(?::[0-9A-Fa-f]{0,4}){2,}")
_INTERFACE_MAC_RE = re.compile(r"(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}")


def _split_sub_unit(name):
    """Return the base and the number of a name with one ".N" sub-unit part, or None."""
    match = _SUB_UNIT_RE.fullmatch(name)
    return match.groups() if match and not _TWO_DOTTED_PARTS_RE.search(name) else None


def _interface_token(name, rules):
    """Return the ``iface-<hash>`` pseudonym of a port name, one for all its upper and lower case spellings."""
    return f"{ANON_INTERFACE_NAME_PREFIX}{_hash(name.casefold(), rules.salt)}"


def _anon_interface_name(value, rules):
    """Anonymize an ifName/ifDescr, and hash it whole when the result still holds address text."""
    name = _anon_interface_name_parts(value, rules)
    if _TWO_DOTTED_PARTS_RE.search(name) or _COLON_RUN_RE.search(name) or _INTERFACE_MAC_RE.search(name):
        return _interface_token(value, rules)
    return name


def _anon_interface_name_parts(value, rules):
    """
    Anonymize an ifName/ifDescr while preserving the logic-bearing port-name token.

    The relationship resolver keys on ``ifName`` (sub-interface ``parent.N`` split, LAG name
    patterns); ``ifDescr`` is only a whole-string name fallback. So we keep the leading port-name
    token verbatim and drop everything after it (the free-text annotation that leaks hostnames,
    customer/engineer names). Names with no recognizable port token become a deterministic
    ``iface-<hash>`` pseudonym.

    Args:
        value (str): The raw ifName/ifDescr value.
        rules (_Rules): The recording-derived rules (salt + compiled LAG patterns).

    Returns:
        str: The preserved token, or a stable pseudonym.

    """
    if _TWO_SUB_UNITS_RE.search(value):
        return _interface_token(value, rules)
    if ANON_INTERFACE_NAME_RE.fullmatch(value):
        return value
    if _INTERFACE_IPV4_RE.search(value) or _DOTTED_NUMBER_RE.fullmatch(value):
        return _interface_token(value, rules)
    match = _PORT_TOKEN_RE.match(value)
    if match:
        # The slot-path run can end on the '-' of a free-text tail ("ether1-customer").
        token = match.group(0).rstrip("-")
        if not _KEPT_PORT_FORM_RE.fullmatch(token) or _HEX_CONTINUATION_RE.match(value, match.end()):
            return _interface_token(value, rules)
        # Whole value is a port name → keep it; otherwise it had a free-text tail → keep only
        # the token (e.g. "lag2, IP interface, ** core-rtr ae42 **" → "lag2").
        return token
    # A name the recording's OWN lag_patterns recognize is logic-bearing even when the built-in
    # prefix list doesn't know it (the patterns are captured precisely because an operator can name
    # aggregates their own way). Hashing it would leave the pattern matching nothing, so replay
    # stops seeing the aggregate at all — the shape the recording exists to reproduce.
    if _LAG_NAME_SHAPE_RE.match(value) and name_matches_lag_pattern(value, rules.lag_patterns):
        return value
    if sub_unit := _split_sub_unit(value):
        base, unit = sub_unit
        kept_base = _anon_interface_name(base, rules)
        # XOS has no ".N" sub-unit, so an XOS base does not keep one.
        if not _XOS_PORT_TOKEN_RE.fullmatch(kept_base):
            return f"{kept_base}.{unit}"
    return _interface_token(value, rules)


# A default Avocent serial-port label is a generic, device-agnostic port name: a known serial/console
# prefix + a port number, optionally with LibreNMS's trailing " Status" (e.g. "ttyS49 Status",
# "Port 7"). Anything else — including a SHORT hostname like "core1" that's structurally just
# letters+digits — is treated as a customised label and pseudonymized, since a bare letters+digits
# rule would preserve (leak) such hostnames. The prefix allowlist is what keeps the two apart.
_SERIAL_DEFAULT_LABEL_RE = re.compile(
    r"^(?:ttyUSB|ttyS|ttyD|tty|port|serial|console|com)[\s-]?\d+(?: Status)?$",
    re.IGNORECASE,
)


def _anon_serial_label(value, rules):
    """
    Anonymize a serial-port sensor description while preserving the is_configured outcome.

    ``map_sensors_to_serial_links`` derives ``is_configured`` from whether the label (after its
    " Status" suffix is stripped) differs from the default port name. A generic/default label
    carries no PII and is kept verbatim so that outcome is preserved; a customised label is the
    remote device's hostname, so it becomes a deterministic ``device-<hash>`` pseudonym (still a
    non-empty value distinct from the port name, so is_configured stays True).

    Args:
        value (str): The raw sensor_descr value.
        rules (_Rules): The recording-derived rules (salt + default serial-label matchers).

    Returns:
        str: The preserved default label, or a stable hostname pseudonym.

    """
    # The recording's own serial_type_patterns come first: THEY define what the default port name
    # is (the seeded Cisco map is "Line {N}", which the built-in prefix list below does not know).
    # Hashing such a label would flip is_configured False -> True on replay.
    if any(matcher.match(value) for matcher in rules.serial_default_labels):
        return value
    if _SERIAL_DEFAULT_LABEL_RE.match(value):
        return value
    return f"device-{_hash(value, rules.salt)}"


def _entity_token(text, rules):
    """Return the pseudonym for one piece of ENTITY text, with its bounded terminal hierarchy locator."""
    text = text.strip()
    if not text or _ENTITY_TOKEN_RE.fullmatch(text) or _ENTITY_LOCATOR_RE.fullmatch(text):
        return text
    token = f"entity-{_hash(text, rules.salt)}"
    locator_match = _ENTITY_LOCATOR_SUFFIX_RE.search(text)
    return f"{token} {locator_match.group('locator')}" if locator_match else token


def _anon_junos_vc_descr(normalized, rules):
    """Keep the Junos Virtual Chassis markers of a description, or return None when it has none."""
    if slot := junos_fpc_slot(normalized):
        return f"{JUNOS_FPC_DESCR_PREFIX} {slot[0]} {_entity_token(slot[1], rules)}".strip()
    if normalized.startswith(JUNOS_FPC_DESCR_PREFIX):
        rest = normalized[len(JUNOS_FPC_DESCR_PREFIX) :]
        return f"{JUNOS_FPC_DESCR_PREFIX} {_entity_token(rest, rules)}".strip()
    marker = re.search(re.escape(JUNOS_VC_ROOT_DESCR_MARKER), normalized, re.IGNORECASE)
    if marker:
        rest = f"{normalized[: marker.start()]} {normalized[marker.end() :]}"
        return f"{_entity_token(rest, rules)} {JUNOS_VC_ROOT_DESCR_MARKER}".strip()
    return None


def _anon_junos_located_descr(normalized, rules):
    """Keep the "@ fpc/pic/port" locator of a Junos description and its PIC/FPC label or VC markers, or return None."""
    for pattern, label in ((JUNOS_PIC_LOCATOR_RE, "PIC:"), (JUNOS_FPC_LOCATOR_RE, "FPC:")):
        if located := pattern.fullmatch(normalized):
            return f"{label} {_entity_token(located['text'], rules)} @ {located['locator']}"
    located = JUNOS_PORT_LOCATOR_RE.fullmatch(normalized)
    if located is None:
        return None
    prefix = _anon_junos_vc_descr(located["text"], rules)
    if prefix is None:
        prefix = _entity_token(located["text"], rules)
    return f"{prefix} @ {located['locator']}"


def _anon_front_panel_descr(value, rules):
    """Keep a leading "Front Panel" of a description as typed and anonymize the rest, or return None."""
    front = _FRONT_PANEL_DESCR_RE.match(value)
    if front is None:
        return None
    rest = _anon_entity_text(value[front.end() :], rules, keep_descr_markers=True)
    return f"{front.group(0)}{rest}" if rest else front.group(0).rstrip()


def _anon_entity_text(value, rules, *, keep_descr_markers=False, keep_scb_prefix=False):
    """Replace private ENTITY text while keeping a bounded terminal hierarchy locator."""
    if keep_descr_markers and (kept := _anon_front_panel_descr(value, rules)) is not None:
        return kept
    normalized = value.strip()
    if keep_descr_markers:
        for keep in (_anon_junos_located_descr, _anon_junos_vc_descr):
            if (kept := keep(normalized, rules)) is not None:
                return kept
    if keep_scb_prefix and normalized.startswith(_SCB_NAME_PREFIX):
        if _SCB_NAME_TOKEN_RE.fullmatch(normalized):
            return normalized
        return f"{_SCB_NAME_PREFIX} entity-{_hash(normalized, rules.salt)}"
    return _entity_token(normalized, rules)


def _anon_oid(value, salt):
    """Map an SNMP OID to a deterministic OID under the example-enterprise arc (hides the vendor)."""
    prefix = "." if value.startswith(".") else ""
    return f"{prefix}1.3.6.1.4.1.32473.{int(_hash(value, salt, 6), 16)}"


def _anon_asn(value, salt):
    """Map a BGP ASN to a deterministic 16-bit private ASN (64512-65534), preserving int type."""
    if value in (None, "", 0):
        return value
    return 64512 + int(_hash(str(value), salt, 4), 16) % 1023


def _anon_vrf_name(value, salt):
    """Map a VRF name to a deterministic pseudonym, keeping the global-instance literal."""
    if value == LIBRENMS_GLOBAL_ROUTING_INSTANCE:
        return value
    return f"vrf-{_hash(value, salt)}"


def _anon_vrf_index(value, salt):
    """Map a VRF SNMP index to a stable dotted-decimal token (the real one can spell the name)."""
    digest = _hash(value, salt, 6)
    return ".".join(str(int(digest[i : i + 2], 16)) for i in (0, 2, 4))


def _anon_route_distinguisher(value, rules):
    """Remap an ASN:NN or IP:NN route distinguisher, keeping which of the two forms it is."""
    salt = rules.salt
    administrator, separator, assigned = value.rpartition(":")
    if not separator:
        return f"rd-{_hash(value, salt)}"
    if _looks_like_ip(administrator):
        administrator = _doc_ip(administrator, rules)
    else:
        administrator = str(_anon_asn(administrator, salt))
    return f"{administrator}:{int(_hash(value, salt, 4), 16)}"


def _looks_like_ip(value):
    """Return whether *value* parses as an IP address."""
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return False
    return True


# Aliases that refer to the same database table must share one mapping.
_ID_NAMESPACES = {
    "device_id": "device",
    "local_device_id": "device",
    "remote_device_id": "device",
    "oob_id": "device",
    "port_id": "port",
    "local_port_id": "port",
    "remote_port_id": "port",
    "high_port_id": "port",
    "low_port_id": "port",
    "ifVrf": "vrf",
    "vrf_id": "vrf",
    "poller_group": "poller_group",
}
# A bare row ID needs its containing table to share the foreign-key mapping.
_ID_CONTAINER_NAMESPACES = {
    "devices": "device",
    "ports": "port",
    "inventory": "entPhysical",
    "sensors": "sensor",
    "vrfs": "vrf",
    "location": "location",
    "links": "link",
    "mappings": "port_stack",
    "transceivers": "transceiver",
}
_DEVICE_ROUTE_RE = re.compile(r"(/api/v0/(?:devices|inventory)/)([0-9]+)(?=/|\?|$)")


class MalformedRecordingError(ValueError):
    """A recorded value that anonymization cannot read, so the recording is refused."""


def _id_namespace(key, container=None):
    """Resolve ID fields and bare row IDs to their database table."""
    if container == "devices" and key in ("parent_id", "dependency_parent_id"):
        return "device"
    if key == "id":
        try:
            return _ID_CONTAINER_NAMESPACES[container]
        except KeyError:
            raise MalformedRecordingError("Database ID has no recognized table context.") from None
    return _ID_NAMESPACES.get(key, key[:-3] if key.endswith("_id") else None)


def _database_id_references(key, value, container):
    """Read each device dependency ID from LibreNMS's comma-separated field."""
    if container == "devices" and key == "dependency_parent_id" and isinstance(value, str):
        return value.split(",")
    return (value,)


def _database_id(value):
    """Normalize numeric IDs and leave absent or nonpositive sentinels unchanged."""
    if value is None or value in ("", "-"):
        return None
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise MalformedRecordingError("Database IDs must be integers or numeric strings.")
    if isinstance(value, str) and not re.fullmatch(r"-?[0-9]+", value):
        raise MalformedRecordingError("Database IDs must be integers or numeric strings.")
    try:
        number = int(value)
    except ValueError:
        # int() refuses a string longer than the interpreter's digit limit.
        raise MalformedRecordingError("Database IDs must be integers or numeric strings.") from None
    return number if number > 0 else None


class _DatabaseIDs:
    """Allocate distinct salted IDs within each table for one recording."""

    def __init__(self, recording, salt):
        self.salt = salt
        self.mapping = {}
        self.used = set()
        # Exclude source IDs from every allocation, including IDs in metadata and routes.
        self.originals = set()
        self._collect(recording)
        for route in recording.get("responses", {}):
            match = _DEVICE_ROUTE_RE.search(route)
            if match and (number := _database_id(match[2])) is not None:
                self.originals.add(number)
        expected = recording.get("expected")
        if isinstance(expected, dict):
            for name in ("lag_members", "sub_interfaces"):
                relationships = expected.get(name)
                if isinstance(relationships, dict):
                    for child, parent in relationships.items():
                        for value in (child, parent):
                            if (number := _database_id(value)) is not None:
                                self.originals.add(number)

    def _collect(self, obj, container=None):
        if isinstance(obj, dict):
            for key, value in obj.items():
                if key in SERIAL_KEYS or key == "member_serials":
                    # A serial value is never a database ID; the expected member serials hold serials too.
                    continue
                if _id_namespace(key, container) is not None:
                    for reference in _database_id_references(key, value, container):
                        if (number := _database_id(reference)) is not None:
                            self.originals.add(number)
                else:
                    self._collect(value, key)
        elif isinstance(obj, list):
            for value in obj:
                self._collect(value, container)

    def remap(self, namespace, value):
        """Keep the JSON type while matching numeric strings to integer references."""
        number = _database_id(value)
        if number is None:
            return value
        identity = (namespace, number)
        if identity not in self.mapping:
            attempt = 0
            while True:
                digest = hashlib.sha256(f"{self.salt}:database-id:{namespace}:{number}:{attempt}".encode()).digest()
                candidate = int.from_bytes(digest[:4]) % 2147483647 + 1
                if candidate not in self.originals and candidate not in self.used:
                    break
                attempt += 1
            self.mapping[identity] = candidate
            self.used.add(candidate)
        mapped = self.mapping[identity]
        return str(mapped) if isinstance(value, str) else mapped

    def route(self, route):
        """Rewrite device IDs in recorded endpoint paths and keep query parameters intact."""
        return _DEVICE_ROUTE_RE.sub(lambda match: match[1] + self.remap("device", match[2]), route)


def _serial_text(value):
    """Return the text of a serial field value that a serial rule reads, or "" when the value holds no serial."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return ""
    serial = str(value).strip()
    return "" if is_librenms_placeholder(serial) else serial


def _holds_serial(obj, key=None):
    """Return whether the walk of *obj* under field *key* reaches a serial field value that a serial rule reads."""
    if isinstance(obj, dict) and key in SERIAL_KEYS:
        return any(_holds_serial(name, key) or _holds_serial(value, key) for name, value in obj.items())
    if isinstance(obj, dict):
        return any(_holds_serial(value, name) for name, value in obj.items())
    if isinstance(obj, list):
        return any(_holds_serial(item, key) for item in obj)
    return key in SERIAL_KEYS and bool(_serial_text(obj))


def has_serial_input(recording) -> bool:
    """Return whether a response of *recording* holds a serial, so its anonymization reads a serial context."""
    return any(_holds_serial(body) for body in recording.get("responses", {}).values())


def _anon_value(key, value, rules, container=None):  # noqa: C901
    """Apply the field rule for a single scalar (non-container) value keyed by *key*."""
    salt = rules.salt
    if (namespace := _id_namespace(key, container)) is not None:
        mapped = [
            rules.database_ids.remap(namespace, reference)
            for reference in _database_id_references(key, value, container)
        ]
        return ",".join(mapped) if isinstance(value, str) else mapped[0]
    if key in PRESERVE_KEYS:
        return value
    if key in GEO_KEYS:
        return None
    if key in BGP_KEYS:
        # Handled before the str-guard below since ASNs arrive as ints.
        return _anon_asn(value, salt)
    if key in OUI_KEYS:
        # Same reason: LibreNMS reports the OUI as an integer.
        return _anon_oui(value, salt)
    if key in SERIAL_KEYS:
        if not _serial_text(value):
            return value
        serial = anonymize_input(value, rules.serial_context or plain_context())
        if not serial:
            # A reported serial without an identity stays reported: no run of three letters or digits gives it one.
            digest = _hash(_serial_text(value), salt)
            return f"{digest[:2]}-{digest[2:4]}-{digest[4:]}"
        return f"SN-{_hash(serial, salt)}"
    if key in MODEL_KEYS:
        if isinstance(value, bool) or not isinstance(value, (str, int, float)):
            return value
        model = str(value).strip().lower()
        if model in _MODEL_PLACEHOLDERS:
            return value
        return rules.model_tokens.setdefault(model, f"MODEL-{_hash(model, salt)}")
    if key == "message" and isinstance(value, str):
        normalized = value.casefold()
        for phrase in LIBRENMS_EMPTY_MESSAGES:
            if phrase in normalized:
                # Keep the fixed phrase and remove any surrounding device identity.
                return value if normalized == phrase else phrase
        return ""
    if not isinstance(value, str) or not value or value == "-":
        # Pseudonym/scrub rules below operate on real string values; leave empties/sentinels
        # and non-strings (ints, bools, null) untouched so logic-bearing numerics survive.
        return value
    if key in SERIAL_LABEL_KEYS:
        return _anon_serial_label(value, rules)
    if key in VRF_NAME_KEYS:
        return _anon_vrf_name(value, salt)
    if key in VRF_INDEX_KEYS:
        return _anon_vrf_index(value, salt)
    if key in ROUTE_DISTINGUISHER_KEYS:
        return _anon_route_distinguisher(value, rules)
    if key in HOSTNAME_KEYS:
        return f"device-{_hash(value, salt)}"
    if key in INTERFACE_NAME_KEYS:
        # The name map has no name that is held in a list.
        return _interface_token(value, rules)
    if key in MFG_KEYS:
        return f"MFG-{_hash(value, salt)}"
    if key in ENTITY_TEXT_KEYS:
        return _anon_entity_text(
            value,
            rules,
            keep_descr_markers=key == "entPhysicalDescr",
            keep_scb_prefix=key == "entPhysicalName",
        )
    if key in VERSION_KEYS:
        return f"fw-{_hash(value, salt)}"
    if key == "os":
        return pseudonymize_os(value)
    if key == "icon":
        # The icon path spells out the OS/vendor (e.g. "images/os/nokia.svg"), which would re-reveal
        # exactly what pseudonymize_os hides — genericize it to stay consistent with the hashed os.
        return "images/os/generic.svg"
    if key in OID_KEYS:
        return _anon_oid(value, salt)
    if key in IP_KEYS:
        return _doc_ip(value, rules)
    if key in MAC_KEYS:
        return _synthetic_mac(value, salt)
    if key in LOCATION_KEYS:
        return "Lab"
    if key in FREETEXT_KEYS or key in SNMP_CREDENTIAL_KEYS:
        return ""
    return value


class _Rules(NamedTuple):
    """The per-recording anonymization context threaded through the walk."""

    salt: str = ""
    serial_context: SerialContext | None = None
    database_ids: _DatabaseIDs | None = None
    model_tokens: dict | None = None
    # Compiled LAG name patterns captured WITH the recording (see _anon_interface_name).
    lag_patterns: tuple = ()
    # Compiled "this is the default port label" matchers built from the recording's
    # serial_type_patterns (see _anon_serial_label).
    serial_default_labels: tuple = ()
    # Documentation addresses already handed out for this recording, keyed by the real address
    # (see _doc_ip). A NamedTuple default is shared by every instance, so a mutable one would leak
    # across recordings: anonymize_recording always passes a fresh dict, and None means "no
    # recording context", which only a direct _Rules() in a test produces.
    doc_ips: dict | None = None
    # The LibreNMS IDs of the devices whose responses the recording holds.
    recorded_devices: frozenset = frozenset()
    # For each device (see _name_owner), the anonymized name of each of its raw port names.
    interface_names: Mapping[int | str | tuple | None, Mapping[str, str]] = MappingProxyType({})


# A serial port_name_pattern is a short template like "ttyS{N}" / "Line {N}" (the model caps it at
# 100 chars), and a recording carries one per recognized vendor sensor table. Bound both, mirroring
# the LAG-pattern caps, so a downloaded recording can't hand us thousands of long templates.
_MAX_SERIAL_PATTERNS = 100
_MAX_SERIAL_PATTERN_LEN = 100


def _compile_serial_default_labels(recording):
    r"""
    Build the "default serial label" matchers from a recording's ``serial_type_patterns``.

    ``map_sensors_to_serial_links`` names the local port by ``port_name_pattern.format(N=<port>)``
    and reads ``is_configured`` from whether the sensor label differs from that name — so what
    counts as a DEFAULT label is defined by the recording's own patterns, not by a fixed prefix
    list. The literal parts are re.escape'd and only ``{N}`` becomes a digit matcher, so the result carries
    no quantifier the (untrusted) template could have supplied.

    Args:
        recording (dict): A recording; a missing/non-dict map yields no matchers.

    Returns:
        tuple[re.Pattern, ...]: Matchers accepting the rendered name, with LibreNMS's optional
            trailing " Status" suffix.

    """
    patterns = recording.get("serial_type_patterns")
    patterns = patterns if isinstance(patterns, dict) else {}
    compiled = []
    for template in list(patterns.values())[:_MAX_SERIAL_PATTERNS]:
        if not isinstance(template, str) or "{N}" not in template or len(template) > _MAX_SERIAL_PATTERN_LEN:
            continue
        head, *tails = template.split("{N}")
        body = re.escape(head) + r"(?P<port>\d+)"
        body += "".join(re.escape(tail) + r"(?P=port)" for tail in tails[:-1])
        body += re.escape(tails[-1])
        compiled.append(re.compile(rf"^{body}(?: Status)?$", re.IGNORECASE))
    return tuple(compiled)


def _is_interface_name(key, value):
    """Return whether *value* is a port name to anonymize, not an empty value or the "-" sentinel."""
    return key in INTERFACE_NAME_KEYS and isinstance(value, str) and value not in ("", "-")


def _name_owner(key, row, recorded_devices):
    """
    Identify the device whose port a name in *row* names.

    Args:
        key (str): The interface-name key.
        row (dict): The row that holds the name.
        recorded_devices (frozenset[int]): The LibreNMS IDs of the devices that the recording holds.

    Returns:
        int | str | tuple | None: The LibreNMS device ID of a neighbour, or its hostname when LibreNMS
            does not know it, or the row itself when it has neither. None for a recorded device: a host
            and its OOB controller share one NetBox device.

    """
    if key != "remote_port":
        return None
    device = _database_id(row.get("remote_device_id"))
    if device in recorded_devices:
        return None
    return device or str(row.get("remote_hostname") or "").strip().casefold() or ("row", id(row))


def _collect_interface_names(obj, recorded_devices, found):
    """Add the ports that hold each raw name to *found*, by device and name; a link adds only the name."""
    if isinstance(obj, dict):
        for key, value in obj.items():
            if _is_interface_name(key, value):
                ports = found[_name_owner(key, obj, recorded_devices)][value]
                if key != "remote_port":
                    ports.add(_database_id(obj.get("port_id")) or f"row-{id(obj)}")
            else:
                _collect_interface_names(value, recorded_devices, found)
    elif isinstance(obj, list):
        for item in obj:
            _collect_interface_names(item, recorded_devices, found)


def _respell(token, index):
    """
    Return *token* with a pattern of upper case letters that is unique to spelling number *index*.

    Raises:
        RuntimeError: When the letters of *token* cannot spell that many different patterns.

    """
    chars = []
    for char in token:
        if char.isalpha():
            index, upper = divmod(index, 2)
            char = char.upper() if upper else char
        chars.append(char)
    if index:
        raise RuntimeError("Cannot keep the spellings of one port name apart; the recording has too many of them")
    return "".join(chars)


def _anon_spellings(names, rules):
    """
    Anonymize the spellings of one port name, which differ only in case, so that they still do.

    Args:
        names (Iterable[str]): The raw spellings.
        rules (_Rules): The recording-derived rules.

    Returns:
        dict[str, str]: The anonymized name of each spelling.

    """
    names = sorted(names)
    kept = [_anon_interface_name(name, rules) for name in names]
    # The port-name prefixes are case-sensitive: when one spelling keeps its token, each spelling keeps it.
    lengths = [len(token) for name, token in zip(names, kept, strict=True) if name.startswith(token)]
    if lengths:
        cut = {name: name[: max(lengths)] for name in names}
        if len({token.casefold() for token in cut.values()}) == 1:
            return cut
    # The ".N" of a hashed name stays only when the rules of each spelling keep it.
    token = kept[0] if len(set(kept)) == 1 else _interface_token(names[0], rules)
    return {name: _respell(token, index) for index, name in enumerate(names)}


def _map_interface_names(ports_by_name, rules):
    """
    Map each raw port name of one device to its anonymized name.

    Lookups by name relate two ports that hold one name, and a port "X" to its sub-unit "X.N". The
    cables tab ignores case and the port relationships do not. So names that differ only in case are
    spellings of one name: the map keeps them equal without regard to case, and different with it.

    The map must not add a relation, so a shortened name that would have one with another port is
    hashed whole. A port and its sub-units keep their names only when the recording can keep all of
    them. Otherwise the port is hashed whole, and each sub-unit takes that pseudonym and its own ".N".

    Args:
        ports_by_name (dict[str, set]): The ports that hold each raw name. A name that only a link
            advertises, in each spelling, has no port, and counts as a port of its own.
        rules (_Rules): The recording-derived rules.

    Returns:
        dict[str, str]: The anonymized name of each raw name.

    """
    spellings, ports = defaultdict(set), defaultdict(set)
    for name, holders in ports_by_name.items():
        spellings[name.casefold()].add(name)
        ports[name.casefold()] |= holders
    sub_units = {}
    for name in ports_by_name:
        sub_unit = _split_sub_unit(name)
        if sub_unit and sub_unit[0].casefold() in ports:
            sub_units[name] = sub_unit
            # A sub-unit can spell its port in its own way, so a port and its sub-units share their spellings.
            spellings[sub_unit[0].casefold()].add(sub_unit[0])
    for name, (base, unit) in sub_units.items():
        spellings[name.casefold()] |= {f"{spelling}.{unit}" for spelling in spellings[base.casefold()]}
    mapped = {}
    for names in spellings.values():
        mapped.update(_anon_spellings(names, rules))
    names_by_kept, sub_units_by_base = defaultdict(set), defaultdict(set)
    for name, kept in mapped.items():
        names_by_kept[kept.casefold()].add(name)
        if sub_unit := _split_sub_unit(kept):
            sub_units_by_base[sub_unit[0].casefold()].add(name)
    hashed = set()
    for kept, names in names_by_kept.items():
        related = names | sub_units_by_base[kept]
        holders = set().union(*(ports[name.casefold()] or {name.casefold()} for name in related))
        # Two spellings of one name are related in the raw names too, so only one exact name for both is new.
        added = len({name.casefold() for name in related}) > 1 or len({mapped[name] for name in related}) < len(related)
        if added and len(holders) > 1:
            hashed |= {name.casefold() for name in related if mapped[name] != name}
    for name, (base, unit) in sub_units.items():
        if mapped[name] != f"{mapped[base]}.{unit}":
            hashed.add(base.casefold())
    for name in hashed:
        token = _interface_token(name, rules)
        mapped.update({spelling: _respell(token, index) for index, spelling in enumerate(sorted(spellings[name]))})
    mapped.update({name: f"{mapped[base]}.{unit}" for name, (base, unit) in sub_units.items()})
    return mapped


def _walk(obj, rules, container=None):
    """Recursively anonymize a parsed JSON body (dict/list/scalar)."""
    if isinstance(obj, dict):
        return {
            key: rules.interface_names[_name_owner(key, obj, rules.recorded_devices)][value]
            if _is_interface_name(key, value)
            else _anon_field(key, value, rules, container)
            for key, value in obj.items()
        }
    if isinstance(obj, list):
        return [_walk(item, rules, container) for item in obj]
    return obj


def _anon_field(key, value, rules, container=None):
    """Anonymize the value of field *key*: a scalar in a list takes the rule of *key*, as does all text under a serial, keys too."""
    if isinstance(value, dict) and key not in SERIAL_KEYS:
        return _walk(value, rules, key)
    if isinstance(value, dict):
        entries = {}
        for name, item in value.items():
            pseudonym = base = _anon_value(key, name, rules, container)
            attempt = 0
            while pseudonym in entries:
                # Two keys can share one pseudonym, such as two texts without a serial identity.
                attempt += 1
                pseudonym = f"{base}~{_hash(f'{attempt}:{name}', rules.salt)}"
            entries[pseudonym] = _anon_field(key, item, rules, container)
        return entries
    if isinstance(value, list):
        return [_anon_field(key, item, rules, container) for item in value]
    return _anon_value(key, value, rules, container)


def anonymize_recording(recording, *, salt="", serial_context=None):
    """
    Return a copy of *recording* with every response body anonymized field-by-field.

    The top-level ``name``/``description`` are auto-populated by the capture view from the NetBox
    device name (e.g. ``"core-rtr01-shape"``), so they are regenerated to a neutral,
    hostname-free token here — this is the single boundary every caller (UI submission, mgmt
    command) passes through. Database IDs are remapped in bodies, endpoint paths, metadata,
    and expected port relationships. Structural SNMP indexes and absence sentinels stay unchanged.
    Pass a fresh *salt* for each capture to prevent ID correlation between recordings.
    A stable salt makes pseudonyms reproducible for tests.

    Args:
        recording (dict): A recording as produced by :func:`.capture.capture_device_recording`.
        salt (str): Optional salt mixed into the deterministic pseudonym hashes.
        serial_context: The production serial context for a live capture. Offline recordings use their stored serials.

    Returns:
        dict: A new recording with anonymized ``responses`` and a neutral name/description.

    """
    out = dict(recording)
    database_ids = _DatabaseIDs(recording, salt)
    out["device_id"] = database_ids.remap("device", recording["device_id"])
    # The recording's own LAG / serial-label patterns decide which names are logic-bearing, so they
    # are compiled once here and threaded through the walk.
    rules = _Rules(
        salt=salt,
        serial_context=serial_context,
        database_ids=database_ids,
        model_tokens={},
        lag_patterns=tuple(compile_lag_patterns(recording)),
        serial_default_labels=_compile_serial_default_labels(recording),
        doc_ips={},
    )
    responses = recording.get("responses", {})
    routes = filter(None, map(_DEVICE_ROUTE_RE.search, responses))
    recorded_devices = frozenset({_database_id(recording["device_id"]), *(int(route[2]) for route in routes)} - {None})
    ports_by_name = defaultdict(lambda: defaultdict(set))
    _collect_interface_names(responses, recorded_devices, ports_by_name)
    rules = rules._replace(
        recorded_devices=recorded_devices,
        interface_names={device: _map_interface_names(names, rules) for device, names in ports_by_name.items()},
    )
    out["responses"] = {database_ids.route(route): _walk(body, rules) for route, body in responses.items()}
    expected = recording.get("expected")
    if isinstance(expected, dict):
        out["expected"] = dict(expected)
        for name in ("lag_members", "sub_interfaces"):
            relationships = expected.get(name)
            if isinstance(relationships, dict):
                out["expected"][name] = {
                    database_ids.remap("port", child): database_ids.remap("port", parent)
                    for child, parent in relationships.items()
                }
        virtual_chassis = expected.get("virtual_chassis")
        if isinstance(virtual_chassis, dict) and isinstance(virtual_chassis.get("member_serials"), list):
            out["expected"]["virtual_chassis"] = {
                **virtual_chassis,
                "member_serials": _anon_field("serial", virtual_chassis["member_serials"], rules),
            }
    # Pseudonymize meta.os too (it's outside `responses`, so _walk doesn't reach it) and key the
    # neutral name off the pseudonymized token, so neither the metadata nor the name leaks the OS.
    meta = dict(recording_meta(recording))
    if "oob_id" in meta:
        meta["oob_id"] = database_ids.remap("device", meta["oob_id"])
    if meta.get("os"):
        meta["os"] = pseudonymize_os(meta["os"])
    out["meta"] = meta
    # lag_patterns keys are raw LibreNMS OS names — pseudonymize them like meta.os so the
    # recording doesn't leak the platform. The pattern VALUES are what signature/replay
    # consume (values-only), so the shape behaviour is unchanged.
    lag_patterns = recording.get("lag_patterns")
    if isinstance(lag_patterns, dict):
        out["lag_patterns"] = {(pseudonymize_os(k) if k else k): v for k, v in lag_patterns.items()}
    # sap_patterns is keyed the same way and needs the same treatment, or a replay reads the SAP
    # rule under an OS name that no longer matches the pseudonymized meta.os.
    sap_patterns = recording.get("sap_patterns")
    if isinstance(sap_patterns, dict):
        out["sap_patterns"] = {(pseudonymize_os(k) if k else k): v for k, v in sap_patterns.items()}
    # serial_type_patterns passes through VERBATIM (via the dict copy above) — deliberately,
    # unlike lag_patterns: its keys are vendor sensor-table identifiers (acsSerialPortTable),
    # not OS names, and replay feeds them back through the sensor_types injection points where
    # matching is exact — pseudonymized keys would recognize nothing. Values are {N}-templates
    # for local port names, not PII.
    out["name"] = f"{meta.get('os') or 'device'}-shape-{_hash(recording.get('name', ''), salt)}"
    out["description"] = "Anonymized LibreNMS data-shape capture."
    return out


def _is_documentation_address(value):
    """Return whether an address belongs to an RFC documentation network."""
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return False
    return any(address in network for network in _DOC_IP_NETWORKS)


def find_pii(recording):
    """
    Sweep a recording's responses for residual secrets the field rules missed.

    Catches IP/MAC/email string patterns, plus any non-empty value under a key whose name
    suggests a credential (defense-in-depth for unexpected secret fields the rules don't
    explicitly scrub). The documentation IP ranges and the synthetic ``02:00:00`` MAC block this
    module emits are treated as safe and not reported.

    Args:
        recording (dict): The recording to scan (typically the anonymized output).

    Returns:
        list[dict]: One ``{"path", "kind", "value"}`` entry per residual match. Credential-key
            findings report ``value`` as ``"<redacted>"`` so the secret itself isn't echoed.

    """
    findings = []

    def scan(obj, path, key=None):
        if isinstance(obj, dict):
            for k, v in obj.items():
                if k == "snmpEngineID" and v:
                    findings.append({"path": f"{path}.{k}", "kind": "device identifier", "value": "<redacted>"})
                    continue
                is_secret_key = any(hint in k.lower() for hint in _SECRET_KEY_HINTS)
                if is_secret_key and v:
                    findings.append({"path": f"{path}.{k}", "kind": "credential", "value": "<redacted>"})
                    # Don't recurse into a flagged secret's value: re-scanning it would re-report the
                    # raw contents as ipv4/mac/email/fqdn, echoing the very secret we just redacted.
                    # This also covers a secret stored as a dict/list (not just a bare string), whose
                    # children would otherwise be walked and surfaced individually.
                    continue
                scan(v, f"{path}.{k}", k)
        elif isinstance(obj, list):
            for i, v in enumerate(obj):
                scan(v, f"{path}[{i}]", key)
        elif isinstance(obj, str):
            # version/model/descr values can look like a dotted IP (e.g. "3.9.0.4") or end in a
            # word — they're identifiers, not addresses/hostnames, so skip address/FQDN flagging.
            ip_exempt = key in _IP_EXEMPT_KEYS
            for kind, regex in (
                ("ipv4", _IPV4_RE),
                ("ipv6", _IPV6_RE),
                ("mac", _MAC_RE),
                ("email", _EMAIL_RE),
                ("fqdn", _FQDN_RE),
            ):
                if ip_exempt and kind in ("ipv4", "ipv6", "fqdn"):
                    continue
                text = (
                    _MIB_QUALIFIED_NAME_RE.sub(lambda mib: " " + mib["suffix"] if ":" in mib["suffix"] else " ", obj)
                    if kind == "ipv6"
                    else obj
                )
                for match in regex.findall(text):
                    # IPv6 hex is case-insensitive, so lower-case before the documentation-range
                    # check (e.g. 2001:DB8::1 must still be exempted like 2001:db8::1).
                    if kind in ("ipv4", "ipv6") and _is_documentation_address(match):
                        continue
                    # A 6-octet MAC also satisfies the loose IPv6 pattern; let the dedicated mac
                    # kind handle it so a synthetic MAC isn't double-reported as a bogus IPv6.
                    if kind == "ipv6" and _MAC_RE.fullmatch(match):
                        continue
                    if kind == "mac" and match.lower().startswith(_SYNTH_MAC_PREFIX):
                        continue
                    findings.append({"path": path, "kind": kind, "value": match})

    # Scan the whole recording, not just `responses`: residual PII can also land in top-level
    # fields (name/description/meta), which feed the same validation + fixture safety net.
    scan(recording, "recording")
    return findings
