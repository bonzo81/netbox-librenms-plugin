"""Real database and cache tests for module preview, replacement, and movement."""

from types import SimpleNamespace

from unittest.mock import patch

import pytest
from django.core.cache import cache

from netbox_librenms_plugin.tests.conftest import (
    make_device,
    make_interface,
    make_module_bay,
    make_module_type,
    make_superuser,
)
from netbox_librenms_plugin.utils import netbox_relocates_module_subtree
from netbox_librenms_plugin.tests.view_test_helpers import (
    assert_titled_icons_are_named,
    assert_update_logged,
    change_logging,
    get as view_get,
    make_request,
    make_user_with_perms,
    make_view,
    message_texts,
    move_offer_fields,
    post as view_post,
    rendered_modal_form,
    rendered_preview_query,
    trusted_module_inventory_payload,
)


pytestmark = pytest.mark.django_db


# NetBox's Module._save_existing() reads the module row with only() these fields and FOR UPDATE.
_NETBOX_LOCKED_MODULE_READ = 'SELECT "dcim_module"."id", "dcim_module"."device_id", "dcim_module"."module_bay_id"'


def _module(device, bay, module_type, serial):
    from dcim.models import Module

    return Module.objects.create(
        device=device,
        module_bay=bay,
        module_type=module_type,
        serial=serial,
        status="active",
    )


def _view(view_class, request):
    return make_view(
        view_class,
        request,
        librenms_api=SimpleNamespace(server_key="default"),
    )


def _cache_inventory(view, device, inventory):
    cache_key = view.get_cache_key(device, "inventory", server_key="default")
    cache.set(
        cache_key,
        trusted_module_inventory_payload(device, inventory),
        timeout=300,
    )
    return cache_key


def _cache_preview(view, device, inventory, request):
    """Cache *inventory* and add the preview grant that the rendered Replace button of the requested row carries."""
    cache_key = _cache_inventory(view, device, inventory)
    query = rendered_preview_query(device, request.GET["ent_index"], user=request.user)
    assert query["module_id"] == request.GET["module_id"]
    request.GET = request.GET.copy()
    request.GET["inventory_binding"] = query["inventory_binding"]
    return cache_key


def _row(index, bay, model, serial, **extra):
    """Return an inventory row that the bay matcher places in *bay*."""
    return {
        "entPhysicalIndex": index,
        "entPhysicalClass": "module",
        "entPhysicalName": bay.name,
        "entPhysicalModelName": model,
        "entPhysicalSerialNum": serial,
        **extra,
    }


