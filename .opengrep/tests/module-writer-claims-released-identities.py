class UpdateModuleSerialView(View):
    def post(self):
        # ruleid: module-writer-claims-released-identities
        assignment_lock([incoming], model=Module, rules=rules)
        # ok: module-writer-claims-released-identities
        assignment_lock([observed_serial, incoming], model=Module, rules=rules)
        # ruleid: module-writer-claims-released-identities
        lock_module_write(observe_module_write(device_ids=[device_id]), incoming=[incoming], rules=rules)
        # ok: module-writer-claims-released-identities
        lock_module_write(
            observe_module_write(device_ids=[device_id], module_ids=[module_id]), incoming=[incoming], rules=rules
        )
        # ruleid: module-writer-claims-released-identities
        lock_module_write(observe_module_write(device_ids=[device_id], module_ids=[]), incoming=[incoming], rules=rules)
        # ruleid: module-writer-claims-released-identities
        lock_module_write(observe_module_write(device_ids=[device_id], module_ids=()), incoming=[incoming], rules=rules)
        # ruleid: module-writer-claims-released-identities
        lock_module_write(observe_module_write(device_ids=[device_id], subtree_roots=()), incoming=[incoming])
        # ruleid: module-writer-claims-released-identities
        lock_module_write(observe_module_write(device_ids=[device_id], subtree_roots=[]), incoming=[incoming])
        # ok: module-writer-claims-released-identities
        lock_module_write(observe_module_write(device_ids=[device_id], module_ids=[module_id], subtree_roots=()))
        # ok: module-writer-claims-released-identities
        lock_module_write(observe_module_write(device_ids=[device_id], module_ids=(module_id,), subtree_roots=[]))
        # ruleid: module-writer-claims-released-identities
        lock_module_write(observe_module_write(device_ids=[device_id], module_ids=(), subtree_roots=[]))

    def post_with_a_local_observation(self):
        observation = observe_module_write(device_ids=[device_id])
        # ruleid: module-writer-claims-released-identities
        lock_module_write(observation, incoming=[incoming], rules=rules)

    def post_with_a_local_releasing_observation(self):
        observation = observe_module_write(device_ids=[device_id], module_ids=[module_id])
        # ok: module-writer-claims-released-identities
        lock_module_write(observation, incoming=[incoming], rules=rules)

    def post_with_a_local_empty_module_list(self):
        observation = observe_module_write(device_ids=[device_id], module_ids=[])
        # ruleid: module-writer-claims-released-identities
        lock_module_write(observation, incoming=[incoming], rules=rules)

    def post_with_a_local_empty_module_tuple(self):
        observation = observe_module_write(device_ids=[device_id], module_ids=())
        # ruleid: module-writer-claims-released-identities
        lock_module_write(observation, incoming=[incoming], rules=rules)

    def post_with_a_local_empty_root_tuple(self):
        observation = observe_module_write(device_ids=[device_id], subtree_roots=())
        # ruleid: module-writer-claims-released-identities
        lock_module_write(observation, incoming=[incoming])

    def post_with_a_local_empty_root_list_and_a_module(self):
        observation = observe_module_write(device_ids=[device_id], module_ids=[module_id], subtree_roots=[])
        # ok: module-writer-claims-released-identities
        lock_module_write(observation, incoming=[incoming])


