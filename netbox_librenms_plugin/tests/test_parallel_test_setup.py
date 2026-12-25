"""Tests for isolated parallel test workers."""

import ast
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml
from django.test import override_settings

from netbox_librenms_plugin.tests.conftest import (
    _seeded_model_rows,
    _seeded_rule_rows,
    _seeded_sap_rows,
    restore_seeded_state,
)
from netbox_librenms_plugin.tests.isolated_settings import TEST_DB_NAME_PREFIX
from netbox_librenms_plugin.tests.parallel import (
    MAX_PARALLEL_WORKERS,
    isolated_redis_databases,
    isolated_test_database_name,
    pytest_xdist_auto_num_workers,
)

REPOSITORY_ROOT = Path(__file__).parents[2]


def _python_child_environment(**overrides):
    """Return the environment for a child Python that imports NetBox and the plugin."""
    # pytest injects the NetBox source path from pyproject; a bare subprocess does not.
    return {**os.environ, "PYTHONPATH": os.pathsep.join(path for path in sys.path if path), **overrides}


def _pytest_plugins_lines(source):
    """Return the line of every module-level ``pytest_plugins`` assignment in *source*."""
    import ast

    lines = []
    for node in ast.parse(source).body:
        # An annotated assignment registers the plugin just the same, and has one target.
        if isinstance(node, ast.AnnAssign):
            targets = [node.target]
        elif isinstance(node, ast.Assign):
            targets = node.targets
        else:
            continue
        if any(isinstance(target, ast.Name) and target.id == "pytest_plugins" for target in targets):
            lines.append(node.lineno)
    return lines


@pytest.mark.parametrize(
    "source",
    ['pytest_plugins = ["helpers"]', 'pytest_plugins: list[str] = ["helpers"]'],
    ids=["plain", "annotated"],
)
def test_the_plugin_scan_sees_both_assignment_forms(source):
    """Pytest honours the annotated form too, and the scan below only knew the plain one."""
    assert _pytest_plugins_lines(source) == [1]


def test_location_mapping_bulk_import_url_resolves():
    """The explicit import route must reach the location mapping form."""
    from django.urls import resolve, reverse

    from netbox_librenms_plugin.forms import LocationMappingImportForm
    from netbox_librenms_plugin.views.mapping_views import LocationMappingBulkImportView

    match = resolve(reverse("plugins:netbox_librenms_plugin:locationmapping_bulk_import"))
    assert match.func.view_class is LocationMappingBulkImportView
    assert match.func.view_class.model_form is LocationMappingImportForm


