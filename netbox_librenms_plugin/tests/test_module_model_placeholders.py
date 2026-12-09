"""A placeholder model name is absent data, not a lookup key.

When a vendor reports ``unspecified`` (or ``builtin`` / ``n/a`` / ``unknown``) as the model for
every SFP in the box, all of those rows collapse onto one lookup key. The schema allows one
``ModuleTypeMapping`` per key per manufacturer, so either every unspecified SFP resolves to the
same wrong ModuleType or none resolve at all. Treat the placeholder as absent and fall back to
``entPhysicalDescr``, which also carries the transceiver API's type on a synthetic row.
"""

import pytest

PLACEHOLDERS = ["unspecified", "unknown", "n/a", "builtin", "UNSPECIFIED", "Builtin", "null", "Not Available"]


@pytest.mark.django_db
@pytest.mark.parametrize("placeholder", ["none", "unspecified", " NONE ", "Unspecified"])
def test_anonymized_placeholder_inventory_keeps_description_matching(recording_server, placeholder):
    from netbox_librenms_plugin.data_shapes.anonymize import anonymize_recording
    from netbox_librenms_plugin.utils import module_type_lookup_candidates, resolve_module_type

    module_type = _module_type("entity-abc123")
    recording = {
        "device_id": 1,
        "responses": {
            "GET /api/v0/inventory/1/all": {
                "status": "ok",
                "inventory": [{"entPhysicalModelName": placeholder, "entPhysicalDescr": "entity-abc123"}],
            }
        },
    }
    for replay in (recording, anonymize_recording(recording)):
        _server, api = recording_server(replay)
        ok, inventory = api.get_device_inventory(replay["device_id"])
        assert ok, inventory
        item = inventory[0]
        assert (
            resolve_module_type(
                item["entPhysicalModelName"], _index(), fallback_names=module_type_lookup_candidates(item)
            )
            == module_type
        )


@pytest.mark.parametrize("name", ["linux-host", "linux-host-oob", "linux-virtual-machine"])
def test_recorded_empty_inventory_uses_the_current_device_id(recording_server, name):
    from netbox_librenms_plugin.tests.recordings import load_recording

    recording = load_recording(name)
    _server, api = recording_server(recording)
    assert api.get_device_inventory(recording["device_id"]) == (True, [])
    full_inventory_routes = [
        route for route in recording["responses"] if "/inventory/" in route and route.endswith("/all")
    ]
    assert full_inventory_routes == [f"GET /api/v0/inventory/{recording['device_id']}/all"]


def _module_type(model, manufacturer_name="Placeholder Vendor"):
    from dcim.models import Manufacturer, ModuleType

    manufacturer, _ = Manufacturer.objects.get_or_create(
        name=manufacturer_name, defaults={"slug": manufacturer_name.lower().replace(" ", "-")}
    )
    return ModuleType.objects.create(manufacturer=manufacturer, model=model)


def _index():
    from netbox_librenms_plugin.utils import get_module_types_indexed

    return get_module_types_indexed()