class TestModuleMismatchPreviewView:
    def _setup(self, tag, *, installed_model="INSTALLED", librenms_model=None, installed_serial="OLD", serial="NEW"):
        from netbox_librenms_plugin.views.sync.modules import ModuleMismatchPreviewView

        device = make_device(f"preview-{tag}")
        module_type = make_module_type(f"{installed_model}-{tag}")
        bay = make_module_bay(device, f"Preview Bay {tag}")
        installed = _module(device, bay, module_type, installed_serial)
        request = make_request(
            "get",
            {"module_id": str(installed.pk), "ent_index": "100", "server_key": "default"},
        )
        view = _view(ModuleMismatchPreviewView, request)
        inventory = [_row(100, bay, librenms_model or module_type.model, serial)]
        return device, installed, request, view, inventory

    def test_the_preview_shows_the_librenms_serial_and_no_mismatch_for_a_legacy_stored_form(self):
        """
        Juniper reports "S/N NS123"; an older release stored the rule output "NS123".

        The serial rules name one part with both texts, so the preview is no serial mismatch.
        """
        from dcim.models import Module

        device, installed, request, view, inventory = self._setup("marker", installed_serial="OLD", serial="S/N NS123")
        cache_key = _cache_preview(view, device, inventory, request)
        # The legacy stored form lands after the page renders, so the module agrees with its row.
        Module.objects.filter(pk=installed.pk).update(serial="NS123")
        try:
            response = view_get(view, request, pk=device.pk)
        finally:
            cache.delete(cache_key)

        html = response.content.decode()
        assert response.status_code == 200
        assert "S/N NS123" in html
        # The reported symptom: the row read as a serial mismatch against itself.
        assert "Only the serial differs" not in html

    @pytest.mark.parametrize(("held", "offered"), [("S/N ABC123", False), ("OTHER123", True)])
    def test_the_preview_offers_no_serial_write_beside_a_legacy_row(self, held, offered):
        """An earlier release stored "S/N S/N ABC123" as its rule output "S/N ABC123"; both writers refuse beside it."""
        from netbox_librenms_plugin.models import NormalizationRule
        from netbox_librenms_plugin.tests.view_test_helpers import module_tab_forms

        NormalizationRule.objects.get_or_create(
            scope="serial", match_pattern=r"^S/N\s+(.+)$", manufacturer=None, defaults={"replacement": r"\1"}
        )
        device, installed, request, view, inventory = self._setup(f"legacy-{offered}", serial="S/N S/N ABC123")
        _module(device, make_module_bay(device, f"Preview Sibling {offered}"), installed.module_type, held)
        cache_key = _cache_preview(view, device, inventory, request)
        try:
            response = view_get(view, request, pk=device.pk)
        finally:
            cache.delete(cache_key)

        assert response.status_code == 200
        actions = [form["action"] for form in module_tab_forms(response.content.decode()).forms]
        assert any("update-module-serial" in action for action in actions) is offered
        assert any("replace-module" in action for action in actions) is offered

    @pytest.mark.parametrize(("serial", "identity"), [("12", False), ("", False), ("NEW123", True)])
    def test_the_preview_says_why_a_serial_without_identity_offers_no_serial_update(self, serial, identity):
        """The serial-only form is hidden for a serial that identifies no hardware, and its alert names the reason."""
        import re

        from dcim.models import Module
        from django.utils.html import escape

        from netbox_librenms_plugin.tests.view_test_helpers import module_tab_forms
        from netbox_librenms_plugin.views.base.modules_view import MODULE_SERIAL_NO_IDENTITY, NO_INCOMING_SERIAL_MESSAGE

        reported = make_module_type(f"REPORTED-identity-{serial or 'blank'}")
        device, installed, request, view, inventory = self._setup(
            f"identity-{serial or 'blank'}", librenms_model=reported.model, serial=serial
        )
        # The page offers the dialog for the type mismatch; the module gets the reported type before the dialog opens.
        cache_key = _cache_preview(view, device, inventory, request)
        Module.objects.filter(pk=installed.pk).update(module_type=reported)
        try:
            response = view_get(view, request, pk=device.pk)
        finally:
            cache.delete(cache_key)

        assert response.status_code == 200
        html = response.content.decode()
        actions = [form["action"] for form in module_tab_forms(html).forms]
        assert any("update-module-serial" in action for action in actions) is identity
        alert = re.search(r"data-serial-refusal>(.*?)</div>\s*</div>", html, re.S)
        assert (alert is not None) is (not identity)
        if not identity:
            reason = MODULE_SERIAL_NO_IDENTITY.format(serial=serial) if serial else NO_INCOMING_SERIAL_MESSAGE
            assert escape(reason) in alert.group(1)

    @pytest.mark.parametrize(("serial", "fits"), [("N" * 50, True), ("N" * 51, False)])
    def test_the_preview_offers_no_serial_write_for_a_serial_that_does_not_fit(self, serial, fits):
        """The serial field holds 50 characters, and both the serial update and Replace store the LibreNMS text."""
        from django.utils.html import escape

        from netbox_librenms_plugin.tests.view_test_helpers import module_tab_forms

        device, _installed, request, view, inventory = self._setup(f"fit-{fits}", serial=serial)
        cache_key = _cache_preview(view, device, inventory, request)
        try:
            response = view_get(view, request, pk=device.pk)
        finally:
            cache.delete(cache_key)

        assert response.status_code == 200
        html = response.content.decode()
        assert serial in html
        actions = [form["action"] for form in module_tab_forms(html).forms]
        assert any("update-module-serial" in action for action in actions) is fits
        assert any("replace-module" in action for action in actions) is fits
        reason = "The LibreNMS serial has 51 characters; the field holds at most 50."
        assert (escape(reason) in html) is (not fits)

    def test_the_preview_of_a_type_mismatch_shows_a_serial_with_an_unpaired_surrogate(self):
        """UTF-8 cannot encode an unpaired surrogate from a JSON escape, so the dialog shows a replacement character."""
        reported_type = make_module_type("SURROGATE-REPORTED-TYPE")
        device, _installed, request, view, inventory = self._setup(
            "surrogate", librenms_model=reported_type.model, serial="ABC\ud800DEF"
        )
        cache_key = _cache_preview(view, device, inventory, request)
        try:
            response = view_get(view, request, pk=device.pk)
        finally:
            cache.delete(cache_key)

        assert response.status_code == 200
        assert "ABC\ufffdDEF" in response.content.decode()

    def test_the_recognised_type_icon_is_named(self):
        device, installed, request, view, inventory = self._setup("named-icon")
        cache_key = _cache_preview(view, device, inventory, request)
        try:
            response = view_get(view, request, pk=device.pk)
        finally:
            cache.delete(cache_key)

        assert response.status_code == 200
        icons = assert_titled_icons_are_named(response.content.decode())
        assert any("mdi-check-decagram" in icon["class"] for icon in icons)

    def test_the_preview_refuses_an_oob_row_named_with_the_grant_of_a_host_row(self):
        """OOB-controller inventory renders no Replace button, so a crafted index for it carries another row's grant."""
        from netbox_librenms_plugin.module_grants import GrantRefusal

        device, _installed, request, view, inventory = self._setup("oob")
        inventory.append({**inventory[0], "entPhysicalIndex": 200, "_source": "oob"})
        cache_key = _cache_preview(view, device, inventory, request)
        request.GET["ent_index"] = "200"
        try:
            response = view_get(view, request, pk=device.pk)
        finally:
            cache.delete(cache_key)

        assert response.status_code == 400
        assert GrantRefusal.STALE.message in response.content.decode()

    @pytest.mark.parametrize(
        "query",
        [
            {},
            {"module_id": "1", "ent_index": "not-an-integer"},
        ],
    )
    def test_invalid_parameters_return_400(self, query):
        from netbox_librenms_plugin.views.sync.modules import ModuleMismatchPreviewView

        device = make_device(f"preview-invalid-{len(query)}")
        request = make_request("get", query)

        response = view_get(_view(ModuleMismatchPreviewView, request), request, pk=device.pk)

        assert response.status_code == 400

    def test_missing_or_unmatched_cache_entry_returns_400(self):
        device, _installed, request, view, inventory = self._setup("cache")

        assert view_get(view, request, pk=device.pk).status_code == 400
        cache_key = _cache_preview(view, device, inventory, request)
        request.GET = request.GET.copy()
        request.GET["ent_index"] = "999"
        try:
            assert view_get(view, request, pk=device.pk).status_code == 400
        finally:
            cache.delete(cache_key)

    def test_exact_real_module_type_renders_the_match_badge(self):
        device, _installed, request, view, inventory = self._setup("matched")
        cache_key = _cache_preview(view, device, inventory, request)
        try:
            response = view_get(view, request, pk=device.pk)
        finally:
            cache.delete(cache_key)

        html = response.content.decode()
        assert response.status_code == 200
        assert "mdi-check-decagram" in html
        assert "NEW" in html

    def test_real_mapping_can_match_a_different_librenms_model_string(self):
        from netbox_librenms_plugin.models import ModuleTypeMapping

        device, installed, request, view, inventory = self._setup(
            "mapped",
            installed_model="MAPPED-TYPE",
            librenms_model="LIBRENMS-PART-NUMBER",
            installed_serial="",
            serial="MAPPED-SERIAL",
        )
        ModuleTypeMapping.objects.create(
            librenms_model="LIBRENMS-PART-NUMBER",
            netbox_module_type=installed.module_type,
            manufacturer=device.device_type.manufacturer,
        )
        cache_key = _cache_preview(view, device, inventory, request)
        try:
            response = view_get(view, request, pk=device.pk)
        finally:
            cache.delete(cache_key)

        html = response.content.decode()
        assert "mdi-check-decagram" in html
        assert "Recognised as NetBox module type MAPPED-TYPE-mapped" in html
        assert "LIBRENMS-PART-NUMBER" in html

    def test_different_mapped_type_renders_the_mismatch_path(self):
        from netbox_librenms_plugin.models import ModuleTypeMapping

        device, installed, request, view, inventory = self._setup(
            "different",
            installed_model="INSTALLED-TYPE",
            librenms_model="OTHER-PART",
        )
        other_type = make_module_type("OTHER-TYPE-different")
        ModuleTypeMapping.objects.create(
            librenms_model="OTHER-PART",
            netbox_module_type=other_type,
            manufacturer=device.device_type.manufacturer,
        )
        cache_key = _cache_preview(view, device, inventory, request)
        try:
            response = view_get(view, request, pk=device.pk)
        finally:
            cache.delete(cache_key)

        html = response.content.decode()
        assert installed.module_type != other_type
        assert "mdi-check-decagram" not in html
        assert "Different module type" in html

    def test_serial_conflict_is_derived_from_the_real_module_table(self):
        device, _installed, request, view, inventory = self._setup("conflict", serial="CONFLICT-SERIAL")
        other_device = make_device("preview-conflict-owner")
        other_type = make_module_type("PREVIEW-CONFLICT-TYPE")
        other_bay = make_module_bay(other_device, "Conflict Bay")
        conflict = _module(other_device, other_bay, other_type, "CONFLICT-SERIAL")
        cache_key = _cache_preview(view, device, inventory, request)
        try:
            response = view_get(view, request, pk=device.pk)
        finally:
            cache.delete(cache_key)

        html = response.content.decode()
        assert str(conflict.device) in html
        assert "CONFLICT-SERIAL" in html

    def test_a_conflict_on_a_device_the_viewer_cannot_see_is_not_named(self):
        """A viewer of the Module who cannot view its Device gets the hidden-conflict text, not the Device and bay."""
        from dcim.models import Device, Module, ModuleBay, ModuleType

        from netbox_librenms_plugin.tests.view_test_helpers import grant
        from netbox_librenms_plugin.views.sync.modules import ModuleMismatchPreviewView

        device, installed, _request, _view_unused, inventory = self._setup("hidden-device", serial="HIDDEN-SERIAL")
        other_device = make_device("preview-hidden-device-owner")
        _module(
            other_device,
            make_module_bay(other_device, "Hidden Owner Bay"),
            make_module_type("HIDDEN-T"),
            "HIDDEN-SERIAL",
        )
        user = make_user_with_perms(
            "preview-hidden-device",
            [
                ("view", Module),
                ("add", Module),
                ("change", Module),
                ("delete", Module),
                ("view", ModuleBay),
                ("view", ModuleType),
            ],
        )
        user = grant(user, "view", Device, constraints={"name": device.name})
        request = make_request(
            "get", {"module_id": str(installed.pk), "ent_index": "100", "server_key": "default"}, user=user
        )
        view = _view(ModuleMismatchPreviewView, request)
        cache_key = _cache_preview(view, device, inventory, request)
        try:
            response = view_get(view, request, pk=device.pk)
        finally:
            cache.delete(cache_key)

        html = response.content.decode()
        assert response.status_code == 200
        assert other_device.name not in html
        assert "Hidden Owner Bay" not in html
        assert 'name="conflict_module_id"' not in html