@pytest.mark.django_db
@pytest.mark.parametrize("certificate_count", [0, 1, 2])
def test_devcontainer_setup_counts_pem_certificates(tmp_path, certificate_count):
    """A PEM marker must reach grep as a pattern, not as a command option."""
    bundle = tmp_path / "ca-bundle.crt"
    bundle.write_text("-----BEGIN CERTIFICATE-----\ntest-certificate\n-----END CERTIFICATE-----\n" * certificate_count)
    setup = (REPOSITORY_ROOT / ".devcontainer/scripts/setup.sh").read_text()
    count_command = next(line.strip() for line in setup.splitlines() if line.strip().startswith("cert_count="))

    result = subprocess.run(
        ["bash", "-c", count_command + '\nprintf "%s" "$cert_count"'],
        env={**os.environ, "CA_BUNDLE_SRC": str(bundle)},
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == str(certificate_count)


def test_no_test_module_registers_a_session_wide_plugin():
    """
    ``pytest_plugins`` in a test module registers that plugin for the whole session.

    Any autouse fixture it carries then applies to every test file collected after it. A
    helper's config mock reached the virtual-chassis tests that way and pinned
    PLUGINS_CONFIG to a default-only server map, which only failed in a full-suite run.
    """
    tests_directory = Path(__file__).parent
    offenders = []
    for path in sorted(tests_directory.rglob("test_*.py")):
        offenders.extend(
            f"{path.relative_to(REPOSITORY_ROOT)}:{line}" for line in _pytest_plugins_lines(path.read_text())
        )

    assert offenders == [], (
        "pytest_plugins registers a plugin session-wide. Bind the fixture into the module "
        "instead, or put shared fixtures in conftest.py. "
        f"Found: {', '.join(offenders)}"
    )


# Import root -> its distribution, for each root that has another name.
DISTRIBUTION_NAMES = {"xdist": "pytest-xdist", "yaml": "pyyaml"}

# NetBox and its requirements.txt provide these.
NETBOX_IMPORT_ROOTS = frozenset(
    "core dcim django_htmx django_rq django_tables2 drf_spectacular extras ipam netaddr netbox psycopg redis "
    "rest_framework rq taggit tenancy users utilities virtualization".split()
)

# The dependencies of the plugin itself.
PLUGIN_IMPORT_ROOTS = frozenset({"netbox_librenms_plugin", "re2"})


def calls_get_librenms_id(tree: ast.AST) -> bool:
    """Return whether an AST calls get_librenms_id directly, under an alias, or through an object."""
    # An `import ... as` binding would otherwise call the helper under a name the scan never sees.
    direct_names = {"get_librenms_id"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            direct_names.update(alias.asname or alias.name for alias in node.names if alias.name == "get_librenms_id")
    return any(
        isinstance(node, ast.Call)
        and (
            (isinstance(node.func, ast.Name) and node.func.id in direct_names)
            or (isinstance(node.func, ast.Attribute) and node.func.attr == "get_librenms_id")
        )
        for node in ast.walk(tree)
    )


def _external_import_roots(tree: ast.AST) -> set[str]:
    """Return the roots of the absolute imports in *tree* that the standard library does not provide."""
    modules = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and not node.level:
            modules.add(node.module)
    return {module.partition(".")[0] for module in modules} - sys.stdlib_module_names


def _undeclared_imports(imported: set[str], requirements: str) -> list[str]:
    """Return the roots of *imported* that NetBox, the plugin and *requirements* do not provide."""
    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name

    lines = [line for line in requirements.splitlines() if line and not line.startswith(("#", "-"))]
    names = {canonicalize_name(Requirement(line).name) for line in lines}
    external = imported - NETBOX_IMPORT_ROOTS - PLUGIN_IMPORT_ROOTS
    return sorted(root for root in external if canonicalize_name(DISTRIBUTION_NAMES.get(root, root)) not in names)


def test_packages_the_test_suite_imports_directly_are_declared():
    """A package that only a developer machine has fails the import in CI."""
    test_modules = list((REPOSITORY_ROOT / "netbox_librenms_plugin" / "tests").rglob("*.py"))
    local = {path.stem for path in (*test_modules, *(REPOSITORY_ROOT / "tools").glob("*.py"))}
    imported = set().union(*(_external_import_roots(ast.parse(path.read_text())) for path in test_modules))
    assert {"django", "pytest"} <= imported, "the scan found no known import, so the check below proves nothing"

    undeclared = _undeclared_imports(imported - local, (REPOSITORY_ROOT / "requirements_dev.txt").read_text())

    assert not undeclared, f"imported by the test suite but not declared in requirements_dev.txt: {undeclared}"


def test_the_import_check_reports_an_unknown_package():
    """The check must also find a package that no list names, at any indent."""
    source = "import os\nimport dcim.models\nimport xdist\ndef parse():\n    from unknown_package import html\n"
    imported = _external_import_roots(ast.parse(source))

    assert _undeclared_imports(imported, "# note\npytest_xdist>=3.9.0\n") == ["unknown_package"]
    assert _undeclared_imports(imported, "pytest-xdist\nunknown.package>=1\n") == []


def test_testing_guide_uses_available_real_object_and_loopback_helpers():
    """Keep the documented real-object and loopback examples runnable after copy and paste."""
    guide = (REPOSITORY_ROOT / "docs" / "development" / "testing.md").read_text()

    assert "mock_librenms_server import librenms_mock_server as run_librenms_server" in guide
    assert "test_modules_view import configure_servers as configure_test_servers" in guide
    assert "assigned_object=make_interface" in guide
    assert "assigned_to=" not in guide


def test_xdist_worker_gets_private_postgresql_and_redis_databases():
    """Assign one PostgreSQL database and two Redis databases to a worker."""
    assert isolated_test_database_name("test_netbox_librenms", "gw3") == "test_netbox_librenms_gw3"
    assert isolated_redis_databases("gw3") == (3, MAX_PARALLEL_WORKERS + 3)


def test_serial_run_keeps_default_database_targets():
    """Keep the caller's targets when pytest does not use xdist."""
    assert isolated_test_database_name("test_netbox_librenms", None) == "test_netbox_librenms"
    assert isolated_redis_databases(None) == (0, 1)


def test_database_name_stays_within_postgresql_limit():
    """Keep a worker suffix when the base name reaches PostgreSQL's limit."""
    database_name = isolated_test_database_name(f"test_{'x' * 70}", "gw7")

    assert len(database_name) == 63
    assert database_name.endswith("_gw7")


def test_more_than_the_supported_workers_is_rejected():
    """Reject workers that cannot receive a private Redis database pair."""
    # Derived from the cap: a hardcoded id becomes a valid worker the moment the cap is raised.
    first_unsupported = f"gw{MAX_PARALLEL_WORKERS}"
    with pytest.raises(ValueError, match=f"At most {MAX_PARALLEL_WORKERS} pytest workers are supported"):
        isolated_redis_databases(first_unsupported)


@pytest.mark.django_db
def test_active_worker_uses_its_private_database_targets(settings):
    """Apply the worker identity to the real Django database and Redis settings."""
    worker_id = os.environ.get("PYTEST_XDIST_WORKER")
    tasks_database, cache_database = isolated_redis_databases(worker_id)

    assert settings.DATABASES["default"]["TEST"]["NAME"] == isolated_test_database_name(
        os.environ["TEST_DB_NAME"],
        worker_id,
    )
    assert settings.RQ_QUEUES["default"]["DB"] == tasks_database
    assert settings.CACHES["default"]["LOCATION"].endswith(f"/{cache_database}")


def test_local_and_ci_commands_request_isolated_workers():
    """Keep the local entry point on the supported count and let CI size itself to the runner."""
    aliases = (REPOSITORY_ROOT / ".devcontainer/scripts/load-aliases.sh").read_text()
    workflow = (REPOSITORY_ROOT / ".github/workflows/test.yaml").read_text()

    assert 'parallel_args=(-n "$workers" --maxschedchunk=1)' in aliases
    assert "pytest -n auto --maxschedchunk=1" in workflow


@pytest.mark.parametrize(
    "source",
    [
        "get_librenms_id(obj)",
        "utils.get_librenms_id(obj)",
        "from netbox_librenms_plugin.utils import get_librenms_id as resolve\nresolve(obj)",
    ],
    ids=["direct", "qualified", "aliased"],
)
def test_shared_boundary_guard_recognizes_direct_and_qualified_calls(source):
    """Detect every supported Python call form for the guarded helper."""
    assert calls_get_librenms_id(ast.parse(source))


def test_views_resolve_librenms_ids_through_the_shared_boundary():
    """Keep assignment conflicts inside the view-layer error boundary."""
    direct_callers = []
    views_root = REPOSITORY_ROOT / "netbox_librenms_plugin" / "views"
    for module in views_root.rglob("*.py"):
        if module == views_root / "mixins.py":
            continue
        tree = ast.parse(module.read_text(encoding="utf-8"))
        if calls_get_librenms_id(tree):
            direct_callers.append(str(module.relative_to(REPOSITORY_ROOT)))

    assert not direct_callers, f"views bypass the shared LibreNMS ID boundary: {direct_callers}"


def test_lint_workflow_python_meets_the_project_minimum():
    """Run the lint workflow on a Python version supported by the project."""
    pyproject = tomllib.loads((REPOSITORY_ROOT / "pyproject.toml").read_text())
    requires_python = pyproject["project"]["requires-python"]
    floor_match = re.search(r"(?:^|,)\s*>=\s*(\d+(?:\.\d+)*)", requires_python)
    assert floor_match is not None, f"requires-python has no inclusive floor: {requires_python!r}"

    workflow = yaml.safe_load((REPOSITORY_ROOT / ".github/workflows/lint-format.yaml").read_text())
    setup_python_steps = [
        step
        for step in workflow["jobs"]["format-and-lint"]["steps"]
        if str(step.get("uses", "")).startswith("actions/setup-python@")
    ]
    assert len(setup_python_steps) == 1

    floor = tuple(int(part) for part in floor_match.group(1).split("."))
    workflow_version = tuple(int(part) for part in str(setup_python_steps[0]["with"]["python-version"]).split("."))
    width = max(len(floor), len(workflow_version))
    assert workflow_version + (0,) * (width - len(workflow_version)) >= floor + (0,) * (width - len(floor))


@pytest.mark.parametrize(
    ("detected_workers", "expected"),
    [("2", 2), (str(MAX_PARALLEL_WORKERS), MAX_PARALLEL_WORKERS), ("32", MAX_PARALLEL_WORKERS)],
)
def test_auto_worker_count_never_exceeds_the_isolated_worker_ceiling(
    pytestconfig, monkeypatch, detected_workers, expected
):
    """`-n auto` on a big machine must stop at the last worker with private Redis databases."""
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", detected_workers)

    assert pytest_xdist_auto_num_workers(pytestconfig) == expected
    isolated_redis_databases(f"gw{expected - 1}")  # the highest worker this count starts


def test_auto_worker_count_stays_capped_without_the_environment_override(pytestconfig, monkeypatch):
    """Without the environment override the hook must still cap the detected CPU count."""
    monkeypatch.delenv("PYTEST_XDIST_AUTO_NUM_WORKERS", raising=False)

    assert 1 <= pytest_xdist_auto_num_workers(pytestconfig) <= MAX_PARALLEL_WORKERS


@pytest.fixture
def xdist_without_auto_worker_hook(monkeypatch):
    """Remove xdist's optional hook from the real plugin module."""
    import xdist.plugin

    monkeypatch.delattr(xdist.plugin, "pytest_xdist_auto_num_workers", raising=False)


def test_fallback_auto_worker_count_preserves_a_valid_override_below_the_cap(
    pytestconfig,
    monkeypatch,
    xdist_without_auto_worker_hook,
):
    expected = MAX_PARALLEL_WORKERS - 1
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", str(expected))
    monkeypatch.setattr(os, "cpu_count", lambda: MAX_PARALLEL_WORKERS * 2)

    assert pytest_xdist_auto_num_workers(pytestconfig) == expected


@pytest.mark.parametrize("override", [str(MAX_PARALLEL_WORKERS * 2), None, "not-a-number"])
def test_fallback_auto_worker_count_caps_an_override_or_cpu_count(
    pytestconfig,
    monkeypatch,
    xdist_without_auto_worker_hook,
    override,
):
    if override is None:
        monkeypatch.delenv("PYTEST_XDIST_AUTO_NUM_WORKERS", raising=False)
    else:
        monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", override)
    monkeypatch.setattr(os, "cpu_count", lambda: MAX_PARALLEL_WORKERS * 2)

    assert pytest_xdist_auto_num_workers(pytestconfig) == MAX_PARALLEL_WORKERS


def test_fallback_auto_worker_count_uses_one_when_cpu_count_is_unknown(
    pytestconfig,
    monkeypatch,
    xdist_without_auto_worker_hook,
):
    monkeypatch.delenv("PYTEST_XDIST_AUTO_NUM_WORKERS", raising=False)
    monkeypatch.setattr(os, "cpu_count", lambda: None)

    assert pytest_xdist_auto_num_workers(pytestconfig) == 1


def test_fallback_highest_auto_worker_has_private_redis_databases(
    pytestconfig,
    monkeypatch,
    xdist_without_auto_worker_hook,
):
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", str(MAX_PARALLEL_WORKERS * 2))

    workers = pytest_xdist_auto_num_workers(pytestconfig)

    assert isolated_redis_databases(f"gw{workers - 1}") == (
        MAX_PARALLEL_WORKERS - 1,
        MAX_PARALLEL_WORKERS * 2 - 1,
    )


def test_auto_worker_count_propagates_type_error_from_xdist(pytestconfig, monkeypatch):
    import xdist.plugin

    def raise_type_error(config):
        raise TypeError("xdist hook failed")

    monkeypatch.setattr(xdist.plugin, "pytest_xdist_auto_num_workers", raise_type_error)

    with pytest.raises(TypeError, match="xdist hook failed"):
        pytest_xdist_auto_num_workers(pytestconfig)


def test_auto_worker_count_propagates_import_error_from_xdist(pytestconfig, monkeypatch):
    import xdist.plugin

    def raise_import_error(config):
        raise ImportError("xdist hook import failed")

    monkeypatch.setattr(xdist.plugin, "pytest_xdist_auto_num_workers", raise_import_error)

    with pytest.raises(ImportError, match="xdist hook import failed"):
        pytest_xdist_auto_num_workers(pytestconfig)


def _resolve_auto_worker_count(tmp_path, *path_args):
    """Run `pytest -n auto` over the given paths and report the worker count it resolved to."""
    resolved = tmp_path / "resolved-workers.txt"
    (tmp_path / "auto_worker_probe.py").write_text(
        "import os\n"
        "from pathlib import Path\n"
        "\n"
        "import pytest\n"
        "\n"
        "\n"
        "def pytest_configure(config):\n"
        '    Path(os.environ["AUTO_WORKER_PROBE_OUTPUT"]).write_text(str(config.option.numprocesses))\n'
        '    pytest.exit("worker count probed")\n'
    )
    environment = {name: value for name, value in os.environ.items() if not name.startswith("PYTEST_")}
    environment["PYTHONPATH"] = os.pathsep.join(filter(None, (str(tmp_path), os.environ.get("PYTHONPATH", ""))))
    environment["AUTO_WORKER_PROBE_OUTPUT"] = str(resolved)
    # Report more workers than the cap allows, so the assertion holds on a small CI runner too.
    environment["PYTEST_XDIST_AUTO_NUM_WORKERS"] = str(MAX_PARALLEL_WORKERS * 4)
    result = subprocess.run(
        [sys.executable, "-m", "pytest", *path_args, "-n", "auto", "--no-cov", "-p", "auto_worker_probe"],
        capture_output=True,
        text=True,
        cwd=REPOSITORY_ROOT,
        env=environment,
        check=False,
    )

    assert resolved.exists(), f"stdout={result.stdout}\nstderr={result.stderr}"
    return int(resolved.read_text())


@pytest.mark.parametrize(
    "path_args",
    [(), ("netbox_librenms_plugin",), ("netbox_librenms_plugin/tests",), (".",)],
    ids=["testpaths", "package", "test-package", "repository-root"],
)
def test_the_auto_worker_cap_applies_to_every_repository_anchor(tmp_path, path_args):
    """`-n auto` must stay capped whichever path the invocation points pytest at."""
    assert _resolve_auto_worker_count(tmp_path, *path_args) == MAX_PARALLEL_WORKERS


@pytest.mark.django_db
def test_a_detected_flush_restores_the_custom_field_with_the_seeded_rows():
    """The probe path must restore everything a flush removes, not only the seeded rows."""
    from extras.models import CustomField

    seeded_models = [model for model, _lookup, _value, _rows in _seeded_model_rows()]
    for model in seeded_models:
        model.objects.all().delete()
    CustomField.objects.filter(name="librenms_id").delete()

    assert restore_seeded_state(force=False) is True

    for model in seeded_models:
        assert model.objects.exists()
    assert CustomField.objects.filter(name="librenms_id").exists()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "field,value", [("enabled", False), ("description", "Changed seed description"), ("pattern", "CHANGED")]
)
def test_changed_ignore_rule_defaults_trigger_seed_restoration(field, value):
    """The probe must detect changes to every declared ignore-rule default."""
    import importlib

    from netbox_librenms_plugin.models import InventoryIgnoreRule

    migration = importlib.import_module("netbox_librenms_plugin.migrations.0010_inventory_and_mapping_models")
    for defaults in migration.INITIAL_INVENTORY_IGNORE_RULES:
        assert InventoryIgnoreRule.objects.filter(**defaults).update(**{field: value}) == 1

    assert restore_seeded_state(force=False) is True

    for defaults in migration.INITIAL_INVENTORY_IGNORE_RULES:
        assert InventoryIgnoreRule.objects.filter(**defaults).count() == 1


@pytest.mark.django_db
def test_intact_seeds_are_left_alone_when_no_flush_is_detected():
    """A probe that finds the seeds intact must not rewrite them."""
    assert restore_seeded_state(force=False) is False


@pytest.mark.django_db
def test_a_surviving_row_does_not_hide_the_seeds_that_went_missing_with_it():
    """A partial row loss must still restore, because one row is not the whole seed."""
    for model, lookup_field, _value, rows in _seeded_model_rows():
        survivor = rows[0][0]
        removed, _details = model.objects.exclude(**{lookup_field: survivor}).delete()
        assert removed, f"{model.__name__} kept every row, so this test never made the seed partial"

    assert restore_seeded_state(force=False) is True

    for model, lookup_field, _value, rows in _seeded_model_rows():
        stored = set(model.objects.values_list(lookup_field, flat=True))
        assert stored >= {lookup for lookup, _value in rows}


@pytest.mark.django_db
def test_a_changed_seed_value_is_restored_even_though_its_lookup_key_survived():
    """A seeded row can keep its key and lose its value, so the value is part of the seeded state."""
    for model, lookup_field, value_field, rows in _seeded_model_rows():
        lookup, _value = rows[0]
        drifted = model.objects.filter(**{lookup_field: lookup}).update(**{value_field: r"^ZZZ\d+$"})
        assert drifted, f"{model.__name__} has no row for {lookup!r}, so nothing drifted"

    assert restore_seeded_state(force=False) is True

    for model, lookup_field, value_field, rows in _seeded_model_rows():
        stored = set(model.objects.values_list(lookup_field, value_field))
        assert stored.issuperset(rows)


def test_a_direct_transactional_db_request_still_starts_with_the_seeds(transactional_db):
    """
    A test may ask for ``transactional_db`` by name instead of marking ``transaction=True``.

    The autouse restore then has to treat it as transactional. Selecting the plain ``db`` fixture
    lets pytest-django flush the seeds afterwards, so the test body runs without them.
    """
    from extras.models import CustomField

    from netbox_librenms_plugin.tests.conftest import _seeded_model_rows

    for model, lookup_field, _value_field, rows in _seeded_model_rows():
        stored = set(model.objects.values_list(lookup_field, flat=True))
        assert stored >= {lookup for lookup, _v in rows}, model.__name__
    assert CustomField.objects.filter(name="librenms_id").exists()


@pytest.mark.django_db
def test_a_flushed_rule_row_is_restored_and_not_reported_as_intact():
    """
    Migration 0017's rules are seeded state too.

    Without them a transactional flush disarms the "S/N " serial strip and the routing-engine
    include rule for every test that follows, which only shows up in a full-suite run.
    """
    # Several rules share a model, so flush each model once rather than once per rule.
    for model in {model for model, _lookup, _defaults in _seeded_rule_rows()}:
        removed, _details = model.objects.all().delete()
        assert removed, f"{model.__name__} had no seeded row to remove"

    assert restore_seeded_state(force=False) is True

    for model, _lookup, defaults in _seeded_rule_rows():
        assert model.objects.filter(**defaults).exists()


@pytest.mark.django_db
def test_a_corrupted_sap_pattern_is_not_reported_as_intact():
    """The intactness check reads the SAP seed too, or a blank sap_name_pattern skips the repair."""
    for model, lookup_field, value_field, rows in _seeded_sap_rows():
        lookup, _value = rows[0]
        blanked = model.objects.filter(**{lookup_field: lookup}).update(**{value_field: ""})
        assert blanked, f"{model.__name__} has no row for {lookup!r}, so nothing was corrupted"

    assert restore_seeded_state(force=False) is True

    for model, lookup_field, value_field, rows in _seeded_sap_rows():
        stored = set(model.objects.values_list(lookup_field, value_field))
        assert stored.issuperset(rows)


@pytest.mark.django_db
def test_a_missing_custom_field_restores_even_though_the_seeded_rows_are_intact():
    """The custom field is seeded state too, so losing it alone must trigger a restore."""
    from extras.models import CustomField

    assert CustomField.objects.filter(name="librenms_id").exists(), "the custom field was already missing"
    CustomField.objects.filter(name="librenms_id").delete()

    assert restore_seeded_state(force=False) is True
    assert CustomField.objects.filter(name="librenms_id").exists()


@pytest.mark.parametrize("damage", ["legacy-type", "missing-object-type"])
@pytest.mark.django_db
def test_an_invalid_custom_field_schema_is_restored(damage):
    """The seed probe must reject a field that cannot store every supported object mapping."""
    from dcim.models import Device, Interface
    from django.contrib.contenttypes.models import ContentType
    from extras.models import CustomField
    from virtualization.models import VirtualMachine, VMInterface

    custom_field = CustomField.objects.get(name="librenms_id")
    required_types = set(
        ContentType.objects.get_for_models(
            Device,
            VirtualMachine,
            Interface,
            VMInterface,
        ).values()
    )

    if damage == "legacy-type":
        CustomField.objects.filter(pk=custom_field.pk).update(type="integer")
    else:
        custom_field.object_types.remove(ContentType.objects.get_for_model(VMInterface))

    assert restore_seeded_state(force=False) is True

    custom_field.refresh_from_db()
    assert custom_field.type == "json"
    assert set(custom_field.object_types.all()) >= required_types


def _run_netbox_test_alias(worker_value=None, *, db_name="test_alias_contract", redis_host="redis-alias-contract"):
    """Run the local test alias with pytest and the venv activation stubbed out."""
    script = "\n".join(
        (
            f'source "{REPOSITORY_ROOT}/.devcontainer/scripts/load-aliases.sh"',
            "source() { :; }",  # skip the venv activation
            "pytest() { printf 'PYTEST %s\\n' \"$*\"; }",
            "netbox-test",
            'printf "STATUS %s\\n" "$?"',
        )
    )
    environment = {
        **os.environ,
        "TEST_DB_NAME": db_name,
        "TEST_REDIS_HOST": redis_host,
    }
    if worker_value is None:
        environment.pop("NETBOX_TEST_WORKERS", None)
    else:
        environment["NETBOX_TEST_WORKERS"] = worker_value
    return subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        env=environment,
        cwd=REPOSITORY_ROOT,
        check=False,
    )