@pytest.mark.django_db
class TestPlaceholderIsNotALookupKey:
    """A mapping keyed on a placeholder must not answer for unrelated hardware."""

    @pytest.mark.parametrize("placeholder", PLACEHOLDERS)
    def test_a_placeholder_model_alone_resolves_to_nothing(self, placeholder):
        """Without a fallback there is no signal at all, so No Type is the honest answer."""
        from netbox_librenms_plugin.utils import resolve_module_type

        _module_type("SFP-10G-LR")

        assert resolve_module_type(placeholder, _index()) is None

    @pytest.mark.parametrize("placeholder", PLACEHOLDERS)
    def test_a_placeholder_model_falls_back_to_the_description(self, placeholder):
        """The description carries the real part number when the model field is a placeholder."""
        from netbox_librenms_plugin.utils import resolve_module_type

        module_type = _module_type("SFP-10G-LR")

        matched = resolve_module_type(placeholder, _index(), fallback_names=["SFP-10G-LR"])

        assert matched == module_type

    def test_a_placeholder_mapping_row_cannot_match_a_placeholder_model(self):
        """The defect: one mapping row keyed "unspecified" answered for every unspecified SFP."""
        from dcim.models import Manufacturer
        from netbox_librenms_plugin.models import ModuleTypeMapping
        from netbox_librenms_plugin.utils import resolve_module_type

        wrong_type = _module_type("SFP-1G-SX")
        manufacturer = Manufacturer.objects.get(name="Placeholder Vendor")
        ModuleTypeMapping.objects.create(
            librenms_model="unspecified",
            netbox_module_type=wrong_type,
            manufacturer=manufacturer,
        )
        right_type = _module_type("SFP-10G-LR")

        matched = resolve_module_type(
            "unspecified",
            _index(),
            manufacturer=manufacturer,
            fallback_names=["SFP-10G-LR"],
        )

        assert matched == right_type

    def test_a_real_model_still_wins_over_its_fallback(self):
        """Positive control: the fallback must only apply when the model is absent."""
        from netbox_librenms_plugin.utils import resolve_module_type

        real = _module_type("SFP-10G-LR")
        _module_type("SFP-1G-SX")

        matched = resolve_module_type("SFP-10G-LR", _index(), fallback_names=["SFP-1G-SX"])

        assert matched == real

    def test_a_real_model_that_matches_nothing_does_not_fall_back(self):
        """A reported model that simply has no ModuleType is not a placeholder."""
        from netbox_librenms_plugin.utils import resolve_module_type

        _module_type("SFP-1G-SX")

        assert resolve_module_type("SFP-40G-SR4", _index(), fallback_names=["SFP-1G-SX"]) is None

    def test_a_placeholder_fallback_is_skipped_too(self):
        """A fallback that is itself a placeholder carries no more signal than the model did."""
        from netbox_librenms_plugin.utils import resolve_module_type

        _module_type("SFP-10G-LR")

        assert resolve_module_type("unspecified", _index(), fallback_names=["builtin", ""]) is None


@pytest.mark.django_db
class TestLookupCandidatesComeFromOneDefinition:
    """Every call site must derive the same candidate order from a row."""

    def test_the_model_leads_and_the_description_follows(self):
        from netbox_librenms_plugin.utils import module_type_lookup_candidates

        candidates = module_type_lookup_candidates(
            {"entPhysicalModelName": "SFP-10G-LR", "entPhysicalDescr": "10GBASE-LR SFP+"}
        )

        assert candidates == ["SFP-10G-LR", "10GBASE-LR SFP+"]

    def test_a_placeholder_model_is_dropped_from_the_candidates(self):
        from netbox_librenms_plugin.utils import module_type_lookup_candidates

        candidates = module_type_lookup_candidates(
            {"entPhysicalModelName": "unspecified", "entPhysicalDescr": "10GBASE-LR SFP+"}
        )

        assert candidates == ["10GBASE-LR SFP+"]

    def test_a_repeated_value_appears_once(self):
        from netbox_librenms_plugin.utils import module_type_lookup_candidates

        candidates = module_type_lookup_candidates(
            {"entPhysicalModelName": "SFP-10G-LR", "entPhysicalDescr": "SFP-10G-LR"}
        )

        assert candidates == ["SFP-10G-LR"]

    def test_a_row_with_nothing_usable_yields_no_candidates(self):
        from netbox_librenms_plugin.utils import module_type_lookup_candidates

        assert module_type_lookup_candidates({"entPhysicalModelName": "builtin", "entPhysicalDescr": "n/a"}) == []


