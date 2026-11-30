"""Contract tests for the module inventory cache: an empty snapshot is data, not a miss."""

from types import SimpleNamespace

import pytest

from netbox_librenms_plugin.module_grants import GrantRefusal
from netbox_librenms_plugin.server_mappings import read_mapping
from netbox_librenms_plugin.sync_cache import module_inventory_cache_payload
from netbox_librenms_plugin.tests.cache_test_helpers import seed_inventory
from netbox_librenms_plugin.tests.mapping_fixtures import stored_mapping_for_test
from netbox_librenms_plugin.tests.view_test_helpers import make_request, make_view, message_texts
from netbox_librenms_plugin.tests.view_test_helpers import post as _post

CACHE_MISS_TEXT = "No cached inventory data. Please refresh modules first."


def _rendered_manifest(device, user):
    """Return the Install Selected form fields that the cached Modules tab renders for *user*."""
    from netbox_librenms_plugin.tests.view_test_helpers import render_module_tab, rendered_module_form

    return rendered_module_form(render_module_tab(device, user=user), "install-selected")[1]


@pytest.mark.django_db
class TestSeedInventoryMatchesTheReaderContract:
    """The shared seed helper must write a payload the production reader accepts."""

    @staticmethod
    def _view_and_device(name, librenms_id):
        from netbox_librenms_plugin.tests.conftest import make_device
        from netbox_librenms_plugin.views.sync.modules import InstallSelectedView

        device = make_device(name, librenms_cf={"default": librenms_id})
        request = make_request("post", {"server_key": "default"})
        view = make_view(InstallSelectedView, request, librenms_api=SimpleNamespace(server_key="default"))
        return view, device

    def test_a_seeded_payload_is_read_back_by_the_production_reader(self):
        """Without a matching id the reader returns None, so every seeded assertion would be vacuous."""
        from django.core.cache import cache

        from netbox_librenms_plugin.inventory_policy import load_inventory_policy
        from netbox_librenms_plugin.sync_cache import cached_module_inventory, module_snapshot_serial_context
        from netbox_librenms_plugin.views.sync.modules import _get_cached_module_snapshot

        view, device = self._view_and_device("seed-inventory-contract", 7)
        inventory = [{"entPhysicalIndex": 1, "entPhysicalName": "Bay 1"}]
        key = seed_inventory(view, device, inventory, librenms_id=7)

        try:
            snapshot = _get_cached_module_snapshot(device, "default", view.get_cache_key)
            # A module action refuses a snapshot whose stamp is not the context of the loaded policy.
            stamp = module_snapshot_serial_context(load_inventory_policy(device.pk), device).fingerprint
            assert (cached_module_inventory(snapshot), snapshot["serial_context"]) == (inventory, stamp)
        finally:
            cache.delete(key)

    @staticmethod
    def _new_master_with_a_stale_chassis(prefix):
        """Return a third member whose loaded chassis still names the old master, and the new master's rule maker."""
        from dcim.models import Manufacturer, VirtualChassis

        from netbox_librenms_plugin.models import NormalizationRule
        from netbox_librenms_plugin.tests.conftest import make_device_with_module_bays, make_virtual_chassis

        plain_maker = Manufacturer.objects.create(name=f"{prefix} plain maker", slug=f"{prefix}-plain-maker")
        rule_maker = Manufacturer.objects.create(name=f"{prefix} rule maker", slug=f"{prefix}-rule-maker")
        owner_maker = Manufacturer.objects.create(name=f"{prefix} owner maker", slug=f"{prefix}-owner-maker")
        NormalizationRule.objects.create(
            scope="serial", match_pattern=r"^X(.+)$", replacement=r"\1", manufacturer=rule_maker
        )
        NormalizationRule.objects.create(
            scope="serial", match_pattern=r"^Y(.+)$", replacement=r"\1", manufacturer=owner_maker
        )
        old_master = make_device_with_module_bays(f"{prefix}-old-master", [], manufacturer=plain_maker)
        new_master = make_device_with_module_bays(f"{prefix}-new-master", [], manufacturer=rule_maker)
        # The snapshot owner is a third member, so the stamp of its own maker differs from the new master's.
        device = make_device_with_module_bays(f"{prefix}-owner", [], manufacturer=owner_maker)
        chassis = make_virtual_chassis(f"{prefix}-chassis", old_master, new_master, device)
        VirtualChassis.objects.filter(pk=chassis.pk).update(master=old_master)
        device.virtual_chassis = VirtualChassis.objects.get(pk=chassis.pk)
        VirtualChassis.objects.filter(pk=chassis.pk).update(master=new_master)
        return device, rule_maker

    def test_the_stamp_reads_the_current_master_not_a_cached_chassis(self):
        """A master set with QuerySet.update() leaves the loaded chassis stale; the stamp must follow the database."""
        from django.core.cache import cache

        from netbox_librenms_plugin.inventory_policy import load_inventory_policy
        from netbox_librenms_plugin.sync_cache import module_snapshot_serial_context
        from netbox_librenms_plugin.views.sync.modules import InstallSelectedView

        device, rule_maker = self._new_master_with_a_stale_chassis("seed-stamp")
        request = make_request("post", {"server_key": "default"})
        view = make_view(InstallSelectedView, request, librenms_api=SimpleNamespace(server_key="default"))

        key = seed_inventory(view, device, [], librenms_id=7)
        try:
            stamp = module_snapshot_serial_context(load_inventory_policy(device.pk), device)
            assert stamp.manufacturer_id == rule_maker.pk
            assert cache.get(key)["serial_context"] == stamp.fingerprint
        finally:
            cache.delete(key)

    def test_the_trusted_payload_stamp_reads_the_current_master_not_a_cached_chassis(self):
        """The trusted payload helper must stamp the rules of the master that the database holds."""
        from netbox_librenms_plugin.inventory_policy import load_inventory_policy
        from netbox_librenms_plugin.sync_cache import module_snapshot_serial_context
        from netbox_librenms_plugin.tests.view_test_helpers import trusted_module_inventory_payload

        device, rule_maker = self._new_master_with_a_stale_chassis("trusted-stamp")

        payload = trusted_module_inventory_payload(device, [], librenms_id=8)

        stamp = module_snapshot_serial_context(load_inventory_policy(device.pk), device)
        assert stamp.manufacturer_id == rule_maker.pk
        assert payload["serial_context"] == stamp.fingerprint

    def test_the_trusted_payload_helper_leaves_cf_recomputable(self):
        """Assigning custom_field_data to cf would alias raw JSON into the cached property."""
        from netbox_librenms_plugin.tests.view_test_helpers import trusted_module_inventory_payload

        view, device = self._view_and_device("trusted-payload-cf", 11)
        stale_cf = device.cf
        trusted_module_inventory_payload(device, [], server_key="default", librenms_id=12)

        # cf is a cached_property over the APPLICABLE custom fields, not the raw column, so it
        # must recompute rather than be the same object the write went into.
        assert device.cf is not stale_cf
        assert device.cf is not device.custom_field_data
        # The contract is NetBox's cf cache itself, which no mapping helper reads.
        cached = device.cf["librenms_id"]  # nosemgrep: no-stored-mapping-access
        assert cached == stored_mapping_for_test(device) == {"default": 12}

    def test_the_helper_refuses_to_seed_without_a_librenms_id(self):
        """A defaulted id would cache an entry the reader always rejects, faking a cache miss."""
        view, device = self._view_and_device("seed-inventory-no-id", 7)

        with pytest.raises(TypeError, match="librenms_id"):
            seed_inventory(view, device, [])