def test_test_alias_defaults_to_the_supported_worker_count():
    """The alias must request exactly the workers the isolation helper can serve."""
    result = _run_netbox_test_alias()

    assert "STATUS 0" in result.stdout
    assert f"-n {MAX_PARALLEL_WORKERS} --maxschedchunk=1" in result.stdout


@pytest.mark.parametrize("worker_value", [str(MAX_PARALLEL_WORKERS + 1), "0", "two"])
def test_test_alias_rejects_worker_counts_without_isolated_databases(worker_value):
    """Reject the value before xdist starts a worker that cannot get its own databases."""
    result = _run_netbox_test_alias(worker_value)

    assert "STATUS 2" in result.stdout
    assert "PYTEST" not in result.stdout
    assert f"NETBOX_TEST_WORKERS must be an integer from 1 through {MAX_PARALLEL_WORKERS}." in result.stderr


def test_test_alias_treats_an_empty_worker_value_as_unset():
    """An empty variable must select the default instead of failing the run."""
    result = _run_netbox_test_alias("")

    assert "STATUS 0" in result.stdout
    assert f"-n {MAX_PARALLEL_WORKERS} --maxschedchunk=1" in result.stdout


def test_test_alias_rejects_a_database_name_the_settings_module_refuses():
    """Reject the name here instead of failing later while the settings module loads."""
    result = _run_netbox_test_alias(db_name="netbox_alias_contract")

    assert "STATUS 1" in result.stdout
    assert "PYTEST" not in result.stdout
    assert f"TEST_DB_NAME must start with '{TEST_DB_NAME_PREFIX}'." in result.stderr


