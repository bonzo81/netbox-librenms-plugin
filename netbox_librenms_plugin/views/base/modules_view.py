import json
import logging
import operator
import re
from collections import ChainMap, Counter, defaultdict
from dataclasses import dataclass, field
from functools import cached_property, reduce

from django.contrib import messages
from django.core.cache import cache
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.views import View

from netbox_librenms_plugin.constants import (
    GENERIC_CONTAINER_MODELS,
    MAIN_INVENTORY_SOURCE,
    OOB_INVENTORY_SOURCE,
    is_librenms_placeholder,
)
from netbox_librenms_plugin.import_utils.virtual_chassis import (
    UNATTRIBUTED_SOURCE,
    VC_NUMBERING_UNRECOGNIZED,
    VCNumberingError,
    attribute_inventory,
    inventory_parents,
    inventory_row_key,
    presentation_copy,
)
from netbox_librenms_plugin.inventory_policy import load_inventory_policy, read_inventory_policy
from netbox_librenms_plugin.inventory_tree import (
    DANGLING_PARENT_KEY,
    entity_index,
    entity_number,
    REPORTED_PARENT_KEY,
    TRANSCEIVER_API_ROW_KEY,
    repair_dangling_parents,
)
from netbox_librenms_plugin.librenms_ids import (
    normalize_librenms_port_id,
)
from netbox_librenms_plugin.module_grants import (
    ACTION_INSTALL_SELECTED,
    RENDER_ATTRIBUTED,
    RENDER_PINNED,
    Placement,
    duplicate_inventory_indices,
    module_inventory_snapshot_digest,
    sign_module_grant,
    signed_device_id,
)
from netbox_librenms_plugin.serial_identity import (
    RELOCATION_HELD,
    Comparison,
    ResolutionKind,
    SerialContext,
    compare,
    display,
    is_identity,
    is_serial_value,
    HolderQuery,
    held_on_devices,
    module_move_identity,
    plain_context,
    module_subtrees,
    relocations_held,
    resolve_modules,
    stored_form_differs,
    stored_form_refusal,
    assignment_fit_refusal,
)
from netbox_librenms_plugin.serial_identity import group as group_serials
from netbox_librenms_plugin.server_mappings import (
    name_match_may_be_port,
    port_holders,
    read_mapping,
)
from netbox_librenms_plugin.server_selection import get_librenms_sync_device
from netbox_librenms_plugin.sync_cache import (
    SyncCacheConsistency,
    SyncTab,
    cached_module_inventory,
    module_inventory_cache_payload,
    module_inventory_snapshot_matches,
    module_snapshot_host_id,
    module_snapshot_serial_context,
    request_actor_id,
)
from netbox_librenms_plugin.utils import (
    cache_remaining_ttl,
    coerce_positive_int,
    get_module_adoptable_interface_names,
    get_module_template_interface_specs,
    is_valid_ports_payload,
    load_module_type_bay_types,
    is_vc_position,
    librenms_text,
    module_bay_fits,
    module_bay_type_fit,
    module_type_bay_type_ids,
    netbox_relocates_module_subtree,
    prefetch_module_bay_types,
)
from netbox_librenms_plugin.views.mixins import (
    CacheMixin,
    LibreNMSAPIMixin,
    LibreNMSPermissionMixin,
    NetBoxObjectPermissionMixin,
)

logger = logging.getLogger(__name__)


# Card classes that can repeat an ancestor's serial and model as one physical card (Nokia TIMETRA-CHASSIS-MIB).
_INTEGRATED_MODULE_CLASSES = frozenset(
    {"module", "port", "ioModule", "cpmModule", "mdaModule", "fabricModule", "xioModule"}
)

# Transceiver entry types that are containers, not real modules.
_SKIP_TRANSCEIVER_TYPES = {"Port Container", "Port", ""}

# Physical classes left out when counting hardware siblings under a parent bay.
_POSITION_UNCOUNTED_CLASSES = {"sensor", "backplane", "stack"}

# Marks a top-level row that an include rule names by entPhysicalDescr.
_PREFER_DESCRIPTION = "_prefer_description"
# The inventory row that a table row shows; a walk from the table row starts here, not at an index lookup.
_INVENTORY_ROW = "_inventory_row"

# Bay name prefixes per hardware class: "<prefix><slot>" names the bay for that slot.
_CLASS_BAY_PREFIXES = {
    "fan": ("Fan Tray ", "Fan ", "FT ", "FT"),
    "powersupply": ("Power Supply ", "PSU ", "PSU", "PS", "PEM ", "PM ", "PM"),
}


def _reserved_bay_class(bay_name):
    """Return the hardware class a bay name reserves the bay for, or None."""
    name = (bay_name or "").strip().casefold()
    for cls, prefixes in _CLASS_BAY_PREFIXES.items():
        for prefix in map(str.casefold, prefixes):
            # A prefix with no trailing space reserves a name only when a number follows ("PS1", not "Port 1").
            if name.startswith(prefix) and (prefix.endswith(" ") or name[len(prefix) : len(prefix) + 1].isdigit()):
                return cls
    return None


def _normalize_librenms_text(value) -> str:
    """Coerce a LibreNMS text value to a trimmed string without changing placeholder semantics."""
    return librenms_text(value)


def _clean_librenms_value(value) -> str:
    """
    Return a LibreNMS model/serial/type value trimmed, with placeholders blanked.

    Coerces through ``librenms_text`` because all-digit values arrive as JSON
    numbers, which a bare ``.strip()`` would crash on (and ``or ""`` would drop 0).

    Args:
        value: The raw value as returned by LibreNMS.

    Returns:
        The cleaned string, or "" for a missing/placeholder value.

    """
    text = _normalize_librenms_text(value)
    return "" if is_librenms_placeholder(text) else text


def _serials_not_one_part(item: dict, transceiver: dict, context: SerialContext) -> bool:
    """Return whether an entity and a transceiver both report a serial and the serials do not prove one part."""
    entity_serial, optic_serial = item.get("entPhysicalSerialNum"), transceiver.get("serial")
    # Equal text of a serial without an identity proves no part, so only the SAME identity keeps the merge.
    return (
        bool(display(entity_serial))
        and bool(display(optic_serial))
        and compare(entity_serial, optic_serial, context) is not Comparison.SAME
    )


# ENTITY-MIB classes of hardware that never holds a port or an optic.
_NO_PORT_HOLDER_CLASSES = frozenset({"cpu", "fan", "powerSupply", "sensor"})
# ENTITY-MIB classes of hardware that is never an optic; a port, module, container or other entity can be.
_NON_OPTIC_CLASSES = _NO_PORT_HOLDER_CLASSES | {"backplane", "chassis", "stack"}


def _never_an_optic(item: dict) -> bool:
    """Return whether an entity is never a transceiver: its class names other hardware, or its serial is a bool."""
    # A serial field that holds no serial (a JSON bool) proves no part, so the entity takes no optic data.
    return _normalize_librenms_text(item.get("entPhysicalClass")) in _NON_OPTIC_CLASSES or not is_serial_value(
        item.get("entPhysicalSerialNum")
    )


def _ifindex_entity_is_the_optic(item: dict, transceiver: dict, context: SerialContext) -> bool:
    """Return whether an entity matched only by port ifIndex has the optic serial identity, or no model or serial."""
    if _never_an_optic(item) or _serials_not_one_part(item, transceiver, context):
        return False
    serial = item.get("entPhysicalSerialNum")
    if is_identity(serial, context):
        return compare(serial, transceiver.get("serial"), context) is Comparison.SAME
    # Equal text of a serial without an identity names no part, so it does not link by ifIndex.
    if display(serial):
        return False
    return not _clean_librenms_value(item.get("entPhysicalModelName"))


# Physical classes whose entities only hold hardware when they report no serial.
_SERIAL_HOLDER_CLASSES = frozenset({"container", "port"})

# Marks an inventory entity that a transceivers API row confirms as an optic.
_TRANSCEIVER_API_MATCH = "_transceiver_api_match"


def _is_holder(item) -> bool:
    """
    Return whether an inventory entity only holds hardware and is not hardware itself.

    Fans and built-in modules can lack a serial, so the serial test covers only containers and ports.
    A missing model alone makes a holder only without a serial: a model-less supply with a serial is hardware.

    Args:
        item (dict): The inventory item to check.

    Returns:
        bool: True if the entity only holds hardware.

    """
    model = _normalize_librenms_text(item.get("entPhysicalModelName")).lower()
    has_serial = bool(display(item.get("entPhysicalSerialNum")))
    if model in GENERIC_CONTAINER_MODELS and (model or not has_serial):
        return True
    return (
        _normalize_librenms_text(item.get("entPhysicalClass")) in _SERIAL_HOLDER_CLASSES
        and not item.get(TRANSCEIVER_API_ROW_KEY)
        and not item.get(_TRANSCEIVER_API_MATCH)
        and not has_serial
    )


UNLINKED_OPTIC_REFUSAL = (
    "This serial has no hardware identity, so the plugin cannot tell if another row already shows this optic."
)
# The refusals of an install; the table offers no Install, Install Branch or selection that one refuses.
INSTALL_NO_TYPE = "no matching type"
INSTALL_NO_BAY = "no matching bay"
INSTALL_HELD = "Serial '{serial}' is already installed on this device. Nothing was installed."
INSTALL_OCCUPANT_OTHER = "The bay holds another module: its type or serial is not the type and serial of this row."
# No write acts on a bay of a module that is not the parent row's module.
BAY_HOLDER_OTHER = "The bay is in another module: its type or serial is not the type and serial of the parent row."
# Update Interface binds a port only to the row's own module.
INTERFACE_MODULE_OTHER = "The installed module is not this row's module: its type or serial is not the row's."


def is_row_module(module, type_id, incoming, context) -> bool:
    """Return whether *module* is the module of an inventory row of type *type_id* and serial *incoming*."""
    # A serial without an identity proves nothing, so it never names the row's module.
    return module.module_type_id == type_id and compare(module.serial, incoming, context) is Comparison.SAME


def install_permissions():
    """Return the object permissions of Install, Install Branch and Install Selected; the table offers them by them."""
    from dcim.models import Device, Interface, Module, ModuleBay, ModuleType

    return [
        ("view", Device),
        ("view", ModuleBay),
        ("view", ModuleType),
        ("add", Module),
        ("add", Interface),
        ("change", Interface),
        ("delete", Interface),
    ]


def install_refusal(
    *,
    never_installable,
    unlinked_optic,
    type_usable,
    bay_found,
    occupant_other,
    holder_other,
    fit_refusal,
    held,
    serial,
) -> str:
    """
    Return why an install of one inventory row writes nothing, else "".

    The table and ``InstallModuleView`` and ``InstallBranchView._install_single`` call it; Install Branch and Install
    Selected install each row through ``_install_single``. *never_installable* is why the row can never install, or
    "". *type_usable* and *bay_found* say that the row resolves to a module type that the user may use and to a
    bay. *occupant_other* says that the bay holds a module that ``is_row_module`` does not accept for the row, and
    *holder_other* that the bay of a new module is in a module that it does not accept for the parent row. *held*
    says that another Module on the device can be the same part as the incoming *serial*.
    """
    if never_installable:
        return never_installable
    if unlinked_optic:
        return UNLINKED_OPTIC_REFUSAL
    if not type_usable:
        return INSTALL_NO_TYPE
    if not bay_found:
        return INSTALL_NO_BAY
    if occupant_other:
        return INSTALL_OCCUPANT_OTHER
    if holder_other:
        return BAY_HOLDER_OTHER
    if fit_refusal:
        return fit_refusal
    if held:
        return INSTALL_HELD.format(serial=serial)
    return ""


def _unlinked_optic_refusal(item, serial, context) -> str:
    """Return why the table offers no install of a transceiver row that no entity links to, or ""."""
    # The merge links an optic only by index or ifIndex, and a serial without an identity can be another row's text.
    if item.get(TRANSCEIVER_API_ROW_KEY) and serial and not is_identity(serial, context):
        return UNLINKED_OPTIC_REFUSAL
    return ""


def _install_refused(row) -> bool:
    """
    Return whether a selected or branch install refuses the row by ``install_refusal``.

    Such an install writes the row only where the table placed it: its matched bay, or a bay of the module that
    it installs for the row's provider. It resolves the type again, so only a resolved type that the user may
    not use refuses, and a matched bay counts only in the view scope. Before the holders are read, the row reads
    as not held.
    """
    facts = row.get("_install")
    if facts is None:
        return False
    return bool(
        install_refusal(
            **facts,
            type_usable=row.get("_install_type_usable", True),
            bay_found=bool(Placement.of(row)) and row.get("_install_bay_usable", True),
            held=row.get("install_held", False),
        )
    )


def _has_skipped_ancestor(item, index_map, action_of) -> bool:
    """
    Return whether an ancestor of an inventory item matches a skip ignore rule.

    A skip rule drops the matched entity and its whole subtree, whatever lies between.

    Args:
        item (dict): The inventory item to check.
        index_map (dict): Inventory items keyed by physical index.
        action_of (Callable[[dict], str | None]): The ignore action of one ancestor, under its own policy.

    Returns:
        bool: True if any ancestor's action is "skip".

    """
    current_idx = item.get("entPhysicalContainedIn", 0)
    visited = set()
    while current_idx and current_idx in index_map and current_idx not in visited:
        visited.add(current_idx)
        ancestor = index_map[current_idx]
        if action_of(ancestor) == "skip":
            return True
        current_idx = ancestor.get("entPhysicalContainedIn", 0)
    return False


def _own_ignore_action(item, index_map, ignore_contexts, default_rules, default_identity):
    """
    Return an inventory item's ignore action under its own attributed policy, or None.

    Args:
        item (dict): The inventory item.
        index_map (dict | None): Inventory items keyed by physical index.
        ignore_contexts (dict | None): The owner and ignore policy for each inventory item.
        default_rules (list): The ignore rules for an item without its own policy.
        default_identity (DeviceIdentity): The device identity for an item without its own policy.

    Returns:
        str | None: The matched rule action, or None.

    """
    rules, identity = BaseModuleTableView._ignore_policy_for_item(
        item, ignore_contexts, default_rules, default_identity
    )
    if not rules:
        return None
    parent = index_map.get(entity_index(item.get("entPhysicalContainedIn"))) if index_map else None
    return _check_ignore_rules(item, parent, rules, index_map, identity)


def _inventory_item_offsettable(item: dict) -> bool:
    """
    Return True if an inventory item's index fields support offset arithmetic.

    Both fields must be non-negative integers or absent. The parent can also use zero for
    the root. RFC 2737 defines entPhysicalIndex as 1..2147483647, so a negative value is
    out of spec, and admitting one would let the OOB offset land on a main index.

    Args:
        item (dict): The inventory item to check.

    Returns:
        bool: True if both index fields support offset arithmetic.

    """
    idx = item.get("entPhysicalIndex")
    parent = item.get("entPhysicalContainedIn")
    idx_ok = idx is None or (isinstance(idx, int) and not isinstance(idx, bool) and idx >= 0)
    parent_ok = parent is None or (isinstance(parent, int) and not isinstance(parent, bool) and parent >= 0)
    return idx_ok and parent_ok


def _admitting_rules(item: dict, rules: list) -> list:
    """
    Return the include rules that admit an inventory item to the Modules table.

    An include rule admits one entPhysicalClass, optionally narrowed by name, description and
    model filters. An item that no rule admits is no row of its own and parents no row.

    Args:
        item (dict): The inventory item.
        rules (list): The ignore rules of the item's own policy.

    Returns:
        list: The include rules that admit the item.

    """
    return [rule for rule in rules if rule.matches_inventory_item(item)]


def keyed_token(value):
    """Return a positive int that a grant or form signs for *value*, so it carries no pk the viewer may not see."""
    payload = json.dumps(value, separators=(",", ":"))
    # Keyed by SECRET_KEY: the client can read the grant, so a plain hash would let it test a guess about pks.
    digest = salted_hmac("netbox_librenms_plugin.module_grant_token", payload, algorithm="sha256").digest()
    return int.from_bytes(digest[:7], "big") + 1


def move_offer_token(source, target_bay_id, occupant_tree, incoming, policy_fingerprint) -> int:
    """
    Return the token of one Move offer.

    It signs the *source* module's row, place and serial, the bay, the pks, serials and module types of the occupant
    tree, the *incoming* LibreNMS serial that the offer compared with the source's serial, and the fingerprint of the
    inventory policy it compared under.
    """
    place = [source.pk, source.device_id, source.module_bay_id, source.serial]
    # A serial or type edit after the preview is not the occupant that the offer showed.
    occupants = [list(node) for node in occupant_tree]
    return keyed_token(["move-offer", *place, target_bay_id, occupants, display(incoming), policy_fingerprint])


# NetBox's edit form shows an object to a change holder, so a view or a change grant lets the user see it.
DISPLAY_ACTIONS = ("view", "change")


def displayable(view, model):
    """Return the objects of *model* that the user of *view* may see: one queryset of the view and change scopes."""
    return reduce(operator.or_, (view.restricted_queryset(model, action) for action in DISPLAY_ACTIONS))


def displayable_modules(view):
    """Return the Modules whose location the user of *view* may see; only a display reads it, never a writer."""
    from dcim.models import Device, Module

    return displayable(view, Module).filter(device__in=displayable(view, Device))


def authorized_modules(view, action):
    """Return the Modules that a writer of *view* may *action*: in the Module *action* scope, on a viewable Device."""
    from dcim.models import Device, Module

    return view.restricted_queryset(Module, action).filter(device__in=view.restricted_queryset(Device))


def replace_removable_holders(view):
    """Return the serial holders that Replace may delete: in the Module view and delete scopes, on a viewable Device."""
    from dcim.models import Module

    return authorized_modules(view, "delete").filter(pk__in=view.restricted_queryset(Module).values("pk"))


class WriteScope:
    """The bays, module types and modules that the writers accept: the view scope, never the display rule."""

    def __init__(self, view, table_data):
        from dcim.models import Module, ModuleBay, ModuleType

        options = [option for row in table_data for option in row.get("carrier_install_options", ())]
        bay_ids = {row.get("module_bay_id") for row in table_data} | {option["bay_id"] for option in options}
        type_ids = {row.get("module_type_id") for row in table_data} | {option["module_type_id"] for option in options}
        self._bays = set(
            view.restricted_queryset(ModuleBay).filter(pk__in=bay_ids - {None}).values_list("pk", flat=True)
        )
        self._types = set(
            view.restricted_queryset(ModuleType).filter(pk__in=type_ids - {None}).values_list("pk", flat=True)
        )
        # The interface writers and the comparison dialog read an installed module in its view scope.
        module_ids = {row.get("installed_module_id") for row in table_data} - {None}
        self._modules = (
            set(view.restricted_queryset(Module).filter(pk__in=module_ids).values_list("pk", flat=True))
            if module_ids
            else set()
        )

    def accepts_bay(self, pk) -> bool:
        """Return True when a writer may write into the bay *pk*."""
        return pk in self._bays

    def accepts_type(self, pk) -> bool:
        """Return True when a writer may write a module of the type *pk*."""
        return pk in self._types

    def accepts_module(self, pk) -> bool:
        """Return True when the interface writers and the comparison dialog may read the installed module *pk*."""
        return pk in self._modules


# A bay, a module type or a device type that the user cannot see shows this text in place of its name, and no link.
RESTRICTED_BAY_LABEL = "restricted module bay"
RESTRICTED_TYPE_LABEL = "restricted module type"
RESTRICTED_DEVICE_TYPE_LABEL = "restricted device type"


class ModuleDisplay:
    """
    Name and link a bay, a module type or a device type, and send a Module or Manufacturer pk, only when shown.

    The bay match and the writers read every bay and type, so a hidden object still blocks a write. Only the
    display withholds its name, pk and URL. ``prefetch`` reads each model once for the pks that it did not read yet.
    """

    # kind -> (model name, name field, label); a Module or a Manufacturer has no label, so only ``shows`` reads it.
    _KINDS = {
        "bay": ("ModuleBay", "name", RESTRICTED_BAY_LABEL),
        "type": ("ModuleType", "model", RESTRICTED_TYPE_LABEL),
        "device_type": ("DeviceType", "model", RESTRICTED_DEVICE_TYPE_LABEL),
        "module": ("Module", "pk", None),
        "manufacturer": ("Manufacturer", "name", None),
    }

    def __init__(self, view, **pks):
        self._view = view
        self._asked = {kind: set() for kind in self._KINDS}
        self._names = {kind: {} for kind in self._KINDS}
        self.prefetch(**pks)

    def prefetch(self, *, bay_ids=(), type_ids=(), device_type_ids=(), module_ids=(), manufacturer_ids=()):
        """Read the objects of each kind in the given pks that the user may see; one query for each kind."""
        from dcim import models

        asked = (
            ("bay", bay_ids),
            ("type", type_ids),
            ("device_type", device_type_ids),
            ("module", module_ids),
            ("manufacturer", manufacturer_ids),
        )
        for kind, pks in asked:
            missing = {pk for pk in pks if pk is not None} - self._asked[kind]
            if missing:
                self._asked[kind] |= missing
                model_name, field_name, _label = self._KINDS[kind]
                # A Module shows with its location, so its Device must show too.
                scope = (
                    displayable_modules(self._view)
                    if kind == "module"
                    else displayable(self._view, getattr(models, model_name))
                )
                self._names[kind].update(scope.filter(pk__in=missing).values_list("pk", field_name))

    def shows(self, kind, pk) -> bool:
        """Return True when the user may see the object *pk* of *kind* (a key of ``_KINDS``)."""
        if pk is None:
            return False
        self.prefetch(**{f"{kind}_ids": [pk]})
        return pk in self._names[kind]

    def name(self, kind, pk) -> str:
        """Return the name of the object *pk* of *kind*, or the restricted label."""
        return self._names[kind][pk] if self.shows(kind, pk) else self._KINDS[kind][2]

    def url(self, kind, pk) -> str:
        """Return the URL of the object *pk* of *kind*, or an empty string."""
        from django.urls import reverse

        return reverse(f"dcim:{self._KINDS[kind][0].lower()}", args=[pk]) if self.shows(kind, pk) else ""


def tree_holds(tree, module_pk) -> bool:
    """Return True when the ``TreeModule`` *tree* holds the Module *module_pk*."""
    return module_pk is not None and any(node.pk == module_pk for node in tree)


def subtree_owns_bay(tree, bay_module_id) -> bool:
    """Return True when the ``TreeModule`` *tree* holds *bay_module_id*, the module that owns a bay."""
    return tree_holds(tree, bay_module_id)


def trees_in_scope(scope, trees) -> set:
    """Return the keys of *trees* whose ``TreeModule`` modules are all in the queryset *scope*; one read."""
    pks = {node.pk for tree in trees.values() for node in tree}
    held = set(scope.filter(pk__in=pks).values_list("pk", flat=True)) if pks else set()
    return {key for key, tree in trees.items() if all(node.pk in held for node in tree)}


def all_trees_in_scope(scope, trees) -> bool:
    """Return True when the queryset *scope* holds every module of the ``TreeModule`` *trees*."""
    return len(trees_in_scope(scope, dict(enumerate(trees)))) == len(trees)


# The refusals of Move; the table and the mismatch dialog offer no Move that one of them refuses.
MODULE_MOVE_REQUIRES_NETBOX_MESSAGE = "Moving a module needs NetBox 4.7 or later. Earlier releases move only the module itself and leave its interfaces, its module bays and any modules installed in them on the original device."
MOVE_NO_IDENTITY = "The module serial has no identity at the destination."
# A row whose matched bay name, or bay position, more than one bay carries gets one of these warnings and no bay.
AMBIGUOUS_BAY_NAME_WARNING = (
    "More than one module bay carries the bay name that this row matches, and nothing in the row tells them "
    "apart, so no install places it. When a Module Bay Mapping already gives the row this name, edit that mapping "
    "to name one bay that fits. Otherwise add a Module Bay Mapping, or rename one of the bays."
)
AMBIGUOUS_BAY_POSITION_WARNING = (
    "More than one module bay has the position that this row matches, and nothing in the row tells them apart, "
    "so no install places it. Add a Module Bay Mapping, or change the position of one of the bays."
)


@dataclass(frozen=True)
class BayDecision:
    """The bay decision of one inventory row: the bay it goes into, or what the bays it matched share."""

    bay: object = None
    # "name" or "position" when more than one bay carries what the row matched.
    shared: str = ""

    @property
    def ambiguous(self) -> bool:
        """Return whether more than one bay carries what the row matched."""
        return bool(self.shared)


# A row below a row whose bay is ambiguous gets this warning and no bay.
AMBIGUOUS_PARENT_WARNING = (
    "The row above this row has an ambiguous bay, so this row has no bay either. Resolve the row above first."
)

_NO_BAY = BayDecision()
_SHARED_NAME = BayDecision(shared="name")
_SHARED_POSITION = BayDecision(shared="position")


def _scope_maps(scope) -> list:
    """Return the name maps of a bay *scope*: each map of a ChainMap, else the one map."""
    return scope.maps if hasattr(scope, "maps") else [scope]


@dataclass(frozen=True)
class ContradictedPort:
    """A port id whose LibreNMS port records disagree: contradicted evidence, not missing evidence."""

    # Every label that one of its records carries; such a label names no port.
    labels: frozenset


def _record_labels(record) -> frozenset:
    return frozenset(label for label in (record["ifName"], record["ifDescr"]) if label)


def librenms_port_records(ports_data) -> dict | None:
    """
    Return ``{port id: {"ifName", "ifDescr", "ifIndex"} | ContradictedPort}`` of a LibreNMS ports payload.

    A record of neither a label nor a valid ifIndex tells nothing. Two records of one port id that
    disagree make the port contradicted, whatever their order. An ifIndex that two port ids report
    makes both ports contradicted. None when the payload is unreadable.
    """
    ports = ports_data.get("ports") if isinstance(ports_data, dict) else None
    if not isinstance(ports, list):
        return None
    records = {}
    port_ids_by_ifindex = {}
    for port in ports:
        if not isinstance(port, dict) or (port_id := normalize_librenms_port_id(port.get("port_id"))) is None:
            continue
        ifname = (port.get("ifName") or "").strip()
        ifdescr = (port.get("ifDescr") or "").strip()
        if_index = entity_index(port.get("ifIndex"))
        if not ifname and not ifdescr and if_index is None:
            continue
        entry = {"ifName": ifname, "ifDescr": ifdescr, "ifIndex": if_index}
        if if_index is not None:
            port_ids_by_ifindex.setdefault(if_index, set()).add(port_id)
        prior = records.setdefault(port_id, entry)
        if isinstance(prior, ContradictedPort):
            records[port_id] = ContradictedPort(prior.labels | _record_labels(entry))
        elif prior != entry:
            records[port_id] = ContradictedPort(_record_labels(prior) | _record_labels(entry))
    # An ifIndex that two port ids report contradicts both ports, over the whole response.
    for port_ids in port_ids_by_ifindex.values():
        for port_id in port_ids if len(port_ids) > 1 else ():
            if isinstance(record := records[port_id], dict):
                records[port_id] = ContradictedPort(_record_labels(record))
    return records


def _bays_named(scope, name):
    """Return every bay of *scope* named *name*; a ChainMap scope keeps the bays of each map, duplicates included."""
    return [scope_map[name] for scope_map in _scope_maps(scope) if name in scope_map]


def _empty_lone_bays(scope) -> list:
    """Return ``(name, bay)`` of each empty bay of *scope* whose name no other bay carries; a shared name places nothing."""
    # The first map holds every name of the scope once, in bay order.
    return [
        (name, bays[0])
        for name in _scope_maps(scope)[0]
        if len(bays := _bays_named(scope, name)) == 1 and not getattr(bays[0], "installed_module", None)
    ]


MOVE_SERIAL_DIFFERS = "The module serial and the LibreNMS serial name different hardware at the destination."
MOVE_INTO_OWN_SUBTREE = "The destination bay belongs to the module or to a module below it. Nothing was moved."
MOVE_OUTSIDE_CHANGE_SCOPE = "A module that Move would change is outside your change permission. Nothing was moved."
MOVE_OCCUPANT_HOLDS_MODULE = "The module in the destination bay contains the module to move. Nothing was moved."
MOVE_REMOVAL_OUTSIDE_DELETE_SCOPE = (
    "A module that Move would delete from the destination bay is outside your delete permission. Nothing was moved."
)