@pytest.mark.django_db
class TestWritersCheckTheOobLinkOfTheSnapshot:
    """A writer reads a snapshot only when the table would: the OOB controller link must match too."""

    @staticmethod
    def _link(device, link):
        from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping, seed_stored_mapping

        if link == "linked":
            seed_mapping(device, "default", oob=999)
        elif link == "corrupt":
            # The custom field is editable in the NetBox UI and API, so a corrupt id is real state.
            seed_stored_mapping(device, {"default": {"id": 7, "oob": {"id": "not-a-number", "type": "oob"}}}, save=True)

    @pytest.mark.parametrize(
        ("cached_oob", "link", "readable"),
        [
            (None, "none", True),
            (999, "linked", True),
            (None, "linked", False),
            (999, "none", False),
            (998, "linked", False),
            (None, "corrupt", False),
        ],
    )
    def test_the_reader_follows_the_table_fingerprint(self, cached_oob, link, readable):
        from netbox_librenms_plugin.serial_identity import SerialRules
        from django.core.cache import cache

        from netbox_librenms_plugin.sync_cache import cached_module_inventory
        from netbox_librenms_plugin.views.sync.modules import _get_cached_module_snapshot

        view, device = TestSeedInventoryMatchesTheReaderContract._view_and_device(f"oob-reader-{link}", 7)
        inventory = [{"entPhysicalIndex": 1, "entPhysicalName": "Bay 1"}]
        cache.set(
            view.get_cache_key(device, "inventory", server_key="default"),
            module_inventory_cache_payload(
                inventory,
                7,
                cached_oob,
                serial_context=SerialRules.load().for_device(device),
                transceivers_ambiguous=False,
            ),
        )
        self._link(device, link)

        snapshot = _get_cached_module_snapshot(device, "default", view.get_cache_key)
        # A writer tests the snapshot itself for None, so a rejected one must not read as an empty payload.
        if readable:
            assert cached_module_inventory(snapshot) == inventory
        else:
            assert snapshot is None

    def test_install_selected_refuses_a_snapshot_built_before_an_oob_link(self):
        from dcim.models import Device, Interface, Module, ModuleBay, ModuleType

        from netbox_librenms_plugin.tests.conftest import make_device_with_module_bays, make_module_type_with_bays
        from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping
        from netbox_librenms_plugin.tests.view_test_helpers import make_user_with_perms
        from netbox_librenms_plugin.views.sync.modules import InstallSelectedView

        device = make_device_with_module_bays("oob-relinked-install", ["Slot 1"])
        seed_mapping(device, "default", own=7)
        make_module_type_with_bays("OOB-CARD")
        inventory = [
            {
                "entPhysicalIndex": 2,
                "entPhysicalClass": "module",
                "entPhysicalName": "Slot 1",
                "entPhysicalModelName": "OOB-CARD",
                "entPhysicalSerialNum": "SN-OOB-CARD",
                "entPhysicalContainedIn": 0,
            }
        ]
        user = make_user_with_perms(
            "oob-relinked-install",
            [
                ("view", Device),
                ("view", ModuleBay),
                ("view", ModuleType),
                ("add", Module),
                ("add", Interface),
                ("change", Interface),
                ("delete", Interface),
            ],
        )
        seed_inventory(InstallSelectedView(), device, inventory, librenms_id=7)
        # The page renders before the OOB link, so its manifest names the snapshot built without it.
        fields = _rendered_manifest(device, user)
        request = make_request("post", {**fields, "select": ["2"]}, user=user)
        view = make_view(InstallSelectedView, request, librenms_api=SimpleNamespace(server_key="default"))
        self._link(device, "linked")

        _post(view, request, pk=device.pk)

        assert CACHE_MISS_TEXT in message_texts(request)
        assert not Module.objects.filter(device=device).exists()