class TestReplaceModuleView:
    def _setup(self, tag, *, new_serial="NEW-SERIAL", item_extra=None):
        from dcim.models import Module

        device = make_device(f"replace-{tag}")
        old_type = make_module_type(f"REPLACE-OLD-{tag}")
        new_type = make_module_type(f"REPLACE-NEW-{tag}")
        bay = make_module_bay(device, f"Replace Bay {tag}")
        installed = _module(device, bay, old_type, f"OLD-SERIAL-{tag}")
        inventory = [_row(100, bay, new_type.model, new_serial, **(item_extra or {}))]
        return Module, device, old_type, new_type, bay, installed, inventory

    @staticmethod
    def _post(device, inventory, *, user=None, ent_index=100):
        """Cache *inventory*, then post the Replace form of the modal that the rendered row opens."""
        from netbox_librenms_plugin.views.sync.modules import ReplaceModuleView

        user = user or make_superuser()
        cache_key = _cache_inventory(ReplaceModuleView(), device, inventory)
        _action, fields = rendered_modal_form(device, ent_index, "replace-module", user=user)
        request = make_request("post", fields, user=user)
        return request, _view(ReplaceModuleView, request), cache_key

    def test_the_replacement_stores_the_librenms_text(self):
        """The replacement stores what the install path writes for the same inventory row: the LibreNMS text."""
        Module, device, _old_type, _new_type, bay, _installed, inventory = self._setup("marker", new_serial="S/N NS123")
        request, view, cache_key = self._post(device, inventory)
        try:
            response = view_post(view, request, pk=device.pk)
        finally:
            cache.delete(cache_key)

        assert response.status_code == 302
        assert Module.objects.get(device=device, module_bay=bay).serial == "S/N NS123"

    def test_a_database_error_in_the_bind_keeps_the_replacement(self):
        """The bind's own savepoint takes a real PostgreSQL error; the replacement still commits."""
        from netbox_librenms_plugin.tests.lock_conflict_helpers import aborting_statement

        Module, device, _old_type, new_type, bay, installed, inventory = self._setup(
            "bind-error", item_extra={"_librenms_port_id": 6690, "_librenms_ifname": "Ethernet69"}
        )
        interface = make_interface(device, "Ethernet69")
        request, view, cache_key = self._post(device, inventory)
        try:
            with aborting_statement(lambda sql, params: sql.startswith('UPDATE "dcim_interface"')) as failed:
                response = view_post(view, request, pk=device.pk)
        finally:
            cache.delete(cache_key)

        interface.refresh_from_db()
        assert failed, "precondition: the bind wrote the interface"
        assert response.status_code == 302
        assert not Module.objects.filter(pk=installed.pk).exists()
        assert Module.objects.get(device=device, module_bay=bay).module_type == new_type
        assert interface.module_id is None
        assert any("interface binding was skipped: unexpected error" in text for text in message_texts(request))

    def test_a_rule_that_leaves_padding_still_keys_the_stored_serial(self):
        """A serial rule is operator-written, so it can drop a prefix and leave the space behind; the key is trimmed."""
        from netbox_librenms_plugin.models import NormalizationRule
        from netbox_librenms_plugin.serial_identity import resolve_module

        NormalizationRule.objects.filter(scope=NormalizationRule.SCOPE_SERIAL).delete()
        NormalizationRule.objects.create(
            scope=NormalizationRule.SCOPE_SERIAL,
            match_pattern=r"^S/N(.+)$",
            replacement=r"\1",
            priority=100,
        )
        Module, device, _old_type, _new_type, bay, _installed, inventory = self._setup("padded", new_serial="S/N NS123")
        request, view, cache_key = self._post(device, inventory)
        try:
            view_post(view, request, pk=device.pk)
        finally:
            cache.delete(cache_key)

        stored = Module.objects.get(device=device, module_bay=bay)
        assert stored.serial == "S/N NS123"
        assert resolve_module("NS123").object == stored

    def test_an_oob_row_named_with_the_grant_of_a_host_row_cannot_replace_the_module(self):
        """A crafted POST naming an OOB row's index deleted the real module; the grant now names the host row only."""
        from netbox_librenms_plugin.module_grants import GrantRefusal

        Module, device, old_type, _new_type, bay, installed, inventory = self._setup("oob")
        inventory.append({**inventory[0], "entPhysicalIndex": 200, "_source": "oob"})
        request, view, cache_key = self._post(device, inventory)
        request.POST = request.POST.copy()
        request.POST["ent_index"] = "200"
        try:
            view_post(view, request, pk=device.pk)
        finally:
            cache.delete(cache_key)

        installed.refresh_from_db()
        assert installed.module_type == old_type
        assert Module.objects.filter(device=device, module_bay=bay).count() == 1
        assert message_texts(request, "error") == [GrantRefusal.STALE.message]

    def test_invalid_parameters_and_missing_cache_redirect_with_errors(self):
        from netbox_librenms_plugin.views.sync.modules import ReplaceModuleView

        device = make_device("replace-invalid")
        invalid_request = make_request("post", {})
        invalid_response = view_post(_view(ReplaceModuleView, invalid_request), invalid_request, pk=device.pk)
        assert invalid_response.status_code == 302
        assert any("Missing or invalid" in text for text in message_texts(invalid_request))

        _Module, device, _old, _new, _bay, _installed, inventory = self._setup("no-cache")
        request, view, cache_key = self._post(device, inventory)
        # The snapshot expires between the render and the click.
        cache.delete(cache_key)
        response = view_post(view, request, pk=device.pk)
        assert response.status_code == 302
        assert any("cache" in text.lower() for text in message_texts(request))

    def test_replacement_deletes_the_old_row_and_creates_the_real_new_module(self):
        Module, device, old_type, new_type, bay, installed, inventory = self._setup("success")
        request, view, cache_key = self._post(device, inventory)
        try:
            response = view_post(view, request, pk=device.pk)
        finally:
            cache.delete(cache_key)

        assert response.status_code == 302
        assert not Module.objects.filter(pk=installed.pk).exists()
        replacement = Module.objects.get(device=device, module_bay=bay)
        assert replacement.module_type == new_type
        assert replacement.serial == "NEW-SERIAL"
        assert any(f"Replaced {old_type.model} with {new_type.model}" in text for text in message_texts(request))

    def test_replacement_refuses_an_inventory_index_reused_after_preview(self):
        """A replacement must not use a new row that reused the previewed inventory index."""
        from netbox_librenms_plugin.module_grants import GrantRefusal

        Module, device, old_type, _new_type, bay, installed, inventory = self._setup("stale")
        replacement_type = make_module_type("REPLACE-REUSED-TYPE")
        replacement_inventory = [
            {
                **inventory[0],
                "entPhysicalModelName": replacement_type.model,
                "entPhysicalSerialNum": "REUSED-SERIAL",
            }
        ]
        request, view, _rendered_key = self._post(device, inventory)
        cache_key = _cache_inventory(view, device, replacement_inventory)
        try:
            response = view_post(view, request, pk=device.pk)
        finally:
            cache.delete(cache_key)

        installed.refresh_from_db()
        assert response.status_code == 302
        assert installed.module_type == old_type
        assert installed.module_bay == bay
        assert Module.objects.filter(device=device, module_bay=bay).count() == 1
        assert GrantRefusal.SNAPSHOT.message in message_texts(request, "error")

    def test_replacement_removes_the_single_real_serial_conflict(self):
        Module, device, _old_type, new_type, bay, installed, inventory = self._setup(
            "conflict",
            new_serial="SHARED-NEW-SERIAL",
        )
        conflict_device = make_device("replace-conflict-owner")
        conflict_type = make_module_type("REPLACE-CONFLICT-OWNER-TYPE")
        conflict_bay = make_module_bay(conflict_device, "Replace Conflict Owner Bay")
        conflict = _module(conflict_device, conflict_bay, conflict_type, "SHARED-NEW-SERIAL")
        request, view, cache_key = self._post(device, inventory)
        try:
            response = view_post(view, request, pk=device.pk)
        finally:
            cache.delete(cache_key)

        assert response.status_code == 302
        assert not Module.objects.filter(pk__in=[installed.pk, conflict.pk]).exists()
        replacement = Module.objects.get(device=device, module_bay=bay)
        assert replacement.module_type == new_type
        assert replacement.serial == "SHARED-NEW-SERIAL"
        assert any("Removed REPLACE-CONFLICT-OWNER-TYPE" in text for text in message_texts(request, "info"))

    @pytest.mark.parametrize(("held", "refused"), [("S/N ABC123", True), ("OTHER123", False)])
    def test_replacement_refuses_a_sibling_that_stores_the_rule_output(self, held, refused):
        """An earlier release stored "S/N S/N ABC123" as its rule output "S/N ABC123", which keys again."""
        from netbox_librenms_plugin.models import NormalizationRule
        from netbox_librenms_plugin.views.sync.modules import REPLACE_HELD_ON_DEVICE

        NormalizationRule.objects.get_or_create(
            scope="serial", match_pattern=r"^S/N\s+(.+)$", manufacturer=None, defaults={"replacement": r"\1"}
        )
        Module, device, old_type, new_type, bay, installed, inventory = self._setup(
            f"legacy-{refused}", new_serial="S/N S/N ABC123"
        )
        sibling = _module(device, make_module_bay(device, f"Replace Sibling {refused}"), old_type, "PRE-RENDER-SN")
        request, view, cache_key = self._post(device, inventory)
        # The dialog offers no Replace beside the legacy row, so its serial lands after the render.
        Module.objects.filter(pk=sibling.pk).update(serial=held)
        try:
            response = view_post(view, request, pk=device.pk)
        finally:
            cache.delete(cache_key)

        assert response.status_code == 302
        replacement = Module.objects.get(device=device, module_bay=bay)
        if refused:
            assert message_texts(request, "error") == [REPLACE_HELD_ON_DEVICE.format(serial="S/N S/N ABC123")]
            assert replacement.pk == installed.pk
        else:
            assert (replacement.module_type, replacement.serial) == (new_type, "S/N S/N ABC123")
        sibling.refresh_from_db()
        assert sibling.serial == held

    def test_interface_scope_is_checked_before_the_old_module_is_deleted(self):
        from dcim.models import Device, Interface, InterfaceTemplate, Module, ModuleBay, ModuleType

        from netbox_librenms_plugin.tests.view_test_helpers import grant

        device = make_device("replace-adoption-scope")
        old_type = make_module_type("REPLACE-ADOPTION-OLD")
        new_type = make_module_type("REPLACE-ADOPTION-NEW")
        InterfaceTemplate.objects.create(module_type=new_type, name="Ethernet1", type="10gbase-x-sfpp")
        bay = make_module_bay(device, "Replace Adoption Bay")
        installed = _module(device, bay, old_type, "ADOPTION-OLD-SERIAL")
        hidden = make_interface(device, "Ethernet1", iface_type="10gbase-x-sfpp")
        user = make_user_with_perms(
            "replace-adoption-scope",
            [
                ("view", Device),
                ("view", ModuleBay),
                ("view", ModuleType),
                ("view", Module),
                ("add", Module),
                ("change", Module),
                ("delete", Module),
                ("add", Interface),
                ("delete", Interface),
            ],
        )
        user = grant(user, "change", Interface, constraints={"device__modules__isnull": True})
        inventory = [_row(100, bay, new_type.model, "ADOPTION-NEW-SERIAL")]
        request, view, cache_key = self._post(device, inventory, user=user)
        try:
            response = view_post(view, request, pk=device.pk)
        finally:
            cache.delete(cache_key)

        assert response.status_code == 302
        assert Module.objects.filter(pk=installed.pk, module_type=old_type, module_bay=bay).exists()
        assert not Module.objects.filter(device=device, module_type=new_type).exists()
        hidden.refresh_from_db()
        assert hidden.module_id is None
        assert any("not available for module adoption" in text for text in message_texts(request))

    def test_real_permission_gate_rejects_a_user_without_module_permissions(self):
        from dcim.models import Device

        from netbox_librenms_plugin.views.sync.modules import ReplaceModuleView

        device = make_device("replace-permission")
        user = make_user_with_perms("replace-permission", [("view", Device)])
        request = make_request("post", {"module_id": "1", "ent_index": "100"}, user=user)

        response = view_post(_view(ReplaceModuleView, request), request, pk=device.pk)

        assert response.status_code == 302
        assert response.url == "/"
        assert any("Missing permissions" in text for text in message_texts(request))