def test_test_alias_rejects_a_blank_redis_host():
    """A whitespace-only host reaches the settings module as no host at all."""
    result = _run_netbox_test_alias(redis_host="   ")

    assert "STATUS 1" in result.stdout
    assert "PYTEST" not in result.stdout
    assert "TEST_REDIS_HOST must not be empty." in result.stderr


def _unset_variable_default(value):
    """Return what a compose ``${NAME:-x}`` or a devcontainer ``${localEnv:NAME:x}`` gives when NAME is unset."""
    match = re.fullmatch(r"\$\{(?:localEnv:)?\w+:-?(.*)\}", value)
    return match.group(1) if match else value


def test_the_devcontainer_environment_runs_the_test_alias():
    """A new devcontainer must run netbox-test with no variable that the developer exports."""
    import json

    path = REPOSITORY_ROOT / ".devcontainer" / "docker-compose.yml"
    environment = yaml.safe_load(path.read_text())["services"]["devcontainer"]["environment"]
    # containerEnv overrides the compose environment, so a value there would hide the one in .devcontainer/.env.
    container_env = json.loads((REPOSITORY_ROOT / ".devcontainer" / "devcontainer.json").read_text())["containerEnv"]
    assert not {"TEST_DB_NAME", "TEST_REDIS_HOST"} & container_env.keys()
    defaults = {name: _unset_variable_default(str(value)) for name, value in environment.items()}

    result = _run_netbox_test_alias(
        db_name=defaults.get("TEST_DB_NAME", ""), redis_host=defaults.get("TEST_REDIS_HOST", "")
    )

    assert "STATUS 0" in result.stdout, result.stderr
    # cache.clear() flushes a whole Redis database, so the tests get their own Redis service, not the app's.
    services = yaml.safe_load((REPOSITORY_ROOT / ".devcontainer" / "docker-compose.yml").read_text())["services"]
    assert defaults["TEST_REDIS_HOST"] != defaults["REDIS_HOST"]
    assert defaults["TEST_REDIS_HOST"] in services