@pytest.mark.django_db
class TestTransceiverMergeTreatsPlaceholdersAsMissing:
    """The merge only replaced an empty or literally "builtin" model, so "unspecified" stuck."""

    @staticmethod
    def _merge_rows(settings, server, transceiver, inventory):
        """Merge one transceiver into ENTITY-MIB rows, through the real HTTP client."""
        from netbox_librenms_plugin.tests.test_modules_view import _real_api_view

        view = _real_api_view(settings, server, librenms_id=101)
        server.register(
            "/api/v0/devices/101/transceivers",
            {"status": "ok", "transceivers": [{"port_id": 99, **transceiver}]},
            method="GET",
        )
        server.register(
            "/api/v0/devices/101/ports",
            {"status": "ok", "ports": [{"port_id": 99, "ifName": "Eth2/1"}]},
            method="GET",
        )
        from netbox_librenms_plugin.serial_identity import SerialRules

        merged, error = view._merge_transceiver_data(inventory, serial_context=SerialRules.load().context(None))
        assert error is None
        return merged

    def _merge(self, settings, server, existing_model):
        """Merge one transceiver over one ENTITY-MIB row."""
        transceiver = {"entity_physical_index": 300, "model": "SFP-10G-LR", "serial": "ABC123", "type": "SFP+"}
        inventory = [
            {
                "entPhysicalIndex": 300,
                "entPhysicalName": "Transceiver slot",
                "entPhysicalClass": "port",
                "entPhysicalModelName": existing_model,
                "entPhysicalSerialNum": "",
                "entPhysicalDescr": "",
                "entPhysicalContainedIn": 0,
            }
        ]
        return self._merge_rows(settings, server, transceiver, inventory)[0]

    @pytest.mark.parametrize("placeholder", ["none", "BUILTIN", "Not Available"])
    def test_a_placeholder_serial_does_not_hide_a_transceiver(self, settings, librenms_server, placeholder):
        """Two rows that both report no serial are not one part, so the API transceiver gets its row."""
        fan = {
            "entPhysicalIndex": 20,
            "entPhysicalName": "Fan 1",
            "entPhysicalClass": "fan",
            "entPhysicalModelName": "FAN-1",
            "entPhysicalSerialNum": placeholder,
            "entPhysicalContainedIn": 0,
        }
        transceiver = {"entity_physical_index": 300, "model": "SFP-10G-LR", "serial": placeholder, "type": "SFP+"}

        merged = self._merge_rows(settings, librenms_server, transceiver, [fan])

        assert [row["entPhysicalIndex"] for row in merged] == [20, 300]
        assert merged[1]["entPhysicalSerialNum"] == ""

    @pytest.mark.parametrize("placeholder", ["unspecified", "none", "BUILTIN"])
    def test_a_placeholder_transceiver_model_falls_back_to_its_type(self, settings, librenms_server, placeholder):
        """The API type names the part better than a model string that names nothing."""
        transceiver = {"entity_physical_index": 300, "model": placeholder, "serial": "ABC123", "type": "SFP+"}

        merged = self._merge_rows(settings, librenms_server, transceiver, [])

        assert merged[0]["entPhysicalModelName"] == "SFP+"

    @pytest.mark.parametrize("placeholder", ["unspecified", "unknown", "n/a", "builtin", "null"])
    def test_a_placeholder_model_is_supplemented_from_the_transceiver_api(self, settings, librenms_server, placeholder):
        assert self._merge(settings, librenms_server, placeholder)["entPhysicalModelName"] == "SFP-10G-LR"

    def test_a_real_model_is_not_overwritten(self, settings, librenms_server):
        """Positive control: the API must not replace a model ENTITY-MIB actually reported."""
        assert self._merge(settings, librenms_server, "SFP-1G-SX")["entPhysicalModelName"] == "SFP-1G-SX"