@pytest.mark.django_db
class TestEmptyInventoryIsNotACacheMiss:
    """A refreshed device whose LibreNMS inventory is empty is data, not a missing snapshot."""

    def test_install_selected_reports_no_match_rather_than_a_missing_snapshot(self):
        from dcim.models import Device, Interface, Module, ModuleBay, ModuleType
        from django.core.cache import cache

        from netbox_librenms_plugin.tests.conftest import make_device
        from netbox_librenms_plugin.tests.view_test_helpers import make_user_with_perms
        from netbox_librenms_plugin.views.sync.modules import InstallSelectedView

        device = make_device("empty-inventory-install", librenms_cf={"default": 7})
        user = make_user_with_perms(
            "empty-inventory-install",
            [
                ("view", Device),
                ("view", ModuleBay),
                ("view", ModuleType),
                ("add", Module),
                ("add", Interface),
                ("change", Interface),
                ("delete", Interface),
            ],
        )
        key = seed_inventory(InstallSelectedView(), device, [], librenms_id=7)
        fields = _rendered_manifest(device, user)
        request = make_request("post", {**fields, "select": ["100"]}, user=user)
        view = make_view(InstallSelectedView, request, librenms_api=SimpleNamespace(server_key="default"))

        try:
            _post(view, request, pk=device.pk)
        finally:
            cache.delete(key)

        texts = message_texts(request)
        assert CACHE_MISS_TEXT not in texts, (
            f"a valid empty inventory was reported as a cache miss; messages were {texts}"
        )
        # The table rendered no row, so its manifest offers none.
        assert any(text.startswith("Nothing was installed: the Modules table does not offer 100") for text in texts), (
            texts
        )

    def test_absent_snapshot_still_reports_a_cache_miss(self):
        """Positive control: with no cache entry at all the miss message must still fire."""
        from dcim.models import Device, Interface, Module, ModuleBay, ModuleType

        from netbox_librenms_plugin.tests.conftest import make_device
        from netbox_librenms_plugin.tests.view_test_helpers import make_user_with_perms
        from netbox_librenms_plugin.views.sync.modules import InstallSelectedView

        device = make_device("absent-inventory-install", librenms_cf={"default": 7})
        user = make_user_with_perms(
            "absent-inventory-install",
            [
                ("view", Device),
                ("view", ModuleBay),
                ("view", ModuleType),
                ("add", Module),
                ("add", Interface),
                ("change", Interface),
                ("delete", Interface),
            ],
        )
        request = make_request("post", {"select": ["100"], "server_key": "default"}, user=user)
        view = make_view(InstallSelectedView, request, librenms_api=SimpleNamespace(server_key="default"))

        _post(view, request, pk=device.pk)

        assert CACHE_MISS_TEXT in message_texts(request)

    def test_install_branch_reads_an_empty_snapshot_rather_than_a_missing_one(self):
        from dcim.models import Device, Interface, Module, ModuleBay, ModuleType
        from django.core.cache import cache

        from netbox_librenms_plugin.tests.conftest import make_device
        from netbox_librenms_plugin.tests.view_test_helpers import make_user_with_perms
        from netbox_librenms_plugin.views.sync.modules import InstallBranchView

        device = make_device("empty-inventory-branch", librenms_cf={"default": 7})
        user = make_user_with_perms(
            "empty-inventory-branch",
            [
                ("view", Device),
                ("view", ModuleBay),
                ("view", ModuleType),
                ("add", Module),
                ("add", Interface),
                ("change", Interface),
                ("delete", Interface),
            ],
        )
        # An empty snapshot renders no branch, so the post has no grant; the writer refuses it as stale, not as missing.
        request = make_request(
            "post",
            {"parent_index": "100", "server_key": "default", "selected_device_id": str(device.pk)},
            user=user,
        )
        view = make_view(InstallBranchView, request, librenms_api=SimpleNamespace(server_key="default"))
        key = seed_inventory(view, device, [], librenms_id=7)

        try:
            _post(view, request, pk=device.pk)
        finally:
            cache.delete(key)

        texts = message_texts(request)
        assert CACHE_MISS_TEXT not in texts, texts
        assert GrantRefusal.STALE.message in texts, texts