@pytest.mark.django_db(transaction=True)
def test_custom_field_restore_drops_stale_content_type_cache(caplog):
    """Repair the custom field after a worker cached a ContentType from another DB state."""
    import logging

    from dcim.models import Interface
    from django.contrib.contenttypes.models import ContentType

    from netbox_librenms_plugin import _ensure_librenms_id_custom_field

    db_alias = "default"
    _ensure_librenms_id_custom_field._executed_aliases.discard(db_alias)
    ContentType.objects.clear_cache()

    interface_type = ContentType.objects.db_manager(db_alias).get_for_model(Interface)
    stale_pk = (ContentType.objects.using(db_alias).order_by("-pk").values_list("pk", flat=True).first() or 0) + 10000
    stale_type = ContentType(
        pk=stale_pk,
        app_label=interface_type.app_label,
        model=interface_type.model,
    )
    # Couples to Django's private ContentTypeManager._cache layout ({alias: {(app_label, model)}}),
    # which the test matrix pins to Django 5.1 and 6.0. If a later release reshapes it, seed the
    # cache through ContentType.objects._add_to_cache(db_alias, stale_type) instead.
    ContentType.objects._cache.setdefault(db_alias, {})[(stale_type.app_label, stale_type.model)] = stale_type

    assert ContentType.objects.db_manager(db_alias).get_for_model(Interface) is stale_type

    with caplog.at_level(logging.ERROR, logger="netbox_librenms_plugin"):
        _ensure_librenms_id_custom_field(sender=None, using=db_alias)

    try:
        assert "Failed to auto-create 'librenms_id' custom field" not in caplog.text
        assert db_alias in _ensure_librenms_id_custom_field._executed_aliases
    finally:
        ContentType.objects.clear_cache()


def test_settings_module_exports_the_stripped_redis_host():
    """A padded host must reach the Redis client cleaned, not fail later at connect time."""
    script = (
        "import os, importlib; "
        "os.environ['DJANGO_SETTINGS_MODULE'] = 'netbox_librenms_plugin.tests.isolated_settings'; "
        "importlib.import_module('netbox_librenms_plugin.tests.isolated_settings'); "
        "print('HOST=' + repr(os.environ['REDIS_HOST'])); "
        "print('CACHE_HOST=' + repr(os.environ['REDIS_CACHE_HOST']))"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        env=_python_child_environment(TEST_DB_NAME="test_netbox_librenms", TEST_REDIS_HOST="  redis  "),
        cwd=REPOSITORY_ROOT,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "HOST='redis'" in result.stdout, result.stdout
    assert "CACHE_HOST='redis'" in result.stdout, result.stdout


@pytest.mark.parametrize("base_shape", ["module_globals", "module_getattr"])
def test_settings_module_takes_the_plugin_servers_from_the_ci_configuration(tmp_path, base_shape):
    """A developer's own NetBox configuration names other servers; the tests must still see CI's servers."""
    import runpy

    environment_configuration = os.environ.get("NETBOX_CONFIGURATION", "netbox.configuration")
    base_configuration = environment_configuration
    if base_shape == "module_getattr":
        # The netbox-docker loader serves its settings only through a module __getattr__ and __dir__.
        (tmp_path / "loader_configuration.py").write_text(
            "import importlib\n"
            f"_loaded = importlib.import_module({environment_configuration!r})\n"
            "def __getattr__(name):\n"
            "    return getattr(_loaded, name)\n"
            "def __dir__():\n"
            "    return dir(_loaded)\n"
        )
        base_configuration = "loader_configuration"
    (tmp_path / "developer_configuration.py").write_text(
        # The netbox-docker configuration prints a banner when it loads.
        "print('loaded config')\n"
        "import importlib, os\n"
        "_base = importlib.import_module(os.environ['BASE_NETBOX_CONFIGURATION'])\n"
        "globals().update({name: getattr(_base, name) for name in dir(_base) if name.isupper()})\n"
        "PLUGINS_CONFIG = {'netbox_librenms_plugin': {'servers': {\n"
        "    'production': {'librenms_url': 'https://librenms.invalid', 'api_token': 'x'},\n"
        "    'stub': {'librenms_url': 'https://stub.invalid', 'api_token': 'x'},\n"
        "}}}\n"
    )
    script = (
        "import importlib; "
        "settings = importlib.import_module('netbox_librenms_plugin.tests.isolated_settings'); "
        "print('SERVERS=' + repr(sorted(settings.PLUGINS_CONFIG['netbox_librenms_plugin']['servers'])))"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "PYTHONPATH": os.pathsep.join([str(tmp_path), *(path for path in sys.path if path)]),
            "BASE_NETBOX_CONFIGURATION": base_configuration,
            "NETBOX_CONFIGURATION": "developer_configuration",
            "DJANGO_SETTINGS_MODULE": "netbox_librenms_plugin.tests.isolated_settings",
            "TEST_DB_NAME": "test_netbox_librenms",
            "TEST_REDIS_HOST": "redis",
        },
        cwd=REPOSITORY_ROOT,
        check=False,
    )

    ci_servers = runpy.run_path(str(REPOSITORY_ROOT / "media" / "configuration.testing.py"))["PLUGINS_CONFIG"]
    assert result.returncode == 0, result.stderr
    expected = "SERVERS=" + repr(sorted(ci_servers["netbox_librenms_plugin"]["servers"]))
    assert expected in result.stdout.splitlines(), result.stdout


def test_playwright_state_machine_has_a_required_separate_ci_job():
    """Run browser behavior independently from the NetBox test matrix."""
    workflow = (REPOSITORY_ROOT / ".github/workflows/test.yaml").read_text()
    makefile = (REPOSITORY_ROOT / "Makefile").read_text()
    requirements = (REPOSITORY_ROOT / "requirements_dev.txt").read_text()
    setup = (REPOSITORY_ROOT / ".devcontainer/scripts/setup.sh").read_text()
    testing_guide = (REPOSITORY_ROOT / "docs/development/testing.md").read_text()
    browser_tests = (REPOSITORY_ROOT / "netbox_librenms_plugin/tests/browser/test_sync_cache_browser.py").read_text()

    assert "playwright>=" in requirements
    assert "pytest.importorskip" not in browser_tests
    assert "browser-tests:" in workflow
    assert "pip install -r requirements_dev.txt" in workflow
    assert "python -m playwright install --with-deps chromium" in workflow
    assert "--ignore=netbox_librenms_plugin/tests/browser" in workflow
    assert "pytest -c netbox_librenms_plugin/tests/browser/pytest.ini" in workflow
    # Both callers take the directory: a new browser module must run without editing them.
    assert (
        "pytest -c netbox_librenms_plugin/tests/browser/pytest.ini netbox_librenms_plugin/tests/browser\n" in makefile
    )
    assert "test_sync_cache_browser.py" not in workflow
    assert "test_sync_cache_browser.py" not in makefile
    assert "python -m playwright install --with-deps chromium" in setup
    # A developer outside the devcontainer and CI installs the browser from the guide.
    assert "python -m playwright install chromium" in testing_guide
    assert (
        "pytest -c netbox_librenms_plugin/tests/browser/pytest.ini "
        "netbox_librenms_plugin/tests/browser --lf" in testing_guide
    )


def test_devcontainer_installs_the_pinned_opengrep_release():
    """Install the repository security gate in the development container."""
    setup = (REPOSITORY_ROOT / ".devcontainer/scripts/setup.sh").read_text()

    assert 'OPENGREP_VERSION="v1.30.0"' in setup
    assert "net-tools git curl" in setup
    assert "opengrep_manylinux_x86" in setup
    assert "35779bdd72e92129c8df2a77f0c55e8c08356801ea92591ef32108d6b28d564c" in setup
    assert "opengrep_manylinux_aarch64" in setup
    assert "a5d5a4a58ba5d46ff51e921663da1c2bba38f4b03987f4aeec87f16c6ad3ecae" in setup
    assert "sha256sum -c" in setup
    assert 'install -m 0755 "$opengrep_binary" /usr/local/bin/opengrep' in setup
    assert "install.sh" not in setup
    assert "opengrep --version" in setup