class TestMoveModuleView:
    def test_invalid_parameters_redirect_with_a_real_error_message(self):
        from netbox_librenms_plugin.views.sync.modules import MoveModuleView

        device = make_device("move-invalid")
        request = make_request("post", {})

        # Relocation exists from NetBox 4.7; CI also gates 4.4/4.6, where the view refuses before
        # it reads these parameters, so the assertion below would pass for the wrong reason.
        with patch("netbox_librenms_plugin.views.sync.modules.netbox_relocates_module_subtree", return_value=True):
            response = view_post(_view(MoveModuleView, request), request, pk=device.pk)

        assert response.status_code == 302
        assert any("Missing or invalid conflict_module_id/target_bay_id" in text for text in message_texts(request))

    def test_moves_a_real_module_and_removes_the_real_target_occupant(self):
        from dcim.models import Module

        from netbox_librenms_plugin.views.sync.modules import MoveModuleView

        source_device = make_device("move-source")
        target_device = make_device("move-target")
        module_type = make_module_type("MOVE-TYPE")
        occupant_type = make_module_type("MOVE-OCCUPANT-TYPE")
        source_bay = make_module_bay(source_device, "Source Bay")
        target_bay = make_module_bay(target_device, "Target Bay")
        moving = _module(source_device, source_bay, module_type, "MOVE-SERIAL")
        occupant = _module(target_device, target_bay, occupant_type, "OCCUPANT-SERIAL")
        request = make_request(
            "post",
            {
                "conflict_module_id": str(moving.pk),
                "target_bay_id": str(target_bay.pk),
                "module_id": str(occupant.pk),
                "selected_device_id": str(target_device.pk),
                "server_key": "default",
                **move_offer_fields(occupant, moving),
            },
        )

        # Relocation exists from NetBox 4.7; CI also gates 4.4/4.6, where the view refuses.
        with (
            change_logging(request),
            patch("netbox_librenms_plugin.views.sync.modules.netbox_relocates_module_subtree", return_value=True),
        ):
            response = view_post(_view(MoveModuleView, request), request, pk=target_device.pk)

        moving.refresh_from_db()
        assert response.status_code == 302
        assert moving.device == target_device
        assert moving.module_bay == target_bay
        assert_update_logged(moving, "module_bay", source_bay.pk, target_bay.pk)
        assert not Module.objects.filter(pk=occupant.pk).exists()
        assert any(
            "Moved MOVE-TYPE from move-source/Source Bay to Target Bay" in text for text in message_texts(request)
        )

    @pytest.mark.skipif(not netbox_relocates_module_subtree(), reason="NetBox moves a module from 4.7.")
    def test_a_move_that_netbox_refuses_under_its_locks_shows_netbox_s_text(self, client):
        """NetBox checks the move again under its row locks in save(); a refusal there is an AbortRequest."""
        from dcim.models import Interface, InterfaceTemplate
        from django.db import connection
        from django.urls import reverse

        source_device, target_device = make_device("move-late-source"), make_device("move-late-target")
        module_type = make_module_type("MOVE-LATE-TYPE")
        InterfaceTemplate.objects.create(module_type=module_type, name="late0", type="other")
        moving = _module(source_device, make_module_bay(source_device, "Source Bay"), module_type, "MOVE-LATE")
        target_bay = make_module_bay(target_device, "Target Bay")
        taken = []

        def take_the_name(execute, sql, params, many, context):
            # NetBox's locked read of the module in save() runs after the view's full_clean().
            if not taken and sql.startswith(_NETBOX_LOCKED_MODULE_READ) and "FOR UPDATE" in sql:
                taken.append(Interface.objects.create(device=target_device, name="late0", type="other"))
            return execute(sql, params, many, context)

        client.force_login(make_superuser("move-late-user"))
        client.raise_request_exception = False
        with connection.execute_wrapper(take_the_name):
            response = client.post(
                reverse("plugins:netbox_librenms_plugin:move_module", kwargs={"pk": target_device.pk}),
                {
                    "conflict_module_id": str(moving.pk),
                    "target_bay_id": str(target_bay.pk),
                    "selected_device_id": str(target_device.pk),
                    **move_offer_fields(None, moving, target_bay.pk),
                },
            )

        assert taken, "precondition: NetBox read the module under its lock"
        assert response.status_code == 302
        texts = message_texts(response.wsgi_request)
        assert len(texts) == 1 and texts[0].startswith("Move failed: Moving this module would conflict with"), texts
        assert "late0" in texts[0]
        moving.refresh_from_db()
        assert moving.device == source_device

    @pytest.mark.skipif(not netbox_relocates_module_subtree(), reason="NetBox moves a module from 4.7.")
    def test_a_deadlock_in_the_move_gets_the_middleware_s_try_again_answer(self, client):
        """NetBox raises AbortRequest from its own 40P01; the handler passes it on as a lock conflict."""
        from django.urls import reverse

        from netbox_librenms_plugin.tests.lock_conflict_helpers import failing_statement
        from netbox_librenms_plugin.transactions import TRY_AGAIN_MESSAGE

        source_device, target_device = make_device("move-deadlock-source"), make_device("move-deadlock-target")
        module_type = make_module_type("MOVE-DEADLOCK-TYPE")
        moving = _module(source_device, make_module_bay(source_device, "Source Bay"), module_type, "MOVE-DEADLOCK")
        target_bay = make_module_bay(target_device, "Target Bay")

        client.force_login(make_superuser("move-deadlock-user"))
        locked_read = lambda sql, params: sql.startswith(_NETBOX_LOCKED_MODULE_READ) and "FOR UPDATE" in sql  # noqa: E731
        with failing_statement(locked_read, "40P01") as failed:
            response = client.post(
                reverse("plugins:netbox_librenms_plugin:move_module", kwargs={"pk": target_device.pk}),
                {
                    "conflict_module_id": str(moving.pk),
                    "target_bay_id": str(target_bay.pk),
                    "selected_device_id": str(target_device.pk),
                    **move_offer_fields(None, moving, target_bay.pk),
                },
            )

        assert failed, "precondition: NetBox read the module under its lock"
        assert response.status_code == 302
        assert message_texts(response.wsgi_request) == [TRY_AGAIN_MESSAGE]
        moving.refresh_from_db()
        assert moving.device == source_device

    @pytest.mark.skipif(not netbox_relocates_module_subtree(), reason="NetBox moves a module from 4.7.")
    @pytest.mark.parametrize("holder", ["destination-module", "moved-child", "moved-pair", "moved-legacy-child"])
    def test_a_move_refuses_a_subtree_serial_that_the_destination_rules_give_a_held_identity(self, client, holder):
        """The destination's maker keys the moved child "XABC" to "ABC", which a destination module or a moved child stores."""
        from dcim.models import Device, DeviceType, Manufacturer, ModuleBay
        from django.urls import reverse

        from netbox_librenms_plugin.models import NormalizationRule
        from netbox_librenms_plugin.serial_identity import RELOCATION_HELD

        tag = f"move-identity-{holder}"
        source_device, target_device = make_device(f"{tag}-source"), make_device(f"{tag}-target")
        target_maker = Manufacturer.objects.create(name=f"Move identity {holder}", slug=f"{tag}-maker")
        NormalizationRule.objects.create(
            scope="serial", match_pattern=r"^X(.+)$", replacement=r"\1", manufacturer=target_maker
        )
        target_type = DeviceType.objects.create(
            manufacturer=target_maker, model=f"Move identity {holder}", slug=f"{tag}-type"
        )
        Device.objects.filter(pk=target_device.pk).update(device_type=target_type)
        target_device.refresh_from_db()
        module_type = make_module_type(f"{tag}-card".upper())
        parent = _module(source_device, make_module_bay(source_device, "Source Bay"), module_type, "ROOT123")
        # A moved pair already shares "ABC" on the source; the destination may still not hold it twice.
        # A moved child that stores "XABC", the destination key of "XXABC", is a legacy holder of it.
        children = {
            "moved-child": ["XABC", "ABC"],
            "moved-pair": ["ABC", "ABC"],
            "moved-legacy-child": ["XXABC", "XABC"],
        }.get(holder, ["XABC"])
        for number, serial in enumerate(children, start=1):
            bay = ModuleBay.objects.create(device=source_device, module=parent, name=f"Sub {number}")
            _module(source_device, bay, module_type, serial)
        if holder == "destination-module":
            _module(target_device, make_module_bay(target_device, "Held Bay"), module_type, "ABC")
        target_bay = make_module_bay(target_device, "Target Bay")
        fields = {
            "conflict_module_id": str(parent.pk),
            "target_bay_id": str(target_bay.pk),
            "selected_device_id": str(target_device.pk),
            **move_offer_fields(None, parent, target_bay.pk),
        }
        occupant = None
        if holder == "destination-module":
            # The move deletes the named occupant first, so the refusal must roll the delete back.
            occupant = _module(target_device, target_bay, make_module_type(f"{tag}-occupant".upper()), "OCCUPANT123")
            fields.update(module_id=str(occupant.pk), **move_offer_fields(occupant, parent))
        client.force_login(make_superuser(f"{tag}-user"))

        response = client.post(
            reverse("plugins:netbox_librenms_plugin:move_module", kwargs={"pk": target_device.pk}), fields
        )

        assert response.status_code == 302
        # Another refusal also redirects and keeps the parent, so the refusal must be the identity conflict.
        assert message_texts(response.wsgi_request) == [RELOCATION_HELD]
        parent.refresh_from_db()
        assert parent.device == source_device
        if occupant is not None:
            occupant.refresh_from_db()
            assert occupant.module_bay == target_bay

    @pytest.mark.skipif(not netbox_relocates_module_subtree(), reason="NetBox moves a module from 4.7.")
    @pytest.mark.parametrize(("held", "refused"), [("S/N ABC123", True), ("OTHER123", False)])
    def test_a_move_refuses_a_destination_row_that_stores_the_rule_output(self, client, held, refused):
        """An earlier release stored "S/N S/N ABC123" as its rule output "S/N ABC123", which keys again."""
        from django.urls import reverse

        from netbox_librenms_plugin.models import NormalizationRule
        from netbox_librenms_plugin.serial_identity import RELOCATION_HELD

        NormalizationRule.objects.get_or_create(
            scope="serial", match_pattern=r"^S/N\s+(.+)$", manufacturer=None, defaults={"replacement": r"\1"}
        )
        tag = f"move-legacy-{refused}"
        source_device, target_device = make_device(f"{tag}-source"), make_device(f"{tag}-target")
        module_type = make_module_type(f"{tag}-card".upper())
        moving = _module(source_device, make_module_bay(source_device, "Source Bay"), module_type, "S/N S/N ABC123")
        holder = _module(target_device, make_module_bay(target_device, "Held Bay"), module_type, held)
        target_bay = make_module_bay(target_device, "Target Bay")
        client.force_login(make_superuser(f"{tag}-user"))

        response = client.post(
            reverse("plugins:netbox_librenms_plugin:move_module", kwargs={"pk": target_device.pk}),
            {
                "conflict_module_id": str(moving.pk),
                "target_bay_id": str(target_bay.pk),
                "selected_device_id": str(target_device.pk),
                **move_offer_fields(None, moving, target_bay.pk),
            },
        )

        assert response.status_code == 302
        moving.refresh_from_db()
        if refused:
            assert message_texts(response.wsgi_request) == [RELOCATION_HELD]
            assert moving.device == source_device
        else:
            assert (moving.device, moving.module_bay) == (target_device, target_bay)
        holder.refresh_from_db()
        assert holder.serial == held

    def test_real_permission_gate_rejects_a_user_without_change_scope(self):
        from dcim.models import Device

        from netbox_librenms_plugin.views.sync.modules import MoveModuleView

        device = make_device("move-permission")
        user = make_user_with_perms("move-permission", [("view", Device)])
        request = make_request(
            "post",
            {"conflict_module_id": "1", "target_bay_id": "1"},
            user=user,
        )

        response = view_post(_view(MoveModuleView, request), request, pk=device.pk)

        assert response.status_code == 302
        assert response.url == "/"
        assert any("Missing permissions" in text for text in message_texts(request))


