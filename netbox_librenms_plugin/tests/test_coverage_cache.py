"""Coverage for import cache behavior through Django's configured cache."""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from django.core.cache import cache


@pytest.fixture
def server_key():
    """Give each concurrently running test an isolated cache namespace."""
    return f"cache-test-{uuid4().hex}"


def _no_serial_rules():
    from netbox_librenms_plugin.serial_identity import SerialRules

    return SerialRules(())


def _metadata(server_key, cached_at, filters, **overrides):
    from netbox_librenms_plugin.import_utils.cache import serial_rules_version

    metadata = {
        "server_key": server_key,
        "cache_timeout": 300,
        "cached_at": cached_at,
        "filters": filters,
        "vc_enabled": False,
        "use_sysname": True,
        "strip_domain": False,
        "device_count": 1,
        "serial_rules": serial_rules_version(_no_serial_rules()),
    }
    metadata.update(overrides)
    return metadata


def _store_indexed_search(server_key, metadata, *, cache_key=None):
    from netbox_librenms_plugin.import_utils.cache import get_cache_index_key

    cache_key = cache_key or f"cached-search:{uuid4().hex}"
    cache.set(cache_key, metadata, timeout=3600)
    cache.set(get_cache_index_key(server_key), [cache_key], timeout=3600)
    return cache_key


def test_isolated_cache_config_preserves_worker_location_and_uses_a_unique_prefix():
    from netbox_librenms_plugin.tests.conftest import _isolated_cache_config

    original = {"default": {"BACKEND": "django_redis.cache.RedisCache", "LOCATION": "redis://cache:6379/0"}}

    first = _isolated_cache_config(original)
    second = _isolated_cache_config(original)

    assert original["default"]["LOCATION"] == "redis://cache:6379/0"
    assert first["default"]["LOCATION"] == "redis://cache:6379/0"
    assert first["default"]["KEY_PREFIX"] != second["default"]["KEY_PREFIX"]


def test_unique_cache_prefixes_isolate_real_backend_deletes(settings):
    from copy import deepcopy

    from django.core.cache import caches
    from django.test import override_settings

    from netbox_librenms_plugin.tests.conftest import _isolated_cache_config

    base = deepcopy(settings.CACHES["default"])
    first_config = _isolated_cache_config({"default": base})["default"]
    second_config = _isolated_cache_config({"default": base})["default"]

    with override_settings(CACHES={"first": first_config, "second": second_config}):
        first = caches["first"]
        second = caches["second"]
        first.set("librenms_probe", "first", timeout=30)
        second.set("librenms_probe", "second", timeout=30)

        first.delete_pattern("librenms_*")

        assert first.get("librenms_probe") is None
        assert second.get("librenms_probe") == "second"
        second.delete("librenms_probe")


class TestCacheKeyContracts:
    def test_location_and_index_keys_are_scoped_to_the_server(self):
        from netbox_librenms_plugin.import_utils.cache import (
            get_cache_index_key,
            get_location_choices_cache_key,
        )

        assert get_location_choices_cache_key("primary") == "librenms_locations_choices:primary"
        assert get_location_choices_cache_key("secondary") == "librenms_locations_choices:secondary"
        assert get_cache_index_key("primary") == "librenms_cache_index_primary"

    def test_metadata_key_is_deterministic_across_filter_order(self):
        from netbox_librenms_plugin.import_utils.cache import get_cache_metadata_key

        first = get_cache_metadata_key("default", {"location": "NYC", "type": "network"}, True)
        reordered = get_cache_metadata_key("default", {"type": "network", "location": "NYC"}, True)

        assert first == reordered

    def test_metadata_key_distinguishes_values_servers_and_naming_options(self):
        from netbox_librenms_plugin.import_utils.cache import get_cache_metadata_key

        baseline = get_cache_metadata_key("primary", {"location": "NYC"}, False)

        assert baseline != get_cache_metadata_key("primary", {"location": "LON"}, False)
        assert baseline != get_cache_metadata_key("secondary", {"location": "NYC"}, False)
        assert baseline != get_cache_metadata_key("primary", {"location": "NYC"}, True)
        assert baseline != get_cache_metadata_key("primary", {"location": "NYC"}, False, use_sysname=False)
        assert baseline != get_cache_metadata_key("primary", {"location": "NYC"}, False, strip_domain=True)

    def test_none_filters_are_excluded_but_valid_falsy_values_are_preserved(self):
        from netbox_librenms_plugin.import_utils.cache import get_cache_metadata_key

        without_optional = get_cache_metadata_key("default", {"location": "NYC"}, False)
        with_none = get_cache_metadata_key("default", {"location": "NYC", "type": None}, False)
        with_zero = get_cache_metadata_key("default", {"location": "NYC", "type": 0}, False)
        with_false = get_cache_metadata_key("default", {"location": "NYC", "type": False}, False)

        assert with_none == without_optional
        assert with_zero != without_optional
        assert with_false != without_optional

    def test_import_device_key_includes_the_server_and_device(self):
        from netbox_librenms_plugin.import_utils.cache import (
            get_import_device_cache_key,
            get_import_search_cache_key,
        )

        assert get_import_device_cache_key(42, "primary") == "import_device_data_primary_42"
        assert get_import_search_cache_key("primary", {"location": "42"}, {"hostname": "edge"}).startswith(
            "librenms_devices_import_primary_"
        )

    @pytest.mark.parametrize("device_id", ["0042", " 42 ", "+42"])
    def test_every_form_of_one_device_id_gives_one_import_device_key(self, device_id):
        from netbox_librenms_plugin.import_utils.cache import get_import_device_cache_key

        assert get_import_device_cache_key(device_id, "primary") == get_import_device_cache_key(42, "primary")

    @pytest.mark.parametrize("device_id", [True, 0, -4, 4.2, "4.2", "abc", None])
    def test_a_device_id_that_is_no_librenms_id_gives_no_import_device_key(self, device_id):
        from netbox_librenms_plugin.import_utils.cache import get_import_device_cache_key

        assert get_import_device_cache_key(device_id, "primary") is None