def test_testing_guide_requires_a_test_database_only_for_database_backed_tests():
    """Describe the test database without claiming that the full suite has no database dependency."""
    testing_guide = (REPOSITORY_ROOT / "docs/development/testing.md").read_text()

    assert "The database-backed suite needs a test database" in testing_guide
    assert "No database connection required" not in testing_guide


def test_test_alias_preserves_the_calling_shell(tmp_path):
    """A test invocation must preserve its caller's directory and environment."""
    import venv

    virtual_environment = tmp_path / "venv"
    venv.EnvBuilder(with_pip=False).create(virtual_environment)
    script = "\n".join(
        (
            # Redirect only the container's activation path. Source the real alias script
            # in place so its repository discovery and shell function remain under test.
            "source() {",
            '  if [ "$1" = /opt/netbox/venv/bin/activate ]; then',
            '    builtin source "$ALIAS_TEST_VENV/bin/activate"',
            "  else",
            '    builtin source "$@"',
            "  fi",
            "}",
            f'source "{REPOSITORY_ROOT}/.devcontainer/scripts/load-aliases.sh"',
            "unset VIRTUAL_ENV",
            'original_path="$PATH"',
            'original_directory="$PWD"',
            "pytest() {",
            '  test "$PLUGIN_DIR" = "$ALIAS_TEST_REPOSITORY" &&',
            '    test "$PWD" = "$ALIAS_TEST_REPOSITORY" &&',
            '    test "$VIRTUAL_ENV" = "$ALIAS_TEST_VENV" && return 23',
            "}",
            "netbox-test",
            "result=$?",
            'test "$result" = 23 || exit 1',
            'test "$PWD" = "$original_directory" || exit 2',
            'test "$PATH" = "$original_path" || exit 3',
            'test -z "${VIRTUAL_ENV:-}" || exit 4',
        )
    )
    result = subprocess.run(
        ["bash", "-c", script],
        cwd=tmp_path,
        env={
            **os.environ,
            "TEST_DB_NAME": "test_alias_contract",
            "TEST_REDIS_HOST": "redis-alias-contract",
            "ALIAS_TEST_VENV": str(virtual_environment),
            "ALIAS_TEST_REPOSITORY": str(REPOSITORY_ROOT),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.django_db
def test_reused_database_restores_inventory_and_serial_seed_rules():
    """A transactional flush must not remove the newer migration seeds permanently."""
    import importlib

    from netbox_librenms_plugin.models import InventoryIgnoreRule, NormalizationRule
    from netbox_librenms_plugin.tests.conftest import seed_migration_rows

    migration = importlib.import_module("netbox_librenms_plugin.migrations.0017_inventory_class_include_rule")
    inventory = {"name": migration.DEFAULT_RULE["name"]}
    serial = {key: migration.SERIAL_RULE[key] for key in ("scope", "match_pattern")}
    InventoryIgnoreRule.objects.filter(**inventory).delete()
    NormalizationRule.objects.filter(**serial).delete()
    seed_migration_rows()
    assert InventoryIgnoreRule.objects.filter(**inventory).exists()
    assert NormalizationRule.objects.filter(**serial).exists()


@pytest.mark.django_db
def test_seed_intactness_requires_the_bridge_seed_identity():
    """A different OS with matching values cannot replace the Linux bridge seed."""
    import importlib

    from netbox_librenms_plugin.models import PortStackLagPattern
    from netbox_librenms_plugin.tests.conftest import _seeds_are_intact

    migration = importlib.import_module(
        "netbox_librenms_plugin.migrations.0019_portstacklagpattern_bridge_name_pattern"
    )
    PortStackLagPattern.objects.filter(librenms_os=migration.BRIDGE_OS).delete()
    PortStackLagPattern.objects.create(
        librenms_os="test-bridge-os",
        lag_name_pattern=migration.LAG_PATTERN,
        bridge_name_pattern=migration.BRIDGE_PATTERN,
        description=migration.SEEDED_DESCRIPTION,
    )

    assert not _seeds_are_intact()


@pytest.mark.django_db
def test_reverse_of_the_inventory_seed_keeps_a_disabled_operator_rule():
    """
    The 0010 rollback matches seeded rows on a signature of non-free-text fields.

    ``enabled`` is a boolean, not free text, so a disabled operator rule that happens to share
    every other signature value must not be swept up with the seed.
    """
    import importlib

    from django.apps import apps as django_apps
    from django.db import connection

    from netbox_librenms_plugin.models import InventoryIgnoreRule

    module = importlib.import_module("netbox_librenms_plugin.migrations.0010_inventory_and_mapping_models")
    seeded = module.INITIAL_INVENTORY_IGNORE_RULES[0]
    operator_rule = InventoryIgnoreRule.objects.create(**{**seeded, "enabled": False})

    # Precondition: the enabled seed row is present, so a pass below is not vacuous.
    assert InventoryIgnoreRule.objects.filter(name=seeded["name"], enabled=True).exists()

    with connection.schema_editor() as editor:
        module._delete_default_inventory_ignore_rules(django_apps, editor)

    # Effect: the seed is gone, and the operator's disabled rule survived it.
    assert not InventoryIgnoreRule.objects.filter(name=seeded["name"], enabled=True).exists()
    assert InventoryIgnoreRule.objects.filter(pk=operator_rule.pk).exists()


def test_testing_guide_librenms_stub_example_defines_every_name_it_uses():
    """A developer copies this block verbatim, so an undefined name is a NameError for them."""
    testing_guide = (REPOSITORY_ROOT / "docs/development/testing.md").read_text()
    block = testing_guide.split("**Drive the LibreNMS API through the loopback stub**", maxsplit=1)[1]
    example = block.split("```python", maxsplit=1)[1].split("```", maxsplit=1)[0]

    tree = ast.parse(example)
    assigned = {
        target.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Name)
    }
    assigned |= {
        node.optional_vars.id
        for node in ast.walk(tree)
        if isinstance(node, ast.withitem) and isinstance(node.optional_vars, ast.Name)
    }
    imported = {
        (alias.asname or alias.name).split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.Import | ast.ImportFrom)
        for alias in node.names
    }
    used = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)}
    # settings, view and device come from the surrounding test in the guide's own narrative.
    external = {"settings", "view", "device", "LibreNMSAPI"}

    undefined = used - assigned - imported - external
    assert not undefined, f"the stub example uses names it never defines: {sorted(undefined)}"


def test_testing_guide_template_keeps_project_imports_inside_the_test_method():
    """The starter template must not import Django-dependent project modules during collection."""
    testing_guide = (REPOSITORY_ROOT / "docs/development/testing.md").read_text()
    template_section = testing_guide.split("### Basic Test Template", maxsplit=1)[1]
    template = template_section.split("```python", maxsplit=1)[1].split("```", maxsplit=1)[0]
    module = ast.parse(template)

    project_imports = [
        node
        for node in module.body
        if isinstance(node, ast.ImportFrom) and node.module.startswith("netbox_librenms_plugin")
    ]

    assert not project_imports, "move project imports inside the template test method"


def test_testing_guide_template_targets_the_arranged_device():
    """The request and persisted-state assertion must refer to the same example row."""
    testing_guide = (REPOSITORY_ROOT / "docs/development/testing.md").read_text()
    template_section = testing_guide.split("### Basic Test Template", maxsplit=1)[1]
    template = template_section.split("```python", maxsplit=1)[1].split("```", maxsplit=1)[0]

    assert "post_view(SomeActionView(), request, device_id=device.pk)" in template


def test_browser_tests_take_their_page_from_the_shared_fixture():
    """A hand-rolled launch skips the teardown that closes the browser after a failing test."""
    browser_directory = REPOSITORY_ROOT / "netbox_librenms_plugin/tests/browser"
    modules = sorted(browser_directory.glob("test_*.py"))

    assert modules, "the scan found no browser module, so the check below would pass vacuously"
    hand_rolled = sorted(path.name for path in modules if "chromium.launch(" in path.read_text())
    assert not hand_rolled, f"take the page from the shared `page` fixture in conftest.py instead: {hand_rolled}"