class ReplaceModuleView(View):
    def post_with_a_local_observation(self):
        observation = observe_module_write(device_ids=[device_id])
        # ruleid: module-writer-claims-released-identities
        lock_module_write(observation, incoming=[incoming])

    def post_with_a_local_releasing_observation(self):
        observation = observe_module_write(device_ids=[device_id], subtree_roots=removals)
        # ok: module-writer-claims-released-identities
        lock_module_write(observation, incoming=[incoming])

    def post(self):
        # ruleid: module-writer-claims-released-identities
        assignment_lock([incoming], model=Module, rules=rules)
        # ok: module-writer-claims-released-identities
        assignment_lock([incoming, *removed], model=Module, rules=rules)
        # ok: module-writer-claims-released-identities
        lock_module_write(observe_module_write(device_ids=[device_id], subtree_roots=removals), incoming=[incoming])
        # ruleid: module-writer-claims-released-identities
        lock_module_write(observe_module_write(device_ids=[device_id], subtree_roots=()), incoming=[incoming])
        # ruleid: module-writer-claims-released-identities
        lock_module_write(observe_module_write(device_ids=[device_id], subtree_roots=[]), incoming=[incoming])
        # ok: module-writer-claims-released-identities
        lock_module_write(observe_module_write(device_ids=[device_id], subtree_roots=[module_id]), incoming=[incoming])


class MoveModuleView(View):
    def post(self):
        # ruleid: module-writer-claims-released-identities
        assignment_lock([serial for _pk, serial in moving], model=Module, rules=rules)
        # ok: module-writer-claims-released-identities
        assignment_lock([serial for _pk, serial in (*moving, *removing)], model=Module, rules=rules)
        # ruleid: module-writer-claims-released-identities
        lock_module_write(observe_module_write(device_ids=[target_device.pk]), rules=rules)
        # ruleid: module-writer-claims-released-identities
        lock_module_write(observe_module_write(device_ids=[target_device.pk], subtree_roots=[conflict_module_id]))
        # ruleid: module-writer-claims-released-identities
        lock_module_write(
            observe_module_write(
                device_ids=[target_device.pk],
                subtree_roots=[occupant_id] if same_device_move else [conflict_module_id],
                observed_ids=[conflict_module_id] if same_device_move else [],
            ),
            rules=rules,
        )
        # ok: module-writer-claims-released-identities
        lock_module_write(
            observe_module_write(device_ids=[target_device.pk], subtree_roots=[conflict_module_id, occupant_id]),
            rules=rules,
        )
        # ok: module-writer-claims-released-identities
        lock_module_write(
            observe_module_write(
                device_ids=[target_device.pk],
                subtree_roots=[occupant_id] if same_device_move else [conflict_module_id, occupant_id],
                observed_ids=[conflict_module_id] if same_device_move else [],
            ),
            rules=rules,
        )
        # ok: module-writer-claims-released-identities
        lock_module_write(
            observe_module_write(device_ids=[target_device.pk], subtree_roots=[], observed_ids=[conflict_module_id])
        )
        # ruleid: module-writer-claims-released-identities
        lock_module_write(
            observe_module_write(
                device_ids=[target_device.pk],
                subtree_roots=[] if same_device_move else [conflict_module_id, occupant_id],
                observed_ids=[conflict_module_id] if same_device_move else [],
            ),
            rules=rules,
        )
        # ruleid: module-writer-claims-released-identities
        lock_module_write(
            observe_module_write(
                device_ids=[target_device.pk],
                subtree_roots=[occupant_id] if same_device_move else [],
                observed_ids=[conflict_module_id] if same_device_move else [],
            ),
            rules=rules,
        )


class MoveModuleView(View):
    def post_with_a_local_observation_without_the_occupant(self):
        observation = observe_module_write(device_ids=[target_device.pk], subtree_roots=[conflict_module_id])
        # ruleid: module-writer-claims-released-identities
        lock_module_write(observation, rules=rules)

    def post_with_a_local_observation_of_an_empty_branch(self):
        observation = observe_module_write(
            device_ids=[target_device.pk],
            subtree_roots=[] if same_device_move else [conflict_module_id, occupant_id],
            observed_ids=[conflict_module_id] if same_device_move else [],
        )
        # ruleid: module-writer-claims-released-identities
        lock_module_write(observation, rules=rules)

    def post_with_a_local_observation_of_both_roots(self):
        observation = observe_module_write(
            device_ids=[target_device.pk],
            subtree_roots=[occupant_id] if same_device_move else [conflict_module_id, occupant_id],
            observed_ids=[conflict_module_id] if same_device_move else [],
        )
        # ok: module-writer-claims-released-identities
        lock_module_write(observation, rules=rules)