@pytest.mark.django_db
class TestTransceiverMergeReadsSerialsAsSerials:
    """The merge read a JSON bool serial as the text "False", which then grouped as a hardware identity."""

    @staticmethod
    def _merge(settings, server, transceivers, inventory):
        """Merge *transceivers* (port 90 + position) into ENTITY-MIB rows, through the real HTTP client."""
        from netbox_librenms_plugin.serial_identity import SerialRules
        from netbox_librenms_plugin.tests.test_modules_view import _real_api_view

        view = _real_api_view(settings, server, librenms_id=102)
        ports = [{"port_id": 90 + position, "ifName": f"Eth3/{position}"} for position in range(len(transceivers))]
        server.register(
            "/api/v0/devices/102/transceivers",
            {
                "status": "ok",
                "transceivers": [
                    {**txr, "port_id": port["port_id"]} for txr, port in zip(transceivers, ports, strict=True)
                ],
            },
            method="GET",
        )
        server.register("/api/v0/devices/102/ports", {"status": "ok", "ports": ports}, method="GET")
        merged, error = view._merge_transceiver_data(inventory, serial_context=SerialRules.load().context(None))
        assert error is None
        return merged

    def test_two_optics_with_a_bool_serial_keep_their_rows(self, settings, librenms_server):
        """A bool is no serial, so it gives no identity, and the second optic is not a duplicate of the first."""
        transceivers = [
            {"entity_physical_index": index, "model": "SFP-10G-LR", "serial": False, "type": "SFP+"}
            for index in (310, 311)
        ]

        merged = self._merge(settings, librenms_server, transceivers, [])

        assert [(row["entPhysicalIndex"], row["entPhysicalSerialNum"]) for row in merged] == [(310, ""), (311, "")]

    def test_a_bool_serial_does_not_fill_an_entity_serial(self, settings, librenms_server):
        entity = {
            "entPhysicalIndex": 310,
            "entPhysicalName": "Transceiver slot",
            "entPhysicalClass": "port",
            "entPhysicalModelName": "SFP-10G-LR",
            "entPhysicalSerialNum": "",
            "entPhysicalContainedIn": 0,
        }
        transceiver = {"entity_physical_index": 310, "model": "SFP-10G-LR", "serial": False, "type": "SFP+"}

        (merged,) = self._merge(settings, librenms_server, [transceiver], [entity])

        assert merged["entPhysicalSerialNum"] == ""

    @pytest.mark.parametrize("serial, text", [(123, "123"), ("ABC123", "ABC123")])
    def test_a_number_or_text_serial_fills_an_entity_with_a_bool_serial(self, settings, librenms_server, serial, text):
        """An entity serial that is a bool is no serial, so the transceiver serial fills it; numbers stay serials."""
        entity = {
            "entPhysicalIndex": 310,
            "entPhysicalName": "Transceiver slot",
            "entPhysicalClass": "port",
            "entPhysicalModelName": "SFP-10G-LR",
            "entPhysicalSerialNum": False,
            "entPhysicalContainedIn": 0,
        }
        transceiver = {"entity_physical_index": 310, "model": "SFP-10G-LR", "serial": serial, "type": "SFP+"}

        (merged,) = self._merge(settings, librenms_server, [transceiver], [entity])

        assert merged["entPhysicalSerialNum"] == text


def test_a_container_with_a_bool_serial_is_a_holder():
    """A bool is no serial, so a container that reports one only holds hardware."""
    from netbox_librenms_plugin.views.base.modules_view import _is_holder

    container = {"entPhysicalClass": "container", "entPhysicalModelName": "", "entPhysicalSerialNum": False}

    assert _is_holder(container) is True
    assert _is_holder({**container, "entPhysicalSerialNum": 0}) is False


@pytest.mark.django_db
@pytest.mark.parametrize("value", [0, 4410])
def test_numeric_inventory_description_can_match_a_real_module_type(recording_server, value):
    from netbox_librenms_plugin.utils import module_type_lookup_candidates, resolve_module_type

    module_type = _module_type(str(value))
    recording = {
        "device_id": 1,
        "responses": {
            "GET /api/v0/inventory/1/all": {
                "status": "ok",
                "inventory": [{"entPhysicalModelName": "unspecified", "entPhysicalDescr": value}],
            }
        },
    }
    _server, api = recording_server(recording)
    ok, inventory = api.get_device_inventory(1)
    assert ok
    item = inventory[0]
    assert (
        resolve_module_type(item["entPhysicalModelName"], _index(), fallback_names=module_type_lookup_candidates(item))
        == module_type
    )
