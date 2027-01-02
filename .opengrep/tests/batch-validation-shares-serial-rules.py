from netbox_librenms_plugin.serial_identity import SerialRules


def unshared_batch(rows, api):
    for row in rows:
        # ruleid: batch-validation-shares-serial-rules
        validate_device_for_import(row, api=api)


def shared_batch(rows, api):
    serial_rules = SerialRules.load()
    for row in rows:
        # ok: batch-validation-shares-serial-rules
        validate_device_for_import(row, api=api, serial_rules=serial_rules)


def none_batch(rows, api):
    for row in rows:
        # ruleid: batch-validation-shares-serial-rules
        validate_device_for_import(row, api=api, serial_rules=None)


def one_device(row, api):
    # ok: batch-validation-shares-serial-rules
    validate_device_for_import(row, api=api)


def polling_batch(queue, api):
    while queue:
        # ruleid: batch-validation-shares-serial-rules
        validate_device_for_import(queue.pop(), api=api)


def reloaded_batch(rows, api):
    for row in rows:
        # ruleid: batch-validation-shares-serial-rules
        validate_device_for_import(row, api=api, serial_rules=SerialRules.load())
        # ruleid: batch-validation-shares-serial-rules
        validate_device_for_import(row, api=api, serial_rules=serial_identity.SerialRules.load())


# import-device-row-through-store: the shared raw row of a device moves only through store_device_rows().
def written_back_row(cache, device_id, server_key, row):
    cache_key = get_import_device_cache_key(device_id, server_key)
    # ruleid: import-device-row-through-store
    cache.set(cache_key, row, timeout=300)


def written_row_inline(cache, device_id, row):
    # ruleid: import-device-row-through-store
    cache.set(get_import_device_cache_key(device_id, "default"), row, 300)
    # ruleid: import-device-row-through-store
    cache.add(import_cache.get_import_device_cache_key(device_id, "default"), row)


def stored_row(cache, device_id, server_key, row, fetched_at):
    cache_key = get_import_device_cache_key(device_id, server_key)
    # ok: import-device-row-through-store
    cache.delete(cache_key)
    # ok: import-device-row-through-store
    store_device_rows([row], fetched_at, server_key, 300)
    # ok: import-device-row-through-store
    cache.set(get_import_search_cache_key(server_key, {}, {}), [row], 300)


# import-device-row-built-in-cache: only import_utils/cache.py builds the shared raw row of a device.
# ruleid: import-device-row-built-in-cache
from netbox_librenms_plugin.import_utils.cache import DEVICE_ROW_FETCHED_AT, device_row


def stamped_rows(row, fetched_at):
    # ruleid: import-device-row-built-in-cache
    stamped = {**row, DEVICE_ROW_FETCHED_AT: fetched_at}
    # ruleid: import-device-row-built-in-cache
    stamped = {**row, import_cache.DEVICE_ROW_FETCHED_AT: fetched_at}
    # ruleid: import-device-row-built-in-cache
    stamped = {**row, "_fetched_at": fetched_at}
    # ruleid: import-device-row-built-in-cache
    stamped = dict(row, _fetched_at=fetched_at)
    # ruleid: import-device-row-built-in-cache
    row["_fetched_at"] = fetched_at
    # ruleid: import-device-row-built-in-cache
    row.setdefault("_fetched_at", fetched_at)
    # ok: import-device-row-built-in-cache
    stamped = device_row(row, fetched_at)
    # ok: import-device-row-built-in-cache
    read_at = row_fetched_at(row)
    # ok: import-device-row-built-in-cache
    labelled = {**row, "fetched_at": fetched_at, "_cached_at": fetched_at}
    # ok: import-device-row-built-in-cache
    return row.get("hardware"), stamped, read_at, labelled


def raw_cached_rows(cache, device_ids, server_key):
    rows = []
    for device_id in device_ids:
        key = get_import_device_cache_key(device_id, server_key)
        # ruleid: import-device-row-built-in-cache
        row = cache.get(key) if key else None
        rows.append(row)
    # ruleid: import-device-row-built-in-cache
    rows.append(cache.get(import_cache.get_import_device_cache_key(device_ids[0], server_key)))
    # ok: import-device-row-built-in-cache
    rows.append(cache.get(get_import_search_cache_key(server_key, {}, {})))
    # ok: import-device-row-built-in-cache
    rows.append(cached_device_rows(device_ids, server_key))
    return rows
