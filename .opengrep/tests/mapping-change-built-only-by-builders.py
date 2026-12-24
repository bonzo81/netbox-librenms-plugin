from netbox_librenms_plugin.server_mappings import MappingChange


def _change(obj, stored_after, outcome):
    # ok: mapping-change-built-only-by-builders
    return MappingChange(target_model=type(obj), after=stored_after, outcome=outcome)


def attach_oob(obj, value):
    # ok: mapping-change-built-only-by-builders
    return _change(obj, value, None)


def assign_port(obj, value):
    # ruleid: mapping-change-built-only-by-builders
    return _change(obj, value, None)


def a_view_that_skips_the_builders(obj, value):
    # ruleid: mapping-change-built-only-by-builders
    return MappingChange(target_model=type(obj), after=value, outcome=None)


def another_method_of_the_same_name(form, field):
    # ok: mapping-change-built-only-by-builders
    return form.change(field)