class InstallModuleView(View):
    def post(self):
        # ok: module-writer-claims-released-identities
        assignment_lock([incoming], model=Module, rules=rules)
        # ok: module-writer-claims-released-identities
        lock_module_write(observe_module_write(device_ids=[device_id]), incoming=[incoming], rules=rules)


class ApplyModuleInterfaceTypesView(View):
    def post(self):
        # ruleid: module-writer-keeps-observed-serials
        observe_module_write(device_ids=[device.pk], module_ids=[module.pk])
        # ok: module-writer-keeps-observed-serials
        observe_module_write(device_ids=[device.pk], observed_ids=[module.pk])


class UpdateModuleSerialView(View):
    def update(self):
        # ok: module-writer-keeps-observed-serials
        observe_module_write(device_ids=[device.pk], module_ids=[module.pk])


def read_render_inventory(cache_key):
    cached_payload = cache.get(cache_key)
    cached_inventory = cached_module_inventory(cached_payload)
    if cached_inventory is None:
        # ruleid: module-snapshot-reader-keeps-the-snapshot
        cache.delete(cache_key)
        return None
    return cached_inventory


def get_cached_module_snapshot(cache_key):
    cached_payload = cache.get(cache_key)
    if cached_module_inventory(cached_payload) is None:
        # ruleid: module-snapshot-reader-keeps-the-snapshot
        cache.delete(cache_key)
        return None
    return cached_payload


def get_cached_module_snapshot_by_expression(device):
    cached_payload = cache.get(get_cache_key(device, "inventory"))
    if cached_module_inventory(cached_payload) is None or not snapshot_matches(cached_payload, device):
        # ruleid: module-snapshot-reader-keeps-the-snapshot
        cache.delete(get_cache_key(device, "inventory"))
        return None
    return cached_payload


def read_inventory(cache_key):
    cached_payload = cache.get(cache_key)
    inventory = cached_module_inventory(cached_payload)
    if inventory is None:
        # ruleid: module-snapshot-reader-keeps-the-snapshot
        cache.delete(cache_key)
    return inventory


def read_inventory_and_clear_selection(cache_key, selection_key):
    cached_payload = cache.get(cache_key)
    inventory = cached_module_inventory(cached_payload)
    if inventory is None:
        # ok: module-snapshot-reader-keeps-the-snapshot
        cache.delete(selection_key)
    return inventory


def build_context(cache_key):
    try:
        return build_table_context()
    except _StaleInventorySnapshot:
        # ruleid: module-snapshot-reader-keeps-the-snapshot
        cache.delete(cache_key)
        return {"table": None}


def refresh_failed(cache_key):
    # ok: module-snapshot-reader-keeps-the-snapshot
    cache.delete(cache_key)


def clear_selection_then_build(cache_key, selection_key):
    try:
        # ok: module-snapshot-reader-keeps-the-snapshot
        cache.delete(selection_key)
        return build_table_context()
    except _StaleInventorySnapshot:
        return {"table": None}
    except ValueError:
        # ok: module-snapshot-reader-keeps-the-snapshot
        cache.delete(cache_key)
        raise


def move_module(queryset, apply):
    with transaction.atomic():
        # ruleid: event-aware-block-inside-plain-atomic
        update_existing_row(queryset, apply)
    with atomic_with_events():
        # ok: event-aware-block-inside-plain-atomic
        update_existing_row(queryset, apply)


def replace_rows(rows, apply):
    with transaction.atomic(savepoint=True):
        # ruleid: event-aware-block-inside-plain-atomic
        with row_savepoint():
            apply(rows)
    with atomic_with_events():
        # ok: event-aware-block-inside-plain-atomic
        with row_savepoint():
            apply(rows)