def test_root_pytest_config_excludes_the_separate_browser_suite():
    """A bare root pytest run must not collect tests owned by the browser config."""
    browser_path = "netbox_librenms_plugin/tests/browser"
    environment = {name: value for name, value in os.environ.items() if not name.startswith("PYTEST_")}
    browser_environment = {
        name: value
        for name, value in environment.items()
        if name not in {"DJANGO_SETTINGS_MODULE", "NETBOX_CONFIGURATION"}
    }
    root_collection = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "--no-cov", "-n", "0"],
        capture_output=True,
        text=True,
        cwd=REPOSITORY_ROOT,
        env=environment,
        check=False,
    )
    browser_collection = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-c",
            f"{browser_path}/pytest.ini",
            browser_path,
            "--collect-only",
            "-q",
        ],
        capture_output=True,
        text=True,
        cwd=REPOSITORY_ROOT,
        env=browser_environment,
        check=False,
    )

    assert root_collection.returncode == 0, root_collection.stderr
    assert "test_sync_cache_browser.py" not in root_collection.stdout
    assert browser_collection.returncode == 0, browser_collection.stderr
    assert "test_sync_cache_browser.py" in browser_collection.stdout


def test_isolated_settings_exclude_unrelated_installed_plugins(settings):
    """Do not import sibling worktrees while resolving URLs for this plugin's tests."""
    assert settings.PLUGINS == ["netbox_librenms_plugin"]
    assert set(settings.PLUGINS_CONFIG) == {"netbox_librenms_plugin"}


def test_isolated_settings_use_the_cross_version_configuration_contract():
    """Load the configured module without requiring a newer NetBox helper."""
    source = (REPOSITORY_ROOT / "netbox_librenms_plugin/tests/isolated_settings.py").read_text()

    assert "netbox.settings_utils" not in source
    assert "importlib.import_module" in source


def test_librenms_config_mock_is_not_applied_to_unrelated_tests(settings):
    """A helper plugin must not replace the configured server catalog globally."""
    from copy import deepcopy

    from netbox.plugins import get_plugin_config

    original_servers = deepcopy(settings.PLUGINS_CONFIG["netbox_librenms_plugin"]["servers"])
    plugin_config = deepcopy(settings.PLUGINS_CONFIG)
    plugin_config["netbox_librenms_plugin"]["servers"] = {
        "isolated": {
            "librenms_url": "https://isolated.example.com",
            "api_token": "test-token",
        }
    }
    with override_settings(PLUGINS_CONFIG=plugin_config):
        assert (
            get_plugin_config("netbox_librenms_plugin", "servers") == plugin_config["netbox_librenms_plugin"]["servers"]
        )

    assert get_plugin_config("netbox_librenms_plugin", "servers") == original_servers


def test_configured_norecursedirs_still_skips_pytest_default_directories(tmp_path):
    """Setting norecursedirs replaces pytest's defaults, so ours must still cover them."""
    configured = tomllib.loads((REPOSITORY_ROOT / "pyproject.toml").read_text())
    patterns = configured["tool"]["pytest"]["ini_options"]["norecursedirs"]
    # Drive a throwaway project with the repository's own patterns, so this stays true by
    # behaviour rather than by a second copy of pytest's default list.
    rendered = ", ".join(f'"{pattern}"' for pattern in patterns)
    (tmp_path / "pyproject.toml").write_text(f"[tool.pytest.ini_options]\nnorecursedirs = [{rendered}]\n")
    for directory in ("venv", "build", "dist", "node_modules", ".hidden"):
        (tmp_path / directory).mkdir()
        (tmp_path / directory / "test_skipped_by_default.py").write_text("def test_skipped(): pass\n")
    (tmp_path / "test_collected.py").write_text("def test_collected(): pass\n")
    environment = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith("PYTEST_") and name not in {"DJANGO_SETTINGS_MODULE", "NETBOX_CONFIGURATION"}
    }

    collection = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider", "-p", "no:randomly"],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env=environment,
        check=False,
    )

    assert "test_collected" in collection.stdout, collection.stdout + collection.stderr
    assert "test_skipped_by_default" not in collection.stdout, (
        "norecursedirs dropped pytest's default exclusions:\n" + collection.stdout
    )


def _run_e2e_setup(tmp_path, *, host_ca_exists=True, wheel_in_build_dir=False):
    """Run a copy of tests/e2e/setup.sh with a stub docker and return the run and the build directory."""
    import shutil

    e2e = tmp_path / "tests" / "e2e"
    shutil.copytree(
        REPOSITORY_ROOT / "tests" / "e2e" / "docker", e2e / "docker", ignore=shutil.ignore_patterns("*.whl")
    )
    shutil.copy(REPOSITORY_ROOT / "tests" / "e2e" / "setup.sh", e2e / "setup.sh")
    wheel = (e2e / "docker" if wheel_in_build_dir else tmp_path) / "netbox_librenms_plugin-0.0.0-py3-none-any.whl"
    wheel.write_bytes(b"wheel")
    host_ca = tmp_path / "host-ca.pem"
    if host_ca_exists:
        host_ca.write_text("CA\n")
    # A stub docker keeps the run local; the script only has to reach the compose calls.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "docker").write_text("#!/bin/sh\nexit 0\n")
    (bin_dir / "docker").chmod(0o755)
    environment = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "NETBOX_CONTAINER_TAG": "v4.7",
        "SSL_CERT_FILE": str(host_ca),
    }
    run = subprocess.run(
        ["bash", str(e2e / "setup.sh"), str(wheel)], capture_output=True, text=True, env=environment, check=False
    )
    return run, e2e / "docker"


@pytest.mark.parametrize("host_ca_exists", [True, False])
def test_e2e_setup_starts_without_a_host_ca_bundle(tmp_path, host_ca_exists):
    """The e2e build treats the host CA as optional, so setup must not stop when the bundle is missing."""
    run, build_dir = _run_e2e_setup(tmp_path, host_ca_exists=host_ca_exists)

    assert run.returncode == 0, run.stdout + run.stderr
    assert (build_dir / "host_ca.crt").read_text() == ("CA\n" if host_ca_exists else "")


def test_e2e_setup_keeps_a_selected_wheel_that_is_already_in_the_build_directory(tmp_path):
    """The cleanup of old wheels must not delete the wheel that the caller selected."""
    run, build_dir = _run_e2e_setup(tmp_path, wheel_in_build_dir=True)

    assert run.returncode == 0, run.stdout + run.stderr
    assert [path.read_bytes() for path in build_dir.glob("*.whl")] == [b"wheel"]