@pytest.mark.django_db
class TestReplaceReadsAreStalenessChecked:
    """The replace/preview readers must honour the same librenms_id fingerprint as the table."""

    @staticmethod
    def _inventory(ent_index=100, model="Foreign Model", serial="FOREIGN-SERIAL"):
        return [
            {
                "entPhysicalIndex": ent_index,
                "entPhysicalClass": "module",
                "entPhysicalModelName": model,
                "entPhysicalSerialNum": serial,
                "entPhysicalContainedIn": 0,
            }
        ]

    def test_replace_rejects_inventory_cached_for_a_different_librenms_device(self):
        from dcim.models import Device, Interface, Module, ModuleBay, ModuleType
        from django.core.cache import cache

        from netbox_librenms_plugin.tests.conftest import (
            install_module,
            make_device,
            make_module_bay,
            make_module_type,
        )
        from netbox_librenms_plugin.tests.view_test_helpers import make_user_with_perms
        from netbox_librenms_plugin.views.sync.modules import ReplaceModuleView

        device = make_device("replace-stale-fingerprint", librenms_cf={"default": 7})
        make_module_bay(device, "Bay 1")
        module = install_module(device, "Bay 1", "Installed Model", serial="INSTALLED")
        # A resolvable type, so the staleness guard is the only thing that can stop the write.
        make_module_type("Foreign Model", manufacturer=device.device_type.manufacturer)
        user = make_user_with_perms(
            "replace-stale-fingerprint",
            [
                ("view", Device),
                ("view", ModuleType),
                ("add", Module),
                ("change", Module),
                ("delete", Module),
                ("add", Interface),
                ("change", Interface),
                ("delete", Interface),
                ("view", ModuleBay),
            ],
        )
        request = make_request(
            "post",
            {"module_id": str(module.pk), "ent_index": "100", "server_key": "default"},
            user=user,
        )
        view = make_view(ReplaceModuleView, request, librenms_api=SimpleNamespace(server_key="default"))
        # The device is linked to LibreNMS id 7; the snapshot was built for id 999.
        key = seed_inventory(view, device, self._inventory(), librenms_id=999)

        try:
            _post(view, request, pk=device.pk)
        finally:
            cache.delete(key)

        assert Module.objects.filter(pk=module.pk, serial="INSTALLED").exists(), (
            "inventory cached for another LibreNMS device was applied to this device"
        )
        assert CACHE_MISS_TEXT in message_texts(request)