# The refusals of the module serial update; the table and the dialog offer no update that one refuses, and the dialog
# shows them, so they do not say that nothing changed.
MODULE_SERIAL_TYPE_DIFFERS = "The LibreNMS model is not the type of the installed module, so only Replace can write it."
NO_INCOMING_SERIAL_MESSAGE = "LibreNMS reports no serial for this module."
MODULE_SERIAL_NO_IDENTITY = "The LibreNMS serial '{serial}' identifies no hardware."
MODULE_SERIAL_UNCHANGED = "The module serial already matches LibreNMS. No change was needed."
MODULE_SERIAL_HELD = "Serial '{serial}' is already installed on this device."


def mismatch_preview_permissions():
    """Return the object permissions of the comparison dialog; the table offers the dialog only with them."""
    from dcim.models import Device, Module

    return [("view", Device), ("view", Module)]


def module_serial_permissions():
    """Return the object permissions of the module serial update; the table and the dialog offer it by them."""
    from dcim.models import Device, Module

    return [("view", Device), ("change", Module)]


def module_serial_refusal(
    *, permission_refusal, serial, type_matches, holder_other, incoming_identity, fit_refusal, changes, held
) -> str:
    """
    Return why the module serial update writes nothing, else "".

    The table, the mismatch dialog and ``UpdateModuleSerialView`` call it. *type_matches* says that the LibreNMS
    model resolves to the installed module's type, *holder_other* that the module's bay is in a module that
    ``is_row_module`` does not accept for the parent row, *incoming_identity* that the incoming *serial* has an
    identity under the device's rules, *changes* that the module stores another text, and *held* that another Module
    on the device can be the same part. :data:`MODULE_SERIAL_UNCHANGED` is a state, not an error.
    """
    if permission_refusal:
        return permission_refusal
    if not type_matches:
        return MODULE_SERIAL_TYPE_DIFFERS
    if holder_other:
        return BAY_HOLDER_OTHER
    if not incoming_identity:
        return MODULE_SERIAL_NO_IDENTITY.format(serial=serial) if serial else NO_INCOMING_SERIAL_MESSAGE
    if fit_refusal:
        return fit_refusal
    if not changes:
        return MODULE_SERIAL_UNCHANGED
    if held:
        return MODULE_SERIAL_HELD.format(serial=serial)
    return ""


def holds_permissions(user, permissions) -> bool:
    """Return whether *user* holds every ``(action, model)`` object permission of *permissions*."""
    from utilities.permissions import get_permission_for_model

    return all(user.has_perm(get_permission_for_model(model, action)) for action, model in permissions)


# The writers refuse a user without these permissions before any decision; the comparison dialog shows this text.
MODULE_ACTION_NOT_PERMITTED = "You do not have every object permission that this action needs."


def permission_refusal(user, permissions, *, in_scope=True) -> str:
    """Return :data:`MODULE_ACTION_NOT_PERMITTED` when *user* lacks one of *permissions* or the object, else ""."""
    return "" if in_scope and holds_permissions(user, permissions) else MODULE_ACTION_NOT_PERMITTED


def move_permissions():
    """Return the object permissions of Move; the table and the mismatch dialog offer Move by them."""
    from dcim.models import Device, Module, ModuleBay

    return [("view", Device), ("view", ModuleBay), ("change", Module), ("delete", Module)]


def move_refusal(
    *,
    permission_refusal,
    relocates,
    holder_other,
    identity,
    into_own_subtree,
    tree_movable,
    occupant_holds_module,
    occupant_deletable,
    relocation_held,
) -> str:
    """
    Return why Move writes nothing, else ""; the table, the mismatch dialog and ``MoveModuleView`` call it.

    *relocates* says that NetBox moves a module's subtree, and *holder_other* that the destination bay is in a
    module that ``is_row_module`` does not accept for the parent row. *identity* is ``module_move_identity`` under the
    destination rules, *into_own_subtree* that the destination bay belongs to the moved tree, and
    *tree_movable* that the user may change every module of it. The occupant facts describe the module that Move
    deletes from the destination bay first, and *relocation_held* that the destination holds a moved identity.
    """
    if permission_refusal:
        return permission_refusal
    if not relocates:
        return MODULE_MOVE_REQUIRES_NETBOX_MESSAGE
    if holder_other:
        return BAY_HOLDER_OTHER
    if identity is Comparison.DIFFERENT:
        return MOVE_SERIAL_DIFFERS
    if identity is not Comparison.SAME:
        return MOVE_NO_IDENTITY
    if into_own_subtree:
        return MOVE_INTO_OWN_SUBTREE
    if not tree_movable:
        return MOVE_OUTSIDE_CHANGE_SCOPE
    if occupant_holds_module:
        return MOVE_OCCUPANT_HOLDS_MODULE
    if not occupant_deletable:
        return MOVE_REMOVAL_OUTSIDE_DELETE_SCOPE
    if relocation_held:
        return RELOCATION_HELD
    return ""


class _StaleInventorySnapshot(Exception):
    """A cached inventory snapshot grouped serials under a serial context that changed since."""


@dataclass(frozen=True)
class DeviceIdentity:
    """The target device facts that the pattern-less ignore rules compare an inventory item with."""

    serial: str = ""
    # Casefolded DeviceType model and part number, without blanks.
    type_models: frozenset = frozenset()
    # The serial context that compares the stored serial with an inventory serial.
    serial_context: SerialContext = field(kw_only=True)
    # The serial context of a Module on the device, which compares two inventory serials.
    module_serial_context: SerialContext = field(kw_only=True)

    @classmethod
    def of(cls, device, serial_context, module_serial_context) -> "DeviceIdentity":
        """Return the serial of *device*, its two serial contexts, and the model and part number of its device type."""
        device_type = device.device_type
        names = (device_type.model, device_type.part_number)
        return cls(
            serial=(device.serial or "").strip(),
            type_models=frozenset(folded for name in names if (folded := (name or "").strip().casefold())),
            serial_context=serial_context,
            module_serial_context=module_serial_context,
        )


# No device means no serial, so this identity never decides a serial match.
NO_DEVICE_IDENTITY = DeviceIdentity(serial_context=plain_context(), module_serial_context=plain_context())


def _is_built_in_unit(item: dict, device_identity: DeviceIdentity) -> bool:
    """Return True when a non-chassis item reports the model or part number of the target device type."""
    if _normalize_librenms_text(item.get("entPhysicalClass")) == "chassis":
        return False
    item_model = _clean_librenms_value(item.get("entPhysicalModelName")).casefold()
    return bool(item_model) and item_model in device_identity.type_models


def _sits_at_chassis_level(item: dict, parent_item: dict | None, index_map: dict | None, *, passes=None) -> bool:
    """
    Return True when an item has no parent or hangs off the chassis.

    Args:
        item (dict): The inventory item.
        parent_item (dict | None): The item's direct parent, if it has one.
        index_map (dict | None): Inventory items keyed by physical index.
        passes (Callable[[dict], bool] | None): Whether the walk may look through an ancestor; None takes
            direct chassis children only.

    Returns:
        bool: True when the item is top-level, or its parent chain reaches the chassis through ancestors that pass.

    """
    if parent_item is None:
        # A parent index that the inventory does not hold is unknown topology, not the top level.
        return not item.get("entPhysicalContainedIn")
    current, seen = parent_item, set()
    while passes is not None and current is not None and passes(current):
        index = current.get("entPhysicalIndex")
        if index_map is None or index in seen:
            return False
        seen.add(index)
        current = index_map.get(entity_index(current.get("entPhysicalContainedIn")))
    if current is None:
        # Only a top-level item may skip the chassis; a chain of passed ancestors must end at one.
        return not seen
    return current.get("entPhysicalClass") == "chassis"


def _passes_through_slot_containers(ancestor: dict) -> bool:
    """Return whether the walk to the chassis may look through *ancestor*: only a slot container."""
    return ancestor.get("entPhysicalClass") == "container"


def _passes_to_the_chassis(device_identity: DeviceIdentity):
    """Return the ancestor test of the model rule: a slot container or another built-in unit."""
    return lambda ancestor: (
        ancestor.get("entPhysicalClass") == "container" or _is_built_in_unit(ancestor, device_identity)
    )


def _matches_target_device(
    rule, item: dict, parent_item: dict | None, index_map: dict | None, device_identity: DeviceIdentity
) -> bool:
    """Return True when a pattern-less rule matches a chassis-level item against the target device."""
    if rule.match_type == rule.MATCH_SERIAL_DEVICE:
        # A line card that shares the device serial is a real FRU, so the serial rule takes direct chassis children.
        if not _sits_at_chassis_level(item, parent_item, index_map):
            return False
        return (
            compare(device_identity.serial, item.get("entPhysicalSerialNum"), device_identity.serial_context)
            is Comparison.SAME
        )
    if rule.match_type == rule.MATCH_MODEL_DEVICE_TYPE:
        # A real line card never carries the chassis PID, so the walk passes slot containers and other built-ins.
        passes = _passes_to_the_chassis(device_identity)
        return _is_built_in_unit(item, device_identity) and _sits_at_chassis_level(
            item, parent_item, index_map, passes=passes
        )
    raise ValueError(f"Unhandled pattern-less match type {rule.match_type!r}")


# Classes of a unit that "Mark built-in" may record: the module classes, not ports, optics, fans or supplies.
_BUILT_IN_CANDIDATE_CLASSES = _INTEGRATED_MODULE_CLASSES - {"port"}


@dataclass(frozen=True)
class BuiltInCandidate:
    """A unit that "Mark built-in" may mark, and whether the mark records its model as the part number."""

    model: str
    # False when the device type already holds the model, so only the rule is missing.
    records_part_number: bool


def built_in_candidate(item: dict, index_map: dict, device_identity: DeviceIdentity, *, has_bay: bool):
    """
    Return the "Mark built-in" candidate of a row, or None.

    A candidate is a main-inventory unit of a module class that matched no bay and reports a model. When its model
    is the model or part number of the target device type, it sits at chassis level as the model rule walks:
    directly below the chassis, or through slot containers and other built-in units; the mark only adds the rule.
    Otherwise the mark records the model as the part number, so the unit must reach the chassis through slot
    containers only: below a built-in unit, the device type already names the chassis.

    Args:
        item (dict): The inventory item of the row.
        index_map (dict): Inventory items keyed by physical index.
        device_identity (DeviceIdentity): The identity of the row's target device.
        has_bay (bool): Whether the row matched a module bay.

    Returns:
        BuiltInCandidate | None: The candidate, or None.

    """
    if has_bay or item.get("_source", MAIN_INVENTORY_SOURCE) != MAIN_INVENTORY_SOURCE:
        return None
    # A row that the transceiver API created or confirmed is an optic, never a chassis part.
    if item.get(TRANSCEIVER_API_ROW_KEY) or item.get(_TRANSCEIVER_API_MATCH):
        return None
    if _normalize_librenms_text(item.get("entPhysicalClass")) not in _BUILT_IN_CANDIDATE_CLASSES:
        return None
    model = _clean_librenms_value(item.get("entPhysicalModelName"))
    parent = index_map.get(entity_index(item.get("entPhysicalContainedIn")))
    records_part_number = model.casefold() not in device_identity.type_models
    # Below a built-in unit the device type already names the chassis, so another model is no chassis part number.
    passes = _passes_through_slot_containers if records_part_number else _passes_to_the_chassis(device_identity)
    if not model or not _sits_at_chassis_level(item, parent, index_map, passes=passes):
        return None
    return BuiltInCandidate(model, records_part_number=records_part_number)


def reusable_built_in_rule(rules):
    """Return the first of the enabled *rules* that hides every built-in unit, or None."""
    return next((rule for rule in rules if rule.hides_built_in_units), None)


def _check_ignore_rules(
    item: dict,
    parent_item: dict | None,
    rules: list,
    index_map: dict | None = None,
    device_identity: DeviceIdentity = NO_DEVICE_IDENTITY,
) -> str | None:
    """
    Return the matched rule action or ``None`` if no rule matches.

    Return values:
        ``None``: no rule matched; process the item normally.
        ``"skip"``: drop the item from the sync table.
        ``"transparent"``: hide the item's row but promote its ENTITY-MIB
                            children to device-level bay matching (used for
                            embedded RPs on fixed-chassis routers).

    Match logic per rule type:

    **serial_matches_device**
        Matches when the item's ``entPhysicalSerialNum`` equals the target
        device's ``Device.serial`` value **and** the item sits at chassis
        level. It must have no parent (top-level entity), or its direct parent
        must have ``entPhysicalClass="chassis"``.  No name pattern is used.
        ``require_serial_match_parent`` is ignored for this type.

        The chassis-level requirement prevents the rule from misfiring on
        chassis-based devices whose line cards happen to share a serial with
        the device record (e.g. Cisco ASR-9904 with ``Device.serial`` set to
        the linecard's serial). Without the guard, the linecard becomes
        transparent and its sub-ports collapse to chassis-level bay matching.

    **model_matches_device_type**
        Matches an item that is not itself the chassis when its
        ``entPhysicalModelName`` equals the target device type's ``model`` or
        ``part_number``, ignoring case. The item must be chassis-level, or reach
        the chassis through ``container`` entities and other built-in units
        (items that this rule would match by model). Fixed IOS XE platforms
        report their built-in units ("module 0", "module R0", "module F0") with
        the chassis PID; fixed NX-OS platforms put the built-in line card in a
        slot container; a Nokia 7250 IXR-X nests "MDA 1/1" below "Slot 1", and
        both report the chassis part number.

    **Name-based types** (ends_with / starts_with / contains / regex):
        Matches on ``entPhysicalName``.  When ``require_serial_match_parent``
        is True the item is only matched if its serial number is non-empty and
        names the same hardware as the first ancestor that reports a serial in the
        ENTITY-MIB hierarchy (walking up from the direct parent): the module serial
        rules must give both serials the same identity, and equal text alone does not match.

    **class_is**
        Matches on ``entPhysicalClass``, ignoring case, with the same serial
        guard as the name-based types.

    Every type also needs every non-blank filter of the rule to match. Include
    rules admit rows to the table and never hide one, so they are skipped.

        Ancestor walking handles cases like Cisco IOS-XR where an IDPROM entry
        is not a direct child of the module it represents. For example,
        ``0/RP0/CPU0-Base Board IDPROM`` is a child of ``0/RP0/CPU0-Mother Board``
        (empty serial), but its serial matches the grandparent ``0/RP0/CPU0``.
        Traversal stops at the first non-empty serial encountered. This
        prevents false positives deeper in the tree.

    Args:
        item (dict): The inventory item to check.
        parent_item (dict | None): The item's direct parent, if it has one.
        rules (list): The ignore rules to evaluate.
        index_map (dict | None): Inventory items keyed by physical index.
        device_identity (DeviceIdentity): The serial and device type models of the target device.

    Returns:
        str | None: The matched rule action, or None if no rule matches.

    """
    name = (item.get("entPhysicalName") or "").strip()

    for rule in rules:
        if rule.action == rule.ACTION_INCLUDE:
            continue
        if rule.match_type in (rule.MATCH_SERIAL_DEVICE, rule.MATCH_MODEL_DEVICE_TYPE):
            matched = _matches_target_device(rule, item, parent_item, index_map, device_identity)
        elif rule.match_type == rule.MATCH_CLASS_IS:
            matched = rule.matches_item_class(item)
        else:
            matched = rule.matches_name(name)
        if not matched or not rule.matches_filters(item):
            continue
        if not (rule.serial_guard_applies and rule.require_serial_match_parent):
            return rule.action
        if _serial_matches_an_ancestor(item, parent_item, index_map, device_identity.module_serial_context):
            return rule.action
    return None


def _serial_matches_an_ancestor(item: dict, parent_item: dict | None, index_map: dict | None, context) -> bool:
    """Return True when the first ancestor that reports a serial has the serial identity of *item* (``Comparison.SAME``)."""
    item_serial = item.get("entPhysicalSerialNum")
    # Without a parent or an own serial the guard can not be satisfied, so the rule does not apply.
    if parent_item is None or not display(item_serial):
        return False
    current = parent_item
    visited: set = set()
    while current is not None:
        current_idx = current.get("entPhysicalIndex")
        if current_idx is not None:
            if current_idx in visited:
                return False
            visited.add(current_idx)
        ancestor_serial = current.get("entPhysicalSerialNum")
        # A reported serial without an identity still stops the walk; only a blank ancestor is passed.
        if display(ancestor_serial):
            # Serials fail closed: equal text without an identity names no shared hardware.
            return compare(ancestor_serial, item_serial, context) is Comparison.SAME
        if index_map is None:
            return False
        next_idx = current.get("entPhysicalContainedIn")
        current = index_map.get(next_idx) if next_idx else None
    return False


def _adoptable_names(names_by_module, module):
    """Return the module's adoptable interface names, predicted once per module in *names_by_module*."""
    if module.pk not in names_by_module:
        names_by_module[module.pk] = get_module_adoptable_interface_names(module.device, module)
    return names_by_module[module.pk]


def _installed_module_may_own(row, interface, names_by_module):
    """Return whether the bind would move *interface* into the row's installed module."""
    return _adoptable_names(names_by_module, row["installed_module"]).may_move(interface.name)


def _get_item_port_identity(item):
    """Return an inventory item's LibreNMS port ID and its candidate interface names, in order."""
    port_id = normalize_librenms_port_id(item.get("_librenms_port_id") or item.get("port_id"))
    interface_names = []
    for value in (
        item.get("_librenms_ifname"),
        item.get("_librenms_ifdescr"),
        item.get("entPhysicalName"),
        item.get("entPhysicalDescr"),
    ):
        name = _normalize_librenms_text(value)
        if name and name not in interface_names:
            interface_names.append(name)
    return port_id, interface_names


def _collect_item_interface_coordinates(item):
    """Collect unique numeric interface coordinate tuples from inventory metadata."""
    _, interface_names = _get_item_port_identity(item)
    coordinates = []
    for name in interface_names:
        parts = BaseModuleTableView._extract_interface_numeric_coordinates(name)
        if parts and parts not in coordinates:
            coordinates.append(parts)
    return coordinates


def _same_port_number(interface_coordinates, item_coordinates):
    """Return whether two coordinate lists name the same port of a module."""
    # Each port of the module shares its module and member coordinates, so only the port number tells ports apart.
    return interface_coordinates[-1] == item_coordinates[-1]


def _coordinates_contradict(interface, item):
    """Return whether the item's coordinates name a port number that *interface* does not have."""
    item_coordinates = _collect_item_interface_coordinates(item)
    coords = BaseModuleTableView._extract_interface_numeric_coordinates(getattr(interface, "name", "") or "")
    if not item_coordinates or not coords:
        return False
    return not any(_same_port_number(coords, item_coords) for item_coords in item_coordinates)


def _select_module_interface_by_coordinates(device, module_interfaces, item):
    """Pick a unique best module interface using coordinate similarity scoring."""
    if not module_interfaces:
        return None

    item_coordinates = _collect_item_interface_coordinates(item)
    if not item_coordinates:
        return None

    vc_position = getattr(device, "vc_position", None)
    scored = []

    for interface in module_interfaces:
        coords = BaseModuleTableView._extract_interface_numeric_coordinates(getattr(interface, "name", "") or "")
        if not coords:
            continue

        best_score = 0
        for item_coords in item_coordinates:
            if not _same_port_number(coords, item_coords):
                continue
            score = 4
            if len(coords) >= 2 and len(item_coords) >= 2 and coords[-2] == item_coords[-2]:
                score += 2
            if is_vc_position(vc_position) and coords[0] == vc_position:
                score += 1
            if score > best_score:
                best_score = score

        if best_score > 0:
            scored.append((best_score, getattr(interface, "pk", None), interface))

    if not scored:
        return None

    scored.sort(key=lambda row: row[0], reverse=True)
    if len(scored) > 1 and scored[0][0] == scored[1][0]:
        return None
    return scored[0][2]


@dataclass(frozen=True)
class ModuleInterfaceChoice:
    """The interface that a port item names, or the refusal status and reason when none may bind."""

    interface: object = None
    source: str = ""
    status: str = ""
    reason: str = ""


def select_module_interface(device, item, *, server_key, interfaces_by_name, module_interfaces):
    """
    Choose the interface of *device* for a port item whose port no interface holds yet.

    The modules table shows this choice and the bind writer binds it, so the two cannot disagree.
    A same-name interface wins when it may stand for the port. When every same-name interface is
    bound to another port, the choice is refused. Otherwise the item's coordinates pick one of
    *module_interfaces*, or a module with exactly one interface gives that interface when their
    coordinates do not contradict. That interface must also be free to stand for the port.

    Args:
        device (Device): The device that owns the interfaces.
        item (dict): The LibreNMS inventory item with its port identity.
        server_key (str): The LibreNMS server key of the port identity.
        interfaces_by_name (dict): The interfaces of *device* keyed by name.
        module_interfaces (list): The interfaces of the installed module, or an empty list.

    Returns:
        ModuleInterfaceChoice: The chosen interface and its source, or the refusal. A refusal of a
            same-name interface carries that interface.

    """
    port_id, interface_names = _get_item_port_identity(item)
    named = [interfaces_by_name[name] for name in interface_names if name in interfaces_by_name]
    for match in named:
        # A name never wins over a binding to a different port; try the next name.
        if name_match_may_be_port(match, server=server_key, port_id=port_id):
            return ModuleInterfaceChoice(interface=match, source="name")
    if named:
        return _bound_elsewhere(named[0])
    if not module_interfaces:
        return ModuleInterfaceChoice()
    by_coordinates = _select_module_interface_by_coordinates(device, module_interfaces, item)
    if by_coordinates is not None:
        candidate, source = by_coordinates, "coordinates"
    elif len(module_interfaces) == 1:
        if _coordinates_contradict(module_interfaces[0], item):
            return ModuleInterfaceChoice()
        candidate, source = module_interfaces[0], "lone_module_interface"
    else:
        return ModuleInterfaceChoice(
            status="skipped",
            reason=f"multiple module interfaces found for port_id {port_id}; manual mapping required",
        )
    if not name_match_may_be_port(candidate, server=server_key, port_id=port_id):
        return _bound_elsewhere(candidate)
    return ModuleInterfaceChoice(interface=candidate, source=source)


def _bound_elsewhere(interface):
    """Return the refusal of *interface* because it is bound to a different LibreNMS port."""
    return ModuleInterfaceChoice(
        interface=interface,
        status="conflict",
        reason=f"{interface.name} is already bound to a different LibreNMS port; not overwriting",
    )


# The table's confidence label for each source of a ModuleInterfaceChoice.
_CHOICE_CONFIDENCE = {"name": "medium", "coordinates": "low", "lone_module_interface": "low"}