@pytest.mark.django_db
@pytest.mark.parametrize("helper", ["bounded_executor", "run_in_threads"])
@pytest.mark.parametrize("connection_source", ["cached", "separate"])
def test_thread_helpers_release_a_worker_blocked_on_a_row_lock_this_thread_holds(helper, connection_source):
    """A failed block must release its worker while this thread still holds the row lock."""
    from threading import Event, current_thread
    from time import monotonic, sleep

    from django.contrib.contenttypes.models import ContentType
    from django.db import connection, connections

    from netbox_librenms_plugin.tests.conftest import bounded_executor, run_in_threads

    locked = ContentType.objects.select_for_update().order_by("pk").first()
    workers = []
    pids = []
    blocking_seen = Event()
    finished = Event()

    def lock_the_same_row():
        workers.append(current_thread())
        db_connection = connections.create_connection("default") if connection_source == "separate" else connection
        try:
            with db_connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                pids.append(cursor.fetchone()[0])
                cursor.execute("SELECT id FROM django_content_type WHERE id = %s FOR UPDATE", [locked.pk])
        finally:
            db_connection.close()
            connections.close_all()
            finished.set()

    def wait_until_blocked():
        try:
            deadline = monotonic() + 10
            with connection.cursor() as cursor:
                while True:
                    if pids:
                        cursor.execute("SELECT cardinality(pg_blocking_pids(%s))", pids)
                        if cursor.fetchone()[0]:
                            blocking_seen.set()
                            return
                    assert monotonic() < deadline, "the worker never waited for the row lock"
                    sleep(0.05)
        finally:
            if helper == "run_in_threads":
                connections.close_all()

    with pytest.raises(TimeoutError):
        if helper == "bounded_executor":
            with bounded_executor(max_workers=1) as executor:
                future = executor.submit(lock_the_same_row)
                wait_until_blocked()
                future.result(timeout=0.1)
        else:
            run_in_threads(lock_the_same_row, wait_until_blocked, barriers=(), timeout=2)
    assert blocking_seen.is_set(), "the worker never waited for the row lock"
    assert finished.is_set(), "the worker still waits for the row lock"
    assert not workers[0].is_alive()


@pytest.mark.django_db
@pytest.mark.parametrize("helper", ["bounded_executor", "run_in_threads"])
@pytest.mark.parametrize("connection_source", ["cached", "separate"])
def test_thread_helpers_bound_worker_database_waits(helper, connection_source):
    """Worker connections must bound connection setup, locks, and statements."""
    from django.db import connection, connections

    from netbox_librenms_plugin.tests.conftest import bounded_executor, run_in_threads

    def read_limits():
        db_connection = connections.create_connection("default") if connection_source == "separate" else connection
        try:
            with db_connection.cursor() as cursor:
                cursor.execute("SELECT current_setting('lock_timeout'), current_setting('statement_timeout')")
                return (*cursor.fetchone(), db_connection.settings_dict["OPTIONS"].get("connect_timeout"))
        finally:
            db_connection.close()
            connections.close_all()

    if helper == "bounded_executor":
        with bounded_executor(max_workers=1) as executor:
            limits = executor.submit(read_limits).result(timeout=5)
    else:
        (limits,) = run_in_threads(read_limits, barriers=(), timeout=5)
    assert limits == ("10s", "30s", 5)


@pytest.mark.parametrize("helper", ["bounded_executor", "run_in_threads", "executor_exit"])
def test_a_stuck_worker_cannot_hold_the_process_open(helper):
    """The interpreter must exit even when a failed block leaves an unreleasable worker."""
    script = """
import sys
from threading import Event
import django
from netbox_librenms_plugin.tests.conftest import bounded_executor, run_in_threads

django.setup()
started = Event()
stuck = Event()

def worker():
    print("the worker started", flush=True)
    started.set()
    stuck.wait()

try:
    if sys.argv[1] != "run_in_threads":
        with bounded_executor(max_workers=1) as executor:
            future = executor.submit(worker)
            assert started.wait(timeout=2)
            if sys.argv[1] == "bounded_executor":
                future.result(timeout=0.1)
    else:
        run_in_threads(worker, barriers=(), timeout=0.5)
except TimeoutError:
    print("the failed block returned", flush=True)
"""
    result = subprocess.run(
        [sys.executable, "-c", script, helper],
        env=_python_child_environment(DJANGO_SETTINGS_MODULE="netbox_librenms_plugin.tests.isolated_settings"),
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )

    assert "the worker started" in result.stdout, result.stdout + result.stderr
    if helper != "executor_exit":
        assert "the failed block returned" in result.stdout, result.stdout + result.stderr
    assert result.returncode == 1, result.stdout + result.stderr
    assert "Worker threads did not stop" in result.stderr
    assert "worker" in result.stderr


@pytest.mark.django_db
@pytest.mark.parametrize("connection_source", ["cached", "separate"])
@pytest.mark.parametrize("closed_peer", [False, True], ids=["single-worker", "closed-peer"])
def test_normal_executor_shutdown_releases_a_worker_blocked_on_a_row_lock(connection_source, closed_peer):
    """End a blocked worker session before the watchdog can discard the test results."""
    from django.db import connection

    script = """
import sys
from threading import Event
from time import monotonic, sleep
import django

django.setup()
from django.conf import settings
settings.DATABASES["default"]["NAME"] = sys.argv[1]
from django.db import DatabaseError, connection, connections, transaction
from netbox_librenms_plugin.tests.conftest import bounded_executor

pids = []
finished = Event()
peer_closed = Event()

def close_in_atomic():
    with transaction.atomic():
        connection.ensure_connection()
        connection.close()
        peer_closed.set()
        Event().wait(timeout=7)

def worker():
    db = connections.create_connection("default") if sys.argv[2] == "separate" else connection
    try:
        with db.cursor() as cursor:
            cursor.execute("SELECT pg_backend_pid()")
            pids.append(cursor.fetchone()[0])
            cursor.execute("SELECT id FROM django_content_type WHERE id = %s FOR UPDATE", [locked_id])
    finally:
        db.close()
        finished.set()

with transaction.atomic():
    with connection.cursor() as cursor:
        cursor.execute("SELECT id FROM django_content_type ORDER BY id LIMIT 1 FOR UPDATE")
        locked_id = cursor.fetchone()[0]
        with bounded_executor(max_workers=2 if sys.argv[3] == "True" else 1) as executor:
            if sys.argv[3] == "True":
                closed = executor.submit(close_in_atomic)
                assert peer_closed.wait(timeout=5)
            future = executor.submit(worker)
            deadline = monotonic() + 5
            while True:
                if pids:
                    cursor.execute("SELECT cardinality(pg_blocking_pids(%s))", pids)
                    if cursor.fetchone()[0]:
                        print("row lock observed", flush=True)
                        break
                assert monotonic() < deadline, "worker did not block on the row lock"
                sleep(0.01)
        if sys.argv[3] == "True":
            assert closed.result(timeout=1) is None
        assert finished.is_set()
        error = future.exception(timeout=1)
        assert isinstance(error, DatabaseError)
        assert getattr(error.__cause__, "sqlstate", None) != "55P03", str(error)
        cursor.execute("SELECT 1")
        assert cursor.fetchone() == (1,)
        print("normal block returned with the lock still held", flush=True)
connections.close_all()
"""
    result = subprocess.run(
        [sys.executable, "-c", script, connection.settings_dict["NAME"], connection_source, str(closed_peer)],
        env=_python_child_environment(DJANGO_SETTINGS_MODULE="netbox_librenms_plugin.tests.isolated_settings"),
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )

    assert "row lock observed" in result.stdout, result.stdout + result.stderr
    assert result.returncode == 0, result.stdout + result.stderr
    assert "normal block returned with the lock still held" in result.stdout
    assert "Worker threads did not stop" not in result.stderr


@pytest.mark.django_db
def test_bounded_executor_finishes_queued_calls_on_normal_exit():
    """Normal shutdown must drain the queue while the watchdog watches the worker."""
    from threading import Event

    from django.db import connection, connections

    from netbox_librenms_plugin.tests.conftest import bounded_executor

    started = Event()

    def query_after_waiting():
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1")
                started.set()
                Event().wait(timeout=0.2)
                cursor.execute("SELECT 1")
                return cursor.fetchone()[0]
        finally:
            connections.close_all()

    with bounded_executor(max_workers=1) as executor:
        waiting = executor.submit(query_after_waiting)
        queued = executor.submit(str, "queued result")
        assert started.wait(timeout=5)

    assert waiting.result(timeout=1) == 1
    assert queued.result(timeout=1) == "queued result"