@pytest.mark.parametrize("index", [0, 7], ids=["root-sentinel", "positive"])
def test_the_move_helper_signs_only_a_positive_row_index(index):
    """A cached row at index 0 is no row that a grant can sign, so the helper adds a row with a positive index."""
    from netbox_librenms_plugin.module_grants import (
        ACTION_MOVE_MODULE,
        module_inventory_snapshot_digest,
        read_module_grant,
    )
    from netbox_librenms_plugin.sync_cache import cached_module_inventory
    from netbox_librenms_plugin.views.mixins import CacheMixin

    source, target = make_device(f"move-helper-source-{index}"), make_device(f"move-helper-target-{index}")
    module_type = make_module_type(f"MOVE-HELPER-TYPE-{index}")
    moving = _module(source, make_module_bay(source, "Source Bay"), module_type, f"MOVE-HELPER-{index}")
    target_bay = make_module_bay(target, "Target Bay")
    row = {
        "entPhysicalIndex": index,
        "entPhysicalContainedIn": 0,
        "entPhysicalClass": "module",
        "entPhysicalName": "Cached module",
        "entPhysicalSerialNum": moving.serial,
    }
    key = CacheMixin().get_cache_key(target, "inventory", server_key="default")
    cache.set(key, trusted_module_inventory_payload(target, [row], librenms_id=77), timeout=300)

    fields = move_offer_fields(None, moving, target_bay.pk)

    grant = read_module_grant(
        fields["inventory_binding"], action=ACTION_MOVE_MODULE, page_device_id=target.pk, server_key="default"
    )
    inventory = cached_module_inventory(cache.get(key))
    # The cached row keeps its place, so the helper read the seeded snapshot.
    assert inventory[0] == row
    # The grant signs a row of the cached snapshot that reports the moved serial, and that snapshot itself.
    signed = [item for item in inventory if item.get("entPhysicalIndex") == grant.ent_index]
    assert [item.get("entPhysicalSerialNum") for item in signed] == [moving.serial]
    assert grant.inventory_digest == module_inventory_snapshot_digest(inventory)
    # A positive cached row is reused; a row at index 0 gets one added row with a positive index.
    assert len(inventory) == (2 if index == 0 else 1)
    assert grant.ent_index == (index or 1)