class TestGetActiveCachedSearches:
    def test_missing_or_empty_index_returns_no_searches(self, server_key):
        from netbox_librenms_plugin.import_utils.cache import get_active_cached_searches, get_cache_index_key

        assert get_active_cached_searches(server_key, _no_serial_rules()) == []

        cache.set(get_cache_index_key(server_key), [], timeout=3600)

        assert get_active_cached_searches(server_key, _no_serial_rules()) == []

    def test_active_entry_returns_remaining_time_and_an_independent_display_copy(self, server_key):
        from netbox_librenms_plugin.import_utils.cache import get_active_cached_searches

        filters = {"hostname": "edge"}
        stored_timestamp = datetime.now(timezone.utc).isoformat()
        cache_key = _store_indexed_search(
            server_key,
            _metadata(server_key, stored_timestamp, filters),
        )

        result = get_active_cached_searches(server_key, _no_serial_rules())

        assert len(result) == 1
        assert result[0]["cache_key"] == cache_key
        assert result[0]["cached_at"] == stored_timestamp
        assert 0 < result[0]["remaining_seconds"] <= 300
        assert result[0]["display_filters"] == {"hostname": "edge"}
        assert result[0]["display_filters"] is not result[0]["filters"]

    def test_location_and_type_filters_use_cached_display_names(self, server_key):
        from netbox_librenms_plugin.import_utils.cache import (
            get_active_cached_searches,
            get_location_choices_cache_key,
        )

        cache.set(
            get_location_choices_cache_key(server_key),
            [("42", "Amsterdam DC"), ("99", "London DC")],
            timeout=3600,
        )
        _store_indexed_search(
            server_key,
            _metadata(
                server_key,
                datetime.now(timezone.utc).isoformat(),
                {"location": "42", "type": "network"},
            ),
        )

        result = get_active_cached_searches(server_key, _no_serial_rules())

        assert result[0]["display_filters"] == {"location": "Amsterdam DC", "type": "Network"}

    def test_expired_entry_is_removed_from_the_real_index(self, server_key):
        from netbox_librenms_plugin.import_utils.cache import get_active_cached_searches, get_cache_index_key

        _store_indexed_search(
            server_key,
            _metadata(server_key, datetime.fromtimestamp(0, timezone.utc).isoformat(), {"hostname": "edge"}),
        )

        assert get_active_cached_searches(server_key, _no_serial_rules()) == []
        assert cache.get(get_cache_index_key(server_key)) == []

    @pytest.mark.parametrize(
        "invalid_metadata",
        [
            None,
            "not-a-mapping",
            {},
            {"server_key": "another-server"},
            {"server_key": "placeholder", "filters": {"hostname": "edge"}},
        ],
    )
    def test_missing_or_invalid_metadata_is_removed_from_the_index(self, server_key, invalid_metadata):
        from netbox_librenms_plugin.import_utils.cache import get_active_cached_searches, get_cache_index_key

        cache_key = f"invalid-search:{uuid4().hex}"
        if invalid_metadata is not None:
            if isinstance(invalid_metadata, dict) and invalid_metadata.get("server_key") == "placeholder":
                invalid_metadata = {**invalid_metadata, "server_key": server_key}
            cache.set(cache_key, invalid_metadata, timeout=3600)
        cache.set(get_cache_index_key(server_key), [cache_key], timeout=3600)

        assert get_active_cached_searches(server_key, _no_serial_rules()) == []
        assert cache.get(get_cache_index_key(server_key)) == []

    def test_complete_metadata_without_filters_stays_in_the_index(self, server_key):
        """A search whose filters clean to {} is still a real cached search."""
        from netbox_librenms_plugin.import_utils.cache import get_active_cached_searches, get_cache_index_key

        cache_key = _store_indexed_search(
            server_key,
            _metadata(server_key, datetime.now(timezone.utc).isoformat(), {}),
        )

        result = get_active_cached_searches(server_key, _no_serial_rules())

        assert [search["cache_key"] for search in result] == [cache_key]
        assert result[0]["display_filters"] == {}
        assert cache.get(get_cache_index_key(server_key)) == [cache_key]

    def test_a_search_of_other_serial_rules_is_hidden_but_stays_in_the_index(self, server_key):
        """A rebuild under the current rules reuses the key, so a listing must not drop it from the index."""
        from netbox_librenms_plugin.import_utils.cache import get_active_cached_searches, get_cache_index_key

        now = datetime.now(timezone.utc).isoformat()
        cache_key = _store_indexed_search(server_key, _metadata(server_key, now, {"hostname": "x"}, serial_rules="old"))

        assert get_active_cached_searches(server_key, _no_serial_rules()) == []
        assert cache.get(get_cache_index_key(server_key)) == [cache_key]

        cache.set(cache_key, _metadata(server_key, now, {"hostname": "x"}), timeout=3600)
        assert [search["cache_key"] for search in get_active_cached_searches(server_key, _no_serial_rules())] == [
            cache_key
        ]

    def test_the_read_time_renders_as_iso_8601(self, server_key):
        """The cached-search timestamp must be safe for JavaScript date parsing."""
        from django.template.loader import render_to_string

        from netbox_librenms_plugin.import_utils.cache import get_active_cached_searches_for_servers

        stored_timestamp = datetime.now(timezone.utc).isoformat()
        _store_indexed_search(
            server_key,
            _metadata(server_key, stored_timestamp, {"hostname": "datetime-edge"}),
        )

        cached_searches = get_active_cached_searches_for_servers({server_key: "Primary"}, _no_serial_rules())
        output = render_to_string(
            "netbox_librenms_plugin/inc/_cached_search_links.html",
            {"cached_searches": cached_searches},
        )

        assert f'data-cache-timestamp="{stored_timestamp}"' in output

    def test_results_are_sorted_most_recent_first(self, server_key):
        from netbox_librenms_plugin.import_utils.cache import get_active_cached_searches, get_cache_index_key

        now = datetime.now(timezone.utc)
        older_key = f"older-search:{uuid4().hex}"
        newer_key = f"newer-search:{uuid4().hex}"
        cache.set(
            older_key,
            _metadata(server_key, (now - timedelta(seconds=60)).isoformat(), {"hostname": "older-edge"}),
            timeout=3600,
        )
        cache.set(
            newer_key,
            _metadata(server_key, now.isoformat(), {"hostname": "newer-edge"}),
            timeout=3600,
        )
        cache.set(get_cache_index_key(server_key), [older_key, newer_key], timeout=3600)

        result = get_active_cached_searches(server_key, _no_serial_rules())

        assert [search["display_filters"]["hostname"] for search in result] == ["newer-edge", "older-edge"]

    def test_multiple_servers_keep_namespaces_and_labels_separate(self):
        from netbox_librenms_plugin.import_utils.cache import (
            get_active_cached_searches_for_servers,
            get_cache_index_key,
        )

        first_server = f"primary-{uuid4().hex}"
        second_server = f"secondary-{uuid4().hex}"
        now = datetime.now(timezone.utc)
        for key, hostname, age in (
            (first_server, "primary-edge", 30),
            (second_server, "secondary-edge", 0),
        ):
            cache_key = f"server-search:{uuid4().hex}"
            cache.set(
                cache_key,
                _metadata(key, (now - timedelta(seconds=age)).isoformat(), {"hostname": hostname}),
                timeout=3600,
            )
            cache.set(get_cache_index_key(key), [cache_key], timeout=3600)

        result = get_active_cached_searches_for_servers(
            {first_server: "Primary LibreNMS", second_server: "Secondary LibreNMS"}, _no_serial_rules()
        )

        assert [(search["server_display_name"], search["display_filters"]["hostname"]) for search in result] == [
            ("Secondary LibreNMS", "secondary-edge"),
            ("Primary LibreNMS", "primary-edge"),
        ]