@pytest.mark.django_db
class TestTrustedPayloadMatchesTheDeviceMapping:
    """The payload fingerprint must equal the mapping the helper actually wrote."""

    @pytest.mark.parametrize(
        ("case", "librenms_cf", "librenms_id"),
        [
            ("legacy-bare-integer", 42, 7),
            ("non-positive-id", {"default": 3}, 0),
        ],
    )
    def test_a_declined_mapping_write_fails_the_helper(self, case, librenms_cf, librenms_id):
        from netbox_librenms_plugin.tests.conftest import make_device
        from netbox_librenms_plugin.tests.view_test_helpers import trusted_module_inventory_payload

        device = make_device(f"trusted-payload-{case}", librenms_cf=librenms_cf)

        with pytest.raises(ValueError, match="skipped the seed"):
            trusted_module_inventory_payload(device, [], librenms_id=librenms_id)

    def test_a_written_mapping_still_returns_the_payload(self):
        """Positive control: the guard must not reject the ordinary path."""
        from netbox_librenms_plugin.serial_identity import SerialRules
        from netbox_librenms_plugin.tests.conftest import make_device
        from netbox_librenms_plugin.tests.view_test_helpers import trusted_module_inventory_payload

        device = make_device("trusted-payload-ok", librenms_cf={"default": 3})

        payload = trusted_module_inventory_payload(device, [{"index": 1}], librenms_id=9)

        assert payload == module_inventory_cache_payload(
            [{"index": 1}], 9, None, serial_context=SerialRules.load().for_device(device), transceivers_ambiguous=False
        )

    def test_a_written_mapping_refreshes_the_cached_custom_field_value(self):
        """The helper must verify a write against current custom field data."""
        from netbox_librenms_plugin.serial_identity import SerialRules
        from netbox_librenms_plugin.tests.conftest import make_device
        from netbox_librenms_plugin.tests.view_test_helpers import trusted_module_inventory_payload

        device = make_device("trusted-payload-cached")
        assert read_mapping(device).own_id("default") is None

        payload = trusted_module_inventory_payload(device, [{"index": 1}], librenms_id=9)

        assert payload == module_inventory_cache_payload(
            [{"index": 1}], 9, None, serial_context=SerialRules.load().for_device(device), transceivers_ambiguous=False
        )
