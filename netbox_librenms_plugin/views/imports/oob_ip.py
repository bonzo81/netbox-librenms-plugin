"""What an attach does with the OOB IP of the Device that gets the controller: the dialog, its digest and the POST read it here."""

from dataclasses import dataclass
from enum import StrEnum

from dcim.models import Device, Interface
from django.db.models import Q
from ipam.models import IPAddress
from utilities.permissions import get_permission_for_model

from netbox_librenms_plugin.ip_addressing import parse_host_address
from netbox_librenms_plugin.ip_rules import ip_rules_for_request
from netbox_librenms_plugin.utils import same_host


class OobIpReason(StrEnum):
    """Why an attach sets no OOB IP."""

    NO_ADDRESS = "no_address"
    INVALID = "invalid"
    ALREADY_SET = "already_set"
    SLOT_TAKEN = "slot_taken"
    IGNORED = "ignored"
    AMBIGUOUS = "ambiguous"
    ADDRESS_TAKEN = "address_taken"
    CHANGE_ADDRESS = "change_address"
    ADD_ADDRESS = "add_address"
    ADD_INTERFACE = "add_interface"
    INTERFACE_NAME = "interface_name"
    INTERFACE_UNAVAILABLE = "interface_unavailable"


# These texts name no other object, because the user may not be allowed to view it.
OOB_IP_TEXTS = {
    OobIpReason.NO_ADDRESS: "LibreNMS reports no IP address for the controller.",
    OobIpReason.INVALID: "the IP address is invalid.",
    OobIpReason.ALREADY_SET: "the device already has this OOB IP.",
    OobIpReason.AMBIGUOUS: "NetBox has more than one IP address for this host address.",
    OobIpReason.ADDRESS_TAKEN: "the IP address belongs to another NetBox object.",
    OobIpReason.CHANGE_ADDRESS: "you do not have permission to change the existing IP address.",
    OobIpReason.ADD_ADDRESS: "you do not have permission to add an IP address.",
    OobIpReason.ADD_INTERFACE: "you do not have permission to add an interface.",
    OobIpReason.INTERFACE_NAME: "the name of the interface is not valid.",
    OobIpReason.INTERFACE_UNAVAILABLE: "the interface is not available to you. Choose another interface or name.",
}


@dataclass(frozen=True)
class OobIpDecision:
    """The decision before the user chooses an interface; without a *reason*, the attach sets the OOB IP."""

    reason: OobIpReason | None = None
    text: str = ""


def usable_oob_interfaces(user, device):
    """Return the interfaces of *device* that *user* may view or change, and so may choose for the OOB IP."""
    # Two subqueries, because a union takes no row lock.
    scopes = [Interface.objects.restrict(user, action).values("pk") for action in ("view", "change")]
    return Interface.objects.filter(Q(pk__in=scopes[0]) | Q(pk__in=scopes[1]), device=device)


def may_add(user, model) -> bool:
    """Return whether *user* may add objects of *model*."""
    return user.has_perm(get_permission_for_model(model, "add"))


def address_is_free_for(address, device) -> bool:
    """
    Return whether the IPAddress row *address* may go to an interface of *device* without taking another object's IP.

    The decision and the check of the locked row share it, so the two readings cannot drift.
    """
    assigned = address.assigned_object
    if not (assigned is None or getattr(assigned, "device_id", None) == device.pk):
        return False
    # An unassigned row can still be the primary or OOB IP of another Device, and each of these is unique.
    holders = Device.objects.filter(Q(primary_ip4=address) | Q(primary_ip6=address) | Q(oob_ip=address))
    return not holders.exclude(pk=device.pk).exists()


def find_oob_address(user, device, host) -> tuple[IPAddress | None, OobIpReason | None]:
    """
    Return the row of the parsed address *host* that *device* can take (None: a new one), or why it cannot take it.

    Only the global table counts: the same host address in a VRF is another address.
    """
    # net_host ignores the prefix length, so several rows can match.
    rows = list(IPAddress.objects.filter(address__net_host=str(host), vrf__isnull=True)[:2])
    if len(rows) > 1:
        return None, OobIpReason.AMBIGUOUS
    if not rows:
        return None, None if may_add(user, IPAddress) else OobIpReason.ADD_ADDRESS
    if not address_is_free_for(rows[0], device):
        return None, OobIpReason.ADDRESS_TAKEN
    if not IPAddress.objects.restrict(user, "change").filter(pk=rows[0].pk).exists():
        return None, OobIpReason.CHANGE_ADDRESS
    return rows[0], None


def decide_oob_ip(request, device, address) -> OobIpDecision:
    """Decide what an attach by the user of *request* does with the OOB IP of *device*, for the row address *address*."""
    if not address:
        return _refused(OobIpReason.NO_ADDRESS)
    try:
        host = parse_host_address(address)
    except ValueError:
        return _refused(OobIpReason.INVALID)
    if device.oob_ip_id is not None:
        current = parse_host_address(str(device.oob_ip))
        # Compares the hosts, so another text form of the same IPv6 address is no difference.
        if same_host(str(current), str(host)):
            return _refused(OobIpReason.ALREADY_SET)
        text = f"the device already has a different OOB IP ({current}). Clear it first to set the new one."
        return OobIpDecision(OobIpReason.SLOT_TAKEN, text)
    # The attach writes into the global table, so only a mapping without a VRF can ignore the address.
    if rule := ip_rules_for_request(request).decide(host, None):
        return OobIpDecision(OobIpReason.IGNORED, f"{rule.reason}.")
    _row, reason = find_oob_address(request.user, device, host)
    if reason is not None:
        return _refused(reason)
    if not may_add(request.user, Interface) and not usable_oob_interfaces(request.user, device).exists():
        return _refused(OobIpReason.ADD_INTERFACE)
    return OobIpDecision()


def _refused(reason) -> OobIpDecision:
    return OobIpDecision(reason, OOB_IP_TEXTS[reason])