class BaseModuleTableView(LibreNMSPermissionMixin, LibreNMSAPIMixin, NetBoxObjectPermissionMixin, CacheMixin, View):
    """
    Base view for synchronizing module/inventory data from LibreNMS.

    Fetches inventory, matches against NetBox module bays and module types,
    and renders a comparison table.
    """

    model = None
    partial_template_name = "netbox_librenms_plugin/_module_sync_content.html"

    def get_object(self, pk):
        """Retrieve the object (Device)."""
        return self.restrict_object_or_404(self.model, pk=pk)

    def get_table(self, data, obj):
        """Return the table class. Subclasses must override this method."""
        raise NotImplementedError("Subclasses must implement get_table()")

    def _get_sync_device(self, obj, server_key=None):
        """
        Resolve the LibreNMS sync device for cache reads/writes in VC contexts.

        Scoped to the POST-resolved server when provided (fallback: session server)
        so a VC member synced from a non-default server resolves the right sync
        device.

        Args:
            obj: The NetBox device (or VC member) being synced.
            server_key: The LibreNMS server key; falls back to the session server
                when None.

        Returns:
            The resolved sync device, or *obj* itself for non-VC devices.

        """
        server_key = server_key or self.librenms_api.server_key
        sync_device = get_librenms_sync_device(obj, server_key=server_key)
        return sync_device or obj

    def _count_adoptable_template_interfaces(self, module):
        """Count standalone interfaces that match an installed module's interface templates."""
        from dcim.models import Interface

        device = getattr(module, "device", None)
        if device is None:
            return 0

        # Short-circuit before the (per-row) interface-name prediction: if the device has no
        # module-less interfaces, nothing can be adopted, so the count is 0 regardless. The
        # existence is cached per device on this render so it costs one query, not one per row —
        # a fully-adopted device then skips the prediction signal entirely.
        # Named to avoid shadowing the module-level Django ``cache`` import: this is a per-render
        # in-memory memo of "device has module-less interfaces", not the Django cache.
        standalone_exists = self.__dict__.setdefault("_standalone_iface_exists", {})
        if device.pk not in standalone_exists:
            standalone_exists[device.pk] = device.interfaces.filter(module__isnull=True).exists()
        if not standalone_exists[device.pk]:
            return 0

        template_names = _adoptable_names(self.__dict__.setdefault("_adoptable_names_by_module", {}), module).names
        if not template_names:
            return 0

        return Interface.objects.filter(device=device, module__isnull=True, name__in=template_names).count()

    def _find_module_interface_type_mismatches(self, module):
        """Return viewable module interfaces whose template has a different type."""
        from dcim.models import Interface

        # A row built outside _build_context has no requester, so nothing can be permission-scoped.
        if getattr(self, "request", None) is None:
            return []
        device = getattr(module, "device", None)
        if device is None:
            return []

        interfaces_by_device = self.__dict__.setdefault("_module_bound_interfaces_by_device", {})
        if device.pk not in interfaces_by_device:
            grouped = {}
            interfaces = (
                self.restricted_queryset(Interface)
                .filter(device=device, module__isnull=False)
                .only("id", "module_id", "name", "type")
                .order_by("name", "pk")
            )
            for interface in interfaces:
                grouped.setdefault(interface.module_id, []).append(interface)
            interfaces_by_device[device.pk] = grouped

        module_interfaces = interfaces_by_device[device.pk].get(module.pk, [])
        if not module_interfaces:
            return []

        template_types = {
            name: template_type
            for name, template_type in get_module_template_interface_specs(device, module)
            if template_type
        }
        return [
            interface
            for interface in module_interfaces
            if interface.name in template_types and interface.type != template_types[interface.name]
        ]

    @staticmethod
    def _attribute_to_members(obj, inventory_data, vc_members, policy):
        """Return ``{item key: (Device, source)}`` for the main inventory, with *obj* for an unowned row."""
        rows = [item for item in inventory_data if item.get("_source") != OOB_INVENTORY_SOURCE]
        # Without members every row stays on the page, so the serial and numbering rules are not read.
        owners = attribute_inventory(
            rows,
            vc_members,
            policy.chassis_serial_context() if vc_members else None,
            policy.chassis_numbering_mode() if vc_members else None,
            member_context=policy.device_serial_context,
        )
        return {
            inventory_row_key(item): (member or obj, source)
            for item, (member, source) in zip(rows, owners, strict=True)
        }

    def post(self, request, pk):  # noqa: C901
        """Fetch inventory from LibreNMS, cache it, and render the module sync table."""
        obj = self.get_object(pk)
        # Rebind the API to the POSTed server BEFORE resolving the sync device / librenms_id
        # so the inventory fetch + cache scope all target the same server in a multi-server
        # tab refresh. Resolve before _get_sync_device so VC resolution uses the same key.
        server_key = self.rebind_api_for_posted_server(request.POST)
        if server_key is None:
            messages.error(request, "Selected LibreNMS server is no longer configured.")
            # rebind_api_for_server() returned None to avoid building a missing/misconfigured
            # default client; reading the lazy `librenms_api` property here would reconstruct it
            # and can raise (a 500 on this HTMX error path). Use the already-cached client's key.
            active_server_key = self.active_server_key
            # render_sync_partial injects the donor-mode flags, resolved under the session/active
            # key — NOT the POSTed key, which failed to rebind and would miss the marker and
            # re-enable a donor's sync controls.
            return self.render_sync_partial(
                request,
                obj,
                active_server_key,
                {"module_sync": {"object": obj, "table": None, "cache_expiry": None, "server_key": None}},
            )
        sync_device = self._get_sync_device(obj, server_key=server_key)

        # coerce_librenms_id fails closed on a poisoned cached value (bool/zero/negative/garbage):
        # get_librenms_id's device-id cache path returns its value verbatim, so a stray True would
        # otherwise int() to 1 and fetch a stranger's inventory. Mirrors the cables/IP views.
        self.librenms_id, lookup_error = self.resolve_librenms_id(sync_device)
        if self.librenms_id is None:
            cache.delete(self.get_cache_key(sync_device, "inventory", server_key=server_key))
            SyncCacheConsistency(obj).mark_refresh_failure(
                SyncTab.MODULES,
                server_key,
                actor_id=request_actor_id(request),
            )
            messages.error(
                request,
                self.scoped_lookup_message(lookup_error) if lookup_error else "Device not found in LibreNMS.",
            )
            return self.render_sync_partial(
                request,
                obj,
                server_key,
                {"module_sync": {"object": obj, "table": None, "cache_expiry": None, "server_key": server_key}},
            )

        success, inventory_data = self.librenms_api.get_device_inventory(self.librenms_id)

        # get_device_inventory validates the container, not the index types. A non-int index
        # would crash the OOB offset.
        if success and not all(_inventory_item_offsettable(item) for item in inventory_data):
            success, inventory_data = (
                False,
                "inventory payload has a negative or non-integer entPhysicalIndex or entPhysicalContainedIn",
            )

        # Treat transport errors, invalid containers, and invalid index types as fetch failures.
        if not success:
            cache.delete(self.get_cache_key(sync_device, "inventory", server_key=server_key))
            SyncCacheConsistency(obj).mark_refresh_failure(
                SyncTab.MODULES,
                server_key,
                actor_id=request_actor_id(request),
            )
            logger.error("Failed to fetch inventory from LibreNMS for device %s: %s", self.librenms_id, inventory_data)
            messages.error(request, "Failed to fetch inventory from LibreNMS; see server logs for details.")
            return self.render_sync_partial(
                request,
                obj,
                server_key,
                {"module_sync": {"object": obj, "table": None, "cache_expiry": None, "server_key": server_key}},
            )

        # Before the transceiver merge: a synthetic row index must not make a missing parent look valid.
        repair_dangling_parents(inventory_data)
        for item in inventory_data:
            item["_source"] = MAIN_INVENTORY_SOURCE

        # Fetch ports once and reuse in subsequent enrichment steps.
        ports_success, ports_data = self.librenms_api.get_ports(self.librenms_id, with_vlans=False)
        ports_error = None
        # A success flag is not enough: a dict whose "ports" is missing/None or carries
        # non-dict entries makes _enrich_inventory_port_identity()/_merge_transceiver_data()
        # silently no-op, leaving port-id enrichment incomplete. Treat that as a fetch
        # failure so the snapshot below is NOT cached as complete (and the user is warned),
        # instead of silently serving a degraded module list until TTL/manual refresh.
        ports_payload_ok = ports_success and is_valid_ports_payload(ports_data)
        if not ports_payload_ok:
            ports_error = str(ports_data) if ports_data else "unknown error"
            ports_data = {}

        # Merge main-device transceiver data BEFORE computing the OOB offset so
        # that synthetic transceiver rows (whose entity_physical_index values come
        # from the transceiver API and may exceed the ENTITY-MIB high-water mark)
        # are counted in main_max_idx.  Vendors like Nokia expose SFPs in the
        # transceiver API with indices that are absent from ENTITY-MIB; without
        # this reordering those high indices could fall inside the OOB namespace.
        from dcim.models import Device

        from netbox_librenms_plugin.models import RuleConfigurationError

        try:
            # One policy read: the merge groups serials under the snapshot owner's context, the snapshot records
            # that context, and the table uses the policy. The snapshot holds LibreNMS facts, so only a rule of
            # that context stops it; the table names any other rule that does not work.
            policy = read_inventory_policy(obj.pk)
            serial_context = module_snapshot_serial_context(policy, sync_device)
            inventory_data, txr_error, txr_ambiguous = self._merge_transceiver_data(
                inventory_data, ports_data=ports_data, serial_context=serial_context
            )
        except Device.DoesNotExist as exc:
            # The page device changed while the policy was read: no table and no snapshot.
            cache.delete(self.get_cache_key(sync_device, "inventory", server_key=server_key))
            SyncCacheConsistency(obj).mark_refresh_failure(
                SyncTab.MODULES,
                server_key,
                actor_id=request_actor_id(request),
            )
            logger.error("Module table for %s not built: %s", obj, exc)
            return self.render_sync_partial(
                request,
                obj,
                server_key,
                {"module_sync": {"object": obj, "table": None, "cache_expiry": None, "server_key": server_key}},
            )
        except RuleConfigurationError as exc:
            # No context to group the serials under: the earlier snapshot and its state stay, and the tab names it.
            logger.error("Module table for %s not built: %s", obj, exc)
            module_sync = {
                "object": obj,
                "table": None,
                "cache_expiry": None,
                "server_key": server_key,
                # The rule that a page load names, so a refresh and a reload name the same rule.
                "inventory_rule_error": (policy.rule_error or exc).shown_to(request.user),
            }
            return self.render_sync_partial(request, obj, server_key, {"module_sync": module_sync})
        for item in inventory_data:
            item.setdefault("_source", MAIN_INVENTORY_SOURCE)
        # Enrich port rows with stable LibreNMS port_id using ports data so
        # interface matching works even when transceiver metadata is absent.
        self._enrich_inventory_port_identity(
            inventory_data, ports_data=ports_data, transceivers_ambiguous=txr_ambiguous
        )

        # If an OOB controller is linked, fetch its inventory and merge.
        # Offset OOB entPhysicalIndex values by a dynamic amount to prevent
        # collisions with the main device's real entPhysicalIndex values.
        # RFC 2737 does not cap entPhysicalIndex, so a static 1_000_000 offset
        # is not safe for high-density chassis. Instead we compute an offset
        # that is always above the main device's highest observed index,
        # including any synthetic transceiver rows added above.
        sync_mapping = read_mapping(sync_device)
        # A bool/negative/non-numeric stored OOB id reads as None, so it is never fired at
        # get_device_inventory(). The int is also the OOB fingerprint cached below.
        oob_id = sync_mapping.oob_id(server_key)
        oob_failed = False
        if sync_mapping.has_oob(server_key) and oob_id is None:
            # An OOB controller IS linked but its stored id is corrupt (non-numeric / bool /
            # zero / negative — e.g. after a manual custom-field edit). A bare falsy check
            # would conflate this with "no OOB linked": the controller's inventory rows would
            # silently vanish, the host-only snapshot would be cached as complete, and every
            # cached render would keep omitting them with no banner — while the Interfaces and
            # Cables tabs fail closed with an explicit warning for the very same state. Take
            # the same partial-outcome path as a fetch failure.
            oob_failed = True
            logger.warning("Invalid OOB controller id for device %s", self.librenms_id)
        elif oob_id:
            oob_success, oob_inventory = self.librenms_api.get_device_inventory(oob_id)
            # get_device_inventory guarantees a list of dicts on success, but not the TYPE of
            # entPhysicalIndex/entPhysicalContainedIn: a numeric string would crash the offset
            # loop below (TypeError on "5" + offset), so fail closed to a host-only snapshot.
            if oob_success and all(_inventory_item_offsettable(item) for item in oob_inventory):
                # The offset clears every main index and every main parent index, so a parent
                # lookup of a main row never reaches a controller row, and the reverse.
                main_max_idx = max(
                    (
                        value
                        for item in inventory_data
                        for value in (item.get("entPhysicalIndex"), item.get("entPhysicalContainedIn"))
                        if value is not None
                    ),
                    default=0,
                )
                # Round up to the next 1000-boundary for a clean namespace. Both ranges are non-negative.
                _OOB_OFFSET = ((main_max_idx // 1000) + 1) * 1000
                repair_dangling_parents(oob_inventory)
                for item in oob_inventory:
                    item["_source"] = OOB_INVENTORY_SOURCE
                    if (idx := item.get("entPhysicalIndex")) is not None:
                        item["entPhysicalIndex"] = idx + _OOB_OFFSET
                    if (parent := item.get("entPhysicalContainedIn")) not in (None, 0):
                        item["entPhysicalContainedIn"] = parent + _OOB_OFFSET
                inventory_data = inventory_data + oob_inventory
            else:
                oob_failed = True
                logger.warning(
                    "OOB inventory fetch failed for device %s (OOB id %s): %s",
                    self.librenms_id,
                    oob_id,
                    oob_inventory,
                )

        # Cache the merged inventory, fingerprinted by main + OOB librenms_id so a
        # re-link to a different controller invalidates the stale merged inventory.
        # Skip caching on any partial fetch — an OOB failure (main-only snapshot), a
        # transceiver-enrichment failure (synthetic transceiver rows dropped), or a ports
        # failure (port-id enrichment missing, so interface matching is degraded).
        # Persisting any of these would let get_context_data() accept the incomplete
        # snapshot as complete (it only fingerprints librenms_id/oob_librenms_id), silently
        # serving a degraded module list and hiding the warning until TTL/manual refresh.
        refresh_incomplete = bool(oob_failed or txr_error or ports_error)
        # A broken rule decides first, as when no serial context can be built: the earlier snapshot and state stay.
        keeps_earlier = refresh_incomplete and policy.rule_error is not None
        if refresh_incomplete and not keeps_earlier:
            cache.delete(self.get_cache_key(sync_device, "inventory", server_key=server_key))
        elif not refresh_incomplete:
            cache.set(
                self.get_cache_key(sync_device, "inventory", server_key=server_key),
                module_inventory_cache_payload(
                    inventory_data,
                    self.librenms_id,
                    oob_id,
                    serial_context=serial_context,
                    transceivers_ambiguous=txr_ambiguous,
                ),
                timeout=self.librenms_api.cache_timeout,
            )

        if refresh_incomplete:
            context = {"object": obj, "table": None, "cache_expiry": None, "server_key": server_key}
            if keeps_earlier:
                # A retry does not fix the rule, so the tab names it beside the retry message.
                context["inventory_rule_error"] = policy.rule_error.shown_to(request.user)
        else:
            context = {
                **self._build_context(
                    request, obj, inventory_data, server_key=server_key, sync_device=sync_device, policy=policy
                ),
                "transceivers_ambiguous": txr_ambiguous,
            }
        # A stack or rule refusal comes after a complete read: the snapshot and the ready state stay, and each render
        # refuses again.
        refused = bool(context.get("vc_numbering_error") or context.get("inventory_rule_error"))
        refresh_incomplete = refresh_incomplete or (context.get("table") is None and not refused)
        if ports_error:
            logger.warning("Port metadata fetch failed for device %s: %s", self.librenms_id, ports_error)
            messages.warning(
                request,
                "Inventory refresh was incomplete: port metadata fetch failed, so no module rows were"
                " loaded. Refresh Modules to try again. See server logs for details.",
            )
        if txr_error:
            logger.warning("Transceiver fetch failed for device %s: %s", self.librenms_id, txr_error)
            messages.warning(
                request,
                "Inventory refresh was incomplete: transceiver fetch failed, so no module rows were loaded."
                " Refresh Modules to try again. See server logs for details.",
            )
        if oob_failed:
            # Keep the toast generic — the device/OOB ids are already in the logger.warning
            # above (line ~418); surfacing internal LibreNMS ids in the UI is needless leakage
            # and inconsistent with the ports/transceiver toasts.
            messages.warning(
                request,
                "Inventory refresh was incomplete: OOB controller inventory fetch failed, so no module rows"
                " were loaded. Refresh Modules to try again. See server logs for details.",
            )
        if not refresh_incomplete:
            if SyncCacheConsistency(obj).mark_refresh_outcome(
                SyncTab.MODULES,
                server_key,
                actor_id=request_actor_id(request),
            ):
                if not refused:
                    messages.success(request, "Inventory data refreshed successfully.")
            else:
                messages.error(
                    request,
                    "Inventory data could not be cached. The rows shown come from this refresh only "
                    "and will not survive a reload. Refresh again before syncing; see server logs for details.",
                )
        elif not keeps_earlier:
            SyncCacheConsistency(obj).mark_refresh_failure(
                SyncTab.MODULES,
                server_key,
                actor_id=request_actor_id(request),
            )
        return self.render_sync_partial(
            request,
            obj,
            server_key,
            {"module_sync": context},
        )

    def _read_render_inventory(self, request, obj, server_key=None):
        """
        Return ``(server key, sync device, cached payload, None)``, or an empty context as the last item.

        The read is scoped to the active server from the request (GET query), the server post() rebinds
        to and caches under. A cached snapshot for another LibreNMS device or OOB link is discarded.
        """
        # The shared helper falls back to the session/default server when the query is blank, so
        # single-server and default-server renders are unchanged.
        scoped_server, unresolved = self.resolve_get_render_server_key(request, server_key)
        if unresolved:
            # The query named a server that no longer resolves (deleted/misconfigured). Render an
            # empty table scoped to that key instead of silently falling back to the default
            # server's cached inventory and attributing it to the requested server.
            return None, None, None, {"table": None, "object": obj, "cache_expiry": None, "server_key": scoped_server}
        # No buildable client (missing/misconfigured default and no ?server_key rebind): there is no
        # valid server scope, so degrade to the empty panel with server_key=None — mirrors the
        # sibling tabs' _render_server_key() None fallback (develop hardening) instead of the
        # "default" placeholder resolve_get_render_server_key falls back to.
        if self._render_server_key() is None:
            return None, None, None, {"table": None, "object": obj, "cache_expiry": None, "server_key": None}
        empty = {"table": None, "object": obj, "cache_expiry": None, "server_key": scoped_server}
        # Scope the VC sync-device resolution to the RESOLVED server explicitly, rather than
        # relying on resolve_get_render_server_key having rebound self.librenms_api as a side
        # effect — otherwise a future ordering/rebind change would silently key VC resolution on
        # the default server while the cache read (below) uses scoped_server.
        sync_device = self._get_sync_device(obj, server_key=scoped_server)
        cache_key = self.get_cache_key(sync_device, "inventory", server_key=scoped_server)
        cached_payload = cache.get(cache_key)
        cached_inventory = cached_module_inventory(cached_payload)
        if cached_inventory is None:
            return None, None, None, empty
        # Validate that the cached inventory was built for the same LibreNMS device.
        # If the object has been remapped to a different device, discard stale inventory.
        # Coerce like post() does: a raw compare both accepts a poisoned bool (True == 1 in
        # Python, serving a snapshot post() would fail closed on) and rejects a string-backed
        # id ("10" != 10, emptying the table until a manual refresh). None (unlinked or
        # uncoercible) never matches — post() can't cache without a valid id.
        # The tab status reads the same host ID, so both reach one verdict.
        current_librenms_id = module_snapshot_host_id(sync_device, scoped_server)
        # The linked OOB controller must match too: merged inventory built for another link is stale.
        if not module_inventory_snapshot_matches(cached_payload, sync_device, scoped_server, current_librenms_id):
            return None, None, None, empty
        return scoped_server, sync_device, cached_payload, None

    def get_context_data(self, request, obj, server_key=None):
        """Get context from cache (used on initial page load and by the module actions' in-place re-render)."""
        scoped_server, sync_device, payload, empty = self._read_render_inventory(request, obj, server_key)
        if empty is not None:
            return self._empty_context(request, obj, empty)
        # Pass the resolved server explicitly (like post() does) so _active_server_key keys on it
        # rather than falling back to self.librenms_api.server_key.
        context = self._build_context(
            request,
            obj,
            payload["inventory"],
            server_key=scoped_server,
            sync_device=sync_device,
            snapshot_serial_context=payload["serial_context"],
        )
        return {**context, "transceivers_ambiguous": payload["transceivers_ambiguous"]}

    @staticmethod
    def _empty_context(request, obj, empty):
        """Return the context of a tab without a snapshot; it still names a rule that does not work."""
        from dcim.models import Device

        from netbox_librenms_plugin.models import RuleConfigurationError

        try:
            load_inventory_policy(obj.pk)
        except RuleConfigurationError as exc:
            return {**empty, "inventory_rule_error": exc.shown_to(request.user)}
        except Device.DoesNotExist:
            return empty
        return empty

    def get_verify_context_data(self, request, page_device, member, server_key=None):
        """
        Return the context of the table pinned to *member*; its table is None when no table could be built.

        The page table is not built again: the verify grant carries what it showed for the row.
        """
        from dcim.models import Device

        from netbox_librenms_plugin.models import RuleConfigurationError

        scoped_server, sync_device, payload, empty = self._read_render_inventory(request, page_device, server_key)
        if empty is not None:
            return self._empty_context(request, page_device, empty)
        try:
            policy = load_inventory_policy(page_device.pk)
        except Device.DoesNotExist:
            return {
                "table": None,
                "object": page_device,
                "cache_expiry": None,
                "server_key": scoped_server,
            }
        except RuleConfigurationError as exc:
            logger.error("Module table for %s not built: %s", page_device, exc)
            return {
                "table": None,
                "object": page_device,
                "server_key": scoped_server,
                "inventory_rule_error": exc.shown_to(request.user),
            }
        if policy.member(member.pk) is None:
            return {"table": None, "object": page_device, "server_key": scoped_server}
        return self._build_context(
            request,
            page_device,
            payload["inventory"],
            server_key=scoped_server,
            sync_device=sync_device,
            policy=policy,
            pin_to=member,
            snapshot_serial_context=payload["serial_context"],
        )

    def _build_context(
        self,
        request,
        obj,
        inventory_data,
        server_key=None,
        sync_device=None,
        *,
        policy=None,
        pin_to=None,
        snapshot_serial_context=None,
    ):
        """
        Build context with matched inventory items and table.

        Args:
            request: The current request.
            obj (Device): The device whose Modules page shows the table.
            inventory_data (list[dict]): The inventory snapshot.
            server_key (str | None): The LibreNMS server of the snapshot.
            sync_device (Device | None): The device that owns the cached snapshot.
            policy (InventoryPolicy | None): The policy inputs of *obj*, loaded here when None.
            pin_to (Device | None): A member that every row is attributed to, as the verify view renders it.
            snapshot_serial_context (str | None): The serial context fingerprint of a cached snapshot; None for fresh rows.

        Returns:
            dict: The module sync context.

        """
        self.request = request
        # Scope cache reads + per-row interface binding to the POST-resolved server when
        # provided (fallback: session server). Stored on self so _build_member_contexts
        # (reached via the row builders) uses the same key without threading it through
        # every intermediate signature.
        self._active_server_key = server_key or self.librenms_api.server_key
        from dcim.models import Device

        from netbox_librenms_plugin.models import RuleConfigurationError

        try:
            return self._build_table_context(
                request,
                obj,
                inventory_data,
                sync_device,
                policy=policy,
                pin_to=pin_to,
                snapshot_serial_context=snapshot_serial_context,
            )
        except _StaleInventorySnapshot:
            # No delete: another request can have stored a fresh snapshot under the key since the read.
            return {"table": None, "object": obj, "cache_expiry": None, "server_key": self._active_server_key}
        except Device.DoesNotExist:
            return {
                "table": None,
                "object": obj,
                "cache_expiry": None,
                "server_key": self._active_server_key,
            }
        except RuleConfigurationError as exc:
            # Rows that a broken rule would admit or place are unknown, so the tab shows no partial table.
            logger.error("Module table for %s not built: %s", obj, exc)
            return {
                "table": None,
                "object": obj,
                "cache_expiry": None,
                "server_key": self._active_server_key,
                "inventory_rule_error": exc.shown_to(request.user),
            }
        except VCNumberingError as exc:
            # A row whose member is unknown would land on the page device, so the tab shows no rows.
            logger.warning("Module table for %s not built: %s", obj, exc)
            return {
                "table": None,
                "object": obj,
                "cache_expiry": None,
                "server_key": self._active_server_key,
                "vc_numbering_error": str(exc),
            }

    def _build_table_context(
        self, request, obj, inventory_data, sync_device, *, policy, pin_to, snapshot_serial_context=None
    ):
        """Build the module table context of ``_build_context``; raise RuleConfigurationError for a broken rule."""
        policy = load_inventory_policy(obj.pk) if policy is None else policy.checked()
        # The refresh grouped transceiver serials under the owner's context; another context makes the snapshot stale.
        if (
            snapshot_serial_context is not None
            and snapshot_serial_context != module_snapshot_serial_context(policy, sync_device).fingerprint
        ):
            raise _StaleInventorySnapshot()
        if policy.vc_members and (unavailable := policy.chassis_serial_context().unavailable):
            # Without member serials a row has no owner, and the page device must not take it.
            messages.warning(request, f"{unavailable} The Modules tab shows no rows and runs no module action.")
            return {"table": None, "object": obj, "cache_expiry": None, "server_key": self._active_server_key}
        # The collector reads devices from the policy load, so the fingerprint covers what it read.
        self._inventory_policy = policy
        owner = policy.page_device if pin_to is None else policy.member(pin_to.pk)
        inventory_snapshot_digest = module_inventory_snapshot_digest(inventory_data)
        # One index on two rows makes every indexed action ambiguous, so the table issues no grant.
        index_ambiguous = bool(duplicate_inventory_indices(inventory_data))
        # On a virtual chassis such a row, a controller row too, can also hide the member of another row.
        if index_ambiguous and policy.vc_members:
            raise VCNumberingError(VC_NUMBERING_UNRECOGNIZED)
        # The rows that can hold another row, keyed by index: the one parent lookup of every walk in this table.
        index_map = inventory_parents(inventory_data)

        # The rows below each parent, so _get_sub_components runs in O(n) total.
        children_by_parent = index_map.children

        # Preload all ModuleBayMapping rows once to avoid N+1 queries in _match_module_bay.
        from netbox_librenms_plugin.utils import load_bay_mappings, preload_normalization_rules

        self._exact_bay_mappings, self._regex_bay_mappings = load_bay_mappings()

        # Resolve ignore policy once per attributed VC member. A stacked device can contain
        # inventory for members with different manufacturers and device serials.
        manufacturer = owner.device_type.manufacturer
        vc_members = [] if pin_to is not None else policy.vc_members
        default_ignore_context, item_ignore_contexts = self._build_inventory_ignore_contexts(
            owner,
            inventory_data,
            vc_members,
            policy,
        )
        ignore_rules = default_ignore_context["ignore_rules"]
        device_identity = default_ignore_context["device_identity"]

        # Preload NormalizationRule rows once to avoid N+1 queries inside the
        # _match_module_bay and resolve_module_type loops.
        self._norm_rules_bay = preload_normalization_rules("module_bay", manufacturer=manufacturer)
        self._norm_rules_type = preload_normalization_rules("module_type", manufacturer=manufacturer)
        self._serial_rules = policy.serial_identity_rules
        # Pre-compute ignore rule results once to avoid calling _check_ignore_rules
        # twice per item (once in _find_transparent_indices, once in _collect_top_items).
        ignore_cache = {}
        for item in inventory_data:
            ignore_cache[inventory_row_key(item)] = _own_ignore_action(
                item, index_map, item_ignore_contexts, ignore_rules, device_identity
            )

        module_types = self._get_module_types()
        self._module_type_ambiguities = self._get_module_type_ambiguities()
        self._carrier_install_rules_by_manufacturer = {}

        transparent_indices = self._find_transparent_indices(inventory_data, ignore_cache)
        top_items = self._collect_top_items(
            inventory_data,
            index_map,
            ignore_rules,
            device_identity,
            transparent_indices,
            ignore_cache,
            ignore_contexts=item_ignore_contexts,
        )
        table_data = self._build_table_rows(
            owner,
            top_items,
            index_map,
            children_by_parent,
            ignore_rules,
            device_identity,
            module_types,
            manufacturer=manufacturer,
            vc_members=vc_members,
            ignore_contexts=item_ignore_contexts,
        )

        # Sort top-level groups by status, keeping children after their parent
        table_data = self._group_children_under_parents(table_data)

        # Bulk-detect serial conflicts for rows that can be replaced/installed
        self._detect_serial_conflicts(table_data, index_map, serial_rules=policy.serial_identity_rules)
        shown = self._module_display(table_data)
        writable = WriteScope(self, table_data)
        self._decide_installs(table_data, writable)
        self._show_viewable_objects(table_data, shown, writable)
        self._mark_grant_rows(table_data, grants_enabled=not index_ambiguous)
        if pin_to is None:
            self._mark_verify_rows(table_data)

        table = self.get_table(table_data, obj)
        table.server_key = self._active_server_key
        table.inventory_snapshot_digest = inventory_snapshot_digest
        table.policy_fingerprint = "" if index_ambiguous else policy.fingerprint
        table.render_mode = RENDER_ATTRIBUTED if pin_to is None else RENDER_PINNED
        # A selection belongs to one snapshot under one policy; another one names no current grant.
        table.attrs["data-selection-snapshot"] = f"{inventory_snapshot_digest}:{policy.fingerprint}"
        table.attrs["data-page-device"] = obj.pk
        table.configure(request)

        # Reuse the device the caller (post / get_context_data) already resolved to avoid a second
        # _get_sync_device() VC-members query per request; falls back to resolving here.
        sync_device = sync_device or self._get_sync_device(obj, server_key=self._active_server_key)
        cache_ttl = cache_remaining_ttl(
            cache, self.get_cache_key(sync_device, "inventory", server_key=self._active_server_key)
        )
        cache_expiry = (
            timezone.now() + timezone.timedelta(seconds=cache_ttl) if cache_ttl is not None and cache_ttl > 0 else None
        )

        refused_shown, refused_hidden = self._devices_without_inventory_class(obj, ignore_rules, item_ignore_contexts)
        return {
            "table": table,
            "object": obj,
            "cache_expiry": cache_expiry,
            "server_key": self._active_server_key,
            # An empty table must not read as a device without hardware.
            "devices_without_inventory_class": refused_shown,
            "hidden_devices_without_inventory_class": refused_hidden,
            "inventory_index_ambiguous": index_ambiguous,
            "install_selected_inventory_binding": self._selection_manifest(table, table_data),
        }

    def _devices_without_inventory_class(self, obj, ignore_rules, item_ignore_contexts):
        """
        Return the devices whose rows follow a policy that has no include rule.

        Returns:
            tuple[list, int]: The devices that the user may see, in row order, and the count of the others.

        """
        from dcim.models import Device

        # A VC row follows the rules of the member it targets, so each policy that a row uses counts.
        policies = {
            context["selected_device"].pk: (context["selected_device"], context["ignore_rules"])
            for context in item_ignore_contexts.values()
        } or {obj.pk: (obj, ignore_rules)}
        refused = [
            device
            for device, rules in policies.values()
            if not any(rule.action == rule.ACTION_INCLUDE for rule in rules)
        ]
        shown_pks = set(
            displayable(self, Device).filter(pk__in=[device.pk for device in refused]).values_list("pk", flat=True)
        )
        shown = [device for device in refused if device.pk in shown_pks]
        return shown, len(refused) - len(shown)

    @cached_property
    def _row_display(self):
        """The ModuleDisplay that the row build reads, so a warning names only objects that the user may see."""
        return ModuleDisplay(self)

    def _shown_manufacturer_pk(self, manufacturer):
        """Return the pk of *manufacturer* for a fix link prefill when the user may see it, else None."""
        pk = getattr(manufacturer, "pk", None)
        return pk if self._row_display.shows("manufacturer", pk) else None

    def _bay_shown(self, scope):
        """Return a check of the bays of *scope* that the user may see; one read for the bays not read yet."""
        maps = _scope_maps(scope) if scope else []
        self._row_display.prefetch(bay_ids=[bay.pk for scope_map in maps for bay in scope_map.values()])
        return lambda bay: self._row_display.shows("bay", bay.pk)

    def _module_display(self, table_data):
        """Return the ModuleDisplay of the bays, types and modules of *table_data*: one query for each model."""
        options = [option for row in table_data for option in row.get("carrier_install_options", ())]
        bay_ids = [row.get("module_bay_id") for row in table_data] + [option["bay_id"] for option in options]
        bay_ids += [
            row["serial_conflict_module"].module_bay_id for row in table_data if row.get("serial_conflict_visible")
        ]
        type_ids = [row.get("module_type_id") for row in table_data] + [option["module_type_id"] for option in options]
        type_ids += [row.get("model_incomplete_target_pk") for row in table_data]
        device_type_ids = [row.get("device_type_incomplete_target_pk") for row in table_data]
        module_ids = [row.get("installed_module_id") for row in table_data]
        return ModuleDisplay(
            self, bay_ids=bay_ids, type_ids=type_ids, device_type_ids=device_type_ids, module_ids=module_ids
        )

    def _show_viewable_objects(self, table_data, shown, writable):
        """Name and link the bays and types of *table_data* that the user may view; drop the module pks it may not see."""
        for row in table_data:
            if row.get("installed_module_id") and not shown.shows("module", row["installed_module_id"]):
                # Each control of an installed module sends its pk, so a module that the user cannot see has none.
                del row["installed_module_id"]
            # The interface writers and the comparison dialog read the module in the view scope, not by a change grant.
            row["module_outside_view"] = bool(row.get("installed_module_id")) and not writable.accepts_module(
                row["installed_module_id"]
            )
            if (bay_id := row.get("module_bay_id")) is not None:
                row["module_bay"] = shown.name("bay", bay_id)
                row["module_bay_url"] = shown.url("bay", bay_id)
                if not writable.accepts_bay(bay_id):
                    # The Move form posts the bay pk, and the Move refuses a bay outside the view scope.
                    row["can_move_from"] = False
                if not shown.shows("bay", bay_id):
                    if suggestion := row.get("type_suggestion"):
                        item = {"entPhysicalModelName": row["model"], "entPhysicalDescr": row["description"]}
                        suggestion["description"] = self._suggest_type_mapping(item, None)["description"]
            if (type_id := row.get("module_type_id")) is not None:
                row["module_type"] = shown.name("type", type_id)
                row["module_type_url"] = shown.url("type", type_id)
            if row.get("model_incomplete") and not shown.shows("type", row["model_incomplete_target_pk"]):
                # The Fix Model badge names the installed type and posts its pk.
                for key in [key for key in row if key.startswith("model_incomplete")]:
                    del row[key]
            if row.get("device_type_incomplete") and not shown.shows(
                "device_type", row["device_type_incomplete_target_pk"]
            ):
                # The Fix Device Type badge names the device type and posts its pk.
                for key in [key for key in row if key.startswith("device_type_incomplete")]:
                    del row[key]
            if row.get("built_in") and not shown.shows("manufacturer", row["built_in"]["manufacturer_id"]):
                row["built_in"]["manufacturer_id"] = None
            if row.get("serial_conflict_visible"):
                row["serial_conflict_bay_name"] = shown.name("bay", row["serial_conflict_module"].module_bay_id)

    def _decide_installs(self, table_data, usable):
        """Offer the Install of each row that ``install_refusal`` allows, and the carriers that *usable* accepts."""
        for row in table_data:
            if "carrier_install_options" in row:
                options = [
                    option
                    for option in row["carrier_install_options"]
                    if usable.accepts_type(option["module_type_id"]) and usable.accepts_bay(option["bay_id"])
                ]
                if options:
                    row["carrier_install_options"] = options
                else:
                    del row["carrier_install_options"]
            facts = row.get("_install")
            if facts is None:
                continue
            # A missing type can come before the install, so only a resolved type outside the scope refuses.
            row["_install_type_usable"] = row.get("module_type_id") is None or usable.accepts_type(
                row["module_type_id"]
            )
            # A provider brings the bay with its module, so only a matched bay outside the scope refuses.
            row["_install_bay_usable"] = row.get("module_bay_id") is None or usable.accepts_bay(row["module_bay_id"])
            if row.get("can_install") and install_refusal(
                **facts,
                type_usable=row["_install_type_usable"],
                bay_found=usable.accepts_bay(row.get("module_bay_id")),
                held=row.get("install_held", False),
            ):
                row["can_install"] = False

    @staticmethod
    def _mark_grant_rows(table_data, *, grants_enabled):
        """
        Mark the rows a selected or branch install may act on, and give each top-level row its branch list.

        A row is selectable when it is main inventory with a positive index that one row alone shows, it is
        not Integrated, and it is not on a member that the user may not view. A branch list holds the
        top-level row and its sub-rows that are selectable, in table order, each with its write target. A
        top-level row offers Install Branch only when its branch list holds an installable sub-row.
        """
        emitted = Counter(coerce_positive_int(row.get("ent_physical_index")) for row in table_data)
        branch = None
        selectable_by_index = {}
        for row in table_data:
            index = coerce_positive_int(row.get("ent_physical_index"))
            placement = Placement.of(row)
            row["selectable"] = bool(
                grants_enabled
                and index is not None
                and emitted[index] == 1
                and row.get("_source") != OOB_INVENTORY_SOURCE
                and row.get("status") != "Integrated"
                and not row.get("member_withheld")
                and not row.get("member_unattributed")
                and not _install_refused(row)
                # The row's bay comes with the modules of the provider and the parent row, so a withheld one withholds it.
                and (
                    placement.bay_id is not None
                    or all(
                        selectable_by_index.get(index, False)
                        for index in (placement.provider_index, placement.parent_index)
                        if index is not None
                    )
                )
            )
            if (index := entity_index(row.get("ent_physical_index"))) is not None:
                selectable_by_index[index] = row["selectable"]
            if row.get("depth", 0) == 0:
                branch = row["branch_rows"] = []
                # The bays of the children of a matched empty bay come with its module, which the holder refuses.
                if row.get("install_withheld"):
                    branch = None
            if branch is not None and row["selectable"]:
                branch.append([index, row["selected_device_id"], *Placement.of(row).columns])
        BaseModuleTableView._mark_install_branch_offers(
            [row for row in table_data if row.get("depth", 0) == 0], table_data
        )

    @staticmethod
    def _mark_install_branch_offers(top_rows, table_data):
        """Offer Install Branch on each top-level row whose branch list names a sub-row marked installable."""
        installable = {
            coerce_positive_int(row.get("ent_physical_index")) for row in table_data if row.get("_branch_installable")
        }
        for top in top_rows:
            top["has_installable_children"] = any(entry[0] in installable for entry in top.get("branch_rows", []))

    @staticmethod
    def _mark_verify_rows(table_data):
        """Give each row of the page table the indices of itself and of the rows below it, in table order."""
        open_rows = []
        for row in table_data:
            depth = row.get("depth", 0)
            while open_rows and open_rows[-1].get("depth", 0) >= depth:
                open_rows.pop()
            open_rows.append(row)
            row["verify_rows"] = []
            index = coerce_positive_int(row.get("ent_physical_index"))
            if index is not None:
                for owner in open_rows:
                    owner["verify_rows"].append(index)

    def _selection_manifest(self, table, table_data):
        """Return the signed list of every rendered row a selected install may name, or None without grants."""
        if table.render_mode != RENDER_ATTRIBUTED or not table.grants_enabled or not table.selection_allowed:
            return None
        rows = {}
        for row in table_data:
            index = coerce_positive_int(row.get("ent_physical_index"))
            if index is not None:
                # A row that the manifest does not authorize signs no placement: its bay can be one the user cannot see.
                placement = Placement.of(row) if row["selectable"] else Placement()
                target = signed_device_id(row, table.device.pk)
                rows.setdefault(index, [index, target, row["selectable"], *placement.columns])
        return sign_module_grant(
            page_device_id=table.device.pk,
            device_id=table.device.pk,
            server_key=table.server_key,
            action=ACTION_INSTALL_SELECTED,
            inventory_digest=table.inventory_snapshot_digest,
            policy_fingerprint=table.policy_fingerprint,
            render_mode=RENDER_ATTRIBUTED,
            rows=list(rows.values()),
        )

    @staticmethod
    def _find_transparent_indices(inventory_data, ignore_cache):
        """Identify ENTITY-MIB items that should be treated as transparent parents."""
        transparent_indices: set = set()
        for item in inventory_data:
            key = inventory_row_key(item)
            # Only a row with an index is an ancestor, so only its index is ever looked up here.
            if key[0] == "index" and ignore_cache.get(key) == "transparent":
                transparent_indices.add(key[1])
        return transparent_indices

    @classmethod
    def _build_inventory_ignore_contexts(
        cls,
        obj,
        inventory_data,
        vc_members,
        policy,
    ):
        """
        Return the page policy and per-item policies for attributed VC members.

        Args:
            obj (Device): The device an unattributed row belongs to; one of the policy's loaded devices.
            inventory_data (list[dict]): The inventory snapshot.
            vc_members (list): The loaded members to attribute rows to, or [] to keep every row on *obj*.
            policy (InventoryPolicy): The loaded rules and devices.

        Returns:
            tuple: ``(default context, {item key: context})``.

        """
        policy_cache = {}
        owners = cls._attribute_to_members(obj, inventory_data, vc_members, policy)

        def policy_for(device):
            if device.pk not in policy_cache:
                manufacturer = device.device_type.manufacturer
                policy_cache[device.pk] = {
                    "manufacturer": manufacturer,
                    "ignore_rules": policy.rules_for(manufacturer),
                    "device_identity": DeviceIdentity.of(
                        device,
                        policy.device_serial_context(device),
                        policy.serial_identity_rules.for_module_target(device),
                    ),
                }
            return policy_cache[device.pk]

        default_context = policy_for(obj)
        item_contexts = {}
        for item in inventory_data:
            item_key = inventory_row_key(item)
            if item.get("_source") == OOB_INVENTORY_SOURCE:
                selected_device, resolution_source = obj, OOB_INVENTORY_SOURCE
            else:
                selected_device, resolution_source = owners[item_key]
            item_contexts[item_key] = {
                **(default_context if item.get("_source") == OOB_INVENTORY_SOURCE else policy_for(selected_device)),
                "selected_device": selected_device,
                "resolution_source": resolution_source,
            }
        return default_context, item_contexts

    @staticmethod
    def _ignore_policy_for_item(item, ignore_contexts, default_rules, default_device_identity):
        """Return one item's attributed policy, or the caller's default policy."""
        context = ignore_contexts.get(inventory_row_key(item)) if ignore_contexts is not None else None
        if context is None:
            return default_rules, default_device_identity
        return context["ignore_rules"], context["device_identity"]

    @staticmethod
    def _has_inventory_ancestor(
        item,
        index_map,
        transparent_indices,
        ignore_contexts,
        default_rules,
        default_device_identity,
    ):
        """Return whether an item belongs below a visible ancestor that an include rule admits."""
        current_idx = item.get("entPhysicalContainedIn", 0)
        visited_ancestors = set()
        while current_idx and current_idx in index_map and current_idx not in visited_ancestors:
            visited_ancestors.add(current_idx)
            ancestor = index_map[current_idx]
            if current_idx in transparent_indices:
                current_idx = ancestor.get("entPhysicalContainedIn", 0)
                continue
            ancestor_rules, _ancestor_device_identity = BaseModuleTableView._ignore_policy_for_item(
                ancestor,
                ignore_contexts,
                default_rules,
                default_device_identity,
            )
            if _admitting_rules(ancestor, ancestor_rules):
                if _is_holder(ancestor):
                    current_idx = ancestor.get("entPhysicalContainedIn", 0)
                    continue
                return True
            current_idx = ancestor.get("entPhysicalContainedIn", 0)
        return False

    @staticmethod
    def _collect_top_items(
        inventory_data,
        index_map,
        ignore_rules,
        device_identity,
        transparent_indices,
        ignore_cache,
        ignore_contexts=None,
    ):
        """
        Collect top-level inventory items for the sync table.

        Includes synthetic transceiver items. Excludes items that no include rule admits, and
        items below a visible admitted ancestor (they appear as sub-components).

        Args:
            inventory_data (list): The inventory items to inspect.
            index_map (dict): Inventory items keyed by physical index.
            ignore_rules (list): The ignore rules to evaluate for uncached items.
            device_identity (DeviceIdentity): The target device identity.
            transparent_indices (set): Physical indices for transparent parents.
            ignore_cache (dict): Cached ignore actions keyed by physical index.
            ignore_contexts (dict | None): Per-item ignore policies for attributed VC members.

        Returns:
            list: The top-level inventory items for the sync table.

        """

        def cached_action(ancestor):
            return ignore_cache.get(inventory_row_key(ancestor))

        top_items = []
        for item in inventory_data:
            # A skipped ancestor drops its whole subtree, as in _collect_descendants.
            if _has_skipped_ancestor(item, index_map, cached_action):
                continue
            item_rules, item_device_identity = BaseModuleTableView._ignore_policy_for_item(
                item,
                ignore_contexts,
                ignore_rules,
                device_identity,
            )
            if item.get(TRANSCEIVER_API_ROW_KEY):
                action = (
                    ignore_cache[key]
                    if (key := inventory_row_key(item)) in ignore_cache
                    else _check_ignore_rules(
                        item,
                        index_map.get(entity_index(item.get("entPhysicalContainedIn"))),
                        item_rules,
                        index_map,
                        item_device_identity,
                    )
                )
                if action in ("skip", "transparent"):
                    continue
                # A nested synthetic row follows the visible-ancestor rule of ordinary rows.
                if BaseModuleTableView._has_inventory_ancestor(
                    item,
                    index_map,
                    transparent_indices,
                    ignore_contexts,
                    ignore_rules,
                    device_identity,
                ):
                    continue
                top_items.append(item)
                continue
            admitting_rules = _admitting_rules(item, item_rules)
            if not admitting_rules:
                continue
            action = (
                ignore_cache[key]
                if (key := inventory_row_key(item)) in ignore_cache
                else _check_ignore_rules(
                    item,
                    index_map.get(entity_index(item.get("entPhysicalContainedIn"))),
                    item_rules,
                    index_map,
                    item_device_identity,
                )
            )
            if action == "skip":
                continue
            # Transparent items are hidden from the table but must NOT be added as
            # top-level items — their children will appear instead.
            if action == "transparent":
                continue
            # Skip entities that only hold hardware, regardless of class.
            if _is_holder(item):
                continue
            # Walk up ancestor chain; skip if any admitted ancestor reaches the table as a row.
            # Transparent ancestors are treated as holders. Ignoring an admitted ancestor here
            # lets a child reach top level while _get_sub_components() also renders it below.
            if BaseModuleTableView._has_inventory_ancestor(
                item,
                index_map,
                transparent_indices,
                ignore_contexts,
                ignore_rules,
                device_identity,
            ):
                continue
            # Mark only rows that reach the table at top level. A Cisco converter is class
            # "other" too, but it hangs under a container and keeps its own name.
            if any(rule.prefer_description for rule in admitting_rules):
                item = presentation_copy(item, **{_PREFER_DESCRIPTION: True})
            top_items.append(item)
        return top_items

    @staticmethod
    def _all_bays_scope(device_bays: dict, module_scoped_bays: dict) -> ChainMap:
        """
        Return every bay of a device for a row without a parent module: its device bays and its modules' bays.

        The scope keeps two bays of one name apart, so the bay decision can see that a name is ambiguous.

        Args:
            device_bays (dict): Device-level bays keyed by name.
            module_scoped_bays (dict): Bay lookups keyed by module ID.

        Returns:
            ChainMap: The maps of the device bays, then one map per module in pk order.

        """
        return ChainMap(*_scope_maps(device_bays), *(module_scoped_bays[mid] for mid in sorted(module_scoped_bays)))

    def _build_table_rows(
        self,
        obj,
        top_items,
        index_map,
        children_by_parent,
        ignore_rules,
        device_identity,
        module_types,
        manufacturer=None,
        vc_members=None,
        ignore_contexts=None,
    ):
        """Build table rows from top-level items and their sub-components."""
        if vc_members is None:
            vc_members = list(obj.virtual_chassis.members.all()) if getattr(obj, "virtual_chassis", None) else []

        items = [*top_items, *(child for children in children_by_parent.values() for child in children)]
        member_contexts = self._build_member_contexts(obj, vc_members, items)
        ignore_contexts = ignore_contexts or {}
        # Bay naming must know which ancestors of a row another member owns.
        owner_ids = {
            key[1]: context["selected_device"].pk for key, context in ignore_contexts.items() if key[0] == "index"
        }
        self._foreign_indices_by_device = {
            device_id: frozenset(index for index, owner_id in owner_ids.items() if owner_id != device_id)
            for device_id in {obj.pk, *(member.pk for member in vc_members)}
        }

        table_data = []

        for item in top_items:
            # Every row has a context, and a presentation copy keeps the key of its row.
            ignore_context = ignore_contexts[inventory_row_key(item)]
            target_device = ignore_context["selected_device"]
            resolution_source = ignore_context["resolution_source"]
            target_ignore_rules = ignore_context["ignore_rules"]
            target_device_identity = ignore_context["device_identity"]
            target_manufacturer = ignore_context["manufacturer"]
            target_context = member_contexts.get(target_device.id) or member_contexts.get(obj.id)
            if target_context is None:
                continue
            self._append_rows_for_item_context(
                table_data,
                item,
                target_context,
                index_map,
                children_by_parent,
                target_ignore_rules,
                target_device_identity,
                module_types,
                manufacturer=target_manufacturer,
                selected_device=target_device,
                resolution_source=resolution_source,
                member_contexts=member_contexts,
                ignore_contexts=ignore_contexts,
            )

        return table_data

    def _build_member_contexts(self, obj, vc_members, items):
        """Build per-member bay context data used for row resolution of the inventory *items*."""
        from dcim.models import Device, Interface

        server_key = getattr(self, "_active_server_key", None) or self.librenms_api.server_key
        # One lookup for every row: the writer binds a held port only to its one holder.
        holders = port_holders((_get_item_port_identity(item)[0] for item in items), server=server_key)
        member_contexts = {}
        context_members = vc_members if vc_members else [obj]
        member_ids = [member.pk for member in context_members]
        viewable_ids_by_member = {member_id: set() for member_id in member_ids}
        for member_id, interface_id in (
            self.restricted_queryset(Interface).filter(device_id__in=member_ids).values_list("device_id", "pk")
        ):
            viewable_ids_by_member[member_id].add(interface_id)
        changeable_ids_by_member = {member_id: set() for member_id in member_ids}
        for member_id, interface_id in (
            self.restricted_queryset(Interface, "change")
            .filter(device_id__in=member_ids)
            .values_list("device_id", "pk")
        ):
            changeable_ids_by_member[member_id].add(interface_id)
        viewable_member_ids = set(
            self.restricted_queryset(Device).filter(pk__in=member_ids).values_list("pk", flat=True)
        )
        for member in context_members:
            # A member the user may not view contributes no bay, module or interface to its rows.
            withheld = member.pk not in viewable_member_ids
            device_bays, module_scoped_bays = ({}, {}) if withheld else self._get_module_bays(member)
            interfaces_by_pk, interfaces_by_name, interfaces_by_module = (
                ({}, {}, {}) if withheld else self._build_interface_indexes(member)
            )
            member_contexts[member.id] = {
                "device": member,
                "withheld": withheld,
                "device_bays": device_bays,
                "hint_bays": self._displayable_lone_empty_bays(device_bays),
                "module_scoped_bays": module_scoped_bays,
                "all_bays": self._all_bays_scope(device_bays, module_scoped_bays),
                "sibling_counts": {mid: len(bays) for mid, bays in module_scoped_bays.items()},
                "interfaces_by_pk": interfaces_by_pk,
                "interfaces_by_name": interfaces_by_name,
                "interfaces_by_module": interfaces_by_module,
                "port_holders": holders,
                # The match reads every interface, so the table shows only one the user may view.
                "viewable_interface_ids": frozenset(viewable_ids_by_member[member.id]),
                # The writer skips a choice outside the change scope, and then its template adoption too.
                "changeable_interface_ids": frozenset(changeable_ids_by_member[member.id]),
                "server_key": server_key,
                "adoptable_names_by_module": self.__dict__.setdefault("_adoptable_names_by_module", {}),
            }
        return member_contexts

    def _build_interface_indexes(self, member):
        """Build the member's interface indexes keyed by primary key, by unique name and by module."""
        interfaces_by_pk = {}
        interfaces_by_name = {}
        interfaces_by_module = {}
        duplicate_names = set()

        interface_manager = getattr(member, "interfaces", None)
        if interface_manager is None or not hasattr(interface_manager, "all"):
            return interfaces_by_pk, interfaces_by_name, interfaces_by_module

        for interface in interface_manager.all():
            interfaces_by_pk[interface.pk] = interface
            interfaces_by_module.setdefault(interface.module_id, []).append(interface)
            name = (getattr(interface, "name", "") or "").strip()
            if name:
                if name in interfaces_by_name:
                    duplicate_names.add(name)
                else:
                    interfaces_by_name[name] = interface

        for name in duplicate_names:
            interfaces_by_name.pop(name, None)

        return interfaces_by_pk, interfaces_by_name, interfaces_by_module

    @staticmethod
    def _attach_interface_match(row, item, target_context):
        """Attach matched NetBox interface metadata to a table row when available."""
        # OOB controller inventory rows are merged into the same list, but only
        # the main device's interfaces are indexed in target_context. Matching an
        # OOB row by name would bind it to an unrelated main-device interface, so
        # skip interface matching entirely for OOB-sourced rows.
        if row.get("_source") == OOB_INVENTORY_SOURCE:
            return
        port_id, _ = _get_item_port_identity(item)
        installed_module_id = row.get("installed_module_id")

        interface = None
        source = None
        confidence = None

        holders = target_context["port_holders"]
        if port_id in holders:
            # The writer binds a held port only to its one holder, so no other interface may match.
            holder = holders[port_id]
            if holder is not None and holder[0] == "dcim.interface":
                interface = target_context["interfaces_by_pk"].get(holder[1])
            source = "port_id"
            confidence = "high"
        else:
            module_interfaces = (
                target_context["interfaces_by_module"].get(installed_module_id, [])
                if port_id is not None and installed_module_id
                else []
            )
            choice = select_module_interface(
                target_context.get("device"),
                item,
                server_key=target_context.get("server_key"),
                interfaces_by_name=target_context.get("interfaces_by_name") or {},
                module_interfaces=module_interfaces,
            )
            if not choice.status:
                interface, source = choice.interface, choice.source
                confidence = _CHOICE_CONFIDENCE.get(source)

        if interface is None or interface.pk not in target_context["viewable_interface_ids"]:
            if port_id is not None:
                # The writer refuses this port's bind, and a refused bind also skips the template adoption.
                row.pop("can_update_interface_binding", None)
            return

        row["matched_interface_name"] = getattr(interface, "name", None) or row.get("name") or "-"
        if source:
            row["matched_interface_source"] = source
        if confidence:
            row["matched_interface_confidence"] = confidence
        try:
            row["matched_interface_url"] = interface.get_absolute_url()
        except Exception:
            row["matched_interface_url"] = None

        row["matched_interface_id"] = getattr(interface, "pk", None)
        candidate_module_id = getattr(interface, "module_id", None)
        row["matched_interface_module_id"] = candidate_module_id

        if not installed_module_id or port_id is None:
            return

        server_key = target_context.get("server_key")
        current_port_id = read_mapping(interface).own_id(server_key) if server_key else None

        if (
            candidate_module_id not in {None, installed_module_id}
            or current_port_id not in {None, port_id}
            or interface.pk not in target_context["changeable_interface_ids"]
            or not row.get("_own_module")
        ):
            # The writer refuses this bind, so it skips the template adoption too.
            row.pop("can_update_interface_binding", None)
            return
        if current_port_id == port_id and (
            candidate_module_id == installed_module_id
            or not _installed_module_may_own(row, interface, target_context["adoptable_names_by_module"])
        ):
            return

        row["can_update_interface_binding"] = True

    def _displayable_lone_empty_bays(self, device_bays) -> dict:
        """Return ``{name: bay}`` of the empty device bays that the holder hint may name: lone and shown to the user."""
        from dcim.models import ModuleBay

        lone = dict(_empty_lone_bays(device_bays))
        if not lone:
            return {}
        shown = set(
            displayable(self, ModuleBay).filter(pk__in=[bay.pk for bay in lone.values()]).values_list("pk", flat=True)
        )
        return {name: bay for name, bay in lone.items() if bay.pk in shown}

    def _activate_row_context(self, target_context, selected_device):
        """Select the device-specific state used while one inventory row is built."""
        self._current_device_bays = target_context.get("device_bays") or {}
        self._current_hint_bays = target_context.get("hint_bays") or {}
        self._current_all_bays = target_context.get("all_bays") or {}
        self._current_foreign_indices = getattr(self, "_foreign_indices_by_device", {}).get(
            selected_device.id, frozenset()
        )
        selected_type = getattr(selected_device, "device_type", None)
        manufacturer = getattr(selected_type, "manufacturer", None)
        self._current_manufacturer = manufacturer
        self._carrier_install_rules = self._carrier_install_rules_for(manufacturer)

    @staticmethod
    def _mark_built_in_candidate(row, item, index_map, ignore_rules, device_identity, selected_device):
        """Give a top-level row the facts of its "Mark built-in" action when its unit is a candidate."""
        # An ambiguous bay places no install, but it names a bay, so the row is no built-in unit.
        has_bay = bool(row.get("module_bay_id")) or row.get("status") == "Ambiguous Bay"
        candidate = built_in_candidate(item, index_map, device_identity, has_bay=has_bay)
        if candidate is None:
            return
        device_type = selected_device.device_type
        rule = reusable_built_in_rule(ignore_rules)
        row["built_in"] = {
            "model": candidate.model,
            "records_part_number": candidate.records_part_number,
            "device_type_id": device_type.pk,
            "manufacturer_id": device_type.manufacturer_id,
            "part_number": device_type.part_number,
            "rule_id": rule.pk if rule else None,
        }

    def _append_rows_for_item_context(  # noqa: C901
        self,
        table_data,
        item,
        target_context,
        index_map,
        children_by_parent,
        ignore_rules,
        device_identity,
        module_types,
        manufacturer,
        selected_device,
        resolution_source,
        member_contexts=None,
        ignore_contexts=None,
    ):
        """Append one top-level item and descendants using one target device context."""
        member_contexts = member_contexts or {selected_device.id: target_context}
        ignore_contexts = ignore_contexts or {}
        self._activate_row_context(target_context, selected_device)
        # Top-level items match against the full bay set: device-level bays plus
        # bays exposed by already-installed carriers/modules. This lets a
        # cpmModule reported by SNMP at the chassis level (e.g. Nokia 'Slot A')
        # resolve into a carrier-installed child bay (e.g. CMA's 'CPM A') via a
        # ModuleBayMapping. device_bays takes precedence on key collisions
        # because all_bays is built as {**module_bay_flat, **device_bays}.
        item_bays = target_context["all_bays"]
        row = self._build_row(
            item,
            index_map,
            item_bays,
            module_types,
            depth=0,
            manufacturer=manufacturer,
            sibling_counts=target_context["sibling_counts"],
        )
        row[_INVENTORY_ROW] = item
        row["selected_device_id"] = selected_device.id
        row["selected_device_name"] = selected_device.name
        row["member_resolution_source"] = resolution_source
        row["member_unattributed"] = resolution_source == UNATTRIBUTED_SOURCE
        row["member_withheld"] = target_context["withheld"]
        self._describe_type_fixes_without_page_device(row, item)
        self._apply_carrier_install_rules(row, item, selected_device)
        self._attach_interface_match(row, item, target_context)
        parent_row_idx = len(table_data)
        table_data.append(row)

        # Flag device type as incomplete when a top-level item has no bay and
        # no mapping suggestion — the device type is likely missing bay templates
        # for that class of component (fan tray, PSU, etc.).
        # _build_row already ran the same pure _suggest_bay_mapping(item, all_bays,
        # scope_preserved=False) and only omits model_suggestion when it returned nothing, so
        # there is no second suggestion to recover here.
        # The table withholds the fix on an unattributed row (see withheld_actions).
        if row.get("status") == "No Bay" and "model_suggestion" not in row and not row["member_withheld"]:
            device_type = getattr(selected_device, "device_type", None)
            if device_type:
                row["device_type_incomplete"] = True
                row["device_type_incomplete_url"] = device_type.get_absolute_url()
                row["device_type_incomplete_name"] = str(device_type)
                row["device_type_incomplete_target_pk"] = device_type.pk
                row["device_type_incomplete_suggestion"] = self._derive_bay_template_suggestion(item)
        self._mark_built_in_candidate(row, item, index_map, ignore_rules, device_identity, selected_device)

        # Determine child bay scope based on parent match state
        parent_module_id = None
        parent_bay_matched_but_uninstalled = False
        parent_installed_module = None
        matched_bay = row.get("_module_bay")
        if matched_bay is not None:
            if getattr(matched_bay, "installed_module", None):
                parent_module_id = matched_bay.installed_module.pk
                parent_installed_module = matched_bay.installed_module
            else:
                parent_bay_matched_but_uninstalled = True
        # A row whose bay is ambiguous has no module, so its children find no bay either.
        parent_ambiguous = row.get("status") == "Ambiguous Bay"

        if parent_bay_matched_but_uninstalled or parent_ambiguous:
            child_bays = {}
        elif parent_module_id:
            child_bays = target_context["module_scoped_bays"].get(parent_module_id, {})
        else:
            child_bays = target_context["device_bays"]

        # Process sub-components with depth-tracked bay scoping
        bays_by_depth = {0: child_bays}
        # Parallel state: at each depth, is the (empty) scope a result of an
        # uninstalled ancestor bay match?  Used to drive the "install parent
        # first" hint on No Bay rows.
        scope_uninstalled_init = parent_bay_matched_but_uninstalled
        scope_uninstalled_by_depth = {0: scope_uninstalled_init}
        # Parallel state: was the scope inherited from an unmatched ancestor?
        # Used to suppress mapping suggestions whose target bays would be at
        # the wrong physical level.
        scope_preserved_init = not (parent_module_id or parent_bay_matched_but_uninstalled or parent_ambiguous)
        scope_preserved_by_depth = {0: scope_preserved_init}
        # Parallel state: is the empty scope specifically because an installed
        # module's type has no bay templates defined?  Distinct from
        # scope_preserved (unmatched ancestor) and scope_uninstalled (bay
        # matched but no module installed).  Propagates through intermediate
        # unmatched containers so deeply-nested items still show the right hint.
        scope_empty_installed_bays_init = bool(parent_module_id) and not child_bays
        scope_empty_installed_bays_by_depth = {0: scope_empty_installed_bays_init}
        # Parallel state: is the scope empty because an ancestor row's bay is ambiguous?
        scope_ambiguous_init = parent_ambiguous
        scope_ambiguous_by_depth = {0: scope_ambiguous_init}
        # The row whose module brings the bays of a scope: the nearest ancestor with a matched, empty bay.
        provider_init = row.get("ent_physical_index") if parent_bay_matched_but_uninstalled else None
        provider_by_depth = {0: provider_init}
        # The nearest row above whose module holds the bay; an Integrated row is part of the card above it.
        parent_row_init = row.get("ent_physical_index")
        parent_row_by_depth = {0: parent_row_init}
        # The row whose installed module holds the scope's bays, and whether that module is not the row's own.
        holder_init = (row.get("ent_physical_index"), not row.get("_own_module")) if parent_module_id else None
        holder_by_depth = {0: holder_init}
        # The scope that each row gives its children, so the children of an Integrated row take its card's scope.
        # Only a valid index is a key here: rows without one are distinct rows that no other row names.
        child_scopes = {}
        if (row_index := entity_index(row.get("ent_physical_index"))) is not None:
            child_scopes[row_index] = (
                target_context,
                child_bays,
                scope_uninstalled_init,
                scope_preserved_init,
                scope_empty_installed_bays_init,
                scope_ambiguous_init,
                provider_init,
                parent_row_init,
                holder_init,
            )
        parent_ent_idx = item.get("entPhysicalIndex")
        if parent_ent_idx is None:
            return

        sub_items = self._get_sub_components(
            parent_ent_idx,
            children_by_parent,
            index_map,
            ignore_rules,
            device_identity,
            ignore_contexts=ignore_contexts,
        )
        target_context_by_depth = {0: target_context}
        for depth, sub_item in sub_items:
            sub_policy = ignore_contexts.get(inventory_row_key(sub_item))
            if sub_policy is None:
                sub_selected_device = selected_device
                sub_resolution_source = resolution_source
                sub_manufacturer = manufacturer
            else:
                sub_selected_device = sub_policy["selected_device"]
                sub_resolution_source = sub_policy["resolution_source"]
                sub_manufacturer = sub_policy["manufacturer"]
            sub_target_context = member_contexts.get(sub_selected_device.id) or target_context
            parent_target_context = target_context_by_depth.get(depth - 1, target_context)
            target_context_by_depth[depth] = sub_target_context

            # Fallbacks return the top-level state so the first iteration
            # (typically depth=1) inherits the right scope semantics rather
            # than silently defaulting to False.
            if sub_target_context is parent_target_context:
                scope_bays = bays_by_depth.get(depth, child_bays)
                scope_uninstalled = scope_uninstalled_by_depth.get(depth, scope_uninstalled_init)
                scope_preserved = scope_preserved_by_depth.get(depth, scope_preserved_init)
                scope_empty_installed_bays = scope_empty_installed_bays_by_depth.get(
                    depth, scope_empty_installed_bays_init
                )
                scope_ambiguous = scope_ambiguous_by_depth.get(depth, scope_ambiguous_init)
                provider = provider_by_depth.get(depth, provider_init)
                parent_row = parent_row_by_depth.get(depth, parent_row_init)
                holder = holder_by_depth.get(depth, holder_init)
            else:
                scope_bays = sub_target_context["all_bays"]
                scope_uninstalled = False
                scope_preserved = False
                scope_empty_installed_bays = False
                scope_ambiguous = False
                provider = parent_row = holder = None
            self._activate_row_context(sub_target_context, sub_selected_device)
            sub_row = self._build_row(
                sub_item,
                index_map,
                scope_bays,
                module_types,
                depth=depth,
                manufacturer=sub_manufacturer,
                sibling_counts=sub_target_context["sibling_counts"],
                scope_uninstalled=scope_uninstalled,
                scope_preserved=scope_preserved,
                scope_empty_installed_bays=scope_empty_installed_bays,
                scope_ambiguous=scope_ambiguous,
                scope_holder_other=bool(holder and holder[1]),
            )
            sub_row[_INVENTORY_ROW] = sub_item
            sub_row["selected_device_id"] = sub_selected_device.id
            sub_row["selected_device_name"] = sub_selected_device.name
            sub_row["member_resolution_source"] = sub_resolution_source
            sub_row["member_unattributed"] = sub_resolution_source == UNATTRIBUTED_SOURCE
            sub_row["member_withheld"] = sub_target_context["withheld"]
            sub_row["_bay_provider"] = provider
            sub_row["_parent_row"] = parent_row
            sub_row["_bay_holder"] = holder[0] if holder else None
            self._describe_type_fixes_without_page_device(sub_row, sub_item)
            self._apply_carrier_install_rules(sub_row, sub_item, sub_selected_device)
            self._attach_interface_match(sub_row, sub_item, sub_target_context)
            table_data.append(sub_row)
            parent_row_by_depth[depth + 1] = sub_row.get("ent_physical_index")

            # Update bay scope for children of this sub-item.
            matched_sub_bay = sub_row.get("_module_bay")
            if matched_sub_bay is not None:
                if getattr(matched_sub_bay, "installed_module", None):
                    sub_module_id = matched_sub_bay.installed_module.pk
                    sub_bays = sub_target_context["module_scoped_bays"].get(sub_module_id, {})
                    bays_by_depth[depth + 1] = sub_bays
                    scope_uninstalled_by_depth[depth + 1] = False
                    scope_preserved_by_depth[depth + 1] = False
                    scope_empty_installed_bays_by_depth[depth + 1] = not sub_bays
                    provider_by_depth[depth + 1] = None
                    holder_by_depth[depth + 1] = (sub_row.get("ent_physical_index"), not sub_row.get("_own_module"))
                else:
                    bays_by_depth[depth + 1] = {}
                    scope_uninstalled_by_depth[depth + 1] = True
                    scope_preserved_by_depth[depth + 1] = False
                    scope_empty_installed_bays_by_depth[depth + 1] = False
                    provider_by_depth[depth + 1] = sub_row.get("ent_physical_index")
                    holder_by_depth[depth + 1] = None
                scope_ambiguous_by_depth[depth + 1] = False
            elif sub_row.get("status") == "Ambiguous Bay":
                # A row whose bay is ambiguous has no module, so its children find no bay either.
                bays_by_depth[depth + 1] = {}
                scope_uninstalled_by_depth[depth + 1] = False
                scope_preserved_by_depth[depth + 1] = False
                scope_empty_installed_bays_by_depth[depth + 1] = False
                scope_ambiguous_by_depth[depth + 1] = True
                provider_by_depth[depth + 1] = None
                holder_by_depth[depth + 1] = None
            else:
                # Preserve parent scope for unmatched intermediate containers
                bays_by_depth[depth + 1] = scope_bays
                scope_uninstalled_by_depth[depth + 1] = scope_uninstalled
                scope_ambiguous_by_depth[depth + 1] = scope_ambiguous
                provider_by_depth[depth + 1] = provider
                holder_by_depth[depth + 1] = holder
                # Integrated children (e.g. Nokia MDA fused into a XIOM) share
                # the integrating ancestor's bay scope at the correct hierarchical
                # level, so propagate the parent's scope_preserved flag rather
                # than forcing True (which would suppress bay-mapping suggestions
                # for their grandchildren).
                if sub_row.get("integrated_in_index"):
                    scope_preserved_by_depth[depth + 1] = scope_preserved
                else:
                    scope_preserved_by_depth[depth + 1] = True
                scope_empty_installed_bays_by_depth[depth + 1] = scope_empty_installed_bays
            integrated_in = entity_index(sub_row.get("integrated_in_index"))
            integrating = child_scopes.get(integrated_in) if integrated_in is not None else None
            if integrating is not None and integrating[0] is sub_target_context:
                # The Integrated row is part of the card of its integrating row, so its children take that scope.
                (
                    _context,
                    bays_by_depth[depth + 1],
                    scope_uninstalled_by_depth[depth + 1],
                    scope_preserved_by_depth[depth + 1],
                    scope_empty_installed_bays_by_depth[depth + 1],
                    scope_ambiguous_by_depth[depth + 1],
                    provider_by_depth[depth + 1],
                    parent_row_by_depth[depth + 1],
                    holder_by_depth[depth + 1],
                ) = integrating
            if (sub_index := entity_index(sub_row.get("ent_physical_index"))) is not None:
                child_scopes[sub_index] = (
                    sub_target_context,
                    bays_by_depth[depth + 1],
                    scope_uninstalled_by_depth[depth + 1],
                    scope_preserved_by_depth[depth + 1],
                    scope_empty_installed_bays_by_depth[depth + 1],
                    scope_ambiguous_by_depth[depth + 1],
                    provider_by_depth[depth + 1],
                    parent_row_by_depth[depth + 1],
                    holder_by_depth[depth + 1],
                )

            # A child that no member reported can sit on any member, so it installs with no branch.
            installs_here = sub_selected_device == selected_device and not sub_row["member_unattributed"]
            if installs_here and sub_row.get("can_install"):
                sub_row["_branch_installable"] = True
            # When parent bay is uninstalled, sub-rows have empty bays so
            # can_install is False, but module_type_id is still resolved.
            # Use it to enable "Install Branch" without a second resolve pass.
            elif (
                installs_here
                and parent_bay_matched_but_uninstalled
                and sub_row.get("module_type_id")
                and not _install_refused(sub_row)
                # The bays of such a child come with its parent, so a parent that cannot be created gives none.
                and not _install_refused(table_data[parent_row_idx])
            ):
                sub_row["_branch_installable"] = True

        # If the installed module's type has no bay templates but has LibreNMS
        # sub-items, flag the parent row so the table can render a "Fix Model"
        # badge linking directly to the module type for quick editing.
        # A child that no member reported gives no suggestion; the table withholds the fix on such a parent.
        if parent_installed_module and not child_bays:
            first_no_bay_child_idx = None
            for i in range(parent_row_idx + 1, len(table_data)):
                if (
                    table_data[i].get("selected_device_id") == selected_device.id
                    and table_data[i].get("no_bay_reason") == "empty_parent_bays"
                    and not table_data[i].get("member_unattributed")
                ):
                    first_no_bay_child_idx = i
                    break
            if first_no_bay_child_idx is not None:
                mt = parent_installed_module.module_type
                table_data[parent_row_idx]["model_incomplete"] = True
                table_data[parent_row_idx]["model_incomplete_url"] = mt.get_absolute_url()
                table_data[parent_row_idx]["model_incomplete_name"] = str(mt)
                table_data[parent_row_idx]["model_incomplete_target_pk"] = mt.pk
                child_row = table_data[first_no_bay_child_idx]
                # Reconstruct a minimal item dict from the row so the helper
                # can extract a sensible bay name suggestion.
                child_item = {
                    "entPhysicalName": child_row.get("name") or "",
                    "entPhysicalClass": child_row.get("item_class") or "",
                    "entPhysicalDescr": child_row.get("description") or "",
                }
                table_data[parent_row_idx]["model_incomplete_suggestion"] = self._derive_bay_template_suggestion(
                    child_item
                )

    def _merge_transceiver_data(self, inventory_data, ports_data=None, *, serial_context: SerialContext):  # noqa: C901
        """
        Merge transceiver API data with entity inventory.

        For vendors like Nokia that don't expose SFPs in ENTITY-MIB,
        the transceiver API provides SFP model, serial, and type info.

        Strategy:
        - For transceivers matching existing inventory items: supplement
          entPhysicalModelName if empty. An item matches by entity_physical_index when its
          ifIndex agrees with the transceiver port's ifIndex and it has no other real serial,
          else by that ifIndex when its serial is an identity of the transceiver's or it has
          neither model nor serial.
        - For transceivers NOT in inventory: create synthetic inventory items
          so they appear in the modules table
        - When the evidence of one record is ambiguous (two candidate rows, a serial holder that reports
          another ifIndex than the port, a target that another record names, a port that records of two
          serial identities report, a contradicted port, or a repeated own index), merge nothing. A serial that two records
          report links neither record.

        Returns:
            (inventory_data, error_message, ambiguous) — error_message is None on success
            or a string when the transceiver API call failed; ambiguous is True when nothing was merged
            because the evidence is ambiguous.

        """
        success, transceivers = self.librenms_api.get_device_transceivers(self.librenms_id)
        if not success:
            return inventory_data, str(transceivers) if transceivers else "unknown error", False
        # get_device_transceivers only reports success for a list of dicts, so the payload shape
        # is already settled here (see its Returns contract).
        if not transceivers:
            return inventory_data, None, False

        # LibreNMS may return SNMP entity indices as ints on one endpoint and numeric strings on
        # another (e.g. ENTITY-MIB "300" vs the transceiver API's 300); entity_number reads both, and no fraction.

        inv_by_index = inventory_parents(inventory_data)
        inv_serials = group_serials(
            inventory_data, serial_context, serial=lambda item: item.get("entPhysicalSerialNum")
        )
        rows_by_ifindex = {}
        for item in inventory_data:
            if (if_index := entity_index(item.get("ifIndex"))) is not None:
                rows_by_ifindex.setdefault(if_index, []).append(item)
        port_name_map = self._build_port_name_map(transceivers, ports_data=ports_data)
        # Records that agree on serial identity, port id and index are one optic.
        identity = {
            id(txr): group
            for group, txrs in enumerate(
                group_serials(transceivers, serial_context, serial=lambda txr: txr.get("serial"))
            )
            for txr in txrs
        }
        agreeing = {}
        for txr in transceivers:
            key = (
                identity.get(id(txr)),
                normalize_librenms_port_id(txr.get("port_id")),
                entity_index(txr.get("entity_physical_index")),
            )
            agreeing.setdefault(key if key[0] is not None else id(txr), txr)
        transceivers = list(agreeing.values())
        # A serial that two records report links neither record, but each one still claims its target.
        contested = {
            id(txr)
            for txrs in group_serials(transceivers, serial_context, serial=lambda txr: txr.get("serial"))
            if len(txrs) > 1
            for txr in txrs
        }

        # Each record names its target before any write. Ambiguous evidence of one record stops the whole merge.
        plans = []
        records_by_port = {}
        for txr in transceivers:
            ent_idx = entity_index(txr.get("entity_physical_index"))
            model = _clean_librenms_value(txr.get("model"))
            serial = display(txr.get("serial"))
            txr_type = _clean_librenms_value(txr.get("type"))
            # A record without an index or identifying data (a container) is no evidence for any row.
            if ent_idx is None or (txr_type in _SKIP_TRANSCEIVER_TYPES and not model and not serial):
                continue

            port_id = normalize_librenms_port_id(txr.get("port_id"))
            if port_id is not None:
                records_by_port.setdefault(port_id, []).append(txr)
            port_meta = port_name_map.get(port_id, {}) if port_id else {}
            # Its port records disagree, or another port reports its ifIndex; or two rows report its index.
            if isinstance(port_meta, ContradictedPort) or ent_idx in inv_by_index.repeated:
                return inventory_data, None, True
            ifname = (port_meta.get("ifName") or "").strip() or None
            ifdescr = (port_meta.get("ifDescr") or "").strip() or None
            port_ifindex = entity_index(port_meta.get("ifIndex"))

            # Junos reports the port's ifIndex as entity_physical_index, which can name an unrelated entity.
            at_index = inv_by_index.get(ent_idx)
            at_ifindex = rows_by_ifindex.get(port_ifindex, [])
            # A row that already carries the record's serial identity decides, when the index or the ifIndex names it.
            holders = inv_serials.find(txr.get("serial"))
            if len(holders) > 1:
                return inventory_data, None, True
            holder_ifindex = entity_index(holders[0].get("ifIndex")) if holders else None
            # A holder that reports another valid ifIndex than the port contradicts the port, named or not. A breakout
            # channel shares its serial with the other channels, so the shared-serial block stops it instead.
            if (
                id(txr) not in contested
                and port_ifindex is not None
                and holder_ifindex is not None
                and holder_ifindex != port_ifindex
            ):
                return inventory_data, None, True
            if holders and (holders[0] is at_index or any(row is holders[0] for row in at_ifindex)):
                # Another row at the port ifIndex is a second candidate, unless it is the holder's port or holder.
                holder = holders[0]
                candidates = [
                    holder,
                    *(
                        row
                        for row in at_ifindex
                        if row is not holder
                        and inv_by_index.get(entity_index(row.get("entPhysicalContainedIn"))) is not holder
                        and inv_by_index.get(entity_index(holder.get("entPhysicalContainedIn"))) is not row
                    ),
                ]
            else:
                # Each row that the evidence names and that can be the optic is a candidate.
                # A row at the index that reports another valid ifIndex contradicts the port, so it is no candidate.
                at_index_ifindex = entity_index(at_index.get("ifIndex")) if at_index is not None else None
                candidates = []
                if at_index is not None and not (
                    _never_an_optic(at_index)
                    or _serials_not_one_part(at_index, txr, serial_context)
                    or (port_ifindex is not None and at_index_ifindex is not None and at_index_ifindex != port_ifindex)
                ):
                    candidates.append(at_index)
                candidates += [
                    row
                    for row in at_ifindex
                    if row is not at_index and _ifindex_entity_is_the_optic(row, txr, serial_context)
                ]
            if len(candidates) > 1:
                return inventory_data, None, True
            existing = candidates[0] if candidates else None
            if existing is not None and not holders and existing is at_index and port_ifindex is not None:
                # A row at the index agrees by reporting the port ifIndex, or by no ifIndex when no row claims it.
                row_ifindex = existing.get("ifIndex")
                if entity_index(row_ifindex) != port_ifindex and (row_ifindex is not None or at_ifindex):
                    existing = None
            # A serial that another row carries is never copied onto this row: link that row, or nothing.
            if existing is not None and holders and holders != (existing,):
                existing = None
            # A record claims its candidate, also when a check stops the link, or a new row at a free index.
            if candidates:
                target = id(candidates[0])
            elif at_index is None:
                target = ("new", ent_idx)
            else:
                continue
            # A new row is made only for an optic whose serial no row carries.
            writes = id(txr) not in contested and (
                existing is not None or (not candidates and not inv_serials.contains(serial))
            )
            plans.append((target, writes, (existing, ent_idx, txr_type, model, serial, port_id, ifname, ifdescr)))

        # One port holds one optic: records of one port id must all report one serial identity.
        for records in records_by_port.values():
            groups = group_serials(records, serial_context, serial=lambda txr: txr.get("serial"))
            if len(records) > 1 and (len(groups) != 1 or groups.absent):
                return inventory_data, None, True
        # A row, or a new index, that two records name makes the merge ambiguous, whatever the order of the records.
        if any(count > 1 for count in Counter(target for target, _writes, _plan in plans).values()):
            return inventory_data, None, True
        for _target, writes, plan in plans:
            if not writes:
                continue
            existing, ent_idx, txr_type, model, serial, port_id, ifname, ifdescr = plan
            # Use transceiver type as model fallback (e.g., "CFP2/QSFP28")
            display_model = model or (txr_type if txr_type not in _SKIP_TRANSCEIVER_TYPES else "")

            if existing is not None:
                existing[_TRANSCEIVER_API_MATCH] = True
                # Supplement existing inventory item if model/serial is missing or a placeholder
                existing_model = _clean_librenms_value(existing.get("entPhysicalModelName"))
                if not existing_model and display_model:
                    existing["entPhysicalModelName"] = display_model
                existing_serial = display(existing.get("entPhysicalSerialNum"))
                if not existing_serial and serial:
                    existing["entPhysicalSerialNum"] = serial
                if port_id:
                    existing["_librenms_port_id"] = port_id
                if ifname:
                    existing["_librenms_ifname"] = ifname
                if ifdescr:
                    existing["_librenms_ifdescr"] = ifdescr
            else:
                # Create synthetic inventory item for SFPs not in entity inventory
                if ifname:
                    name = ifname
                elif ifdescr:
                    name = ifdescr
                elif port_id:
                    name = f"Transceiver (port {port_id})"
                else:
                    name = f"Transceiver {ent_idx}"

                synthetic = {
                    "entPhysicalIndex": ent_idx,
                    "entPhysicalName": name,
                    "entPhysicalClass": "port",
                    "entPhysicalModelName": display_model,
                    "entPhysicalSerialNum": serial,
                    "entPhysicalDescr": txr_type,
                    "entPhysicalContainedIn": 0,
                    TRANSCEIVER_API_ROW_KEY: True,
                    "_librenms_port_id": port_id,
                    "_librenms_ifname": ifname,
                    "_librenms_ifdescr": ifdescr,
                }
                inventory_data.append(synthetic)

        # Nest synthetic transceivers under their parent inventory item by
        # matching the leading slash-separated path components of the synthetic
        # name (e.g. ``1/1/c1`` or ``2/x1/1/c2``) against existing item
        # entPhysicalName values. Vendors that name slot/MDA items with the
        # same path (Nokia: ``MDA 1/1`` / ``MDA 2/x1/1``; Juniper FPC ports;
        # etc.) get correctly hierarchical rendering instead of a flat list of
        # orphan transceivers at the top of the modules table.
        self._nest_synthetic_transceivers(inventory_data)

        return inventory_data, None, False

    @staticmethod
    def _nest_synthetic_transceivers(inventory_data):
        """
        Set ``entPhysicalContainedIn`` on synthetic transceiver items by matching path prefixes.

        The match compares a path prefix in each transceiver name against an existing item's name.
        This vendor-agnostic match only relies on the convention that ports are named like
        ``a/b/c`` and their parent module is named in a way that ends with the path prefix
        (e.g. ``MDA 1/1`` for ``1/1/c1``, or ``XIOM 2/x1`` for ``2/x1/1/c2``
        if the MDA is missing). Items already nested by ENTITY-MIB
        (``entPhysicalContainedIn != 0``) and non-synthetic items are left untouched.
        A fan, power supply, sensor or CPU holds no optic, so it is never the parent.

        Args:
            inventory_data (list): The inventory items to update.

        """
        # Every named row that can hold an optic counts toward a match, so a row without an index can still make a
        # name shared.
        named_rows = [
            (name, row)
            for row in inventory_data
            if _normalize_librenms_text(row.get("entPhysicalClass")) not in _NO_PORT_HOLDER_CLASSES
            and (name := (row.get("entPhysicalName") or "").strip())
        ]
        # Only an ENTITY-MIB row with a valid index can hold a row, so another transceiver API row is never a parent.
        parents = {id(row): index for index, row in inventory_parents(inventory_data).items()}

        for it in inventory_data:
            if not it.get(TRANSCEIVER_API_ROW_KEY):
                continue
            if it.get("entPhysicalContainedIn"):
                continue
            name = (it.get("entPhysicalName") or "").strip()
            if not name or "/" not in name:
                continue
            parts = name.split("/")
            # Try the longest prefix first, shortening one component at a time
            for i in range(len(parts) - 1, 0, -1):
                prefix = "/".join(parts[:i])
                matches = [
                    row
                    for name, row in named_rows
                    if row is not it and (name == prefix or name.endswith(" " + prefix) or name.endswith("/" + prefix))
                ]
                if not matches:
                    continue
                # Two members of one model both report "MDA 1/1", so a shared name names no parent.
                if len(matches) == 1 and id(matches[0]) in parents:
                    it["entPhysicalContainedIn"] = parents[id(matches[0])]
                break

    def _enrich_inventory_port_identity(self, inventory_data, ports_data=None, *, transceivers_ambiguous):  # noqa: C901
        """Backfill `_librenms_port_id` / labels for port-class inventory rows from LibreNMS ports data."""
        # The merge found the port evidence of the device ambiguous, so no row takes a port from it.
        if transceivers_ambiguous:
            return
        if ports_data is None:
            success, ports_data = self.librenms_api.get_ports(self.librenms_id, with_vlans=False)
            if not success:
                return
        port_meta_by_id = librenms_port_records(ports_data)
        if port_meta_by_id is None:
            return

        label_to_port_id = {}
        ambiguous_labels = set()

        for port_id, record in port_meta_by_id.items():
            # A label of a contradicted port is not unique, so it names no port, also not another one.
            if isinstance(record, ContradictedPort):
                ambiguous_labels |= record.labels
                continue
            for label in [record["ifName"], record["ifDescr"]]:
                if not label:
                    continue
                existing = label_to_port_id.get(label)
                if existing is None:
                    label_to_port_id[label] = port_id
                elif existing != port_id:
                    ambiguous_labels.add(label)

        for label in ambiguous_labels:
            label_to_port_id.pop(label, None)

        for item in inventory_data:
            if _normalize_librenms_text(item.get("entPhysicalClass")).lower() != "port":
                continue

            port_id = normalize_librenms_port_id(item.get("_librenms_port_id"))

            if port_id is None:
                candidates = BaseModuleTableView._interface_name_candidates(item)

                matched_ids = [label_to_port_id[label] for label in candidates if label in label_to_port_id]
                matched_ids = sorted(set(matched_ids))
                if len(matched_ids) != 1:
                    continue
                port_id = matched_ids[0]
                item["_librenms_port_id"] = port_id

            meta = port_meta_by_id.get(port_id)
            if not meta or isinstance(meta, ContradictedPort):
                continue
            if meta.get("ifName") and not item.get("_librenms_ifname"):
                item["_librenms_ifname"] = meta["ifName"]
            if meta.get("ifDescr") and not item.get("_librenms_ifdescr"):
                item["_librenms_ifdescr"] = meta["ifDescr"]

    def _build_port_name_map(self, transceivers, ports_data=None):
        """
        Build port_id → interface labels mapping for transceiver ports.

        Fetches port data from LibreNMS to resolve port IDs to interface labels,
        enabling better bay matching for synthetic transceiver items (e.g.,
        Nokia 1/1/c1 instead of opaque port IDs).

        Args:
            transceivers (list): The transceiver records to map.
            ports_data (dict | None): Optional pre-fetched LibreNMS port data.

        Returns:
            dict: Interface labels keyed by normalized port ID.

        """
        # Normalize first: a set of raw ids keeps True and drops 1, which True equals.
        normalized_port_ids = {
            port_id for txr in transceivers if (port_id := normalize_librenms_port_id(txr.get("port_id"))) is not None
        }
        if not normalized_port_ids:
            return {}

        if ports_data is None:
            success, ports_data = self.librenms_api.get_ports(self.librenms_id, with_vlans=False)
            if not success:
                return {}
        records = librenms_port_records(ports_data) or {}
        return {port_id: record for port_id, record in records.items() if port_id in normalized_port_ids}

    @staticmethod
    def _interface_name_candidates(item):
        """Return unique interface label candidates for bay matching."""
        candidates = []
        for value in [
            item.get("_librenms_ifname"),
            item.get("_librenms_ifdescr"),
            item.get("entPhysicalName"),
            item.get("entPhysicalDescr"),
        ]:
            label = _normalize_librenms_text(value)
            if label and label not in candidates:
                candidates.append(label)
        return candidates

    @staticmethod
    def _extract_interface_port_indices(item):
        """
        Extract candidate numeric port indices from interface-style labels.

        The first candidate is the preferred bay/port index. Additional
        candidates are fallbacks for vendor-specific naming schemes.

        Args:
            item (dict): The inventory item that contains interface labels.

        Returns:
            list: Candidate numeric port indices in preferred order.

        """
        indices = []
        for label in BaseModuleTableView._interface_name_candidates(item):
            coordinates = BaseModuleTableView._extract_interface_numeric_coordinates(label)
            if coordinates:
                preferred = coordinates[-1]
                if preferred > 0 and preferred not in indices:
                    indices.append(preferred)
                # Juniper-style labels often use zero-based final port numbers
                # (for example xe-2/1/0), while bay names are typically 1-based.
                if preferred == 0 and 1 not in indices:
                    indices.append(1)
                if len(coordinates) >= 2:
                    module_position = coordinates[-2]
                    if module_position > 0 and module_position not in indices:
                        indices.append(module_position)

            port_index = BaseModuleTableView._extract_port_index_from_label(label)
            if port_index is not None and port_index > 0 and port_index not in indices:
                indices.append(port_index)
        return indices

    @staticmethod
    def _extract_interface_numeric_coordinates(label):
        """
        Extract slash-delimited numeric coordinates from interface labels.

        Examples:
        - TenGigabitEthernet1/1/1 -> [1, 1, 1]
        - GigabitEthernet5/0/24 -> [5, 0, 24]
        - xe-2/1/0 -> [2, 1, 0]

        Args:
            label (str): The interface label to parse.

        Returns:
            list: The numeric coordinates, or an empty list for an invalid label.

        """
        if not label or "/" not in label:
            return []

        raw_parts = [part.strip() for part in label.split("/")]
        coordinates = []
        for part in raw_parts:
            suffix = BaseModuleTableView._extract_trailing_digits(part)
            if suffix is None:
                return []
            try:
                coordinates.append(int(suffix))
            except (TypeError, ValueError):
                return []
        return coordinates

    @staticmethod
    def _extract_trailing_digits(value):
        """Return the trailing digit run from a string, or None when absent."""
        if not value:
            return None

        trimmed = value.rstrip()
        end = len(trimmed)
        start = end
        while start > 0 and trimmed[start - 1].isdigit():
            start -= 1

        if start == end:
            return None
        return trimmed[start:end]

    @staticmethod
    def _extract_port_index_from_label(label):
        """Return trailing interface index from labels like Te1/1/1 or Eth42."""
        if not label:
            return None

        if "/" in label:
            tail_segment = label.rsplit("/", 1)[-1].strip()
            if tail_segment.isdigit():
                return int(tail_segment)

        trailing_digits = BaseModuleTableView._extract_trailing_digits(label)
        if trailing_digits is not None:
            try:
                return int(trailing_digits)
            except ValueError:
                return None
        return None

    @staticmethod
    def _decide_bay_by_interface_label(item, scope, accepted_bay_types):
        """Decide the bay from the port index of an interface label when positional matching is unavailable."""
        names = [
            pattern
            for port_index in BaseModuleTableView._extract_interface_port_indices(item)
            for pattern in [f"SFP {port_index}", f"Port {port_index}", f"Bay {port_index}", f"Slot {port_index}"]
        ]
        return BaseModuleTableView._decide_bay_by_names(names, scope, accepted_bay_types)

    @staticmethod
    def _decide_bay_by_names(names, scope, accepted_bay_types):
        """Return the decision of the first name of *names* that names a fitting bay, or None when none does."""
        for name in names:
            bays = _bays_named(scope, name)
            if len(bays) > 1:
                return _SHARED_NAME
            if bays and module_bay_fits(bays[0], accepted_bay_types):
                return BayDecision(bays[0])
        return None

    def _get_sub_components(
        self,
        parent_idx,
        children_by_parent,
        index_map,
        ignore_rules,
        device_identity=NO_DEVICE_IDENTITY,
        ignore_contexts=None,
    ):
        """
        Find descendant items with a model name (real hardware, not empty containers).

        Args:
            parent_idx (int): The physical index where the search starts.
            children_by_parent (dict): Child items keyed by parent physical index.
            index_map (dict): Inventory items keyed by physical index.
            ignore_rules (list): The ignore rules to apply.
            device_identity (DeviceIdentity): The target device identity.
            ignore_contexts (dict | None): Per-item policies for attributed VC members.

        Returns:
            list[tuple[int, dict]]: The descendant items paired with their depths.

        """
        results = []
        self._collect_descendants(
            parent_idx,
            children_by_parent,
            index_map,
            ignore_rules,
            device_identity=device_identity,
            depth=1,
            results=results,
            visited={inventory_row_key(parent)} if (parent := index_map.get(parent_idx)) is not None else set(),
            ignore_contexts=ignore_contexts,
        )
        return results

    def _collect_descendants(
        self,
        parent_idx,
        children_by_parent,
        index_map,
        ignore_rules,
        depth,
        results,
        visited=None,
        device_identity=NO_DEVICE_IDENTITY,
        ignore_contexts=None,
    ):
        """Recursively collect descendant items that are hardware, not holders."""
        if visited is None:
            visited = set()
        for child in children_by_parent.get(parent_idx, []):
            child_idx = child.get("entPhysicalIndex")
            # Rows at index 0 or without an index are distinct rows, so the row key tells them apart.
            if (child_key := inventory_row_key(child)) in visited:
                continue
            visited.add(child_key)
            # Apply ignore rules: skip drops the item and its subtree; transparent
            # hides the item but promotes its children to the current depth level.
            parent_item = index_map.get(parent_idx)
            child_rules, child_device_identity = self._ignore_policy_for_item(
                child,
                ignore_contexts,
                ignore_rules,
                device_identity,
            )
            action = _check_ignore_rules(child, parent_item, child_rules, index_map, child_device_identity)
            if action == "skip":
                continue
            if action == "transparent":
                # Don't add this item, but recurse at the same depth so its children
                # are promoted (appear at the same level as the transparent item would).
                self._collect_descendants(
                    child_idx,
                    children_by_parent,
                    index_map,
                    ignore_rules,
                    depth=depth,
                    results=results,
                    visited=visited,
                    device_identity=child_device_identity,
                    ignore_contexts=ignore_contexts,
                )
                continue
            if not _is_holder(child):
                results.append((depth, child))
                # Continue looking for deeper components (e.g., SFPs inside converters)
                self._collect_descendants(
                    child_idx,
                    children_by_parent,
                    index_map,
                    ignore_rules,
                    depth=depth + 1,
                    results=results,
                    visited=visited,
                    device_identity=child_device_identity,
                    ignore_contexts=ignore_contexts,
                )
            else:
                # Skip holders, but check their children
                self._collect_descendants(
                    child_idx,
                    children_by_parent,
                    index_map,
                    ignore_rules,
                    depth=depth,
                    results=results,
                    visited=visited,
                    device_identity=child_device_identity,
                    ignore_contexts=ignore_contexts,
                )

    def _group_children_under_parents(self, table_data):
        """
        Keep every child row directly under its own top-level row, in inventory order.

        The order is the LibreNMS inventory order the rows arrive in. Rows were once ordered
        by status, which moved a row up the table the moment an install changed its status.
        """
        # Group into top-level items with their children
        groups = []
        current_group = None
        for row in table_data:
            if row.get("depth", 0) == 0:
                current_group = {"parent": row, "children": []}
                groups.append(current_group)
            elif current_group is not None:
                current_group["children"].append(row)

        # Flatten back
        result = []
        for group in groups:
            result.append(group["parent"])
            result.extend(group["children"])
        return result

    def _get_module_bays(self, obj):
        """
        Get module bays for the device, organized by scope.

        Returns:
            tuple: (device_bays, module_bays) where:
                - device_bays: a ChainMap of {name: bay} for device-level bays (module=None); a repeated name
                  gets a further map
                - module_bays: {module_id: {name: bay}} for bays created by installed modules

        """
        from dcim.models import ModuleBay

        # Prefetch the installed module's device/type/platform: the per-row interface-name
        # prediction (get_module_adoptable_interface_names → naming-plugin rule lookup) reads
        # installed_module.device.device_type/platform, which is otherwise an N+1 per
        # installed-module row (all resolving to the same page device).
        bays = (
            ModuleBay.objects.filter(device=obj)
            .select_related(
                "installed_module__module_type",
                "installed_module__device__device_type",
                "installed_module__device__platform",
                "module__module_bay",
            )
            .prefetch_related(
                # Interface adoption and type comparison instantiate the installed module's templates.
                # Prefetch them so these checks do not add one query per row.
                "installed_module__module_type__interfacetemplates",
            )
        )
        return BaseModuleTableView._partition_bays(prefetch_module_bay_types(bays))

    @staticmethod
    def _partition_bays(bays):
        """Return ``(device bays keyed by name, {module id: bays keyed by name})`` of the bays of one device."""
        # NetBox allows two device bays of one name, so each repeat of a name goes to a further map.
        device_maps = [{}]
        module_scoped_bays = {}
        for bay in bays:
            if bay.module_id:
                module_scoped_bays.setdefault(bay.module_id, {})[bay.name] = bay
                continue
            free = next((names for names in device_maps if bay.name not in names), None)
            if free is None:
                device_maps.append(free := {})
            free[bay.name] = bay
        return ChainMap(*device_maps), module_scoped_bays

    def _accepted_bay_types(self, module_type):
        """Return the module bay types *module_type* fits, from one load per render."""
        type_bay_types = getattr(self, "_type_bay_types", None)
        if type_bay_types is None:
            type_bay_types = self._type_bay_types = load_module_type_bay_types()
        return module_type_bay_type_ids(module_type, type_bay_types)

    def _get_module_types(self):
        """Get all module types indexed by model/part_number, with ModuleTypeMapping applied."""
        from netbox_librenms_plugin.utils import get_module_types_indexed

        return get_module_types_indexed()

    def _get_module_type_ambiguities(self):
        """Return part_number/model strings that map to multiple NetBox ModuleTypes."""
        from netbox_librenms_plugin.utils import get_module_type_ambiguities

        return get_module_type_ambiguities()

    def _get_carrier_install_rules(self, manufacturer):
        """Return CarrierAutoInstallRule rows applicable to this device."""
        from dcim.models import Manufacturer as _Manufacturer
        from django.db.models import Q

        from netbox_librenms_plugin.models import CarrierAutoInstallRule

        qs = CarrierAutoInstallRule.objects.select_related("manufacturer", "carrier_module_type")
        if isinstance(manufacturer, _Manufacturer):
            qs = qs.filter(Q(manufacturer__isnull=True) | Q(manufacturer=manufacturer))
        else:
            qs = qs.filter(manufacturer__isnull=True)
        return list(qs)

    def _carrier_install_rules_for(self, manufacturer):
        """Return cached carrier rules for one row's selected manufacturer."""
        rule_cache = self.__dict__.setdefault("_carrier_install_rules_by_manufacturer", {})
        manufacturer_id = getattr(manufacturer, "pk", None)
        if manufacturer_id not in rule_cache:
            rule_cache[manufacturer_id] = self._get_carrier_install_rules(manufacturer)
        return rule_cache[manufacturer_id]

    def _describe_type_fixes_without_page_device(self, row, item):
        """Leave the page device bay and manufacturer out of the type fixes of a row that no member reported."""
        if not row["member_unattributed"]:
            return
        if row.get("type_suggestion"):
            row["type_suggestion"] = self._suggest_type_mapping(item, None)
        if row.get("module_type_create"):
            row["module_type_create"].pop("manufacturer", None)

    def _apply_carrier_install_rules(self, row, item, selected_device):
        """
        Attach carrier_install_options to a No Bay row when configured rules match.

        Rules match when:
          * device_type_pattern (if set) fullmatches the selected device's
            device_type model;
          * librenms_child_class equals (case-insensitive) the item's
            entPhysicalClass;
          * librenms_child_name_pattern fullmatches the item's entPhysicalName;
          * at least one EMPTY device-level bay's name fullmatches
            netbox_bay_name_pattern.

        Each matching (rule, empty bay) pair becomes one suggestion. Also
        attaches ``device_empty_bay_names`` on No Bay rows so the table can
        pre-fill an "Add Carrier Rule" link.

        Args:
            row (dict): The table row to update.
            item (dict): The LibreNMS inventory item for the row.
            selected_device (Device): The selected NetBox device.

        """
        # A carrier fills an empty bay, which does not resolve the ambiguous bay of the row above.
        if row.get("status") != "No Bay" or row.get("no_bay_reason") == "ambiguous_parent":
            return
        # OOB controller rows are stamped read-only in _build_row; never offer carrier
        # install options on them either (this runs after _build_row, so the central
        # stamp doesn't cover it).
        if row.get("_source") == OOB_INVENTORY_SOURCE:
            return
        device_bays = getattr(self, "_current_device_bays", None) or {}
        if not device_bays:
            return
        empty_bays = _empty_lone_bays(device_bays)
        if not empty_bays:
            return
        # Always expose empty bay names on No Bay rows so the table can
        # pre-fill an "Add Carrier Rule" form even when no rule matches.
        bay_shown = self._bay_shown(device_bays)
        row["device_empty_bay_names"] = [name for name, bay in empty_bays if bay_shown(bay)]
        # A mapping to a name that another bay of the row's scope carries leaves the row ambiguous.
        all_bays = getattr(self, "_current_all_bays", None) or device_bays
        row["mappable_bay_names"] = [name for name, _ in empty_bays if len(_bays_named(all_bays, name)) == 1]

        rules = getattr(self, "_carrier_install_rules", None) or []
        if not rules:
            return
        device_type = getattr(selected_device, "device_type", None)
        device_type_model = getattr(device_type, "model", "") or ""
        item_class = _normalize_librenms_text(item.get("entPhysicalClass")).lower() if item else ""
        item_name = (item.get("entPhysicalName") or "").strip() if item else ""

        options = []
        for rule in rules:
            if rule.librenms_child_class.strip().lower() != item_class:
                continue
            dt_re = rule._compiled_device_type_pattern
            if dt_re is not None and not dt_re.fullmatch(device_type_model):
                continue
            child_re = rule._compiled_child_name_pattern
            if child_re is None or not child_re.fullmatch(item_name):
                continue
            bay_re = rule._compiled_bay_name_pattern
            if bay_re is None:
                continue
            mt = rule.carrier_module_type
            for bay_name, bay in empty_bays:
                if not bay_re.fullmatch(bay_name):
                    continue
                options.append(
                    {
                        "rule_id": rule.pk,
                        "module_type_id": mt.pk,
                        "module_type_name": str(mt),
                        "bay_id": bay.pk,
                        "bay_name": bay_name,
                    }
                )
        if options:
            row["carrier_install_options"] = options

    @staticmethod
    def _find_parent_container_name_static(item, index_map, foreign_indices):
        """
        Resolve the nearest ancestor container name by walking up the containment chain.

        Skips ancestors with an empty entPhysicalName and continues upward until a
        non-empty name is found or the chain is exhausted. When another device owns
        that ancestor, only a container names the bay; another class gives no name.

        Args:
            item (dict): The inventory item whose ancestors to inspect.
            index_map (dict): Inventory items keyed by physical index.
            foreign_indices (Container[int]): The indices that a device other than the row's target owns.

        Returns:
            str | None: The nearest non-empty ancestor name, or None if no name is found.

        """
        contained_in = item.get("entPhysicalContainedIn", 0)
        visited: set = set()
        while contained_in and contained_in in index_map and contained_in not in visited:
            visited.add(contained_in)
            parent = index_map[contained_in]
            name = (parent.get("entPhysicalName") or "").strip()
            if name:
                if contained_in in foreign_indices and parent.get("entPhysicalClass") != "container":
                    return None
                return name
            contained_in = parent.get("entPhysicalContainedIn", 0)
        return None

    @staticmethod
    def _build_bay_candidate_names(item, index_map, foreign_indices):
        """
        Build deduplicated candidate names for bay matching.

        Candidate order is stable: nearest parent container name first, then
        interface/item label variants.

        Args:
            item (dict): The inventory item to describe.
            index_map (dict): Inventory items keyed by physical index.
            foreign_indices (Container[int]): The indices that a device other than the row's target owns.

        Returns:
            list[str]: Candidate names in matching order.

        """
        parent_name = BaseModuleTableView._find_parent_container_name_static(item, index_map, foreign_indices)
        candidate_names = [parent_name] if parent_name else []
        for candidate in BaseModuleTableView._interface_name_candidates(item):
            if candidate not in candidate_names:
                candidate_names.append(candidate)
        return candidate_names

    @staticmethod
    def _normalized_bay_aliases(names, norm_rules_bay, manufacturer):
        """Return the module bay normalization of each of *names* that is new, in order: lookup aliases only."""
        from netbox_librenms_plugin.utils import apply_normalization_rules

        aliases = []
        for name in names:
            normalized = apply_normalization_rules(
                name, "module_bay", manufacturer=manufacturer, preloaded_rules=norm_rules_bay
            )
            if normalized != name and normalized not in names and normalized not in aliases:
                aliases.append(normalized)
        return aliases

    @staticmethod
    def decide_bay(
        item,
        index_map,
        scope,
        *,
        exact_mappings,
        regex_mappings,
        manufacturer,
        norm_rules_bay,
        foreign_indices,
        accepted_bay_types=frozenset(),
    ) -> BayDecision:
        """
        Decide the bay of an inventory row; the table, Install Branch, Install Selected and Mark built-in call it.

        Each method runs over the whole candidate list before the next method starts: exact mappings, then regex
        mappings, then a bay named like a candidate, then the position. A name that more than one bay of *scope*
        carries makes the row ambiguous, whatever bay types and FPCs the bays have. A locator that the row reports
        (``@ <fpc>/``; a normalized alias is no locator) only refuses a decided bay of another FPC, also a bay that
        the position decides. A mapping
        whose target names a bay of the scope decides: when that bay refuses the module, a later mapping may still
        place the row, but no name or position does. A bay that refuses the module is never chosen.

        Args:
            item (dict): The inventory item to place.
            index_map (dict): Inventory items keyed by physical index.
            scope (dict | ChainMap): The bays in scope keyed by name; a ChainMap keeps two bays of one name.
            exact_mappings (list): The exact ModuleBayMapping entries.
            regex_mappings (list): The regex ModuleBayMapping entries.
            manufacturer (Manufacturer | None): The manufacturer of the device whose bays are matched; its module bay
                rules apply, and inside each class tier its bay mappings apply before the global ones.
            norm_rules_bay (dict | None): Preloaded module bay normalization rules; None reads them per name.
            foreign_indices (Container[int]): The indices that a device other than the row's target owns.
            accepted_bay_types (frozenset): The module bay types the matched module type fits.

        Returns:
            BayDecision: The bay, or that the matched name is ambiguous, or neither.

        """
        phys_class = _normalize_librenms_text(item.get("entPhysicalClass"))
        reported = BaseModuleTableView._build_bay_candidate_names(item, index_map, foreign_indices)
        candidates = reported + BaseModuleTableView._normalized_bay_aliases(reported, norm_rules_bay, manufacturer)
        manufacturer_id = getattr(manufacturer, "pk", None)
        mapped = False

        def on_row_fpc(bay):
            # A reported locator only refuses a decided bay; it reads the FPC part only, so it never picks one of two.
            return all(BaseModuleTableView._fpc_slot_matches(name, bay) for name in reported)

        targets = [
            *BaseModuleTableView._exact_mapping_targets(candidates, phys_class, exact_mappings, manufacturer_id),
            *BaseModuleTableView._regex_mapping_targets(candidates, phys_class, regex_mappings, manufacturer_id),
        ]
        for _name, target in targets:
            bays = _bays_named(scope, target)
            if len(bays) > 1:
                return _SHARED_NAME
            if bays:
                if on_row_fpc(bays[0]) and module_bay_fits(bays[0], accepted_bay_types):
                    return BayDecision(bays[0])
                mapped = True
        if mapped:
            return _NO_BAY
        for name in candidates:
            bays = _bays_named(scope, name)
            if len(bays) > 1:
                return _SHARED_NAME
            if bays and on_row_fpc(bays[0]) and module_bay_fits(bays[0], accepted_bay_types):
                return BayDecision(bays[0])
        decision = BaseModuleTableView._decide_bay_by_position(
            item, index_map, scope, foreign_indices, accepted_bay_types
        )
        return _NO_BAY if decision.bay is not None and not on_row_fpc(decision.bay) else decision

    def _match_module_bay(self, item, index_map, module_bays, accepted_bay_types=frozenset()):
        """
        Return the bay decision of an inventory item with the view's preloaded mappings and rules.

        Args:
            item (dict): The inventory item to match.
            index_map (dict): Inventory items keyed by physical index.
            module_bays (dict | ChainMap): The bays in scope keyed by name.
            accepted_bay_types (frozenset): The module bay types the matched module type fits.

        Returns:
            BayDecision: The decision of :meth:`decide_bay`.

        """
        exact_mappings = getattr(self, "_exact_bay_mappings", None)
        regex_mappings = getattr(self, "_regex_bay_mappings", None)
        if exact_mappings is None or regex_mappings is None:
            from netbox_librenms_plugin.utils import load_bay_mappings

            exact_mappings, regex_mappings = load_bay_mappings()
        return BaseModuleTableView.decide_bay(
            item,
            index_map,
            module_bays,
            exact_mappings=exact_mappings,
            regex_mappings=regex_mappings,
            manufacturer=getattr(self, "_current_manufacturer", None),
            norm_rules_bay=getattr(self, "_norm_rules_bay", None),
            foreign_indices=getattr(self, "_current_foreign_indices", frozenset()),
            accepted_bay_types=accepted_bay_types,
        )

    @staticmethod
    def _fpc_slot_matches(candidate_name, bay):
        """
        Validate a matched bay against a positional FPC descriptor.

        Returns True if the descriptor has no FPC reference, or if the bay's parent
        module slot position matches the FPC number in the descriptor. Prevents
        orphaned top-level items (e.g. QSFP @ 1/1/1 when FPC1 is not installed)
        from incorrectly matching bays belonging to a different FPC's module.

        Args:
            candidate_name (str): The positional descriptor to validate.
            bay (ModuleBay): The regex-matched NetBox module bay.

        Returns:
            bool: True if the descriptor and bay slot are consistent.

        """
        match = re.search(r"@\s+(\d+)/", candidate_name)
        if not match:
            return True
        try:
            expected_fpc = int(match.group(1))
        except (ValueError, IndexError):
            return True
        module = getattr(bay, "module", None)
        if not module:
            return True
        parent_bay = getattr(module, "module_bay", None)
        if not parent_bay:
            return True
        # A Juniper bay position is "fpc/pic" and the descriptor names the FPC only, so read
        # the first component. Every component must be numeric: a leading digit alone also
        # starts "0/RP0", "0/FT0" and "2/x1", where it is a chassis index and not an FPC.
        parts = str(parent_bay.position).split("/")
        return all(part.isdigit() for part in parts) and int(parts[0]) == expected_fpc

    @staticmethod
    def _filter_mappings_by_manufacturer(mappings, manufacturer_id):
        """
        Order mappings by manufacturer scoping priority.

        Put device-manufacturer matches first, then vendor-agnostic (NULL) mappings.
        Skip mappings that are scoped to a different manufacturer.

        Args:
            mappings (list): The mappings to filter and order.
            manufacturer_id (int | None): The selected device manufacturer ID.

        Returns:
            list: Matching manufacturer-scoped mappings followed by global mappings.

        """
        scoped = []
        global_ = []
        for m in mappings:
            mfr = getattr(m, "manufacturer_id", None)
            if mfr is None:
                global_.append(m)
            elif manufacturer_id and mfr == manufacturer_id:
                scoped.append(m)
        return scoped + global_

    @staticmethod
    def _exact_mapping_targets(candidates, phys_class, exact_mappings, manufacturer_id):
        """
        Yield ``(candidate name, target bay name)`` for each exact ModuleBayMapping of a candidate, in lookup order.

        Class-scoped mappings come before classless ones, and within each tier manufacturer-matched mappings
        come before global ones; a mapping of another manufacturer is skipped.
        """
        scoped_mappings = BaseModuleTableView._filter_mappings_by_manufacturer(exact_mappings, manufacturer_id)
        for name in candidates:
            for entity_class in (phys_class, "") if phys_class else ("",):
                for mapping in scoped_mappings:
                    if mapping.librenms_name == name and mapping.librenms_class == entity_class:
                        yield name, mapping.netbox_bay_name

    @staticmethod
    def _regex_mapping_targets(candidates, phys_class, regex_mappings, manufacturer_id):
        """
        Yield ``(candidate name, expanded target bay name)`` for each regex ModuleBayMapping that fullmatches.

        Class-scoped mappings come before classless ones, and manufacturer-matched mappings before global ones.
        """
        scoped_mappings = BaseModuleTableView._filter_mappings_by_manufacturer(regex_mappings, manufacturer_id)
        if phys_class:
            ordered = [m for m in scoped_mappings if m.librenms_class == phys_class]
            ordered += [m for m in scoped_mappings if m.librenms_class == ""]
        else:
            ordered = [m for m in scoped_mappings if m.librenms_class == ""]
        for name in candidates:
            for mapping in ordered:
                # An exact mapping has no pattern.
                compiled = mapping._compiled_pattern
                if compiled is not None and (match := compiled.fullmatch(name)):
                    yield name, match.expand(mapping.netbox_bay_name)

    @staticmethod
    def _position_anchor(item, index_map, foreign_indices):
        """
        Find the ancestor that gives an item its slot position, and the container slot below it.

        Walk up through modelless containers to the nearest ancestor with a real hardware model.
        A modelless ancestor of another class (e.g. an IOS-XR class="module" with model="N/A"
        under a linecard) is scaffolding, not a bay position, so the walk gives no anchor there.
        When another device owns the anchor, only a container gives the position.

        Args:
            item (dict): The inventory item to place.
            index_map (dict): Inventory items keyed by physical index.
            foreign_indices (Container[int]): The indices that a device other than the row's target owns.

        Returns:
            tuple[int, int] | None: The anchor index and the container slot index, or None.

        """
        current_idx = item.get("entPhysicalContainedIn", 0)
        container_idx = None
        visited = set()
        while current_idx and current_idx in index_map and current_idx not in visited:
            visited.add(current_idx)
            ancestor = index_map[current_idx]
            model = _normalize_librenms_text(ancestor.get("entPhysicalModelName")).lower()
            is_container = ancestor.get("entPhysicalClass") == "container"
            if model and model not in GENERIC_CONTAINER_MODELS:
                if not container_idx or (current_idx in foreign_indices and not is_container):
                    return None
                return current_idx, container_idx
            if not is_container:
                return None
            container_idx = current_idx
            current_idx = ancestor.get("entPhysicalContainedIn", 0)
        return None

    @staticmethod
    def _decide_bay_by_position(item, index_map, scope, foreign_indices, accepted_bay_types=frozenset()):
        """
        Decide the bay by the item's positional order among container siblings.

        When an item is inside a container (no model), find the nearest ancestor
        with a real hardware model, count which container slot the item occupies,
        and match to the bay by number (e.g., SFP 1, SFP 2).

        Args:
            item (dict): The inventory item to match.
            index_map (dict): Inventory items keyed by physical index.
            scope (dict | ChainMap): The bays in scope keyed by name.
            foreign_indices (Container[int]): The indices that a device other than the row's target owns.
            accepted_bay_types (frozenset): The module bay types the matched module type fits.

        Returns:
            BayDecision: The position-matched bay, or that more than one bay matches, or neither.

        """
        anchor = BaseModuleTableView._position_anchor(item, index_map, foreign_indices)
        if anchor is None:
            return _NO_BAY
        parent_with_model_idx, container_idx = anchor

        # Determine position: count siblings under the parent, filtering out
        # non-hardware items (sensors, LEDs) that would shift the bay index.
        # Every row below the parent counts, also one without a valid index of its own.
        siblings = sorted(
            [
                i
                for i in index_map.children.get(parent_with_model_idx, [])
                if _normalize_librenms_text(i.get("entPhysicalClass")) not in _POSITION_UNCOUNTED_CLASSES
            ],
            key=lambda x: entity_number(x.get("entPhysicalParentRelPos")) or 0,
        )
        slot_num = None
        for i, sib in enumerate(siblings):
            if entity_index(sib.get("entPhysicalIndex")) == container_idx:
                slot_num = i + 1
                break

        if slot_num is None:
            return _NO_BAY

        # Pick patterns appropriate for the item's hardware class.  Without this,
        # a fan or power-supply lands in a module/line-card "Slot N" bay because
        # `Slot N` is in every chassis device — silently mis-installing the wrong
        # hardware class.  When NetBox lacks bays named for the item's class
        # (e.g. no "Fan Tray N" / "PSU N" defined on the device type), we
        # surface "No Bay" and let the user fix the model rather than guess.
        phys_class = _normalize_librenms_text(item.get("entPhysicalClass")).lower()
        if phys_class in _CLASS_BAY_PREFIXES:
            patterns = [f"{prefix}{slot_num}" for prefix in _CLASS_BAY_PREFIXES[phys_class]]
        elif phys_class in {"module", "port", "iomodule", "cpmmodule", "mdamodule", "fabricmodule", "xiomodule"}:
            patterns = [f"SFP {slot_num}", f"Slot {slot_num}", f"Bay {slot_num}", f"Port {slot_num}"]
        else:
            return _NO_BAY

        decision = BaseModuleTableView._decide_bay_by_names(
            patterns, scope, accepted_bay_types
        ) or BaseModuleTableView._decide_bay_by_position_value(scope, slot_num, phys_class, accepted_bay_types)
        if decision is None and phys_class == "port":
            # Final fallback for interface-like children: infer bay index from labels such as Te1/1/1.
            decision = BaseModuleTableView._decide_bay_by_interface_label(item, scope, accepted_bay_types)
        return decision or _NO_BAY

    @staticmethod
    def _decide_bay_by_position_value(scope, slot_num, phys_class, accepted_bay_types):
        """Decide the bay by its NetBox ``position`` field when the name is inconsistent; None when no bay matches."""
        if not isinstance(slot_num, int) or slot_num < 1:
            return None

        expected_positions = {str(slot_num)}
        if slot_num <= 26:
            expected_positions.add(chr(ord("A") + slot_num - 1))

        maps = scope.maps if hasattr(scope, "maps") else [scope]
        matches = []
        seen = set()
        for scope_map in maps:
            for bay in scope_map.values():
                marker = id(bay)
                if marker in seen:
                    continue
                seen.add(marker)

                position = str(getattr(bay, "position", "") or "").strip().upper()
                if position not in expected_positions:
                    continue
                type_fit = module_bay_type_fit(bay, accepted_bay_types)
                # Shared bay types decide. Without them, a bay named for another hardware class only shares the number.
                if type_fit or (type_fit is None and _reserved_bay_class(bay.name) in (None, phys_class)):
                    matches.append(bay)

        if len(matches) > 1:
            return _SHARED_POSITION
        return BayDecision(matches[0]) if matches else None

    def _row_serial_context(self, manufacturer=None) -> SerialContext:
        """
        Return the serial context of the device the row actually targets: a Module uses its device's manufacturer.

        A virtual-chassis row can resolve to a member whose manufacturer differs from the page
        device's, and serial rules are manufacturer-scoped, so the target's manufacturer decides.
        """
        target_manufacturer = getattr(self, "_current_manufacturer", None) or manufacturer
        return self._serial_rules.context(getattr(target_manufacturer, "pk", None))

    def _build_row(  # noqa: C901
        self,
        item,
        index_map,
        module_bays,
        module_types,
        depth=0,
        manufacturer=None,
        sibling_counts=None,
        scope_uninstalled=False,
        scope_preserved=False,
        scope_empty_installed_bays=False,
        scope_ambiguous=False,
        scope_holder_other=False,
    ):
        """
        Build a single table row from a LibreNMS inventory item.

        ``scope_uninstalled`` (caller-provided) indicates the empty bay scope
        is empty because some ancestor's bay matched but has no installed
        module. The user can fix the row by installing the ancestor first
        (which materialises the bay templates) rather than by editing the
        device/module-type templates.

        ``scope_preserved`` indicates the scope was inherited from an
        ancestor that didn't match a bay (so the bays in scope don't
        accurately reflect the item's nesting level).  Used to suppress
        misleading mapping suggestions that would land deeply-nested
        items in chassis-level bays.

        ``scope_empty_installed_bays`` indicates the empty scope is because
        the nearest installed module ancestor's type has no bay templates
        defined.  Propagates through intermediate unmatched containers so
        deeply-nested items (e.g. SFPs nested under a transceiver carrier)
        still show "No Bay on Parent" rather than plain "No Bay".

        Args:
            item (dict): The LibreNMS inventory item to render.
            index_map (dict): Inventory items keyed by physical index.
            module_bays (dict): Available NetBox module bays keyed by name.
            module_types (dict): Available NetBox module types keyed for matching.
            depth (int): The row's depth in the inventory hierarchy.
            manufacturer (Manufacturer | None): The selected device manufacturer.
            sibling_counts (dict | None): Sibling bay counts used for name-conflict checks.
            scope_uninstalled (bool): Whether an ancestor matched an empty module bay.
            scope_preserved (bool): Whether the bay scope came from an unmatched ancestor.
            scope_empty_installed_bays (bool): Whether the installed parent type has
                no bay templates.
            scope_ambiguous (bool): Whether the scope is empty because an ancestor row's bay is ambiguous.
            scope_holder_other (bool): Whether the scope's bays are in a module that is not its parent row's module.

        Returns:
            dict: The table row for the inventory item.

        """
        from netbox_librenms_plugin.utils import (
            has_nested_name_conflict,
            module_type_lookup_candidates,
            resolve_module_type,
        )

        model_name = _normalize_librenms_text(item.get("entPhysicalModelName"))
        # The row shows the LibreNMS text; serial_identity compares it under the target's rules.
        serial = display(item.get("entPhysicalSerialNum"))
        serial_context = self._row_serial_context(manufacturer)
        phys_class = _normalize_librenms_text(item.get("entPhysicalClass"))
        name = item.get("entPhysicalName", "") or "-"
        description = _normalize_librenms_text(item.get("entPhysicalDescr"))
        # An include rule can name its rows by entPhysicalDescr: a Juniper MX304 names both
        # Routing Engines "JNP304-RE-S", and the description holds the label that separates them.
        if item.get(_PREFER_DESCRIPTION):
            name = description or name
        parent_report = {
            field: item[key]
            for field, key in (("dangling_parent", DANGLING_PARENT_KEY), ("reported_parent", REPORTED_PARENT_KEY))
            if key in item
        }

        # OOB-controller modules come from a *separate* device. Comparing them against this
        # host's bays/types/installed modules is meaningless, and the host matching below could
        # render an OOB row as "Matched"/"Installed" whenever labels happened to line up — a
        # false-positive comparison. Short-circuit *before* any host bay/type/status resolution
        # (and before the integrated-child check below — an OOB controller can itself expose
        # integrated-child duplicates, which would otherwise steal the row into the "Integrated"
        # path and drop its OOB status). Emit a read-only informational row with neutral
        # bay/type/status. (A late post-match scrub can't undo a status the matching computed.)
        if item.get("_source") == OOB_INVENTORY_SOURCE:
            return {
                "name": name,
                "model": model_name or "-",
                "serial": serial or "-",
                "description": description,
                "item_class": phys_class,
                "module_bay": "-",
                "module_type": "-",
                "status": "OOB",
                "can_install": False,
                "module_bay_id": None,
                "module_type_id": None,
                "depth": depth,
                "ent_physical_index": item.get("entPhysicalIndex"),
                "has_installable_children": False,
                "librenms_port_id": item.get("_librenms_port_id"),
                "librenms_ifname": item.get("_librenms_ifname"),
                "librenms_ifdescr": item.get("_librenms_ifdescr"),
                "interface_name_hint": item.get("_librenms_ifname") or item.get("_librenms_ifdescr"),
                "_source": OOB_INVENTORY_SOURCE,
                **parent_report,
            }

        # Detect "integrated child" SNMP duplicates (e.g. Nokia XIOM with a
        # fixed integrated MDA exposed as two ENTITY-MIB rows sharing the
        # same serial+model).  The child row is informational only — it has
        # no separate bay/type to match — so render it muted with no
        # actions and no warnings.
        integrating_ancestor = self._find_integrating_ancestor(item, index_map, serial_context)
        if integrating_ancestor is not None:
            ancestor_name = (integrating_ancestor.get("entPhysicalName") or "").strip() or "parent module"
            return {
                "name": name,
                "model": model_name or "-",
                "serial": serial or "-",
                "description": description,
                "item_class": phys_class,
                "module_bay": "-",
                "module_type": "-",
                "status": "Integrated",
                "can_install": False,
                "module_bay_id": None,
                "module_type_id": None,
                "depth": depth,
                "ent_physical_index": item.get("entPhysicalIndex"),
                "has_installable_children": False,
                "integrated_in_name": ancestor_name,
                "integrated_in_index": integrating_ancestor.get("entPhysicalIndex"),
                "_source": item.get("_source", MAIN_INVENTORY_SOURCE),
                **parent_report,
            }

        # Match to NetBox module type (direct lookup, normalization fallback, then Generic fallback).
        # Type mappings are manufacturer-scoped, so a virtual-chassis row resolves against the
        # member it targets rather than the page device.
        row_manufacturer = getattr(self, "_current_manufacturer", None) or manufacturer
        norm_rules_type = getattr(self, "_norm_rules_type", None)
        matched_type = resolve_module_type(
            model_name,
            module_types,
            manufacturer=row_manufacturer,
            norm_rules=norm_rules_type,
            fallback_names=module_type_lookup_candidates(item),
        )

        # The type comes first because a guessed bay must fit it.
        decision = self._match_module_bay(item, index_map, module_bays, self._accepted_bay_types(matched_type))
        matched_bay = decision.bay

        # Determine status; override to "Name Conflict" when the matched module
        # type uses {module} in interface templates and has sibling bays (which
        # would produce duplicate interface names on install).
        status = "Ambiguous Bay" if decision.ambiguous else self._determine_status(matched_bay, matched_type, serial)
        name_conflict_reason = ""
        if matched_type and matched_bay:
            name_conflict_reason = has_nested_name_conflict(matched_type, matched_bay, sibling_counts)
            if name_conflict_reason:
                status = "Name Conflict"

        row = {
            "name": name,
            "model": model_name or "-",
            "serial": serial or "-",
            "description": description,
            "item_class": phys_class,
            "module_bay": matched_bay.name if matched_bay else "-",
            "module_type": matched_type.model if matched_type else "-",
            "status": status,
            "can_install": False,
            "module_bay_id": matched_bay.pk if matched_bay else None,
            # The decided bay itself: a later step never looks a bay up again by its name.
            "_module_bay": matched_bay,
            # The bay is in a module that is not the parent row's module, so no write acts on it.
            "_holder_other": bool(scope_holder_other and matched_bay),
            "module_type_id": matched_type.pk if matched_type else None,
            "depth": depth,
            "ent_physical_index": item.get("entPhysicalIndex"),
            "has_installable_children": False,
            "librenms_port_id": item.get("_librenms_port_id"),
            "librenms_ifname": item.get("_librenms_ifname"),
            "librenms_ifdescr": item.get("_librenms_ifdescr"),
            "interface_name_hint": item.get("_librenms_ifname") or item.get("_librenms_ifdescr"),
            "_source": item.get("_source", MAIN_INVENTORY_SOURCE),
            # The serial rules of the row's target, for the identity checks after the rows are built.
            "_serial_context": serial_context,
            **parent_report,
        }
        if name_conflict_reason:
            row["name_conflict_reason"] = name_conflict_reason

        # Surface NetBox-model gaps that produced No Bay / No Type so the user
        # can fix the model rather than wonder why nothing matched.
        if status == "Ambiguous Bay":
            row["model_warning"] = (
                AMBIGUOUS_BAY_POSITION_WARNING if decision.shared == "position" else AMBIGUOUS_BAY_NAME_WARNING
            )
        elif status == "No Bay" and scope_ambiguous:
            # No fix of this row helps while the row above it has no single bay.
            row["no_bay_reason"] = "ambiguous_parent"
            row["model_warning"] = AMBIGUOUS_PARENT_WARNING
        elif status == "No Bay":
            candidates = self._build_bay_candidate_names(
                item, index_map, getattr(self, "_current_foreign_indices", frozenset())
            )
            row["mapping_source_name"] = name if name in candidates else next(iter(candidates), "")
            bay_shown = self._bay_shown(module_bays)
            suggestion = self._suggest_bay_mapping(
                item,
                module_bays,
                scope_preserved=scope_preserved,
                accepted_bay_types=self._accepted_bay_types(matched_type),
                bay_shown=bay_shown,
            )
            holder_hint = None
            if suggestion is None:
                holder_hint = self._build_holder_install_hint(
                    item,
                    phys_class,
                    getattr(self, "_current_hint_bays", None),
                    scope_uninstalled=scope_uninstalled,
                    scope_empty_installed_bays=scope_empty_installed_bays,
                )
            row["model_warning"] = self._build_no_bay_warning(
                item,
                module_bays,
                suggestion,
                scope_uninstalled=scope_uninstalled,
                scope_empty_installed_bays=scope_empty_installed_bays,
                holder_hint=holder_hint,
            )
            if suggestion:
                # Pre-fill manufacturer from current device so the new mapping
                # is auto-scoped to the vendor (the user can clear it in the
                # form to make it global).
                if mfr_id := self._shown_manufacturer_pk(getattr(self, "_current_manufacturer", None)):
                    suggestion["manufacturer"] = mfr_id
                row["model_suggestion"] = suggestion
            if holder_hint:
                row["holder_hint_present"] = True
                row["carrier_rule_manufacturer"] = self._shown_manufacturer_pk(
                    getattr(self, "_current_manufacturer", None)
                )
            # Tag the root cause so the table can render a more specific status
            # badge: installed parent module has no bay templates at all.
            if scope_empty_installed_bays and not scope_uninstalled:
                phys_class_lc = (phys_class or "").strip().lower()
                if phys_class_lc == "port":
                    row["no_bay_reason"] = "interface_child"
                else:
                    row["no_bay_reason"] = "empty_parent_bays"
        elif status == "No Type":
            ambiguities = getattr(self, "_module_type_ambiguities", None)
            ambiguity_candidates = self._find_ambiguity_candidates(
                model_name, ambiguities, manufacturer=row_manufacturer, norm_rules=norm_rules_type
            )
            self._row_display.prefetch(
                type_ids=[mt.pk for mt in ambiguity_candidates],
                manufacturer_ids=[mt.manufacturer_id for mt in ambiguity_candidates],
            )
            row["model_warning"] = self._build_no_type_warning(
                item,
                ambiguity_candidates=ambiguity_candidates,
                type_shown=lambda mt: self._row_display.shows("type", mt.pk),
                maker_shown=lambda mt: self._row_display.shows("manufacturer", mt.manufacturer_id),
            )
            # Don't offer "Add Module Type" or auto-mapping when the user
            # already has too many; they must disambiguate first.
            if not ambiguity_candidates:
                type_suggestion = self._suggest_type_mapping(item, matched_bay)
                if type_suggestion:
                    # Pre-fill manufacturer from current device so the new
                    # mapping is auto-scoped to the vendor (the user can clear
                    # it in the form to make it global).
                    if mfr_id := self._shown_manufacturer_pk(getattr(self, "_current_manufacturer", None)):
                        type_suggestion["manufacturer"] = mfr_id
                    row["type_suggestion"] = type_suggestion
                module_type_create = self._suggest_module_type_create(
                    item, manufacturer if self._shown_manufacturer_pk(manufacturer) else None
                )
                if module_type_create:
                    row["module_type_create"] = module_type_create

        # Add URLs for matched objects
        if matched_bay:
            row["module_bay_url"] = matched_bay.get_absolute_url()
            # Check if a module is already installed in this bay
            if hasattr(matched_bay, "installed_module") and matched_bay.installed_module:
                installed = matched_bay.installed_module
                row["installed_module"] = installed
                row["installed_module_id"] = installed.pk
                row["_own_module"] = is_row_module(installed, getattr(matched_type, "pk", None), serial, serial_context)
                self._apply_installed_status(row, installed, matched_type, serial, serial_context)
                # Replace, Move and Update Serial of the comparison dialog all refuse a bay of another module.
                if row["_holder_other"]:
                    row["can_replace"] = False
                if row.get("status") != "Type Mismatch":
                    interface_type_mismatches = self._find_module_interface_type_mismatches(installed)
                    if interface_type_mismatches:
                        row["interface_type_mismatch_count"] = len(interface_type_mismatches)
                        row["interface_type_mismatch_names"] = [
                            interface.name for interface in interface_type_mismatches[:10]
                        ]
                if row["_own_module"]:
                    adoptable_interface_count = self._count_adoptable_template_interfaces(installed)
                    if adoptable_interface_count:
                        row["can_update_interface_binding"] = True
                        row["adoptable_interface_count"] = adoptable_interface_count
            elif matched_type:
                # Bay exists, type matched, no module installed → can install
                row["can_install"] = True

        unlinked_optic_refusal = _unlinked_optic_refusal(item, serial, serial_context)
        # A type or a free bay can come after the render, so such a row is never selectable.
        row["unlinked_optic"] = bool(unlinked_optic_refusal)
        from dcim.models import Module

        # An install creates the module with the LibreNMS serial, and the writer refuses one that does not fit.
        creates = matched_type and not row.get("installed_module_id")
        # The type scope and the holder on the device are read for every row at once, after the rows are built.
        row["_install"] = {
            "never_installable": "",
            "unlinked_optic": bool(unlinked_optic_refusal),
            "occupant_other": bool(row.get("installed_module_id")) and not row["_own_module"],
            # An occupied bay binds the row's own module only; a new module needs the parent row's module as holder.
            "holder_other": row["_holder_other"] and not row.get("installed_module_id"),
            "fit_refusal": stored_form_refusal(serial, Module) if creates else "",
            "serial": display(serial),
        }
        row["can_install"] = row["can_install"] and not install_refusal(
            **row["_install"], type_usable=True, bay_found=True, held=False
        )
        if creates:
            row["serial_fit_refusal"] = row["_install"]["fit_refusal"] or unlinked_optic_refusal
        elif unlinked_optic_refusal:
            # A Replace or an interface adoption writes to the occupant, so it refuses as the install does.
            row["serial_fit_refusal"] = unlinked_optic_refusal
            row["can_replace"] = False
            row["can_update_interface_binding"] = False

        if matched_type:
            row["module_type_url"] = matched_type.get_absolute_url()

        # Re-apply "Name Conflict" last — _apply_installed_status may have
        # overwritten it with "Installed" / "Serial Mismatch" / "Type Mismatch".
        if name_conflict_reason:
            row["status"] = "Name Conflict"

        # Note: OOB-controller rows never reach here — they short-circuit to a neutral
        # read-only row before any host bay/type/status matching (see the _source == "oob"
        # block above), so no host-side action flags or model-editing payloads are ever set.

        return row

    @staticmethod
    def _apply_installed_status(row, installed, matched_type, serial, serial_context):
        """Set status and action flags when a module is already installed."""
        if matched_type is not None and installed.module_type_id != matched_type.pk:
            row["status"] = "Type Mismatch"
            row["can_replace"] = True
        elif matched_type is not None:
            from dcim.models import Module

            update_serial = False
            # A LibreNMS serial without a hardware identity never contradicts the stored one.
            if is_identity(serial, serial_context) and (
                compare(installed.serial, serial, serial_context) is not Comparison.SAME
            ):
                row["status"] = "Serial Mismatch"
                update_serial = True
                row["can_replace"] = True
            else:
                row["status"] = "Installed"
                # A legacy stored form names the same hardware; the update action writes the LibreNMS text.
                if stored_form_differs(installed.serial, serial, serial_context):
                    row["serial_stored_form_differs"] = True
                    update_serial = True
            fit_refusal = assignment_fit_refusal(serial, Module, serial_context)
            if update_serial:
                # The writer refuses a serial that does not fit the field, so the row shows why instead of the action.
                row["serial_fit_refusal"] = fit_refusal
            # The holder on the device is read for every row at once, after the rows are built.
            # The table flag gives the control only to a user who holds the update's permissions.
            row["_serial_update"] = {
                "permission_refusal": "",
                "serial": display(serial),
                "type_matches": True,
                "holder_other": row["_holder_other"],
                "incoming_identity": is_identity(serial, serial_context),
                "fit_refusal": fit_refusal,
                "changes": update_serial,
            }
            row["can_update_serial"] = not module_serial_refusal(**row["_serial_update"], held=False)
        else:
            row["status"] = "No Type"

    def _determine_status(self, matched_bay, matched_type, serial):
        """Determine the sync status for an inventory item."""
        if matched_bay and matched_type:
            return "Matched"
        if not matched_bay:
            return "No Bay"
        if not matched_type:
            return "No Type"
        return "Unmatched"

    @staticmethod
    def _derive_bay_template_suggestion(item):
        """
        Derive an Add Bay Template suggestion from a LibreNMS inventory item.

        - ``name``: the LibreNMS item name as-is (the user can edit before
          submit).  Falls back to a class-derived placeholder when the name
          is empty.
        - ``position``: the trailing digit/letter token of the name when
          present (e.g. "Slot 1" -> "1", "CMA-A" -> "A").
        - ``label``: the LibreNMS description (entPhysicalDescr) trimmed,
          which is usually a richer human-readable label than the bay name.

        Args:
            item (dict): The LibreNMS inventory item to describe.

        Returns:
            dict: Suggested values with ``name``, ``position``, and ``label`` keys.

        """
        raw_name = (item.get("entPhysicalName") or "").strip()
        descr = _normalize_librenms_text(item.get("entPhysicalDescr"))
        phys_class = _normalize_librenms_text(item.get("entPhysicalClass")).lower()

        position = ""
        if raw_name:
            m = re.search(r"(\d+|[A-Za-z]+)$", raw_name)
            if m:
                position = m.group(0)

        if not raw_name:
            class_placeholders = {
                "fan": "Fan Tray 1",
                "powersupply": "Power Supply 1",
                "port": "Port 1",
            }
            raw_name = class_placeholders.get(phys_class, "Slot 1")
            position = re.search(r"\d+$", raw_name).group(0)

        return {
            "name": raw_name,
            "position": position,
            "label": descr,
            # Original LibreNMS values — passed through to the Add Bay Template
            # modal so it can offer to also create a matching ModuleBayMapping
            # when the user picks a NetBox bay name that differs from the
            # LibreNMS one (case differences, vendor naming, etc.).  Bay
            # matching is exact + case-sensitive dict lookup, so without a
            # mapping the row would still show "No Bay" after the bay is added.
            "librenms_name": (item.get("entPhysicalName") or "").strip(),
            "librenms_class": _normalize_librenms_text(item.get("entPhysicalClass")),
        }

    @staticmethod
    def _build_no_bay_warning(
        item,
        module_bays,
        suggestion=None,
        scope_uninstalled=False,
        scope_empty_installed_bays=False,
        holder_hint=None,
    ):
        """
        Explain the missing NetBox model data when bay matching produces "No Bay".

        Distinguishes:
          - empty scope due to an uninstalled ancestor -> install the ancestor
            module first (its bay templates will then be available)
          - empty scope due to no bay templates -> add bay templates to the
            parent module/device type
          - non-empty scope, hardware-class mismatch (fan / powerSupply) ->
            add the appropriate class bay templates
          - non-empty scope, generic module/port -> add Slot/SFP/Bay/Port
            templates or a ModuleBayMapping

        When a `suggestion` dict is provided (from `_suggest_bay_mapping`),
        appends the proposed regex/target so the user sees a concrete fix
        alongside the diagnosis.

        Args:
            item (dict): The unmatched LibreNMS inventory item.
            module_bays (dict): The module bays available in the current scope.
            suggestion (dict | None): An optional proposed ModuleBayMapping.
            scope_uninstalled (bool): Whether an ancestor matched an empty module bay.
            scope_empty_installed_bays (bool): Whether the installed parent type has
                no bay templates.
            holder_hint (str | None): An optional holder or carrier installation hint.

        Returns:
            str: The warning that describes how to resolve the missing bay.

        """
        phys_class = _normalize_librenms_text(item.get("entPhysicalClass")).lower()
        class_hints = {
            "fan": "Fan Tray N or Fan N",
            "powersupply": "Power Supply N, PSU N, or PEM N",
        }
        module_classes = {"module", "port", "iomodule", "cpmmodule", "mdamodule", "fabricmodule", "xiomodule"}

        if phys_class in class_hints:
            class_part = f"No bay defined for class={phys_class}; add {class_hints[phys_class]} bay templates"
        elif phys_class == "port":
            class_part = "No matching bay in NetBox. Create a matching bay such as Slot N, SFP N, Bay N, or Port N"
        elif phys_class in module_classes:
            class_part = "No matching bay in NetBox. Create a matching bay such as Slot N, SFP N, Bay N, or Port N"
        else:
            class_part = "No matching bay; verify NetBox bay templates"

        if not module_bays:
            if scope_uninstalled:
                base = (
                    "An ancestor module bay matched but has no module installed in NetBox; "
                    "install the parent module first so its bay templates become available, "
                    "then refresh this tab."
                )
            elif scope_empty_installed_bays and phys_class == "port":
                base = (
                    "Parent module is installed, but the matching child bay is missing in NetBox. "
                    "Create that child bay, or add the bay template on the parent module type "
                    "(for example SFP N, Slot N, Bay N, or Port N), then refresh this tab. "
                    "If the LibreNMS interface label differs from the NetBox bay name, add a ModuleBayMapping."
                )
            else:
                base = (
                    f"Parent module type has no bay templates defined in NetBox. {class_part} "
                    "to the parent module/device type, or add a ModuleBayMapping."
                )
        else:
            base = (
                f"{class_part} on the NetBox device or parent module type. If the names differ, add a ModuleBayMapping."
            )

        if suggestion:
            base += (
                f" Suggested mapping: librenms_name='{suggestion['librenms_name']}' "
                f"(regex), librenms_class='{suggestion.get('librenms_class') or ''}', "
                f"netbox_bay_name='{suggestion['netbox_bay_name']}' "
                f"— would map '{suggestion['example_item']}' to '{suggestion['example_bay']}' "
                "and any sibling with the same trailing-number pattern."
            )
        if holder_hint:
            base += f" {holder_hint}"
        return base

    @staticmethod
    def _build_holder_install_hint(
        item, phys_class, device_bays, scope_uninstalled=False, scope_empty_installed_bays=False
    ):
        """
        Vendor-agnostic hint that surfaces the "missing holder/carrier module" pattern.

        Some chassis (e.g. Nokia 7750 SR-s with CMA controller carriers, mezzanine
        carriers, line-card cassettes) expose a holder module bay at the chassis
        level. Until the holder ModuleType is installed in that bay, NetBox does
        not expose the holder's nested child bays. LibreNMS-reported children
        (CPMs, MDAs, mezzanines) appear with no matching bay.

        Triggers only when:
          * the unmatched item is a module-class component (not fan/PSU);
          * we are not already showing a more specific hint
            (scope_uninstalled / scope_empty_installed_bays);
          * the device has at least one EMPTY device-level bay.

        The hint is informational only. It lists the empty bay names so the
        user can recognise the pattern and install the appropriate holder
        ModuleType themselves. Doing so will expose nested child bays which
        will then match LibreNMS-reported children automatically.

        Args:
            item (dict): The unmatched LibreNMS inventory item.
            phys_class (str): The item's physical class.
            device_bays (dict | None): Device-level module bays keyed by name.
            scope_uninstalled (bool): Whether an ancestor matched an empty module bay.
            scope_empty_installed_bays (bool): Whether the installed parent type has
                no bay templates.

        Returns:
            str | None: The holder installation hint, or None when the pattern does not apply.

        """
        if scope_uninstalled or scope_empty_installed_bays:
            return None
        # Only items that could plausibly be a "card inside a carrier" — i.e.
        # named module-class items at the top of the SNMP tree. Excludes plain
        # 'port' (transceivers, where the right fix is line-card bay templates,
        # not a chassis-level carrier) and items whose name encodes a path
        # like '1/1/c1' (clearly nested, not a top-level holder child).
        holder_child_classes = {
            "module",
            "iomodule",
            "cpmmodule",
            "mdamodule",
            "fabricmodule",
            "xiomodule",
            "container",
        }
        if (phys_class or "").strip().lower() not in holder_child_classes:
            return None
        item_name = (item.get("entPhysicalName") or "").strip() if item else ""
        if "/" in item_name:
            return None
        if not device_bays:
            return None
        empty_names = sorted(name for name, _bay in _empty_lone_bays(device_bays))
        if not empty_names:
            return None
        # Cap the listed names to keep the message readable on wide chassis.
        shown = empty_names[:5]
        more = "" if len(empty_names) <= 5 else f" (+{len(empty_names) - 5} more)"
        names_text = ", ".join(f"'{n}'" for n in shown) + more
        return (
            f"Tip: device has empty bay(s) [{names_text}]. "
            "Some chassis require a holder/carrier module (e.g. controller-card "
            "carrier, mezzanine carrier, line-card cassette) to be installed in "
            "such a bay before nested child bays become available — install the "
            "appropriate ModuleType if applicable, then refresh."
        )

    @staticmethod
    def _suggest_bay_mapping(item, module_bays, scope_preserved=False, accepted_bay_types=frozenset(), *, bay_shown):
        r"""
        Suggest a ModuleBayMapping that would resolve a No Bay row.

        Heuristic: when the item's name ends with a number and a bay in scope
        ends with the same number, propose a regex that captures the trailing
        number and maps it to the corresponding bay.  Example: item "0/0" with
        bay "Slot 0" in scope yields ``^0/(\\d+)$`` -> ``Slot \\1``, which
        generalises to all sibling slots without needing one mapping per slot.

        Suppressed in two cases to avoid wrong suggestions:

        * **scope_preserved=True**: the bay scope was inherited from a
          higher ancestor that didn't match a bay, so the item is at a
          deeper hierarchical level than ``module_bays`` represents.
          Suggesting "0/0/0 -> Slot 0" when "Slot 0" is actually a chassis
          line-card bay would invite installing a transceiver into a
          line-card slot.

        * **Class-bay mismatch**: the item's hardware class disagrees with
          every bay in scope.  A fan only proposes mappings to Fan/Fan
          Tray/FT named bays; a power supply only to Power Supply / PSU /
          PEM / PM bays.  Module/port classes accept Slot/SFP/Bay/Port.

        A bay that ``bay_shown`` refuses still counts for the uniqueness check, but the
        suggestion never names it.

        Returns a dict with the suggested mapping fields, or None when no
        plausible mapping can be derived.
        """
        if scope_preserved:
            return None
        item_name = (item.get("entPhysicalName") or "").strip()
        if not item_name or not module_bays:
            return None
        # A mapping targets only a name that one bay of the scope carries and whose bay fits the module, as decide_bay.
        unique_names = [
            name
            for name in module_bays
            if len(bays := _bays_named(module_bays, name)) == 1
            and module_bay_fits(bays[0], accepted_bay_types)
            and bay_shown(bays[0])
        ]

        # Match either trailing digits (e.g. "Slot 1", "0/0") or a trailing
        # alphabetic token (e.g. "Slot A", "CMA-A") so chassis that label
        # carrier-card slots with letters get a mapping suggestion too.
        m = re.search(r"(\d+|[A-Za-z]+)$", item_name)
        if not m:
            return None
        item_trail = m.group(0)
        item_prefix = item_name[: m.start()]
        trail_is_digits = item_trail.isdigit()
        item_class = _normalize_librenms_text(item.get("entPhysicalClass"))
        # Description-based fallback: when the item description encodes a
        # class+slot hint like "MIC: ... @ 0/0/*" (Juniper), try mapping to a
        # bay named "<CLASS> <slot>" even when the LibreNMS name is just a
        # model number with no positional info. Runs before the class filter
        # so 'container' MICs/PICs/etc. still get a suggestion.
        descr_suggestion = BaseModuleTableView._suggest_bay_mapping_from_descr(
            item, unique_names, item_name, item_class
        )

        # Filter bays by hardware class so transceivers don't propose chassis
        # line-card bays as targets, fans don't propose Slot N, etc.
        class_keywords = {
            "fan": ("fan", "ft"),
            "powersupply": ("psu", "power supply", "pem", "pm"),
        }
        module_classes = {"module", "port", "iomodule", "cpmmodule", "mdamodule", "fabricmodule", "xiomodule"}
        phys_class = item_class.lower()
        if phys_class in class_keywords:
            keywords = class_keywords[phys_class]
            candidate_names = [n for n in unique_names if any(k in n.lower() for k in keywords)]
        elif phys_class in module_classes:
            candidate_names = unique_names
        else:
            return descr_suggestion

        # Tighten matching for module-class items with an alphabetic prefix
        # (e.g. "Sfm 1", "Card 1"): require the candidate bay's alphabetic
        # prefix tokens to share at least one token with the item's prefix,
        # otherwise we end up suggesting "Sfm 1" -> "Card 1" just because both
        # end in "1". Items with no alphabetic prefix (e.g. "0/0", "1/1/1")
        # keep the previous numeric-only behaviour. Skipped for fan/powerSupply
        # because class_keywords already curates the candidate set for those.
        # Also skipped for trailing-letter items where the trail itself ("A",
        # "B") is the discriminator and prefix tokens (e.g. "Slot" vs "CPM")
        # frequently disagree across vendor naming conventions.
        require_token_overlap = phys_class in module_classes and trail_is_digits
        item_alpha_tokens = {t.lower() for t in re.findall(r"[A-Za-z]+", item_prefix)}

        candidate_bay = None
        bay_prefix = None

        def _bay_compatible(bay_name: str) -> bool:
            if not require_token_overlap or not item_alpha_tokens:
                return True
            bay_alpha_tokens = {t.lower() for t in re.findall(r"[A-Za-z]+", bay_name)}
            return bool(item_alpha_tokens & bay_alpha_tokens)

        trail_pattern = r"\d+$" if trail_is_digits else r"[A-Za-z]+$"
        for bay_name in candidate_names:
            bm = re.search(trail_pattern, bay_name)
            if bm and bm.group(0) == item_trail and _bay_compatible(bay_name):
                candidate_bay = bay_name
                bay_prefix = bay_name[: bm.start()]
                break

        if candidate_bay is None:
            if descr_suggestion is not None:
                return descr_suggestion
            # Final fallback: same trail-heuristic but anchored on the
            # description. Handles entries whose entPhysicalName is the model
            # string (no positional info) while entPhysicalDescr carries the
            # human-readable position — e.g. Juniper fan trays where
            # name='JNP10008-FTC2' and descr='Fan Tray Controller 0' should
            # map to bay 'Fan Tray 0'. Mapping evaluation already considers
            # entPhysicalDescr (see decide_bay candidates), so a
            # descr-anchored regex resolves at lookup time.
            return BaseModuleTableView._suggest_bay_mapping_from_descr_trail(
                item, candidate_names, item_name, item_class
            )

        capture_group = r"(\d+)" if trail_is_digits else r"([A-Za-z]+)"
        librenms_pattern = "^" + re.escape(item_prefix) + capture_group + "$"
        netbox_target = bay_prefix + r"\1"

        return {
            "librenms_name": librenms_pattern,
            "netbox_bay_name": netbox_target,
            "is_regex": True,
            "librenms_class": item_class,
            "description": (
                f"Auto-suggested from device modules tab: maps LibreNMS '{item_name}' "
                f"and similar names sharing the same prefix to NetBox bay '{candidate_bay}'."
            ),
            "example_item": item_name,
            "example_bay": candidate_bay,
        }

    @staticmethod
    def _suggest_bay_mapping_from_descr(item, bay_names, item_name, item_class):
        r"""
        Derive a ModuleBayMapping suggestion from the item's description.

        The description must encode a class+slot hint like ``"MIC: ... @ 0/0/*"``
        (Juniper). This is useful when the LibreNMS name is just a model number with
        no positional info that the name-based heuristic could latch onto.

        Args:
            item (dict): The LibreNMS inventory item to inspect.
            bay_names (list): The names that one bay of the scope alone carries.
            item_name (str): The item's display name.
            item_class (str): The item's physical class.

        Returns:
            dict | None: A suggestion with a description regex and a target bay name such as
                ``"MIC \\1"``, or None when the description does not fit the pattern or the implied
                bay is not present in scope.

        """
        descr = _normalize_librenms_text(item.get("entPhysicalDescr"))
        if not descr or not bay_names:
            return None
        dm = re.match(r"^([A-Z][A-Za-z0-9_]{0,15}):\s+.*@\s*(\d+)(?:/|\s|$)", descr)
        if not dm:
            return None
        descr_class = dm.group(1)
        descr_slot = dm.group(2)
        expected_bay = f"{descr_class} {descr_slot}"
        if expected_bay not in bay_names:
            return None
        librenms_pattern = "^" + re.escape(descr_class) + r":\s+.*@\s*(\d+)(?:/.*)?$"
        return {
            "librenms_name": librenms_pattern,
            "netbox_bay_name": f"{descr_class} \\1",
            "is_regex": True,
            "librenms_class": item_class,
            "description": (
                f"Auto-suggested from device modules tab: maps LibreNMS items "
                f"whose description starts with '{descr_class}:' and includes "
                f"'@ <slot>/...' to NetBox bay '{descr_class} <slot>' "
                f"(e.g. '{descr}' → '{expected_bay}')."
            ),
            "example_item": item_name,
            "example_bay": expected_bay,
        }

    @staticmethod
    def _suggest_bay_mapping_from_descr_trail(item, candidate_names, item_name, item_class):
        r"""
        Derive a ModuleBayMapping suggestion from ``entPhysicalDescr``.

        Useful for vendors that report the model string in entPhysicalName
        and the human-readable position in entPhysicalDescr (e.g. Juniper
        fan trays: name='JNP10008-FTC2', descr='Fan Tray Controller 0').
        Mapping lookup already considers entPhysicalDescr (see
        ``decide_bay`` candidates), so a descr-anchored regex
        such as ``^Fan Tray Controller (\\d+)$`` will resolve correctly at
        match time.

        ``candidate_names`` should be the bay-name list already filtered by
        hardware class (the same list ``_suggest_bay_mapping`` built for the
        name-based pass) so transceivers don't propose chassis line-card
        bays as targets, fans don't propose Slot N, etc.

        Args:
            item (dict): The LibreNMS inventory item to inspect.
            candidate_names (list): Class-filtered bay names to consider.
            item_name (str): The item's display name.
            item_class (str): The item's physical class.

        Returns:
            dict | None: The suggestion, or None when no plausible mapping can be derived because
                there is no description, no trailing token, the description equals the name, or no
                bay shares the trailing token.

        """
        descr = _normalize_librenms_text(item.get("entPhysicalDescr"))
        if not descr or not candidate_names:
            return None
        # Skip when descr is identical to the name we already tried — the
        # name-based heuristic was authoritative for that string.
        if descr == item_name:
            return None
        m = re.search(r"(\d+|[A-Za-z]+)$", descr)
        if not m:
            return None
        descr_trail = m.group(0)
        descr_prefix = descr[: m.start()]
        trail_is_digits = descr_trail.isdigit()
        trail_pattern = r"\d+$" if trail_is_digits else r"[A-Za-z]+$"
        candidate_bay = None
        bay_prefix = None
        for bay_name in candidate_names:
            bm = re.search(trail_pattern, bay_name)
            if bm and bm.group(0) == descr_trail:
                candidate_bay = bay_name
                bay_prefix = bay_name[: bm.start()]
                break
        if candidate_bay is None:
            return None
        capture_group = r"(\d+)" if trail_is_digits else r"([A-Za-z]+)"
        librenms_pattern = "^" + re.escape(descr_prefix) + capture_group + "$"
        netbox_target = bay_prefix + r"\1"
        return {
            "librenms_name": librenms_pattern,
            "netbox_bay_name": netbox_target,
            "is_regex": True,
            "librenms_class": item_class,
            "description": (
                f"Auto-suggested from device modules tab: maps LibreNMS items "
                f"whose description matches '{descr_prefix}<N>' to NetBox bay "
                f"'{bay_prefix}<N>' (e.g. '{descr}' → '{candidate_bay}'). "
                f"Triggered because entPhysicalName ('{item_name}') carries "
                f"no positional token but entPhysicalDescr does."
            ),
            "example_item": descr,
            "example_bay": candidate_bay,
        }

    @staticmethod
    def _suggest_type_mapping(item, matched_bay):
        """
        Suggest a ModuleTypeMapping that would resolve a No Type row.

        Uses the LibreNMS model name as ``librenms_model`` and builds a helpful
        ``description`` from the physical description and bay context so the
        create form arrives pre-filled for the user.  The user still needs to
        select or create the matching NetBox ModuleType.

        Args:
            item (dict): The LibreNMS inventory item to describe.
            matched_bay (ModuleBay | None): The matched NetBox module bay.

        Returns:
            dict | None: The pre-filled mapping values, or None when the model name is blank.
                No meaningful mapping can be created without at least a model name to key on.

        """
        model = _normalize_librenms_text(item.get("entPhysicalModelName"))
        if not model:
            return None

        parts = [f"Auto-suggested: maps LibreNMS model '{model}'"]
        phys_descr = _normalize_librenms_text(item.get("entPhysicalDescr"))
        if phys_descr:
            parts.append(f"described as '{phys_descr}'")
        if matched_bay:
            parts.append(f"fitted in bay '{matched_bay.name}'")
        parts.append("to a NetBox ModuleType.")
        description = " ".join(parts)

        return {
            "librenms_model": model,
            "description": description,
        }

    @staticmethod
    def _suggest_module_type_create(item, manufacturer):
        """
        Suggest pre-fill values for NetBox's native ModuleType create form.

        Returns a dict suitable for building a querystring against
        ``/dcim/module-types/add/`` so the user can create the missing
        ModuleType in one click instead of opening the form blank.

        Pre-filled fields (all derived from the LibreNMS ENTITY-MIB row):
          * ``manufacturer``: PK of the device's manufacturer (when known)
          * ``model``: entPhysicalModelName (truncated to 100 chars)
          * ``part_number``: entPhysicalModelName (truncated to 50 chars)
          * ``description``: entPhysicalDescr (truncated to 200 chars)
          * ``comments``: full entPhysicalDescr when it had to be truncated for
            ``description``

        Args:
            item (dict): The LibreNMS inventory item to describe.
            manufacturer (Manufacturer | None): The selected device manufacturer.

        Returns:
            dict | None: The pre-filled ModuleType values, or None when no model name was reported.
                Without a model name, there is nothing meaningful to pre-fill, and adding a type
                cannot make the row installable.

        """
        model = _normalize_librenms_text(item.get("entPhysicalModelName"))
        if not model:
            return None

        suggestion = {
            "model": model[:100],
            "part_number": model[:50],
        }
        if manufacturer is not None:
            suggestion["manufacturer"] = manufacturer.pk

        phys_descr = _normalize_librenms_text(item.get("entPhysicalDescr"))
        if phys_descr:
            suggestion["description"] = phys_descr[:200]
            if len(phys_descr) > 200:
                suggestion["comments"] = phys_descr

        return suggestion

    @staticmethod
    def _build_no_type_warning(item, ambiguity_candidates=None, *, type_shown, maker_shown):
        """
        Hint when LibreNMS reports a model that NetBox doesn't define.

        When ``ambiguity_candidates`` is a non-empty list of ModuleType
        instances, the warning explains that NetBox has *multiple* types
        sharing the same model/part_number string, so the plugin refuses to
        guess.  The message names each conflicting ``manufacturer / model``
        pair that the user may see, and counts the others as restricted. It
        leaves out the manufacturer of a shown type that the user may not see.

        Args:
            item (dict): The LibreNMS inventory item to describe.
            ambiguity_candidates (list | None): Conflicting NetBox ModuleType instances.
            type_shown (Callable): Returns True for a ModuleType that the user may see.
            maker_shown (Callable): Returns True for a ModuleType whose Manufacturer the user may see.

        Returns:
            str: The warning for the missing or ambiguous module type.

        """
        model = _normalize_librenms_text(item.get("entPhysicalModelName"))
        if not model:
            return "LibreNMS did not report a model name for this item; cannot match to a NetBox ModuleType."
        if ambiguity_candidates:
            shown = [mt for mt in ambiguity_candidates if type_shown(mt)]
            names = [f"{mt.manufacturer.name} / {mt.model}" if maker_shown(mt) else mt.model for mt in shown]
            if hidden := len(ambiguity_candidates) - len(shown):
                names.append(f"{hidden} {RESTRICTED_TYPE_LABEL}{'s' if hidden > 1 else ''}")
            return (
                f"Cannot match LibreNMS model '{model}': NetBox has "
                f"{len(ambiguity_candidates)} ModuleTypes sharing this model or part_number "
                f"({', '.join(names)}). Resolve the duplicate in NetBox (delete one, "
                "rename, or set distinct part_numbers) so the lookup becomes unambiguous."
            )
        return (
            f"No NetBox ModuleType matches '{model}'. Create a ModuleType for this "
            "model (or add a ModuleTypeMapping) so the row becomes installable."
        )

    @staticmethod
    def _find_ambiguity_candidates(model_name, ambiguities, manufacturer=None, norm_rules=None):
        """
        Return the list of ModuleType candidates that collide for *model_name*.

        Checks both the raw LibreNMS string and the normalized form (so a
        Nokia ``3HE18883AARB01`` whose normalized key ``3HE18883AA`` is
        ambiguous is still detected).  Returns an empty list when there is
        no collision (or when *ambiguities* is falsy).

        Args:
            model_name (str): The raw LibreNMS model name.
            ambiguities (dict | None): ModuleType collisions keyed by model string.
            manufacturer (Manufacturer | None): The selected device manufacturer.
            norm_rules (list | None): Preloaded module type normalization rules.

        Returns:
            list: The colliding ModuleType instances, or an empty list when no collision exists.

        """
        from netbox_librenms_plugin.utils import apply_normalization_rules

        if not (model_name and ambiguities):
            return []
        if model_name in ambiguities:
            return list(ambiguities[model_name])
        normalized = apply_normalization_rules(
            model_name, "module_type", manufacturer=manufacturer, preloaded_rules=norm_rules
        )
        if normalized != model_name and normalized in ambiguities:
            return list(ambiguities[normalized])
        return []

    @staticmethod
    def _find_integrating_ancestor(item, index_map, serial_context):
        """
        Detect the integrated-child SNMP pattern.

        Some vendors expose the same physical card as two ENTITY-MIB rows:
        a parent module and a child module. These rows share both
        ``entPhysicalSerialNum`` and ``entPhysicalModelName``.  Returns the
        ancestor item that matches *item*'s serial+model (so the caller can
        present the row as ``Integrated in <parent>`` instead of trying to
        find a bay/type for a card that does not physically exist as a
        separate entity).

        Returns None when no such ancestor exists, when serial/model are
        empty/placeholder values, or when *item* is not itself a
        module-class entry (we don't dedupe chassis / PSU / fan rows
        because shared serials there usually indicate a real vendor data
        bug we want to surface).

        Args:
            item (dict): The inventory item to inspect.
            index_map (dict): Inventory items keyed by physical index.
            serial_context (SerialContext): The serial rules of the device the row targets.

        Returns:
            dict | None: The ancestor with the same serial and model, or None if no
                such ancestor exists.

        """
        item_class = _normalize_librenms_text(item.get("entPhysicalClass"))
        if item_class not in _INTEGRATED_MODULE_CLASSES:
            return None
        item_serial = item.get("entPhysicalSerialNum")
        item_serial_text = display(item_serial)
        if not item_serial_text:
            return None
        item_model = _clean_librenms_value(item.get("entPhysicalModelName")).lower()
        if not item_model:
            return None

        visited: set = set()
        current_idx = item.get("entPhysicalContainedIn", 0)
        while current_idx and current_idx not in visited:
            visited.add(current_idx)
            ancestor = index_map.get(current_idx)
            if ancestor is None:
                return None
            anc_class = _normalize_librenms_text(ancestor.get("entPhysicalClass"))
            # Stop at chassis — never dedupe against the chassis itself.
            if anc_class == "chassis":
                return None
            if anc_class in _INTEGRATED_MODULE_CLASSES:
                # Serials fail closed: equal text without an identity names two cards, not one.
                same_serial = (
                    compare(ancestor.get("entPhysicalSerialNum"), item_serial, serial_context) is Comparison.SAME
                )
                anc_model = _clean_librenms_value(ancestor.get("entPhysicalModelName")).lower()
                if same_serial and anc_model and anc_model == item_model:
                    return ancestor
            current_idx = ancestor.get("entPhysicalContainedIn", 0)
        return None

    @staticmethod
    def _shares_serial_with_ancestor(row, index_map):
        """
        Return True when this row repeats a serial one of its own inventory ancestors reports.

        A fan tray and its fans, or a PSU and its sensors, routinely report one serial. Those rows
        describe parts of the same physical unit, so a match between them is not evidence that the
        unit is installed twice.
        """
        if not index_map:
            return False
        # The start is the row itself; only the steps up read the parent rows of *index_map*.
        item = row[_INVENTORY_ROW]
        context = row["_serial_context"]
        serial = item.get("entPhysicalSerialNum")
        if not is_identity(serial, context):
            return False
        seen = set()
        while item is not None:
            parent_index = item.get("entPhysicalContainedIn")
            if parent_index is None or parent_index in seen:
                return False
            seen.add(parent_index)
            item = index_map.get(parent_index)
            if item is None:
                return False
            if compare(item.get("entPhysicalSerialNum"), serial, context) is Comparison.SAME:
                return True
        return False

    def _identity_candidate_rows(self, table_data, index_map):
        """
        Return the rows that can carry serial evidence about a separate physical part.

        Eligibility is a property of the row's own data, never of what bay matching enabled.
        Rows with no serial text, read-only rows, and rows repeating an ancestor's serial
        carry no evidence about a separate physical part.
        """
        rows = []
        for row in table_data:
            if row.get("_source") == OOB_INVENTORY_SOURCE or row.get("status") == "Integrated":
                continue
            if not display(row.get("serial")):
                continue
            if self._shares_serial_with_ancestor(row, index_map):
                continue
            rows.append(row)
        return rows

    def _offer_moves(self, move_candidates, serial_rules):
        """Set ``can_move_from`` on each ``(row, holder, bay owner)`` candidate that ``move_refusal`` allows."""
        # A Move changes every module of the holder's tree and refuses a bay of that tree; one walk serves all rows.
        trees = module_subtrees({holder.pk for _row, holder, _owner in move_candidates})
        movable = trees_in_scope(authorized_modules(self, "change"), trees) if trees else set()
        # A cross-device Move refuses beside a destination row that holds a moved identity; one read per Device.
        crossing = defaultdict(list)
        for row, holder, _owner in move_candidates:
            if holder.pk in movable and holder.device_id != row.get("selected_device_id"):
                crossing[row.get("selected_device_id")].append((row, holder))
        # A refusal holds for one target Device only. A row without a target cannot run the check, so it offers none.
        held = {(None, holder.pk) for _row, holder in crossing.pop(None, [])}
        for target_id, pairs in crossing.items():
            refused = relocations_held(
                {holder.pk: trees[holder.pk] for _row, holder in pairs},
                pairs[0][0]["_serial_context"],
                target_id,
                rules=serial_rules,
            )
            held |= {(target_id, holder_pk) for holder_pk in refused}
        relocates = netbox_relocates_module_subtree()
        for row, holder, owner in move_candidates:
            # Another request can delete the holder after the serial lookup; a deleted holder has no Move.
            if holder.pk not in trees:
                continue
            # The table Move fills an empty bay, so it deletes no occupant.
            # The table flag gives the control only to a user who holds the Move permissions.
            refusal = move_refusal(
                permission_refusal="",
                relocates=relocates,
                holder_other=row["_holder_other"],
                identity=module_move_identity(row["serial"], holder.serial, row["_serial_context"]),
                into_own_subtree=subtree_owns_bay(trees[holder.pk], owner),
                tree_movable=holder.pk in movable,
                occupant_holds_module=False,
                occupant_deletable=True,
                relocation_held=(row.get("selected_device_id"), holder.pk) in held,
            )
            if not refusal:
                row["can_move_from"] = True
                row["move_token"] = move_offer_token(
                    holder, row.get("module_bay_id"), (), row["serial"], self._inventory_policy.fingerprint
                )

    def _detect_serial_conflicts(self, table_data, index_map=None, *, serial_rules=None):
        """
        Bulk-check whether a row's LibreNMS serial already names a Module in NetBox.

        Eligibility is a property of the row's own data, not of what bay matching enabled. Gating
        this on ``can_replace``/``can_install`` meant the rows where bay matching FAILED — the ones
        that most need to say "this is already installed over there" — were the ones skipped.

        When a single conflict is found the row gets:

          serial_conflict_module: the conflicting Module object (with device/module_bay loaded)
          can_move_from: True if the bay is empty and ``move_refusal`` allows the Move of that module into it

        More than one match sets ``serial_conflict_ambiguous`` and picks nothing.
        A holder on the row's target Device clears ``can_install``, also for a row that repeats an ancestor's serial.

        Args:
            table_data (list): The table rows to check and update.
            index_map (dict | None): The parent rows by index, for the steps up each row's ancestry.
            serial_rules (SerialRules | None): The page's serial rules; None reads them.

        """
        rows = self._identity_candidate_rows(table_data, index_map)
        if rows:
            self._find_serial_conflicts(rows, serial_rules)
        # The writers read the holder on the target Device with the same reader, under their locks. A row that repeats
        # an ancestor's serial is no evidence of a conflict, but the writers still meet the ancestor's module as holder.
        writes = [
            row
            for row in table_data
            if row.get("selected_device_id") is not None
            and display(row.get("serial"))
            and ((row.get("_install") and not row.get("installed_module_id")) or row.get("can_update_serial"))
        ]
        queries = [
            HolderQuery(
                row["serial"],
                row["selected_device_id"],
                row["_serial_context"],
                (row["installed_module_id"],) if row.get("installed_module_id") else (),
            )
            for row in writes
        ]
        # The serial update writes the installed module, so the writer's change scope decides its offer; one read.
        updated = [row["installed_module_id"] for row in writes if row.get("_serial_update")]
        changeable = (
            set(authorized_modules(self, "change").filter(pk__in=updated).values_list("pk", flat=True))
            if updated
            else set()
        )
        for row, held in zip(writes, held_on_devices(queries, rules=serial_rules), strict=True):
            if row.get("_install") and not row.get("installed_module_id"):
                row["install_held"] = held is not None
                # The bays below an empty bay come with its module, so a branch below a held install has none.
                row["install_withheld"] = held is not None and bool(row.get("can_install"))
            if row.get("_serial_update"):
                row["can_update_serial"] = row["installed_module_id"] in changeable and not module_serial_refusal(
                    **row["_serial_update"], held=held is not None
                )

    def _find_serial_conflicts(self, rows, serial_rules):
        """Name the one other Module that holds the serial of each row in *rows*, and offer the Moves it allows."""
        from dcim.models import ModuleBay

        # Existence is read unrestricted: a module the operator cannot see still occupies the
        # serial. Which of them may be NAMED is decided separately, below.
        # One spare read: each row leaves out the module in its own bay below.
        resolutions = resolve_modules([row["serial"] for row in rows], rules=serial_rules, spare=1)
        matched_pks = {module.pk for resolution in resolutions.values() for module in resolution.matches}
        # Fail closed when there is no request to scope against: name nothing rather than risk
        # disclosing a module the operator cannot see.
        visible_conflict_pks = set()
        scoped = matched_pks and getattr(self, "request", None) is not None
        if scoped:
            # A module is named only when the user may view it and its device.
            visible_conflict_pks = set(
                displayable_modules(self).filter(pk__in=matched_pks).values_list("pk", flat=True)
            )
        bay_ids = {row["module_bay_id"] for row in rows if row.get("module_bay_id")}
        bay_owners = dict(ModuleBay.objects.filter(pk__in=bay_ids).values_list("pk", "module_id")) if bay_ids else {}
        move_candidates = []
        for row in rows:
            serial = row["serial"]
            resolution = resolutions[serial]
            installed_id = row.get("installed_module_id")
            # Exclude the module already in the current bay
            own_bay = [installed_id] if installed_id else ()
            found = resolution.excluding(own_bay)
            if found.kind is ResolutionKind.UNIQUE:
                conflict = found.object
                row["serial_conflict_module"] = conflict
                row["serial_conflict_visible"] = conflict.pk in visible_conflict_pks
                # The table Move fills an empty bay.
                if not installed_id:
                    move_candidates.append((row, conflict, bay_owners.get(row.get("module_bay_id"))))
            elif found.kind is ResolutionKind.AMBIGUOUS:
                row["serial_conflict_ambiguous"] = True

        if scoped:
            self._offer_moves(move_candidates, serial_rules)
