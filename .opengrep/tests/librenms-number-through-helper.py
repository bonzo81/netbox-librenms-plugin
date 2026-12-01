from netbox_librenms_plugin.import_utils.virtual_chassis import entity_index, entity_number
from netbox_librenms_plugin.librenms_ids import normalize_librenms_port_id


def build_port_name_map(ports):
    port_map = {}
    for port in ports:
        try:
            # ruleid: librenms-number-through-helper
            port_id = int(port.get("port_id"))
        except (TypeError, ValueError):
            continue
        port_map[port_id] = port
    return port_map


def merge(txr, port_name_map):
    port_id = txr.get("port_id")
    try:
        # ruleid: librenms-number-through-helper
        port_id = int(port_id) if port_id is not None else None
    except (TypeError, ValueError):
        port_id = None
    return port_name_map.get(port_id, {})


def siblings_by_position(siblings):
    # ruleid: librenms-number-through-helper
    return sorted(siblings, key=lambda x: int(x.get("entPhysicalParentRelPos") or 0))


def walk(by_index, current):
    # ruleid: librenms-number-through-helper
    return by_index.get(current.get("entPhysicalContainedIn"))


def is_member_row(positions, row):
    # ruleid: librenms-number-through-helper
    return row.get("entPhysicalIndex") in positions


def is_member_row_by_subscript(positions, row):
    # ruleid: librenms-number-through-helper
    return row["entPhysicalIndex"] in positions


def is_foreign_by_subscript(foreign, row):
    # ruleid: librenms-number-through-helper
    return row["entPhysicalContainedIn"] not in foreign


def collect_by_subscript(seen, groups, pending, txr):
    # ruleid: librenms-number-through-helper
    seen.add(txr["port_id"])
    # ruleid: librenms-number-through-helper
    groups.setdefault(txr["entPhysicalContainedIn"], []).append(txr)
    # ruleid: librenms-number-through-helper
    pending.pop(txr["entPhysicalIndex"], None)
    # ok: librenms-number-through-helper
    seen.add(txr["entPhysicalName"])


def collect(visited, child):
    # ruleid: librenms-number-through-helper
    visited.add(child.get("entPhysicalIndex"))


def raw_key(index_map, item):
    # ruleid: librenms-number-through-helper
    return index_map[item["entPhysicalContainedIn"]]


def filter_children(rows, parent, index):
    # ruleid: librenms-number-through-helper
    children = [row for row in rows if str(row.get("entPhysicalContainedIn")) == str(parent)]
    # ruleid: librenms-number-through-helper
    others = [row for row in rows if str(row["entPhysicalIndex"]) != index]
    # ok: librenms-number-through-helper
    named = [row for row in rows if str(row.get("entPhysicalName")) == index]
    # ok: librenms-number-through-helper
    padded = [row for row in rows if entity_number(row.get("entPhysicalContainedIn")) == entity_number(parent)]
    return children, others, named, padded


def checked(index_map, positions, ports, row, port):
    # ok: librenms-number-through-helper
    parent = index_map.get(entity_index(row.get("entPhysicalContainedIn")))
    # ok: librenms-number-through-helper
    member = entity_index(row.get("entPhysicalIndex")) in positions
    # ok: librenms-number-through-helper
    port_id = normalize_librenms_port_id(port.get("port_id"))
    # ok: librenms-number-through-helper
    slot = entity_number(row.get("entPhysicalParentRelPos")) or 0
    # ok: librenms-number-through-helper
    name = index_map.get(row.get("entPhysicalName"))
    # ok: librenms-number-through-helper
    named = row["entPhysicalName"] in positions
    return parent, member, port_id, slot, name, named, ports


def other_numbers(request):
    # ok: librenms-number-through-helper
    return int(request.GET.get("module_id"))


def entity_number(value):
    # ok: librenms-number-through-helper
    return int(value)