class TestAnEntryLivesOnlyForItsRead:
    """Redis keeps an entry for whole seconds; no reader may use it after the lifetime of its LibreNMS read."""

    def test_a_cached_list_whose_read_lifetime_has_passed_is_read_again(self, live_librenms):
        from netbox_librenms_plugin.import_utils.cache import fetch_time, get_import_search_cache_key
        from netbox_librenms_plugin.import_utils.filters import read_librenms_devices_for_import

        row = {"device_id": 171, "hostname": "lifetime-list-device"}
        live_librenms.server.register("/api/v0/devices", {"status": "ok", "devices": [row]})
        # The Redis entry outlives the read by up to the rounding of its timeout.
        cache.set(
            get_import_search_cache_key(live_librenms.api.server_key, {}, {}),
            {"devices": [row], "fetched_at": fetch_time() - 2, "timeout": 1},
            timeout=300,
        )

        listing = read_librenms_devices_for_import(live_librenms.api, {}, force_refresh=False)

        assert listing.from_cache is False
        assert [request["path"] for request in live_librenms.server.requests] == ["/api/v0/devices"]

    @pytest.mark.parametrize(("elapsed", "stored"), [(100.0, True), (300.5, False)], ids=["live", "expired"])
    def test_the_shared_rows_expire_with_their_read(self, server_key, monkeypatch, elapsed, stored):
        """A row lives for the rest of its read: Redis gets that rest as its timeout, and an elapsed read stores none."""
        from netbox_librenms_plugin.import_utils import cache as cache_module

        read_at = 1000.0
        # The clock is the only boundary; the live row keeps 200 s in Redis, so a runner pause cannot expire it.
        monkeypatch.setattr(f"{cache_module.__name__}.fetch_time", lambda: read_at + elapsed)

        cache_module.store_device_rows(
            [{"device_id": 172, "hostname": "lifetime-row-device"}], read_at, server_key, 300
        )

        key = cache_module.get_import_device_cache_key(172, server_key)
        assert (172 in cache_module.cached_device_rows([172], server_key)) is stored
        if stored:
            # The Redis timeout is the 200 s left of the read, not the whole lifetime of 300 s.
            assert 190_000 < cache.pttl(key) <= 200_000

    def test_a_shared_row_whose_read_lifetime_ends_while_it_is_built_is_not_stored(self, server_key, monkeypatch):
        from netbox_librenms_plugin.import_utils import cache as cache_module

        read_at = 1000.0
        copied = []
        build_row = cache_module.device_row
        monkeypatch.setattr(f"{cache_module.__name__}.device_row", lambda *args: copied.append(1) or build_row(*args))
        # The clock is the only boundary: the lifetime has 0.5 s left before the copy and none after it.
        monkeypatch.setattr(f"{cache_module.__name__}.fetch_time", lambda: read_at + (301.0 if copied else 299.5))

        cache_module.store_device_rows(
            [{"device_id": 174, "hostname": "lifetime-copy-device"}], read_at, server_key, 300
        )

        assert copied
        assert cache_module.cached_device_rows([174], server_key) == {}

    def test_a_job_entry_whose_read_lifetime_ends_while_it_is_built_is_not_stored(self, monkeypatch):
        from netbox_librenms_plugin.import_utils import cache as cache_module

        read_at = 1000.0
        copied = []
        build_row = cache_module.device_row
        monkeypatch.setattr(f"{cache_module.__name__}.device_row", lambda *args: copied.append(1) or build_row(*args))
        # The clock is the only boundary: the lifetime has 0.5 s left before the copy and none after it.
        monkeypatch.setattr(f"{cache_module.__name__}.fetch_time", lambda: read_at + (301.0 if copied else 299.5))
        rows = [{"device_id": 173, "hostname": "lifetime-job-device"}]

        stored = cache_module.store_filter_job_rows(9173, rows, {}, read_at, 300)

        assert stored is False
        assert cache.get(cache_module.get_filter_job_rows_cache_key(9173)) is None

    def test_search_metadata_whose_read_lifetime_has_passed_is_not_current(self, server_key):
        from netbox_librenms_plugin.import_utils.cache import search_metadata_is_current

        read_at = datetime.now(timezone.utc) - timedelta(seconds=2)
        expired = _metadata(server_key, read_at.isoformat(), {}, cache_timeout=1)
        live = _metadata(server_key, read_at.isoformat(), {}, cache_timeout=300)

        assert search_metadata_is_current(expired, _no_serial_rules()) is False
        assert search_metadata_is_current(live, _no_serial_rules()) is True
