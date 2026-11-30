"""Shared helpers for observing sync-cache invalidation in ORM tests."""


def snapshot_state(obj, server_key="default"):
    """Return which applicable tabs still hold a snapshot for *obj*."""
    from django.core.cache import cache

    from netbox_librenms_plugin.sync_cache import SyncCacheConsistency

    coordinator = SyncCacheConsistency(obj)
    return {
        tab: cache.get(coordinator.snapshot_key(tab, server_key)) is not None for tab in coordinator.applicable_tabs()
    }


def drain_pending_commit_callbacks():
    """Discard cleanups queued by fixture writes before a test seeds snapshots."""
    from django.db import transaction

    transaction.get_connection().run_on_commit.clear()


def plugin_commit_callbacks(callbacks):
    """Keep only this plugin's hooks. NetBox registers commit callbacks of its own (deferred search flush since 4.7)."""
    return [cb for cb in callbacks if getattr(cb, "__module__", None) == "netbox_librenms_plugin.cache_signals"]


def seed_every_tab(obj, server_key="default"):
    """Give *obj* a snapshot on every applicable tab so invalidation is observable."""
    from django.core.cache import cache

    from netbox_librenms_plugin.sync_cache import SyncCacheConsistency

    drain_pending_commit_callbacks()
    coordinator = SyncCacheConsistency(obj)
    keys = []
    for tab in coordinator.applicable_tabs():
        key = coordinator.snapshot_key(tab, server_key)
        cache.set(key, [{"seeded": tab.value}], timeout=300)
        keys.append(key)
    assert keys, f"no tab applies to {obj!r}, so nothing was seeded and every assertion would be vacuous"
    assert all(cache.get(key) is not None for key in keys), "the seed never landed"
    return keys


def seed_inventory(view, device, inventory, *, librenms_id, server_key="default"):
    """Write one inventory payload the way ``BaseModuleTableView.post`` writes it.

    ``librenms_id`` is required: the reader rejects a payload whose id is missing, so a defaulted
    ``None`` would seed a cache entry that can never be read back and silently pass as a miss.
    """
    from django.core.cache import cache

    from netbox_librenms_plugin.inventory_policy import load_inventory_policy
    from netbox_librenms_plugin.sync_cache import module_inventory_cache_payload, module_snapshot_serial_context

    key = view.get_cache_key(device, "inventory", server_key=server_key)
    # Read the chassis from the database, as the production writer does, not from cached relations.
    serial_context = module_snapshot_serial_context(load_inventory_policy(device.pk), device)
    payload = module_inventory_cache_payload(
        inventory, librenms_id, None, serial_context=serial_context, transceivers_ambiguous=False
    )
    cache.set(key, payload, timeout=300)
    return key


def clear_snapshots(keys):
    """Delete snapshot keys seeded by a test."""
    from django.core.cache import cache

    for key in keys:
        cache.delete(key)
