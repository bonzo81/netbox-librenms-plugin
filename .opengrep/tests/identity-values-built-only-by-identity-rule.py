import dataclasses
from dataclasses import replace

from netbox_librenms_plugin import identity_rule
from netbox_librenms_plugin.identity_rule import CheckedRow, Discovery, Verdict, checked_host_row


def forged_verdict(obj, server, device_id):
    # ruleid: identity-values-built-only-by-identity-rule
    return Verdict(target=obj, server=server, device_id=device_id, reasons=frozenset())


def forged_row(obj, server, row, verdict):
    # ruleid: identity-values-built-only-by-identity-rule
    return CheckedRow(source_model=type(obj), source_pk=obj.pk, server=server, row=row, verdict=verdict)


def qualified_row(obj, row):
    # ruleid: identity-values-built-only-by-identity-rule
    return identity_rule.CheckedRow(source_pk=obj.pk, row=row)


def cleared_reasons(verdict):
    # ruleid: identity-values-built-only-by-identity-rule
    return replace(verdict, reasons=frozenset())


def swapped_verdict(checked, verdict):
    # ruleid: identity-values-built-only-by-identity-rule
    return dataclasses.replace(checked, verdict=verdict)


def checked_by_the_rule(api, obj):
    # ok: identity-values-built-only-by-identity-rule
    return checked_host_row(api, obj, live=True, discovery=Discovery.READ)


def expected_binding_only(checked):
    # ok: identity-values-built-only-by-identity-rule
    return replace(checked, expected_binding=checked.device_id)
