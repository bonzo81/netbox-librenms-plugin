"""Hardware serial identity: the rule language, key admission, lookups, grouping, storage and writers."""

import re
from queue import SimpleQueue

import pytest
from django.core.exceptions import ValidationError
from django.db import connection
from django.test.utils import CaptureQueriesContext

from netbox_librenms_plugin.tests.conftest import bounded_executor, transactional_db_with_all_apps
from netbox_librenms_plugin.tests.lock_conflict_helpers import backend_pid, second_connection, wait_for_lock_wait

SEEDED = r"^S/N\s+(.+)$"


def _rules_only(*rules):
    """Replace every serial rule with *rules*: ``(pattern, replacement, manufacturer)`` tuples."""
    from netbox_librenms_plugin.models import NormalizationRule

    NormalizationRule.objects.filter(scope=NormalizationRule.SCOPE_SERIAL).delete()
    return [
        NormalizationRule.objects.create(
            scope=NormalizationRule.SCOPE_SERIAL, match_pattern=pattern, replacement=replacement, manufacturer=owner
        )
        for pattern, replacement, owner in rules
    ]


def _manufacturer(tag):
    from dcim.models import Manufacturer

    return Manufacturer.objects.create(name=f"Serial maker {tag}", slug=f"serial-maker-{tag}")


def _device_of(manufacturer, name, serial):
    from dcim.models import DeviceType

    from netbox_librenms_plugin.tests.conftest import make_device

    device = make_device(name, serial=serial)
    device.device_type = DeviceType.objects.create(
        manufacturer=manufacturer, model=f"Serial model {name}", slug=f"serial-model-{name}"
    )
    device.save()
    return device


@pytest.mark.django_db
class TestSerialRuleLanguage:
    """A serial rule extracts one capture group of a full match; other scopes keep substitution."""

    @pytest.mark.parametrize(
        ("pattern", "replacement"),
        [
            (SEEDED, r"X\1"),
            (SEEDED, r"\1\1"),
            (SEEDED, "literal"),
            (SEEDED, r"\g<0>"),
            (SEEDED, r"\2"),
            (r"^S/N\s+(?P<serial>.+)$", r"\g<missing>"),
            (SEEDED, r"\1 "),
            (SEEDED, ""),
            (r"^S/N\s+(?P<serial>.+)$", r"X\g<serial>"),
            (r"^S/N\s+(?P<serial>.+)$", r"\g<serial >"),
            (SEEDED, "\\g<\u0661>"),
        ],
    )
    def test_clean_refuses_a_replacement_that_is_not_one_defined_group(self, pattern, replacement):
        from netbox_librenms_plugin.models import NormalizationRule

        with pytest.raises(ValidationError) as refused:
            NormalizationRule(scope="serial", match_pattern=pattern, replacement=replacement).full_clean()

        assert "replacement" in refused.value.message_dict

    @pytest.mark.parametrize(
        ("scope", "replacement", "saved"),
        [
            ("serial", r"X\1", False),
            ("serial", r"\1", True),
            ("serial", r"\g<serial>", True),
            ("module_type", r"X\1", True),
        ],
        ids=["serial-template", "serial-number", "serial-name", "other-scope-template"],
    )
    def test_the_rule_add_view_saves_a_serial_rule_only_with_one_group_reference(
        self, client, scope, replacement, saved
    ):
        from django.urls import reverse

        from netbox_librenms_plugin.models import NormalizationRule
        from netbox_librenms_plugin.tests.conftest import make_superuser

        pattern = r"^S/N\s+(?P<serial>.+)$"
        client.force_login(make_superuser("serial-rule-add-user"))
        response = client.post(
            reverse("plugins:netbox_librenms_plugin:normalizationrule_add"),
            {"scope": scope, "match_pattern": pattern, "replacement": replacement, "priority": 100},
        )

        # The pattern is not the seeded rule's, so only the posted rule can match.
        assert (
            NormalizationRule.objects.filter(scope=scope, match_pattern=pattern, replacement=replacement).exists()
            is saved
        )
        if saved:
            assert response.status_code == 302
        else:
            assert "replacement" in response.context["form"].errors

    @pytest.mark.parametrize(
        ("pattern", "replacement"),
        [
            (SEEDED, r"\1"),
            (SEEDED, r"\g<1>"),
            (r"^S/N\s+(?P<serial>.+)$", r"\g<serial>"),
            ("^S/N\\s+(?P<a\u0301>.+)$", "\\g<a\u0301>"),
        ],
    )
    def test_clean_accepts_one_group_reference(self, pattern, replacement):
        from netbox_librenms_plugin.models import NormalizationRule
        from netbox_librenms_plugin.serial_identity import SerialRules, naming_token

        NormalizationRule(scope="serial", match_pattern=pattern, replacement=replacement).full_clean()
        _rules_only((pattern, replacement, None))

        assert naming_token("S/N ABC123", SerialRules.load().context(None)) == "ABC123"

    def test_another_scope_keeps_a_substitution_template(self):
        from netbox_librenms_plugin.models import NormalizationRule

        rule = NormalizationRule(scope="module_type", match_pattern=r"^(.+)-AA$", replacement=r"X\1")
        rule.full_clean()

        assert rule.apply("ABC-AA") == "XABC"

    def test_a_group_reference_reads_the_group_and_never_expands_a_template(self):
        r"""With 100 groups, the template \100 is an octal escape; \g<100> reads group 100."""
        from netbox_librenms_plugin.models import NormalizationRule
        from netbox_librenms_plugin.serial_identity import SerialRules, naming_token

        pattern = "(.)" * 99 + "([A-Z0-9]+)"
        value = "A" * 99 + "ZZZ123"
        with pytest.raises(ValidationError):
            NormalizationRule(scope="serial", match_pattern=pattern, replacement=r"\100").full_clean()
        assert re.sub(pattern, r"\100", value) == "@"
        _rules_only((pattern, r"\g<100>", None))

        assert naming_token(value, SerialRules.load().context(None)) == "ZZZ123"

    @pytest.mark.parametrize(
        ("pattern", "value"),
        [(r"^(A)?(BCDEF)$", "BCDEF"), (r"^(A)|(BCDEF)$", "BCDEF"), (r"^BCDEF()$", "BCDEF")],
        ids=["optional", "alternation", "empty"],
    )
    def test_a_group_that_takes_no_part_or_is_empty_ends_the_chain_without_an_identity(self, pattern, value):
        from netbox_librenms_plugin.serial_identity import Comparison, SerialRules, compare, is_identity

        _rules_only((pattern, r"\1", None), (r"^(.+)$", r"\1", None))
        context = SerialRules.load().context(None)

        assert not is_identity(value, context)
        assert compare(value, value, context) is Comparison.ABSENT

    def test_a_rule_that_does_not_fullmatch_leaves_the_value(self):
        from netbox_librenms_plugin.serial_identity import SerialRules, naming_token

        _rules_only((r"S/N\s+(.+)", r"\1", None))
        context = SerialRules.load().context(None)

        # A search would find "S/N ABC" inside the value; a full match does not.
        assert naming_token("X S/N ABC", context) == "X S/N ABC"
        assert naming_token("S/N ABC", context) == "ABC"

    @pytest.mark.parametrize(
        ("pattern", "replacement", "value", "token"),
        [
            (r"S/N\s+([A-Z]+)", r"\1", "S/N ABC123", "S/N ABC123"),
            (r"^(X)-(.+)$", r"\2", "X-ABC123", "ABC123"),
        ],
        ids=["prefix-match-is-no-match", "second-group"],
    )
    def test_a_rule_extracts_the_group_that_its_replacement_names_from_a_full_match(
        self, pattern, replacement, value, token
    ):
        from netbox_librenms_plugin.serial_identity import SerialRules, naming_token

        _rules_only((pattern, replacement, None))

        assert naming_token(value, SerialRules.load().context(None)) == token

    def test_a_placeholder_has_no_identity_before_any_rule_runs(self):
        """A rule could turn "unknown" into "known", which has an identity; the placeholder check comes first."""
        from netbox_librenms_plugin.serial_identity import SerialRules, is_identity

        _rules_only((r"^un(known)$", r"\1", None))

        assert not is_identity("unknown", SerialRules.load().context(None))

    def test_manufacturer_rules_run_before_the_global_rules(self):
        from netbox_librenms_plugin.serial_identity import SerialRules, naming_token

        maker = _manufacturer("order")
        _rules_only((r"^G-(.+)$", r"\1", None), (r"^M-(.+)$", r"\1", maker))
        rules = SerialRules.load()

        assert naming_token("M-G-ABC", rules.context(maker.pk)) == "ABC"
        assert naming_token("M-G-ABC", rules.context(None)) == "M-G-ABC"

    def test_a_stored_rule_that_does_not_conform_fails_every_decision_of_its_chain(self):
        from netbox_librenms_plugin.models import NormalizationRule, RuleConfigurationError
        from netbox_librenms_plugin.serial_identity import SerialRules, resolve_device
        from netbox_librenms_plugin.tests.conftest import make_device

        (rule,) = _rules_only((SEEDED, r"\1", None))
        # A QuerySet.update() skips clean(), so the stored rule can still be non-conforming.
        NormalizationRule.objects.filter(pk=rule.pk).update(replacement=r"X\1")
        make_device("non-conforming-rule-holder", serial="ABC-123")

        with pytest.raises(RuleConfigurationError) as broken:
            resolve_device("ABC-123")
        assert broken.value.rule_pk == rule.pk
        with pytest.raises(RuleConfigurationError):
            SerialRules.load().context(None)

    def test_a_serial_rule_is_never_applied_as_a_substitution(self):
        from netbox_librenms_plugin.models import NormalizationRule

        (rule,) = _rules_only((SEEDED, r"\1", None))

        with pytest.raises(TypeError):
            NormalizationRule.objects.get(pk=rule.pk).apply("S/N ABC")


@pytest.mark.django_db
class TestKeyAdmission:
    """A placeholder, before or after the rules, and a key without three letters or digits are no identity."""

    @pytest.mark.parametrize(
        ("value", "identity"),
        [
            ("A++", False),
            ("S/N-12", False),
            ("AB-1", False),
            ("12", False),
            (0, False),
            ("ABC", True),
            ("ABC++", True),
            ("abc", True),
            ("A_B", False),
            ("A1B2C3", True),
            ("123", True),
            (12345, True),
            ("", False),
            ("  ", False),
            (None, False),
            ("n/a", False),
            (" Unknown ", False),
            ("S/N unknown", False),
            ("S/N ABC", True),
            ("S/N AB", False),
            # Only an ASCII run gives a trigram, so a run of other letters or digits is no identity.
            ("ééé", False),
            ("١٢٣", False),
        ],
    )
    def test_the_admission_rule(self, value, identity):
        from netbox_librenms_plugin.serial_identity import SerialRules, is_identity

        _rules_only((SEEDED, r"\1", None))

        assert is_identity(value, SerialRules.load().context(None)) is identity

    @pytest.mark.parametrize(
        "value", [True, False, ["ABC123"], {"serial": "ABC123"}], ids=["true", "false", "list", "object"]
    )
    def test_a_value_that_is_not_text_or_a_number_has_no_identity(self, value):
        """A JSON boolean, list or object has text that a stored serial can equal, but it names no hardware."""
        from netbox_librenms_plugin.serial_identity import (
            Comparison,
            ResolutionKind,
            SerialRules,
            compare,
            is_identity,
            resolve_device,
        )
        from netbox_librenms_plugin.tests.conftest import make_device

        _rules_only()
        stored = str(value)
        make_device(f"malformed-serial-{len(stored)}", serial=stored)
        context = SerialRules.load().context(None)

        assert not is_identity(value, context)
        assert compare(stored, value, context) is Comparison.ABSENT
        assert resolve_device(value).kind is ResolutionKind.ABSENT

    @pytest.mark.parametrize("stored", ["unknown", "AB", "S/N N/A", "1"])
    def test_a_value_without_an_identity_binds_no_device_and_costs_no_lookup(self, stored):
        from netbox_librenms_plugin.serial_identity import ResolutionKind, SerialRules, resolve_device
        from netbox_librenms_plugin.tests.conftest import make_device

        _rules_only((SEEDED, r"\1", None))
        make_device(f"no-identity-{len(stored)}-{stored.replace('/', '')}", serial=stored)
        rules = SerialRules.load()
        rules.candidates()

        with CaptureQueriesContext(connection) as queries:
            assert resolve_device(stored, rules=rules).kind is ResolutionKind.ABSENT
        assert len(queries) == 0

    def test_a_value_without_a_three_character_run_reads_no_rule_of_another_manufacturer(self):
        """No chain gives "12" an identity, so a broken rule of an unrelated maker refuses neither its lookup nor its lock."""
        from dcim.models import Device

        from netbox_librenms_plugin.models import NormalizationRule, RuleConfigurationError
        from netbox_librenms_plugin.serial_identity import ResolutionKind, SerialRules, assignment_lock, resolve_device

        (rule,) = _rules_only((r"^(.+)$", r"\1", _manufacturer("short-broken")))
        NormalizationRule.objects.filter(pk=rule.pk).update(replacement=r"X\1")
        rules = SerialRules.load()

        assert resolve_device("12", rules=rules).kind is ResolutionKind.ABSENT
        assignment_lock(["12"], model=Device, rules=rules)
        with pytest.raises(RuleConfigurationError):
            resolve_device("ABC123", rules=rules)

    @pytest.mark.parametrize("value", ["ABC123\x00", "ABC123\ud800"], ids=["nul", "lone-surrogate"])
    @pytest.mark.parametrize("check", ["lookup", "lock", "assignment"])
    def test_an_unstorable_value_reads_no_rule(self, value, check):
        """No stored serial holds a NUL byte or a lone surrogate, so a broken rule refuses none of its checks."""
        from dcim.models import Device

        from netbox_librenms_plugin.models import NormalizationRule, RuleConfigurationError
        from netbox_librenms_plugin.serial_identity import (
            Assignment,
            ResolutionKind,
            SerialRules,
            assignment_lock,
            device_assignment,
            resolve_device,
        )
        from netbox_librenms_plugin.tests.conftest import make_device

        (rule,) = _rules_only((r"^(.+)$", r"\1", None))
        NormalizationRule.objects.filter(pk=rule.pk).update(replacement=r"X\1")
        rules = SerialRules.load()

        if check == "lookup":
            assert resolve_device(value, rules=rules).kind is ResolutionKind.ABSENT
        elif check == "lock":
            assignment_lock([value], model=Device, rules=rules)
        else:
            device = make_device(f"unstorable-serial-{ord(value[-1])}")
            assert device_assignment(device, value, rules=rules) == Assignment(None, absent=True)
        with pytest.raises(RuleConfigurationError):
            resolve_device("ABC123", rules=rules)

    @pytest.mark.parametrize("check", ["assignment", "retype", "written"])
    def test_a_value_without_a_three_character_run_reads_no_rule_in_the_writer_checks(self, check):
        """A broken rule of the device's own chain refuses no writer check of "12": no chain gives it an identity."""
        from netbox_librenms_plugin.models import NormalizationRule, RuleConfigurationError
        from netbox_librenms_plugin.serial_identity import (
            Assignment,
            SerialRules,
            device_assignment,
            retype_held,
            written_device_conflict,
        )
        from netbox_librenms_plugin.tests.conftest import make_device

        (rule,) = _rules_only((r"^(.+)$", r"\1", None))
        NormalizationRule.objects.filter(pk=rule.pk).update(replacement=r"X\1")
        device = make_device(f"short-serial-{check}", serial="12")
        new_type = _device_of(_manufacturer(f"short-{check}"), f"short-{check}-type", "").device_type
        rules = SerialRules.load()

        if check == "assignment":
            assert device_assignment(device, "12", rules=rules) == Assignment(None, absent=True)
        elif check == "retype":
            assert retype_held(device, new_type, rules=rules) is False
        else:
            assert written_device_conflict(device, rules=rules) is None
        with pytest.raises(RuleConfigurationError):
            device_assignment(device, "ABC123", rules=rules)

    def test_a_value_without_a_three_character_run_reads_no_rule_in_the_module_writer(self):
        """A broken rule of the device's chain refuses no Module write check of "12": no chain gives it an identity."""
        from netbox_librenms_plugin.models import NormalizationRule, RuleConfigurationError
        from netbox_librenms_plugin.serial_identity import Assignment, SerialRules, module_assignment
        from netbox_librenms_plugin.tests.conftest import install_module, make_device_with_module_bays

        (rule,) = _rules_only((r"^(.+)$", r"\1", None))
        NormalizationRule.objects.filter(pk=rule.pk).update(replacement=r"X\1")
        device = make_device_with_module_bays("short-serial-module", ["Slot 1"])
        module = install_module(device, "Slot 1", "SHORT-SERIAL-CARD", serial="12")
        rules = SerialRules.load()

        assert module_assignment(module, "12", rules=rules) == Assignment(None, absent=True)
        with pytest.raises(RuleConfigurationError):
            module_assignment(module, "ABC123", rules=rules)

    def test_a_module_placeholder_binds_no_module(self):
        from netbox_librenms_plugin.serial_identity import ResolutionKind, resolve_module
        from netbox_librenms_plugin.tests.conftest import install_module, make_device_with_module_bays

        device = make_device_with_module_bays("module-placeholder", ["Slot 1"])
        install_module(device, "Slot 1", "PLACEHOLDER-CARD", serial="BUILTIN")

        assert resolve_module("BUILTIN").kind is ResolutionKind.ABSENT

    def test_a_rule_whose_output_is_a_placeholder_leaves_no_identity(self):
        from netbox_librenms_plugin.serial_identity import ResolutionKind, resolve_device
        from netbox_librenms_plugin.tests.conftest import make_device

        # "unknown" has a run of three letters, so only the placeholder check after the rules refuses it.
        _rules_only((r"^VENDOR-(unknown)$", r"\1", None))
        make_device("rule-output-placeholder", serial="VENDOR-unknown")

        assert resolve_device("VENDOR-unknown").kind is ResolutionKind.ABSENT

    def test_every_admitted_contains_pattern_holds_a_three_character_run(self):
        """The admission rule guarantees a trigram: assert the run in the escaped pattern, not with show_trgm()."""
        from netbox_librenms_plugin.serial_identity import contains_pattern

        for key in ["ABC", "ABC++", "S/N-ABC", "a%b_c\\ABC", "1-2-345"]:
            pattern = contains_pattern(key)
            assert re.search(r"[A-Za-z0-9]{3}", pattern), pattern


def _member_with_broken_rule(tag, *, broken, with_module):
    """Return a non-master chassis member and a new DeviceType; the rule of the *broken* side does not conform."""
    from dcim.models import VirtualChassis

    from netbox_librenms_plugin.models import NormalizationRule
    from netbox_librenms_plugin.tests.conftest import install_module, make_module_bay, make_virtual_chassis

    master_maker, member_maker, new_maker = (_manufacturer(f"{tag}-{part}") for part in ("m", "s", "n"))
    (rule,) = _rules_only((SEEDED, r"\1", {"master": master_maker, "member": member_maker, "new": new_maker}[broken]))
    # A QuerySet.update() skips clean(), as a rule stored before the replacement check did.
    NormalizationRule.objects.filter(pk=rule.pk).update(replacement=r"X\1")
    master = _device_of(master_maker, f"{tag}-master", "MASTER-RETYPE")
    member = _device_of(member_maker, f"{tag}-member", "MEMBER-RETYPE")
    chassis = make_virtual_chassis(tag, master, member)
    VirtualChassis.objects.filter(pk=chassis.pk).update(master=master)
    if with_module:
        make_module_bay(member, "Slot 1", position="1")
        install_module(member, "Slot 1", f"{tag}-card", serial="CARD-RETYPE")
    member.refresh_from_db()
    return member, _device_of(new_maker, f"{tag}-new", "OTHER-RETYPE").device_type


@pytest.mark.django_db
class TestLookup:
    """One query finds every row whose key equals the incoming key under the row's own context."""

    @pytest.mark.parametrize(("stored", "incoming"), [("S/N ABC-LOOK", "ABC-LOOK"), ("ABC-LOOK", "S/N ABC-LOOK")])
    def test_a_decorated_serial_and_its_bare_form_find_each_other(self, stored, incoming):
        from netbox_librenms_plugin.serial_identity import ResolutionKind, resolve_device
        from netbox_librenms_plugin.tests.conftest import make_device

        _rules_only((SEEDED, r"\1", None))
        device = make_device("lookup-both-ways", serial=stored)

        found = resolve_device(incoming)

        assert found.kind is ResolutionKind.UNIQUE
        assert found.object == device

    def test_a_manufacturer_rule_confirms_only_rows_of_that_manufacturer(self):
        from netbox_librenms_plugin.serial_identity import ResolutionKind, resolve_device

        scoped = _manufacturer("scoped")
        other = _manufacturer("other")
        _rules_only((r"^X(.+)$", r"\1", scoped))
        with_rule = _device_of(scoped, "lookup-scoped", "XABC-1")
        _device_of(other, "lookup-unscoped", "XDEF-1")

        assert resolve_device("ABC-1").object == with_rule
        assert resolve_device("DEF-1").kind is ResolutionKind.NO_MATCH

    @pytest.mark.parametrize(
        ("stored", "incoming"),
        [("XMEMBER-SN2", "MEMBER-SN2"), ("MEMBER-SN2", "XMEMBER-SN2")],
        ids=["decorated-storage", "legacy-storage"],
    )
    def test_a_chassis_member_uses_the_rules_of_its_masters_manufacturer(self, stored, incoming):
        from netbox_librenms_plugin.serial_identity import resolve_device
        from netbox_librenms_plugin.tests.conftest import make_virtual_chassis

        master_maker = _manufacturer("master")
        member_maker = _manufacturer("member")
        _rules_only((r"^X(.+)$", r"\1", master_maker))
        master = _device_of(master_maker, "lookup-master", "MASTER-SN1")
        member = _device_of(member_maker, "lookup-member", stored)
        chassis = make_virtual_chassis("lookup-chassis", master, member)
        chassis.master = master
        chassis.save()

        assert resolve_device(incoming).object == member

    def test_a_master_outside_its_chassis_makes_a_probed_match_unavailable(self):
        from dcim.models import Device, VirtualChassis

        from netbox_librenms_plugin.serial_identity import ResolutionKind, resolve_device
        from netbox_librenms_plugin.tests.conftest import make_device, make_virtual_chassis

        master = make_device("lookup-stray-master", serial="STRAY-SN1")
        member = make_device("lookup-stray-member", serial="STRAY-SN2")
        chassis = make_virtual_chassis("lookup-stray-chassis", member)
        other = VirtualChassis.objects.create(name="lookup-stray-other")
        Device.objects.filter(pk=master.pk).update(virtual_chassis=other, vc_position=1)
        VirtualChassis.objects.filter(pk=chassis.pk).update(master=master)

        found = resolve_device("STRAY-SN2")

        assert found.kind is ResolutionKind.UNAVAILABLE
        assert found.object is None

    @pytest.mark.parametrize(("stored", "incoming"), [("ABCXDEF", "ABC_DEF"), ("ABC-DEF", "ABC%DEF")])
    def test_like_wildcards_in_a_key_stay_literal(self, stored, incoming):
        from dcim.models import Device

        from netbox_librenms_plugin.serial_identity import (
            ResolutionKind,
            _SerialCandidates,
            contains_pattern,
            resolve_device,
        )
        from netbox_librenms_plugin.tests.conftest import make_device

        tag = incoming.replace("%", "p")
        make_device(f"lookup-wildcard-{tag}", serial=stored)
        literal = make_device(f"lookup-wildcard-literal-{tag}", serial=f"Z{incoming}Z")
        # The SQL candidate read itself, not only the confirmed result: a confirmation drops a wildcard row too.
        candidates = Device.objects.filter(_SerialCandidates([incoming], [contains_pattern(incoming)]))

        assert list(candidates.values_list("pk", flat=True)) == [literal.pk]
        assert resolve_device(incoming).kind is ResolutionKind.NO_MATCH

    def test_a_backslash_in_a_serial_matches_literally(self):
        # A decorated stored value is found only by the LIKE candidate read, not by the exact match.
        from netbox_librenms_plugin.serial_identity import ResolutionKind, resolve_device
        from netbox_librenms_plugin.tests.conftest import make_device

        _rules_only((SEEDED, r"\1", None))
        device = make_device("lookup-backslash", serial="S/N ABC\\DEF")

        assert resolve_device("ABC\\DEF").object == device
        assert resolve_device("ABCXDEF").kind is ResolutionKind.NO_MATCH

    def test_unicode_padding_that_the_index_keeps_is_still_found(self):
        from netbox_librenms_plugin.serial_identity import resolve_device
        from netbox_librenms_plugin.tests.conftest import make_device

        device = make_device("lookup-nbsp", serial=" NBSP-SERIAL ")

        assert resolve_device("NBSP-SERIAL").object == device

    def test_an_external_queryset_update_is_seen_by_the_next_lookup(self):
        from dcim.models import Device

        from netbox_librenms_plugin.serial_identity import ResolutionKind, resolve_device
        from netbox_librenms_plugin.tests.conftest import make_device

        _rules_only((SEEDED, r"\1", None))
        device = make_device("lookup-external-edit", serial="OLD-EXTERNAL")
        Device.objects.filter(pk=device.pk).update(serial="S/N NEW-EXTERNAL")

        assert resolve_device("NEW-EXTERNAL").object == device
        assert resolve_device("OLD-EXTERNAL").kind is ResolutionKind.NO_MATCH

    def test_one_query_reads_the_candidates_of_a_whole_batch(self):
        from netbox_librenms_plugin.serial_identity import ResolutionKind, SerialRules, resolve_devices
        from netbox_librenms_plugin.tests.conftest import make_device

        _rules_only((SEEDED, r"\1", None))
        serials = [f"BATCH-SN{number:03}" for number in range(20)]
        for number, serial in enumerate(serials[:10]):
            make_device(f"lookup-batch-{number}", serial=f"S/N {serial}")
        rules = SerialRules.load()
        rules.candidates()

        with CaptureQueriesContext(connection) as queries:
            found = resolve_devices(serials, rules=rules)

        assert len(queries) == 1
        assert [found[serial].kind for serial in serials] == [ResolutionKind.UNIQUE] * 10 + [
            ResolutionKind.NO_MATCH
        ] * 10

    @pytest.mark.parametrize("serials", [(123, 123.0), (123.0, 123)])
    def test_batches_resolve_integer_and_float_serials_as_distinct_text(self, serials):
        from netbox_librenms_plugin.serial_identity import (
            SerialRules,
            resolve_device,
            resolve_device_write,
            resolve_devices,
            resolve_devices_write,
            resolve_module,
            resolve_modules,
        )
        from netbox_librenms_plugin.tests.conftest import install_module, make_device, make_device_with_module_bays

        _rules_only()
        device = make_device_with_module_bays("lookup-numeric-bays", ["Slot 1", "Slot 2"])
        devices = {text: make_device(f"lookup-numeric-{text}", serial=text) for text in ("123", "123.0")}
        modules = {
            "123": install_module(device, "Slot 1", "NUMERIC-CARD", serial="123"),
            "123.0": install_module(device, "Slot 2", "NUMERIC-CARD", serial="123.0"),
        }
        rules = SerialRules.load()
        context = rules.for_device(device)

        reads = resolve_devices(serials, rules=rules)
        writes = resolve_devices_write(serials, context, rules=rules)
        module_reads = resolve_modules(serials, rules=rules)
        assert {key: result.object for key, result in reads.items()} == devices
        assert {key: result.object for key, result in writes.items()} == devices
        assert {key: result.object for key, result in module_reads.items()} == modules

        for value, key in [(123, "123"), (123.0, "123.0"), (" 123 ", "123")]:
            assert resolve_device(value, rules=rules) == reads[key]
            assert resolve_device_write(value, context, rules=rules) == writes[key]
            assert resolve_module(value, rules=rules) == module_reads[key]

    @pytest.mark.parametrize("value", [True, ["ABC123"], {"serial": "ABC123"}], ids=["boolean", "list", "object"])
    def test_batches_do_not_match_the_string_representation_of_malformed_serials(self, value):
        from netbox_librenms_plugin.serial_identity import (
            ResolutionKind,
            SerialRules,
            resolve_devices,
            resolve_devices_write,
            resolve_modules,
        )
        from netbox_librenms_plugin.tests.conftest import install_module, make_device_with_module_bays

        _rules_only()
        text = str(value)
        device = make_device_with_module_bays("lookup-malformed", ["Slot 1"], serial=text)
        module = install_module(device, "Slot 1", "MALFORMED-CARD", serial=text)
        rules = SerialRules.load()
        context = rules.for_device(device)

        # A malformed value has no text of its own, so each result of a batch of it alone is Absent.
        for results in (
            resolve_devices([value], rules=rules),
            resolve_devices_write([value], context, rules=rules),
            resolve_modules([value], rules=rules),
        ):
            assert {result.kind for result in results.values()} == {ResolutionKind.ABSENT}

        # A real text serial still matches when it shares the malformed value's result key.
        for serials in ([value, text], [text, value]):
            assert resolve_devices(serials, rules=rules)[text].object == device
            assert resolve_devices_write(serials, context, rules=rules)[text].object == device
            assert resolve_modules(serials, rules=rules)[text].object == module

    @pytest.mark.parametrize("lock", [False, True], ids=["read", "locked"])
    def test_a_large_batch_confirms_each_row_only_against_the_values_of_its_key(self, monkeypatch, lock):
        from dcim.models import Device

        from netbox_librenms_plugin import serial_identity
        from netbox_librenms_plugin.serial_identity import resolve_devices
        from netbox_librenms_plugin.tests.conftest import make_device

        _rules_only((SEEDED, r"\1", None))
        serials = [f"SCALE-SN{number:03}" for number in range(300)]
        template = make_device("lookup-scale-template")
        devices = Device.objects.bulk_create(
            Device(
                name=f"lookup-scale-{number}",
                device_type_id=template.device_type_id,
                role_id=template.role_id,
                site_id=template.site_id,
                status="active",
                serial=f"S/N {serial}" if number % 2 else serial,
            )
            for number, serial in enumerate(serials)
        )
        compared = []
        original = serial_identity._matches_serial

        def counting(*args):
            compared.append(args)
            return original(*args)

        monkeypatch.setattr(serial_identity, "_matches_serial", counting)

        found = resolve_devices(serials, lock=lock)

        assert {serial: found[serial].object.pk for serial in serials} == {
            serial: device.pk for serial, device in zip(serials, devices, strict=True)
        }
        assert len(compared) <= 2 * len(serials), len(compared)

    @pytest.mark.parametrize("lookup", ["read", "write"])
    def test_a_later_holder_reads_no_value_that_two_holders_settled(self, monkeypatch, lookup):
        """Many spellings of one key: once two holders settle them, a later holder row does not read them again."""
        from dcim.models import Device

        from netbox_librenms_plugin import serial_identity
        from netbox_librenms_plugin.serial_identity import (
            ResolutionKind,
            SerialRules,
            resolve_devices,
            resolve_devices_write,
        )
        from netbox_librenms_plugin.tests.conftest import make_device

        _rules_only((SEEDED, r"\1", None))
        spellings = ["SETTLED-SN1", *(f"S/N{' ' * width}SETTLED-SN1" for width in range(1, 60))]
        template = make_device("settled-holder-template")
        Device.objects.bulk_create(
            Device(
                name=f"settled-holder-{number}",
                device_type_id=template.device_type_id,
                role_id=template.role_id,
                site_id=template.site_id,
                status="active",
                serial="SETTLED-SN1",
            )
            for number in range(60)
        )
        read = []
        original = serial_identity._row_candidates

        def counting(*args):
            candidates = original(*args)
            read.append(len(candidates))
            return candidates

        monkeypatch.setattr(serial_identity, "_row_candidates", counting)

        # The value without a holder keeps the scan open to the last row.
        values = [*spellings, "UNHELD-SN9"]
        if lookup == "read":
            found = resolve_devices(values)
        else:
            # A write lookup also lists each value under the key that the writer's context gives it.
            rules = SerialRules.load()
            found = resolve_devices_write(values, rules.context(None), rules=rules)

        assert {
            (found[spelling].kind, len(found[spelling].matches), found[spelling].complete) for spelling in spellings
        } == {(ResolutionKind.AMBIGUOUS, 2, False)}
        assert found["UNHELD-SN9"].kind is ResolutionKind.NO_MATCH
        assert all(not found[value].uncertain for value in spellings)
        assert sum(read) <= 2 * len(spellings), sum(read)

    def test_a_module_lookup_counts_only_the_devices_it_names(self):
        from netbox_librenms_plugin.serial_identity import ResolutionKind, resolve_module
        from netbox_librenms_plugin.tests.conftest import install_module, make_device_with_module_bays

        first = make_device_with_module_bays("module-scope-a", ["Slot 1"])
        second = make_device_with_module_bays("module-scope-b", ["Slot 1"])
        on_first = install_module(first, "Slot 1", "SCOPE-CARD", serial="SCOPE-SN1")
        install_module(second, "Slot 1", "SCOPE-CARD", serial="S/N SCOPE-SN1")
        _rules_only((SEEDED, r"\1", None))

        assert resolve_module("SCOPE-SN1", device_ids=[first.pk]).object == on_first
        assert resolve_module("SCOPE-SN1").kind is ResolutionKind.AMBIGUOUS

    def test_the_query_and_every_trigram_index_use_one_trimmed_expression(self):
        """The ORM sends the expression that the indexes store; the catalog is read, never a query plan."""
        from dcim.models import Device, Module

        from netbox_librenms_plugin.serial_identity import TRIM_CHARACTERS, resolve_device

        expected = f"btrim((serial)::text, '{TRIM_CHARACTERS}'::text)"
        sent = []

        def capture(execute, sql, params, many, context):
            sent.append(sql)
            return execute(sql, params, many, context)

        with connection.execute_wrapper(capture):
            resolve_device("EXPRESSION-SN1")
        (lookup,) = [sql for sql in sent if "LIKE ANY" in sql]
        trim_literal = "'" + TRIM_CHARACTERS + "'"
        assert lookup.count(f'BTRIM("dcim_device"."serial", {trim_literal})') == 2

        with connection.cursor() as cursor:
            # An index of the same name on a table of another schema must not count; the test rolls it back.
            cursor.execute("CREATE SCHEMA nblp_index_name_probe")
            cursor.execute("CREATE TABLE nblp_index_name_probe.dcim_module (serial varchar(50))")
            cursor.execute(
                "CREATE INDEX nblp_dcim_module_serial_trgm_idx ON nblp_index_name_probe.dcim_module (serial)"
            )
            cursor.execute("SET LOCAL quote_all_identifiers = off")
            cursor.execute(
                """
                SELECT index_class.relname, index_state.indrelid::regclass::text, access_method.amname,
                       operator_class.opcname, pg_get_expr(index_state.indexprs, index_state.indrelid),
                       index_state.indisvalid
                FROM pg_index AS index_state
                JOIN pg_class AS index_class ON index_class.oid = index_state.indexrelid
                JOIN pg_am AS access_method ON access_method.oid = index_class.relam
                JOIN pg_opclass AS operator_class ON operator_class.oid = index_state.indclass[0]
                WHERE index_class.relname = ANY(%s)
                  AND index_state.indrelid IN (to_regclass(%s), to_regclass(%s))
                ORDER BY index_class.relname
                """,
                [
                    [
                        "nblp_dcim_device_serial_trgm_idx",
                        "nblp_dcim_module_serial_trgm_idx",
                        "nblp_dcim_device_serial_trim_idx",
                    ],
                    Device._meta.db_table,
                    Module._meta.db_table,
                ],
            )
            indexes = cursor.fetchall()

        device, module = Device._meta.db_table, Module._meta.db_table
        assert indexes == [
            ("nblp_dcim_device_serial_trgm_idx", device, "gin", "gin_trgm_ops", expected, True),
            ("nblp_dcim_device_serial_trim_idx", device, "btree", "text_ops", expected, True),
            ("nblp_dcim_module_serial_trgm_idx", module, "gin", "gin_trgm_ops", expected, True),
        ]

    def test_the_migration_trims_the_characters_that_the_owner_trims(self):
        import importlib

        from netbox_librenms_plugin.serial_identity import TRIM_CHARACTERS

        module = importlib.import_module("netbox_librenms_plugin.migrations.0030_serial_trigram_indexes")

        assert module._SERIAL_TRIM_CHARACTERS == TRIM_CHARACTERS


@pytest.mark.django_db
class TestAmbiguity:
    """Two or more equivalent rows are Ambiguous, also when the user cannot see one of them."""

    def test_two_forms_of_one_serial_are_ambiguous_from_either_side(self):
        from netbox_librenms_plugin.serial_identity import ResolutionKind, resolve_device
        from netbox_librenms_plugin.tests.conftest import make_device

        _rules_only((SEEDED, r"\1", None))
        decorated = make_device("ambiguous-decorated", serial="S/N TWIN-SN1")
        bare = make_device("ambiguous-bare", serial="TWIN-SN1")

        for incoming in ("TWIN-SN1", "S/N TWIN-SN1"):
            found = resolve_device(incoming)
            assert found.kind is ResolutionKind.AMBIGUOUS
            assert found.object is None
            assert {device.pk for device in found.matches} == {decorated.pk, bare.pk}

    def test_a_batch_records_at_most_two_holders_of_each_value(self):
        from netbox_librenms_plugin.serial_identity import ResolutionKind, resolve_devices
        from netbox_librenms_plugin.tests.conftest import make_device

        _rules_only((SEEDED, r"\1", None))
        holders = {make_device(f"ambiguous-cap-{number}", serial="CAP-SN1").pk for number in range(4)}

        # The unmatched value keeps the batch read open after CAP-SN1 has two holders.
        found = resolve_devices(["CAP-SN1", "S/N CAP-SN1", "CAP-OPEN-SN2"])

        for value in ("CAP-SN1", "S/N CAP-SN1"):
            assert found[value].kind is ResolutionKind.AMBIGUOUS
            assert len(found[value].matches) == 2
            assert {row.pk for row in found[value].matches} <= holders
            assert found[value].complete is False
            assert found[value].uncertain == ()
        assert found["CAP-OPEN-SN2"].kind is ResolutionKind.NO_MATCH

    def test_excluding_one_of_two_rows_leaves_a_unique_match(self):
        from netbox_librenms_plugin.serial_identity import resolve_device
        from netbox_librenms_plugin.tests.conftest import make_device

        first = make_device("ambiguous-exclude-a", serial="EXCL-SN1")
        second = make_device("ambiguous-exclude-b", serial=" EXCL-SN1 ")

        assert resolve_device("EXCL-SN1", exclude_pks=[first.pk]).object == second

    @pytest.mark.parametrize("lock", [False, True], ids=["read", "locked"])
    def test_a_read_that_stops_at_two_refuses_an_exclusion_it_cannot_count(self, lock):
        """A locked read checks each match again after its lock; that check counts the spare read too."""
        from netbox_librenms_plugin.serial_identity import ResolutionKind, resolve_modules
        from netbox_librenms_plugin.tests.conftest import install_module, make_device_with_module_bays

        holders = [
            install_module(
                make_device_with_module_bays(f"spare-{tag}-{lock}", ["Slot 1"]),
                "Slot 1",
                "SPARE-CARD",
                serial="SPARE-SN1",
            )
            for tag in "abc"
        ]

        with pytest.raises(RuntimeError):
            resolve_modules(["SPARE-SN1"], lock=lock)["SPARE-SN1"].excluding([holders[0].pk])
        found = resolve_modules(["SPARE-SN1"], spare=1, lock=lock)["SPARE-SN1"].excluding([holders[0].pk])
        assert (found.kind, [row.pk for row in found.matches]) == (
            ResolutionKind.AMBIGUOUS,
            [holder.pk for holder in holders[1:]],
        )

    def test_a_spare_read_of_two_holders_is_complete(self):
        """The read did not stop at two matches, so it can leave one out and name the other."""
        from netbox_librenms_plugin.serial_identity import ResolutionKind, resolve_modules
        from netbox_librenms_plugin.tests.conftest import install_module, make_device_with_module_bays

        holders = [
            install_module(
                make_device_with_module_bays(f"spare-two-{tag}", ["Slot 1"]), "Slot 1", "SPARE-CARD", serial="SPARE-SN2"
            )
            for tag in "ab"
        ]

        read = resolve_modules(["SPARE-SN2"], spare=1)["SPARE-SN2"]
        found = read.excluding([holders[0].pk])

        assert (read.kind, read.complete) == (ResolutionKind.AMBIGUOUS, True)
        assert (found.kind, found.object) == (ResolutionKind.UNIQUE, holders[1])

    def test_import_validation_blocks_a_duplicate_that_the_user_cannot_see(self):
        from dcim.models import Device

        from netbox_librenms_plugin.import_utils import validate_device_for_import
        from netbox_librenms_plugin.import_utils.disclosure import scope_validation_disclosures
        from netbox_librenms_plugin.tests.conftest import make_device
        from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms

        _rules_only((SEEDED, r"\1", None))
        visible = make_device("hidden-dup-visible", serial="S/N HIDDEN-SN1")
        make_device("hidden-dup-hidden", serial="HIDDEN-SN1")
        user = grant(make_user_with_perms("hidden-dup-user", []), "view", Device, constraints={"pk": visible.pk})
        validation = validate_device_for_import(
            {"device_id": 7701, "hostname": "hidden-dup-row", "sysName": "hidden-dup-row", "serial": "HIDDEN-SN1"},
            include_vc_detection=False,
        )

        scope_validation_disclosures([validation], user)

        assert validation["existing_device"] is None
        assert validation["serial_duplicate"] is True
        assert validation["can_import"] is False


@pytest.mark.django_db
class TestGroupingAndPresentation:
    def test_a_group_of_two_equivalent_observations_is_kept_whole(self):
        from netbox_librenms_plugin.serial_identity import SerialRules, group

        _rules_only((SEEDED, r"\1", None))
        groups = group(["S/N GRP-SN1", "GRP-SN1", "GRP-SN2", "n/a"], SerialRules.load().context(None))

        assert sorted(len(items) for items in groups) == [1, 2]
        assert groups.find("GRP-SN1") == ("S/N GRP-SN1", "GRP-SN1")
        assert groups.absent == ["n/a"]
        assert groups.find("unknown") == ()

    def test_the_stored_form_is_the_trimmed_text_and_refuses_an_overlong_serial(self):
        from dcim.models import Device, Module

        from netbox_librenms_plugin.serial_identity import stored_form

        assert stored_form("  S/N RAW-SN1 ", Device) == "S/N RAW-SN1"
        assert stored_form(" n/a ", Module) == ""
        assert stored_form(0, Device) == "0"
        with pytest.raises(ValidationError) as refused:
            stored_form("S" * 51, Device)
        assert "serial" in refused.value.message_dict
        with pytest.raises(ValidationError) as malformed:
            stored_form(True, Device)
        assert "serial" in malformed.value.message_dict

    def test_a_legacy_stored_form_is_same_hardware_in_another_form(self):
        from netbox_librenms_plugin.serial_identity import SerialRules, display, stored_form_differs

        _rules_only((SEEDED, r"\1", None))
        context = SerialRules.load().context(None)

        assert stored_form_differs("LEGACY-SN1", "S/N LEGACY-SN1", context)
        assert not stored_form_differs("S/N LEGACY-SN1", " S/N LEGACY-SN1 ", context)
        assert not stored_form_differs("OTHER-SN1", "S/N LEGACY-SN1", context)
        assert display(" S/N LEGACY-SN1 ") == "S/N LEGACY-SN1"

    def test_padding_around_a_matching_stored_serial_is_another_form_that_the_writers_heal(self):
        from dcim.models import Device, Module

        from netbox_librenms_plugin.serial_identity import (
            SerialRules,
            device_assignment,
            module_assignment,
            stored_form_differs,
        )
        from netbox_librenms_plugin.tests.conftest import install_module, make_device_with_module_bays

        _rules_only()
        rules = SerialRules.load()
        assert stored_form_differs(" PAD12345 ", "PAD12345", rules.context(None))
        assert not stored_form_differs("PAD12345", " PAD12345 ", rules.context(None))
        device = make_device_with_module_bays("padded-serial", ["Slot 1"])
        module = install_module(device, "Slot 1", "PADDED-CARD")
        Device.objects.filter(pk=device.pk).update(serial=" PAD12345 ")
        Module.objects.filter(pk=module.pk).update(serial="\tCARD12345")
        device.refresh_from_db()
        module.refresh_from_db()

        assert device_assignment(device, "PAD12345", rules=rules).value == "PAD12345"
        assert module_assignment(module, "CARD12345", rules=rules).value == "CARD12345"
        Device.objects.filter(pk=device.pk).update(serial="PAD12345")
        device.refresh_from_db()
        assert device_assignment(device, " PAD12345 ", rules=rules).value is None

    def test_a_rule_edit_changes_the_freshness_token(self):
        from netbox_librenms_plugin.serial_identity import SerialRules, freshness_token

        (rule,) = _rules_only((SEEDED, r"\1", None))
        before = freshness_token("S/N FRESH-SN1", SerialRules.load().context(None))
        rule.match_pattern = r"^S/N:?\s+(.+)$"
        rule.save()

        assert freshness_token("S/N FRESH-SN1", SerialRules.load().context(None)) != before
        assert freshness_token("S/N FRESH-SN2", SerialRules.load().context(None)) != freshness_token(
            "S/N FRESH-SN1", SerialRules.load().context(None)
        )


@pytest.mark.django_db
class TestWriters:
    """Every refusing outcome blocks a write; an absent incoming serial never clears a stored one."""

    def test_the_refusing_outcomes(self):
        from netbox_librenms_plugin.serial_identity import REFUSING, ResolutionKind

        assert REFUSING == {ResolutionKind.UNIQUE, ResolutionKind.AMBIGUOUS, ResolutionKind.UNAVAILABLE}

    @pytest.mark.parametrize("first", ["global", "scoped"])
    def test_both_write_orders_of_two_rule_equivalent_serials_refuse_the_second(self, first):
        """A global device reports "PREFIX-ABC123"; a device of a maker whose rule strips "PREFIX-" reports "ABC123"."""
        from netbox_librenms_plugin.serial_identity import SerialRules, device_assignment
        from netbox_librenms_plugin.tests.conftest import make_device

        maker = _manufacturer("write-order")
        _rules_only((r"^PREFIX-(.+)$", r"\1", maker))
        devices = {"global": make_device("write-order-global"), "scoped": _device_of(maker, "write-order-scoped", "")}
        reported = {"global": "PREFIX-ABC123", "scoped": "ABC123"}
        second = "scoped" if first == "global" else "global"
        devices[first].serial = reported[first]
        devices[first].save()
        rules = SerialRules.load()

        assignment = device_assignment(devices[second], reported[second], rules=rules)

        assert assignment.value is None
        assert assignment.conflict.object == devices[first]

    @pytest.mark.parametrize("first", ["a", "b"])
    def test_two_manufacturer_rules_that_give_one_identity_refuse_the_second_write(self, first):
        """Maker A strips "A-" and maker B strips "B-": "A-ABC123" and "B-ABC123" are one identity."""
        from netbox_librenms_plugin.serial_identity import SerialRules, device_assignment

        makers = {tag: _manufacturer(f"two-rules-{first}-{tag}") for tag in ("a", "b")}
        _rules_only(*((rf"^{tag.upper()}-(.+)$", r"\1", maker) for tag, maker in makers.items()))
        devices = {tag: _device_of(maker, f"two-rules-{first}-{tag}", "") for tag, maker in makers.items()}
        second = "b" if first == "a" else "a"
        devices[first].serial = f"{first.upper()}-ABC123"
        devices[first].save()

        assignment = device_assignment(devices[second], f"{second.upper()}-ABC123", rules=SerialRules.load())

        assert assignment.value is None
        assert assignment.conflict.object == devices[first]

    def test_a_manufacturer_with_pk_zero_is_a_candidate_context(self):
        """PostgreSQL accepts an explicit pk of 0, so the lookup probes that manufacturer's rules too."""
        from dcim.models import Manufacturer

        from netbox_librenms_plugin.serial_identity import SerialRules, device_assignment
        from netbox_librenms_plugin.tests.conftest import make_device

        maker = Manufacturer.objects.create(pk=0, name="Serial maker zero", slug="serial-maker-zero")
        _rules_only((r"^X(.+)$", r"\1", maker))
        holder = _device_of(maker, "pk-zero-holder", "ABC123")
        writer = make_device("pk-zero-writer")

        assignment = device_assignment(writer, "XABC123", rules=SerialRules.load())

        assert assignment.value is None
        assert assignment.conflict.object == holder

    def test_the_check_after_a_write_reads_the_writer_rule_of_each_peer(self):
        """Maker A strips "A-" and maker B strips "B-"; the stored rows of one write set name one identity."""
        from netbox_librenms_plugin.serial_identity import ResolutionKind, SerialRules, written_device_conflict

        makers = {tag: _manufacturer(f"written-peers-{tag}") for tag in ("a", "b")}
        _rules_only(*((rf"^{tag.upper()}-(.+)$", r"\1", maker) for tag, maker in makers.items()))
        devices = {
            tag: _device_of(maker, f"written-peers-{tag}", f"{tag.upper()}-ABC123") for tag, maker in makers.items()
        }
        rules = SerialRules.load()

        for written, other in (("a", "b"), ("b", "a")):
            conflict = written_device_conflict(devices[written], rules=rules)
            assert (conflict.kind, conflict.object) == (ResolutionKind.UNIQUE, devices[other])

    def test_the_check_after_a_write_refuses_an_identity_that_two_other_rows_hold(self):
        """Three rows of one write set hold one identity; each check after the write sees two holders."""
        from netbox_librenms_plugin.serial_identity import ResolutionKind, SerialRules, written_device_conflict
        from netbox_librenms_plugin.tests.conftest import make_device

        _rules_only((SEEDED, r"\1", None))
        written = make_device("written-three-a", serial="S/N THREE-ABC123")
        make_device("written-three-b", serial="THREE-ABC123")
        make_device("written-three-c", serial="S/N THREE-ABC123")

        conflict = written_device_conflict(written, rules=SerialRules.load())

        assert conflict.kind is ResolutionKind.AMBIGUOUS

    def test_a_serial_swap_inside_one_write_set_skips_the_peer_that_the_same_write_changes(self):
        """Two devices swap their serials; each first assignment must not count the peer's old serial."""
        from netbox_librenms_plugin.serial_identity import SerialRules, device_assignment
        from netbox_librenms_plugin.tests.conftest import make_device

        _rules_only((SEEDED, r"\1", None))
        first = make_device("swap-first", serial="SWAP-AAA111")
        second = make_device("swap-second", serial="SWAP-BBB222")
        rules = SerialRules.load()

        assert device_assignment(first, "SWAP-BBB222", rules=rules, write_set_pks=[second.pk]).value == "SWAP-BBB222"
        assert device_assignment(first, "SWAP-BBB222", rules=rules).conflict.object == second

    @pytest.mark.parametrize("incoming", ["0", "", None])
    def test_an_incoming_serial_without_an_identity_keeps_the_stored_serial(self, incoming):
        from netbox_librenms_plugin.serial_identity import SerialRules, device_assignment
        from netbox_librenms_plugin.tests.conftest import make_device

        _rules_only((SEEDED, r"\1", None))
        device = make_device(f"keep-serial-{incoming}", serial="KEEP-ABC123")

        assignment = device_assignment(device, incoming, rules=SerialRules.load())

        assert (assignment.value, assignment.conflict) == (None, None)
        assert assignment.absent

    def test_the_check_after_a_write_finds_another_holder_of_the_written_identity(self):
        """Two rows of one write set skip each other before the write; the check after it finds the duplicate."""
        from netbox_librenms_plugin.serial_identity import ResolutionKind, SerialRules, written_device_conflict
        from netbox_librenms_plugin.tests.conftest import make_device

        _rules_only((SEEDED, r"\1", None))
        written = make_device("written-dup-a", serial="S/N DUP-ABC123")
        other = make_device("written-dup-b", serial="DUP-ABC123")
        rules = SerialRules.load()

        conflict = written_device_conflict(written, rules=rules)

        assert (conflict.kind, conflict.object) == (ResolutionKind.UNIQUE, other)
        assert written_device_conflict(written, rules=rules, exclude_pks=[other.pk]) is None

    @pytest.mark.parametrize("holder", ["ambiguous", "unavailable"])
    def test_a_device_write_refuses_an_ambiguous_or_unavailable_holder(self, holder):
        """Two holders, or a holder whose chassis context is unavailable, refuse the write as one holder does."""
        from dcim.models import Device, VirtualChassis

        from netbox_librenms_plugin.serial_identity import ResolutionKind, SerialRules, device_assignment
        from netbox_librenms_plugin.tests.conftest import make_device, make_virtual_chassis

        _rules_only((SEEDED, r"\1", None))
        if holder == "ambiguous":
            make_device("write-holder-a", serial="HELD-ABC123")
            make_device("write-holder-b", serial="HELD-ABC123")
        else:
            master = make_device("write-stray-master", serial="STRAY-MASTER1")
            member = make_device("write-stray-member", serial="HELD-ABC123")
            chassis = make_virtual_chassis("write-stray-chassis", member)
            other = VirtualChassis.objects.create(name="write-stray-other")
            Device.objects.filter(pk=master.pk).update(virtual_chassis=other, vc_position=1)
            VirtualChassis.objects.filter(pk=chassis.pk).update(master=master)
        writer = make_device(f"write-{holder}-writer")

        assignment = device_assignment(writer, "HELD-ABC123", rules=SerialRules.load())

        assert assignment.value is None
        assert assignment.conflict.kind is ResolutionKind(holder)

    @pytest.mark.parametrize("check", ["assignment", "after-write", "retype"])
    def test_a_device_write_refuses_a_legacy_row_that_can_be_the_same_hardware(self, check):
        """The maker's rule changes its own output: the legacy row stores the write's key of the value, unconfirmed."""
        from netbox_librenms_plugin.serial_identity import (
            UNCERTAIN_HOLDER,
            ResolutionKind,
            SerialRules,
            device_assignment,
            retype_held,
            written_device_conflict,
        )
        from netbox_librenms_plugin.tests.conftest import make_device

        maker = _manufacturer(f"legacy-{check}")
        _rules_only((r"^(.+)-X$", r"\1", maker))
        legacy = _device_of(maker, f"legacy-{check}-row", "LEGACY-SN1-X")
        writer = _device_of(maker, f"legacy-{check}-writer", "")
        rules = SerialRules.load()

        if check == "retype":
            plain = make_device(f"legacy-{check}-plain", serial="LEGACY-SN1-X-X")
            assert retype_held(plain, legacy.device_type, rules=rules) is True
            return
        if check == "assignment":
            conflict = device_assignment(writer, "LEGACY-SN1-X-X", rules=rules).conflict
        else:
            writer.serial = "LEGACY-SN1-X-X"
            writer.save()
            conflict = written_device_conflict(writer, rules=rules)
        assert (conflict.kind, conflict.reason, conflict.uncertain) == (
            ResolutionKind.UNAVAILABLE,
            UNCERTAIN_HOLDER,
            (legacy,),
        )

    def test_repeated_prefix_writers_share_a_transaction_lock(self):
        from dcim.models import Device
        from django.db import OperationalError, transaction

        from netbox_librenms_plugin.serial_identity import SerialRules, assignment_lock
        from netbox_librenms_plugin.tests.lock_conflict_helpers import lock_timeout, raised_sqlstates

        _rules_only((r"^X(.+)$", r"\1", None))
        rules = SerialRules.load()
        assignment_lock(["XABC"], model=Device, rules=rules)

        def second_writer():
            try:
                with (
                    lock_timeout(500),
                    raised_sqlstates() as states,
                    pytest.raises(OperationalError),
                    transaction.atomic(),
                ):
                    assignment_lock(["XXABC"], model=Device, rules=rules)
                return states
            finally:
                connection.close()

        with bounded_executor(max_workers=1) as executor:
            assert executor.submit(second_writer).result(timeout=5) == ["55P03"]

    @pytest.mark.parametrize(("stored", "incoming"), [("XABC", "XXABC"), ("XXABC", "XABC")])
    def test_a_repeated_prefix_refuses_a_device_assignment_in_either_order(self, stored, incoming):
        from netbox_librenms_plugin.serial_identity import UNCERTAIN_HOLDER, SerialRules, device_assignment

        maker = _manufacturer("repeated-prefix")
        _rules_only((r"^X(.+)$", r"\1", None))
        holder = _device_of(maker, "prefix-holder", stored)
        writer = _device_of(maker, "prefix-writer", "")

        assignment = device_assignment(writer, incoming, rules=SerialRules.load())

        assert assignment.value is None
        assert assignment.conflict.reason == UNCERTAIN_HOLDER
        assert assignment.conflict.uncertain == (holder,)

    def test_the_write_lookup_refuses_an_unavailable_writer_context(self):
        from netbox_librenms_plugin.serial_identity import (
            ResolutionKind,
            SerialContext,
            SerialRules,
            resolve_device_write,
        )

        _rules_only((SEEDED, r"\1", None))
        context = SerialContext(None, (), unavailable="The chassis master is outside the chassis.")

        found = resolve_device_write("ABC123", context, rules=SerialRules.load())

        assert found.kind is ResolutionKind.UNAVAILABLE

    def test_the_check_after_a_write_refuses_a_member_whose_master_left_the_chassis(self):
        """The writer refuses an unavailable context, so the check after the write refuses it too."""
        from dcim.models import Device, VirtualChassis

        from netbox_librenms_plugin.serial_identity import ResolutionKind, SerialRules, written_device_conflict
        from netbox_librenms_plugin.tests.conftest import make_device, make_virtual_chassis

        _rules_only((SEEDED, r"\1", None))
        master = make_device("written-stray-master", serial="WRITTEN-MASTER1")
        member = make_device("written-stray-member", serial="WRITTEN-ABC123")
        chassis = make_virtual_chassis("written-stray-chassis", member)
        other = VirtualChassis.objects.create(name="written-stray-other")
        Device.objects.filter(pk=master.pk).update(virtual_chassis=other, vc_position=1)
        VirtualChassis.objects.filter(pk=chassis.pk).update(master=master)
        member.refresh_from_db()

        conflict = written_device_conflict(member, rules=SerialRules.load())

        assert conflict is not None
        assert conflict.kind is ResolutionKind.UNAVAILABLE

    @pytest.mark.parametrize("rows", ["modules", "members"])
    def test_a_type_change_that_gives_two_serials_of_its_scope_one_identity_refuses(self, rows):
        """No other device holds the serials; the new rules alone key "XABC123" and "ABC123" to one identity."""
        from dcim.models import VirtualChassis

        from netbox_librenms_plugin.serial_identity import SerialRules, retype_conflict, retype_scope
        from netbox_librenms_plugin.tests.conftest import (
            install_module,
            make_device,
            make_module_bay,
            make_virtual_chassis,
        )

        old_maker, new_maker = _manufacturer(f"merge-old-{rows}"), _manufacturer(f"merge-new-{rows}")
        _rules_only((r"^X(.+)$", r"\1", new_maker))
        device = _device_of(old_maker, f"merge-{rows}", "MERGE-OWN1")
        if rows == "modules":
            for slot, serial in (("Slot 1", "XABC123"), ("Slot 2", "ABC123")):
                make_module_bay(device, slot, position=slot[-1])
                install_module(device, slot, f"merge-card-{slot[-1]}", serial=serial)
        else:
            members = [make_device(f"merge-member-{serial}", serial=serial) for serial in ("XABC123", "ABC123")]
            chassis = make_virtual_chassis(f"merge-chassis-{rows}", device, *members)
            VirtualChassis.objects.filter(pk=chassis.pk).update(master=device)
            device.refresh_from_db()
        new_type = _device_of(new_maker, f"merge-new-type-{rows}", "MERGE-OTHER1").device_type
        rules = SerialRules.load()

        assert retype_conflict(device, new_type, rules=rules, scope=retype_scope(device)) is True

    def test_a_member_of_a_new_chassis_is_skipped_when_a_device_holds_its_decorated_serial(self):
        from dcim.models import Device

        from netbox_librenms_plugin.tests.conftest import create_prepared_stack, make_device

        _rules_only((SEEDED, r"\1", None))
        existing = make_device("member-dedupe-existing", serial="S/N MEMBER-DEDUPE")
        master = make_device("member-dedupe-master", serial="MASTER-DEDUPE")
        members = [{"serial": "MASTER-DEDUPE", "position": 1}, {"serial": "MEMBER-DEDUPE", "position": 2}]

        chassis = create_prepared_stack(master, members, {"device_id": 7702})

        assert list(chassis.members.values_list("pk", flat=True)) == [master.pk]
        assert list(Device.objects.filter(serial__contains="MEMBER-DEDUPE").values_list("pk", flat=True)) == [
            existing.pk
        ]

    def test_a_chassis_master_type_change_checks_the_serial_of_every_member(self):
        """A member keeps the master's context: a new master type decides the member serials too."""
        from dcim.models import VirtualChassis

        from netbox_librenms_plugin.serial_identity import SerialRules, retype_conflict, retype_scope
        from netbox_librenms_plugin.tests.conftest import make_device, make_virtual_chassis

        old_maker, new_maker = _manufacturer("retype-old"), _manufacturer("retype-new")
        _rules_only((SEEDED, r"\1", None), (r"^X(AB)C$", r"\1", old_maker))
        master = _device_of(old_maker, "retype-master", "MASTER-SN1")
        member = make_device("retype-member", serial="XABC")
        chassis = make_virtual_chassis("retype-chassis", master, member)
        VirtualChassis.objects.filter(pk=chassis.pk).update(master=master)
        master.refresh_from_db()
        _device_of(new_maker, "retype-holder", "XABC")
        same_rules_type = _device_of(old_maker, "retype-same-maker", "OTHER-SN1").device_type
        new_type = _device_of(new_maker, "retype-new-type", "OTHER-SN2").device_type
        rules = SerialRules.load()

        scope = retype_scope(master)

        assert sorted(serial for _pk, serial in scope.devices) == ["MASTER-SN1", "XABC"]
        assert retype_conflict(master, new_type, rules=rules, scope=scope) is True
        assert retype_conflict(master, same_rules_type, rules=rules, scope=scope) is False
        assert retype_scope(member).devices == ()

    def test_a_type_change_refuses_a_holder_whose_own_rule_gives_the_new_identity(self):
        """The new maker strips "A-" and the holder's maker strips "B-"; only the holder's own rule names ABC123."""
        from netbox_librenms_plugin.serial_identity import SerialRules, retype_conflict, retype_scope

        old_maker, new_maker, holder_maker = (_manufacturer(f"retype-own-{tag}") for tag in ("old", "new", "holder"))
        _rules_only((r"^A-(.+)$", r"\1", new_maker), (r"^B-(.+)$", r"\1", holder_maker))
        device = _device_of(old_maker, "retype-own-device", "A-ABC123")
        _device_of(holder_maker, "retype-own-holder", "B-ABC123")
        new_type = _device_of(new_maker, "retype-own-new-type", "OTHER-SN3").device_type

        assert retype_conflict(device, new_type, rules=SerialRules.load(), scope=retype_scope(device)) is True

    @pytest.mark.parametrize("writes_serial", [False, True], ids=["type-only", "serial-in-the-same-write"])
    def test_a_type_change_with_the_same_rules_refuses_only_a_serial_that_the_same_write_sets(self, writes_serial):
        """Two devices store "SHARED-SN1"; the type alone gives it no new holder, a write of the held serial does."""
        from netbox_librenms_plugin.serial_identity import SerialRules, retype_conflict, retype_scope
        from netbox_librenms_plugin.tests.conftest import make_device

        _rules_only((SEEDED, r"\1", None))
        device = make_device(f"same-rules-retype-{writes_serial}", serial="OWN-SN1" if writes_serial else "SHARED-SN1")
        make_device(f"same-rules-retype-holder-{writes_serial}", serial="SHARED-SN1")
        scope = retype_scope(device)
        maker = _manufacturer(f"same-rules-{writes_serial}")
        new_type = _device_of(maker, f"same-rules-type-{writes_serial}", "").device_type
        if writes_serial:
            device.serial = "SHARED-SN1"

        assert retype_conflict(device, new_type, rules=SerialRules.load(), scope=scope) is writes_serial

    @pytest.mark.parametrize("broken", ["master", "member", "new"])
    def test_a_member_type_change_without_modules_reads_no_serial_rule(self, broken):
        """A member keeps the master's context and has no Module serials, so the change decides no serial."""
        from netbox_librenms_plugin.serial_identity import SerialRules, retype_conflict, retype_held, retype_scope

        member, new_type = _member_with_broken_rule(f"member-retype-{broken}", broken=broken, with_module=False)
        rules = SerialRules.load()

        assert retype_held(member, new_type, rules=rules) is False
        assert retype_conflict(member, new_type, rules=rules, scope=retype_scope(member)) is False

    def test_a_member_type_change_reads_the_broken_rule_of_its_module_serials(self):
        from netbox_librenms_plugin.models import RuleConfigurationError
        from netbox_librenms_plugin.serial_identity import SerialRules, retype_held

        member, new_type = _member_with_broken_rule("member-retype-module", broken="member", with_module=True)

        with pytest.raises(RuleConfigurationError):
            retype_held(member, new_type, rules=SerialRules.load())

    def test_a_page_stops_on_each_broken_rule_that_the_locks_of_a_type_change_read(self):
        """The locks of the Module serials read the rules of every manufacturer, also the rule of the chassis master."""
        from netbox_librenms_plugin.models import RuleConfigurationError
        from netbox_librenms_plugin.serial_identity import SerialRules, retype_held, retype_lock, retype_scope

        member, new_type = _member_with_broken_rule("member-retype-module-master", broken="master", with_module=True)

        with pytest.raises(RuleConfigurationError):
            retype_lock(retype_scope(member), rules=SerialRules.load())
        with pytest.raises(RuleConfigurationError):
            retype_held(member, new_type, rules=SerialRules.load())

    def test_a_member_is_skipped_when_another_device_holds_its_key_under_the_master_rules(self):
        from dcim.models import Device

        from netbox_librenms_plugin.tests.conftest import create_prepared_stack, make_device

        master_maker = _manufacturer("key-member")
        _rules_only((SEEDED, r"\1", None), (r"^X(.+)$", r"\1", master_maker))
        master = _device_of(master_maker, "key-member-master", "MASTER-KEY1")
        make_device("key-member-holder", serial="ABC")
        members = [{"serial": "MASTER-KEY1", "position": 1}, {"serial": "XABC", "position": 2}]

        chassis = create_prepared_stack(master, members, {"device_id": 7808})

        assert list(chassis.members.values_list("pk", flat=True)) == [master.pk]
        assert not Device.objects.filter(serial="XABC").exists()

    def test_a_chassis_is_not_created_when_the_master_type_changed_after_the_master_decision(self):
        """Under maker A the root "ABC" is FPC "XABC"; a type change to maker B, which has no rule, leaves no master."""
        from dcim.models import Device, DeviceType, VirtualChassis

        from netbox_librenms_plugin.import_utils.virtual_chassis import create_virtual_chassis_with_members
        from netbox_librenms_plugin.tests.conftest import prepared_stack

        maker_a, maker_b = _manufacturer("master-decision-a"), _manufacturer("master-decision-b")
        _rules_only((SEEDED, r"\1", None), (r"^X(.+)$", r"\1", maker_a))
        master = _device_of(maker_a, "master-decision", "ABC")
        members = [
            {"serial": "XABC", "position": 0, "root_serial": "ABC"},
            {"serial": "XDEF", "position": 1, "root_serial": "ABC"},
        ]
        prepared, master_member = prepared_stack(master, members)
        assert master_member["is_master"]
        # The same DeviceType row moves to maker B, so the stack stays prepared for the master's type.
        DeviceType.objects.filter(pk=master.device_type_id).update(manufacturer=maker_b)

        with pytest.raises(ValueError, match="does not match under the current device type"):
            create_virtual_chassis_with_members(master, prepared, {"device_id": 7809}, master_member=master_member)

        assert not VirtualChassis.objects.filter(members__pk=master.pk).exists()
        assert not Device.objects.filter(serial="XDEF").exists()

    def test_an_import_refuses_a_serial_that_a_device_committed_after_the_validation(self, settings):
        from netbox_librenms_plugin.import_utils import validate_device_for_import
        from netbox_librenms_plugin.import_utils.device_operations import import_single_device
        from netbox_librenms_plugin.tests.conftest import configure_default_librenms_server, make_device

        configure_default_librenms_server(settings)
        _rules_only((SEEDED, r"\1", None))
        libre_device = {
            "device_id": 7703,
            "hostname": "import-race-new",
            "sysName": "import-race-new",
            "serial": "IMPORT-RACE",
        }
        validation = validate_device_for_import(libre_device, include_vc_detection=False)
        assert validation["existing_device"] is None
        # Another import commits the same hardware in its decorated form after this validation.
        holder = make_device("import-race-holder", serial="S/N IMPORT-RACE")

        result = import_single_device(
            7703,
            server_key="default",
            validation=validation,
            manual_mappings={
                "site_id": holder.site_id,
                "device_type_id": holder.device_type_id,
                "device_role_id": holder.role_id,
            },
            libre_device=libre_device,
        )

        assert result["success"] is False
        assert "IMPORT-RACE" in result["error"]
        assert "import-race-holder" not in result["error"]


@pytest.mark.django_db
class TestHolderOnDevice:
    """One reader answers whether a Module on a write's target Device holds a serial, for the Modules tab and its writers."""

    @staticmethod
    def _devices(tag, count=2):
        from netbox_librenms_plugin.tests.conftest import make_device_with_module_bays

        return [make_device_with_module_bays(f"holder-{tag}-{n}", ["Slot 1", "Slot 2"]) for n in range(count)]

    def test_only_a_module_on_the_target_device_holds_the_serial(self):
        from netbox_librenms_plugin.serial_identity import HolderQuery, SerialRules, held_on_devices
        from netbox_librenms_plugin.tests.conftest import install_module

        _rules_only()
        target, other = self._devices("scope")
        rules = SerialRules.load()
        context = rules.for_module_target(target)
        own = install_module(target, "Slot 1", "HOLDER-CARD", serial="HELD-ON-TARGET")
        install_module(other, "Slot 1", "HOLDER-CARD", serial="HELD-ELSEWHERE")

        held = held_on_devices(
            [
                HolderQuery("HELD-ON-TARGET", target.pk, context),
                HolderQuery("HELD-ON-TARGET", target.pk, context, (own.pk,)),
                HolderQuery("HELD-ELSEWHERE", target.pk, context),
                HolderQuery("NOT-HELD-ANYWHERE", target.pk, context),
            ],
            rules=rules,
        )

        assert held[0] is not None and held[0].object == own
        assert held[1:] == [None, None, None]

    def test_one_read_answers_each_device_of_a_batch(self, django_assert_num_queries):
        """Rows on two members share one writer context, so one read serves both."""
        from netbox_librenms_plugin.serial_identity import HolderQuery, SerialRules, held_on_devices
        from netbox_librenms_plugin.tests.conftest import install_module

        _rules_only()
        first, second = self._devices("batch")
        rules = SerialRules.load()
        context = rules.for_module_target(first)
        install_module(second, "Slot 1", "HOLDER-CARD", serial="BATCH-SN1")
        queries = [HolderQuery("BATCH-SN1", first.pk, context), HolderQuery("BATCH-SN1", second.pk, context)]

        with django_assert_num_queries(1):
            held = held_on_devices(queries, rules=rules)

        assert [resolution is not None for resolution in held] == [False, True]

    def test_a_batch_reads_one_device_alone_once_for_rows_that_ask_the_same_question(self, django_assert_num_queries):
        """The shared read stops at its match cap, so each device is read alone, once for each distinct question."""
        from netbox_librenms_plugin.serial_identity import HolderQuery, SerialRules, held_on_devices
        from netbox_librenms_plugin.tests.conftest import install_module

        _rules_only()
        first, second = self._devices("repeat")
        rules = SerialRules.load()
        context = rules.for_module_target(first)
        holders = [install_module(first, slot, "HOLDER-CARD", serial="REPEAT-SN1") for slot in ("Slot 1", "Slot 2")]
        install_module(second, "Slot 1", "HOLDER-CARD", serial="REPEAT-SN1")
        queries = [
            *[HolderQuery("REPEAT-SN1", first.pk, context)] * 3,
            HolderQuery("REPEAT-SN1", first.pk, context, (holders[0].pk,)),
            HolderQuery("REPEAT-SN1", second.pk, context),
        ]

        # The shared read, then one read of the first device for each exclusion set, then one of the second device.
        with django_assert_num_queries(4):
            held = held_on_devices(queries, rules=rules)

        assert [sorted(row.pk for row in resolution.matches) for resolution in held[:3]] == [
            sorted(holder.pk for holder in holders)
        ] * 3
        assert [row.pk for row in held[3].matches] == [holders[1].pk]
        assert held[4] is not None

    def test_a_legacy_row_on_the_device_holds_the_serial(self):
        """A row that stores the rule output of the serial can be the same part, so it refuses a write beside it."""
        from dcim.models import Module

        from netbox_librenms_plugin.serial_identity import HolderQuery, SerialRules, held_on_devices
        from netbox_librenms_plugin.tests.conftest import install_module

        _rules_only((r"^0(.+)$", r"\1", None))
        (target,) = self._devices("legacy", count=1)
        legacy = install_module(target, "Slot 1", "HOLDER-CARD")
        # An earlier release stored the rule output; the rule strips its own output again.
        Module.objects.filter(pk=legacy.pk).update(serial="0LEGACY123")
        rules = SerialRules.load()

        (held,) = held_on_devices([HolderQuery("00LEGACY123", target.pk, rules.for_module_target(target))], rules=rules)

        assert held is not None
        assert [row.pk for row in (*held.matches, *held.uncertain)] == [legacy.pk]

    def test_a_legacy_row_after_two_holders_of_a_batch_with_a_spare_read_holds_the_serial(self):
        """The batch reads one match past the Ambiguous count, so a legacy row after two holders stays uncertain."""
        from dcim.models import Module

        from netbox_librenms_plugin.serial_identity import HolderQuery, SerialRules, held_on_devices
        from netbox_librenms_plugin.tests.conftest import install_module

        _rules_only((r"^0(.+)$", r"\1", None))
        first, second = self._devices("spare-legacy")
        holders = [install_module(first, slot, "HOLDER-CARD") for slot in ("Slot 1", "Slot 2")]
        legacy = install_module(second, "Slot 1", "HOLDER-CARD")
        Module.objects.filter(pk__in=[holder.pk for holder in holders]).update(serial="00SPARE123")
        # An earlier release stored the rule output; the rule strips its own output again.
        Module.objects.filter(pk=legacy.pk).update(serial="0SPARE123")
        rules = SerialRules.load()
        context = rules.for_module_target(first)
        # The excluded row of the first query makes the batch read one spare match.
        queries = [
            HolderQuery("00SPARE123", first.pk, context, (holders[0].pk,)),
            HolderQuery("00SPARE123", second.pk, context),
        ]

        held_first, held_second = held_on_devices(queries, rules=rules)

        assert [row.pk for row in held_first.matches] == [holders[1].pk]
        assert held_second is not None
        assert ([row.pk for row in held_second.matches], [row.pk for row in held_second.uncertain]) == ([], [legacy.pk])

    @pytest.mark.parametrize("requested", ["ab", "ba", "ac", "abc", "cba", "bd"])
    def test_one_read_of_nested_roots_gives_each_root_its_whole_tree(self, requested):
        """A requested root below another requested root keeps every module below it."""
        from netbox_librenms_plugin.serial_identity import module_subtree_serials, module_subtrees
        from netbox_librenms_plugin.tests.conftest import install_module

        (device,) = self._devices("nested", count=1)
        a = install_module(device, "Slot 1", "NESTED-A", serial="NESTED-A", child_bays=["Bay B"])
        b = install_module(device, "Bay B", "NESTED-B", serial="NESTED-B", child_bays=["Bay C"], parent_module=a)
        c = install_module(device, "Bay C", "NESTED-C", serial="NESTED-C", child_bays=["Bay D"], parent_module=b)
        d = install_module(device, "Bay D", "NESTED-D", serial="NESTED-D", parent_module=c)
        roots = [{"a": a, "b": b, "c": c, "d": d}[key].pk for key in requested]

        trees = module_subtrees(roots)

        assert trees == {pk: module_subtree_serials(pk) for pk in roots}
        assert [len(trees[pk]) for pk in roots] == [{a.pk: 4, b.pk: 3, c.pk: 2, d.pk: 1}[pk] for pk in roots]

    def test_the_tree_read_ends_on_a_nesting_cycle(self):
        """A row update outside NetBox validation can nest two modules in each other; each module counts once."""
        from dcim.models import Module, ModuleBay

        from netbox_librenms_plugin.serial_identity import module_subtrees
        from netbox_librenms_plugin.tests.conftest import install_module

        (device,) = self._devices("cycle", count=1)
        a = install_module(device, "Slot 1", "CYCLE-A", serial="CYCLE-A", child_bays=["Bay B"])
        b = install_module(device, "Bay B", "CYCLE-B", serial="CYCLE-B", child_bays=["Bay A"], parent_module=a)
        Module.objects.filter(pk=a.pk).update(module_bay=ModuleBay.objects.get(module=b, name="Bay A"))

        trees = module_subtrees([a.pk])

        assert [module.pk for module in trees[a.pk]] == sorted([a.pk, b.pk])


@pytest.fixture
def serial_librenms(settings, monkeypatch):
    """A real loopback LibreNMS under the server key ``default``."""
    from netbox_librenms_plugin.tests.conftest import configure_librenms_servers
    from netbox_librenms_plugin.tests.mock_librenms_server import librenms_mock_server

    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    with librenms_mock_server() as server:
        configure_librenms_servers(
            settings, {"default": {"librenms_url": server.url, "api_token": "serial-token", "cache_timeout": 0}}
        )
        yield server


def _validate(payload):
    from netbox_librenms_plugin.import_utils.device_operations import validate_device_for_import

    return validate_device_for_import(payload, api=None, server_key="default", include_vc_detection=False)


@pytest.mark.django_db
class TestEquivalentFormsAcrossDecisions:
    """S1: a stored "S/N X" and an incoming "X" name one device in every decision that looks a serial up."""

    def test_the_drift_check_of_a_linked_device_names_the_equivalent_holder(self):
        from netbox_librenms_plugin.tests.conftest import make_device

        _rules_only((SEEDED, r"\1", None))
        make_device("drift-linked", serial="OLD-DRIFT-SN", librenms_cf={"default": {"id": 7801}})
        holder = make_device("drift-holder", serial="S/N DRIFT-SN1")

        result = _validate({"device_id": 7801, "hostname": "drift-linked", "serial": "DRIFT-SN1"})

        assert result["serial_action"] == "conflict"
        assert result["serial_conflict"]["pk"] == holder.pk

    def test_the_merge_peer_is_found_in_its_other_form(self):
        from netbox_librenms_plugin.tests.conftest import make_device

        _rules_only((SEEDED, r"\1", None))
        host = make_device("merge-forms-host", serial="MERGE-SN1", librenms_cf={"default": {"id": 42}})
        oob = make_device("merge-forms-oob", serial="S/N MERGE-SN1", librenms_cf={"default": {"id": 99}})

        result = _validate({"device_id": 7804, "hostname": host.name, "sysName": host.name, "serial": "MERGE-SN1"})

        assert result["serial_action"] == "merge_netbox_devices"
        assert result["merge_candidates"]["oob_named"]["pk"] == oob.pk

    def test_the_serial_match_binds_the_device_that_stores_the_decorated_form(self):
        from netbox_librenms_plugin.tests.conftest import make_device

        _rules_only((SEEDED, r"\1", None))
        device = make_device("decorated-forms", serial="S/N DECORATED-SN1")

        validation = _validate({"device_id": 7805, "hostname": "unmatched-decorated", "serial": "DECORATED-SN1"})

        assert validation["existing_device"] == device
        assert validation["existing_match_type"] == "serial"

    def test_a_serial_update_refuses_an_equivalent_serial_that_another_device_holds(self, client, serial_librenms):
        from dcim.models import Device
        from django.urls import reverse

        from netbox_librenms_plugin.import_utils.disclosure import serial_conflict_text
        from netbox_librenms_plugin.serial_identity import Resolution, ResolutionKind
        from netbox_librenms_plugin.tests.conftest import make_device, make_superuser
        from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping
        from netbox_librenms_plugin.tests.view_test_helpers import message_texts

        _rules_only((SEEDED, r"\1", None))
        target = seed_mapping(make_device("assign-forms-target", serial="ASSIGN-OLD1"), "default", own=7802)
        holder = make_device("assign-forms-holder", serial="S/N ASSIGN-SN1")
        incoming = "ASSIGN-SN1"
        serial_librenms.device_info_response(device_id=7802, hostname=target.name, serial=incoming)
        client.force_login(make_superuser("assign-forms-user"))

        response = client.post(
            reverse("plugins:netbox_librenms_plugin:update_device_serial", kwargs={"pk": target.pk}),
            {"server_key": "default"},
        )

        assert Device.objects.get(pk=target.pk).serial == "ASSIGN-OLD1"
        request = response.wsgi_request
        conflict = Resolution(ResolutionKind.UNIQUE, (holder,))
        assert message_texts(request, "error") == [serial_conflict_text(conflict, incoming, request.user)]

    def test_a_serial_update_refuses_a_serial_whose_key_under_the_target_rules_another_device_holds(
        self, client, serial_librenms
    ):
        """The target's maker keys "XABC" to "ABC", which another maker's device stores plainly."""
        from dcim.models import Device
        from django.urls import reverse

        from netbox_librenms_plugin.import_utils.disclosure import serial_conflict_text
        from netbox_librenms_plugin.serial_identity import Resolution, ResolutionKind
        from netbox_librenms_plugin.tests.conftest import make_device, make_superuser
        from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping
        from netbox_librenms_plugin.tests.view_test_helpers import message_texts

        target_maker = _manufacturer("key-write-target")
        _rules_only((SEEDED, r"\1", None), (r"^X(.+)$", r"\1", target_maker))
        target = seed_mapping(_device_of(target_maker, "key-write-target", ""), "default", own=7806)
        holder = make_device("key-write-holder", serial="ABC")
        incoming = "XABC"
        serial_librenms.device_info_response(device_id=7806, hostname=target.name, serial=incoming)
        client.force_login(make_superuser("key-write-user"))

        response = client.post(
            reverse("plugins:netbox_librenms_plugin:update_device_serial", kwargs={"pk": target.pk}),
            {"server_key": "default"},
        )

        assert Device.objects.get(pk=target.pk).serial == ""
        request = response.wsgi_request
        conflict = Resolution(ResolutionKind.UNIQUE, (holder,))
        assert message_texts(request, "error") == [serial_conflict_text(conflict, incoming, request.user)]

    def test_an_import_refuses_a_serial_whose_key_under_the_new_type_rules_another_device_holds(self, settings):
        from netbox_librenms_plugin.import_utils import validate_device_for_import
        from netbox_librenms_plugin.import_utils.device_operations import import_single_device
        from netbox_librenms_plugin.tests.conftest import configure_default_librenms_server, make_device

        configure_default_librenms_server(settings)
        target_maker = _manufacturer("key-import")
        _rules_only((SEEDED, r"\1", None), (r"^X(.+)$", r"\1", target_maker))
        new_type = _device_of(target_maker, "key-import-type-donor", "DONOR-SN1").device_type
        holder = make_device("key-import-holder", serial="ABC")
        libre_device = {"device_id": 7807, "hostname": "key-import-new", "sysName": "key-import-new", "serial": "XABC"}

        validation = validate_device_for_import(libre_device, include_vc_detection=False)
        assert validation["existing_device"] is None

        result = import_single_device(
            7807,
            server_key="default",
            validation=validation,
            manual_mappings={
                "site_id": holder.site_id,
                "device_type_id": new_type.pk,
                "device_role_id": holder.role_id,
            },
            libre_device=libre_device,
        )

        assert result["success"] is False
        assert result["error"] == (
            "Cannot import device 7807: a NetBox device already has serial 'XABC'. Refresh the import list."
        )
        assert "key-import-holder" not in result["error"]

    def test_a_serial_update_refuses_a_serial_that_a_legacy_row_can_hold(self, client, serial_librenms):
        """The maker's rule changes its own output, so the legacy "LEGACY-SN1-X" can be the hardware "LEGACY-SN1-X-X"."""
        from dcim.models import Device
        from django.urls import reverse

        from netbox_librenms_plugin.import_utils.disclosure import serial_conflict_text
        from netbox_librenms_plugin.serial_identity import UNCERTAIN_HOLDER, Resolution, ResolutionKind
        from netbox_librenms_plugin.tests.conftest import make_superuser
        from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping
        from netbox_librenms_plugin.tests.view_test_helpers import message_texts

        maker = _manufacturer("legacy-write-target")
        _rules_only((r"^(.+)-X$", r"\1", maker))
        target = seed_mapping(_device_of(maker, "legacy-write-target", "LEGACY-OLD1"), "default", own=7821)
        _device_of(maker, "legacy-write-holder", "LEGACY-SN1-X")
        incoming = "LEGACY-SN1-X-X"
        serial_librenms.device_info_response(device_id=7821, hostname=target.name, serial=incoming)
        client.force_login(make_superuser("legacy-write-user"))

        response = client.post(
            reverse("plugins:netbox_librenms_plugin:update_device_serial", kwargs={"pk": target.pk}),
            {"server_key": "default"},
        )

        assert Device.objects.get(pk=target.pk).serial == "LEGACY-OLD1"
        request = response.wsgi_request
        conflict = Resolution(ResolutionKind.UNAVAILABLE, reason=UNCERTAIN_HOLDER)
        assert message_texts(request, "error") == [serial_conflict_text(conflict, incoming, request.user)]

    def test_an_import_refuses_a_serial_that_a_legacy_row_can_hold(self, settings):
        from dcim.models import Device

        from netbox_librenms_plugin.import_utils import validate_device_for_import
        from netbox_librenms_plugin.import_utils.device_operations import _serial_taken_message, import_single_device
        from netbox_librenms_plugin.serial_identity import UNCERTAIN_HOLDER, Resolution, ResolutionKind
        from netbox_librenms_plugin.tests.conftest import configure_default_librenms_server

        configure_default_librenms_server(settings)
        maker = _manufacturer("legacy-import")
        _rules_only((r"^(.+)-X$", r"\1", maker))
        legacy = _device_of(maker, "legacy-import-holder", "LEGACY-SN2-X")
        incoming = "LEGACY-SN2-X-X"
        libre_device = {"device_id": 7822, "hostname": "legacy-import-new", "sysName": "legacy-import-new"}
        libre_device["serial"] = incoming

        validation = validate_device_for_import(libre_device, include_vc_detection=False)
        assert validation["existing_device"] is None

        result = import_single_device(
            7822,
            server_key="default",
            validation=validation,
            manual_mappings={
                "site_id": legacy.site_id,
                "device_type_id": legacy.device_type_id,
                "device_role_id": legacy.role_id,
            },
            libre_device=libre_device,
        )

        assert result["success"] is False
        refusal = Resolution(ResolutionKind.UNAVAILABLE, reason=UNCERTAIN_HOLDER)
        assert result["error"] == _serial_taken_message(7822, incoming, refusal)
        assert not Device.objects.filter(name="legacy-import-new").exists()

    def test_a_serial_update_heals_a_legacy_stored_form(self, client, serial_librenms):
        from dcim.models import Device
        from django.urls import reverse

        from netbox_librenms_plugin.tests.conftest import make_device, make_superuser
        from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping

        _rules_only((SEEDED, r"\1", None))
        target = seed_mapping(make_device("heal-forms-target", serial="HEAL-SN1"), "default", own=7803)
        serial_librenms.device_info_response(device_id=7803, hostname=target.name, serial="S/N HEAL-SN1")
        client.force_login(make_superuser("heal-forms-user"))

        client.post(
            reverse("plugins:netbox_librenms_plugin:update_device_serial", kwargs={"pk": target.pk}),
            {"server_key": "default"},
        )

        assert Device.objects.get(pk=target.pk).serial == "S/N HEAL-SN1"


_REPLACED_HELPERS = frozenset(
    {
        "normalize_serial",
        "normalize_stack_serial",
        "normalize_inventory_serial",
        "vc_serial_key",
        "serials_match",
        "chassis_serial_key",
        "devices_with_serial",
        "find_devices_by_serial",
        "candidate_vc_serial_keys",
        "members_by_serial_key",
        "serial_rule_sets",
    }
)


@pytest.fixture
def caching_librenms(settings, monkeypatch, request):
    """A real loopback LibreNMS whose search results the plugin caches, under a server key of this test only."""
    from netbox_librenms_plugin.librenms_api import LibreNMSAPI
    from netbox_librenms_plugin.tests.conftest import configure_librenms_servers
    from netbox_librenms_plugin.tests.mock_librenms_server import librenms_mock_server

    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    server_key = re.sub(r"[^a-z0-9]+", "-", f"serial-cache-{request.node.name}".lower())
    with librenms_mock_server() as server:
        configure_librenms_servers(
            settings, {server_key: {"librenms_url": server.url, "api_token": "cache-token", "cache_timeout": 300}}
        )
        yield server, LibreNMSAPI(server_key=server_key)


def _cached_search(caching_librenms, serial, *, expect_cache_hit=False):
    """Validate one search row and check whether it came from the LibreNMS cache."""
    from netbox_librenms_plugin.import_utils.bulk_import import process_device_filters

    server, api = caching_librenms
    row = {"device_id": 7810, "hostname": "cache-incoming", "sysName": "cache-incoming", "serial": serial}
    server.register("/api/v0/devices", {"status": "ok", "devices": [{**row, "disabled": 0, "hardware": "", "os": ""}]})
    server.vc_inventory_callable(7810, [], {})
    (found,), from_cache = process_device_filters(
        api,
        {"hostname": "cache-incoming"},
        vc_detection_enabled=False,
        clear_cache=False,
        show_disabled=True,
        return_cache_status=True,
    )
    assert from_cache is expect_cache_hit
    return found["_validation"]


@pytest.mark.django_db
class TestWarmSearchResults:
    """Cached LibreNMS rows use the current serial rules and NetBox devices."""

    def test_vc_cache_keys_serialize_each_rule_snapshot_once(self, caching_librenms):
        from cProfile import Profile

        from netbox_librenms_plugin.import_utils.virtual_chassis import _vc_cache_key
        from netbox_librenms_plugin.serial_identity import SerialRules, _rules_digest

        _, api = caching_librenms
        (rule,) = _rules_only((SEEDED, r"\1", None))
        rules = SerialRules.load()

        with Profile() as profile:
            before = _vc_cache_key(api, 1, rules)
            _vc_cache_key(api, 2, rules)
        assert [entry.callcount for entry in profile.getstats() if entry.code == _rules_digest.__code__] == [1]

        rule.match_pattern = r"^Serial (.+)$"
        rule.save()
        assert _vc_cache_key(api, 1, SerialRules.load()) != before
        assert _vc_cache_key(api, 1, rules) == before

    def test_a_rule_deletion_drops_the_serial_match_on_a_warm_search(self, caching_librenms):
        from netbox_librenms_plugin.tests.conftest import make_device

        _rules_only((SEEDED, r"\1", None))
        holder = make_device("cache-rule-holder", serial="S/N CACHE-SN1")
        assert _cached_search(caching_librenms, "CACHE-SN1")["existing_device"] == holder

        _rules_only()

        assert _cached_search(caching_librenms, "CACHE-SN1", expect_cache_hit=True)["existing_device"] is None

    def test_a_rule_deletion_recomputes_serial_drift_on_a_warm_search(self, caching_librenms):
        from netbox_librenms_plugin.tests.conftest import make_device

        _rules_only((SEEDED, r"\1", None))
        make_device("cache-incoming", serial="S/N CACHE-SN3")
        assert _cached_search(caching_librenms, "CACHE-SN3")["serial_action"] is None

        _rules_only()

        assert _cached_search(caching_librenms, "CACHE-SN3", expect_cache_hit=True)["serial_action"] == "update_serial"

    @pytest.mark.parametrize("change", ["equivalent-duplicate", "holder-serial-changed"])
    def test_a_row_change_drops_the_serial_match_on_a_warm_search(self, caching_librenms, change):
        from dcim.models import Device

        from netbox_librenms_plugin.tests.conftest import make_device

        _rules_only((SEEDED, r"\1", None))
        holder = make_device(f"cache-row-holder-{change}", serial="S/N CACHE-SN2")
        assert _cached_search(caching_librenms, "CACHE-SN2")["existing_device"] == holder

        if change == "equivalent-duplicate":
            make_device(f"cache-row-twin-{change}", serial="CACHE-SN2")
        else:
            Device.objects.filter(pk=holder.pk).update(serial="REPLACED-SN9")
        validation = _cached_search(caching_librenms, "CACHE-SN2", expect_cache_hit=True)

        assert validation["existing_device"] is None
        assert validation["serial_duplicate"] is (change == "equivalent-duplicate")
        if change == "equivalent-duplicate":
            assert validation["can_import"] is False


@pytest.mark.django_db
class TestCompletedSearchJobResults:
    """S5: a completed background search shows the serial match that the current rows give."""

    @pytest.mark.parametrize("change", ["equivalent-duplicate", "holder-serial-changed"])
    def test_a_row_change_drops_the_serial_match_of_a_completed_job(self, caching_librenms, change):
        from uuid import uuid4

        from core.models import Job
        from dcim.models import Device

        from netbox_librenms_plugin.jobs import FilterDevicesJob
        from netbox_librenms_plugin.tests.conftest import make_device, make_superuser
        from netbox_librenms_plugin.views.imports.list import LibreNMSImportView

        _rules_only((SEEDED, r"\1", None))
        holder = make_device(f"job-holder-{change}", serial="S/N JOB-SN1")
        assert _cached_search(caching_librenms, "JOB-SN1")["existing_device"] == holder
        user = make_superuser(f"job-serial-user-{change}")
        job = Job.objects.create(name="Completed import search", user=user, job_id=uuid4(), data={})
        FilterDevicesJob(job).run(
            filters={"hostname": "cache-incoming"},
            vc_detection_enabled=False,
            clear_cache=False,
            show_disabled=True,
            server_key=caching_librenms[1].server_key,
        )
        Job.objects.filter(pk=job.pk).update(status="completed")
        if change == "equivalent-duplicate":
            make_device(f"job-twin-{change}", serial="JOB-SN1")
        else:
            Device.objects.filter(pk=holder.pk).update(serial="REPLACED-SN9")

        (row,) = LibreNMSImportView()._load_job_results(job.pk, user)

        assert row["_validation"]["existing_device"] is None
        assert row["_validation"]["serial_duplicate"] is (change == "equivalent-duplicate")
        if change == "equivalent-duplicate":
            assert (row["_validation"]["can_import"], row["_validation"]["is_ready"]) == (False, False)


def _literal_keys(value):
    """Return the literal string keys of a ``{...}`` or ``dict(...)`` expression, else []."""
    import ast

    if isinstance(value, ast.Dict):
        return [key.value for key in value.keys if isinstance(key, ast.Constant) and isinstance(key.value, str)]
    if isinstance(value, ast.Call) and getattr(value.func, "id", "") == "dict":
        return [keyword.arg for keyword in value.keywords if keyword.arg]
    return []


def _function_scopes(tree):
    """Return ``{node: function}`` for each node, with the innermost function that holds it, or the module."""
    import ast

    owners = {}

    def visit(node, owner):
        for child in ast.iter_child_nodes(node):
            owners[child] = owner
            visit(child, child if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else owner)

    visit(tree, tree)
    return owners


def _local_dict_keys(tree, owners):
    """Return ``{(function, name): keys}`` for each ``name = {...}`` or ``name = dict(...)``; later changes are not followed."""
    import ast

    keys = {}
    for node in ast.walk(tree):
        # An annotated binding (``name: dict = {...}``) is an AnnAssign with one target.
        if isinstance(node, ast.Assign) or (isinstance(node, ast.AnnAssign) and node.value is not None):
            for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                if isinstance(target, ast.Name):
                    keys.setdefault((owners[node], target.id), []).extend(_literal_keys(node.value))
    return keys


def _lookup_names(keyword, local_keys, owners, scope):
    """Return the lookup names of one call keyword; a ``**`` keyword has no arg, so its dictionary keys name them."""
    import ast

    if keyword.arg:
        return [keyword.arg]
    if isinstance(keyword.value, ast.Name):
        # The name resolves in the function of the call, else in the functions that enclose it.
        while (scope, keyword.value.id) not in local_keys and scope in owners:
            scope = owners[scope]
        return local_keys.get((scope, keyword.value.id), [])
    return _literal_keys(keyword.value)


def _serial_bypasses(source):
    """Return ``(line, form)`` for each replaced-helper reference and each lookup on the serial column."""
    import ast

    tree = ast.parse(source)
    owners = _function_scopes(tree)
    local_keys = _local_dict_keys(tree, owners)
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            found += [(node.lineno, alias.name) for alias in node.names if alias.name in _REPLACED_HELPERS]
        elif isinstance(node, (ast.Name, ast.Attribute)):
            name = node.id if isinstance(node, ast.Name) else node.attr
            if name in _REPLACED_HELPERS:
                found.append((node.lineno, name))
        if isinstance(node, ast.Call):
            callee = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
            if callee in {"filter", "exclude", "get", "get_or_create", "update_or_create", "Q"}:
                for keyword in node.keywords:
                    names = _lookup_names(keyword, local_keys, owners, owners[node])
                    found += [(node.lineno, name) for name in names if "serial" in name.split("__")]
    return found


def test_the_guard_scan_finds_each_bypass_form():
    """The control: without it, a scan that finds nothing would pass the package check by accident."""
    source = (
        "from netbox_librenms_plugin.utils import normalize_serial\n"
        "virtual_chassis.vc_serial_key()\n"
        "Device.objects.filter(serial=value)\n"
        "Module.objects.exclude(device=device, serial__in=values)\n"
        "Q(serial__iexact=value)\n"
        "Module(device=device, serial=value)\n"
        "Module.objects.filter(device__serial=value)\n"
        "Q(module__serial__iexact=value)\n"
        "Device.objects.filter(**{'serial': value})\n"
        "Device.objects.filter(serial_number=value, **{'name': value})\n"
        "lookup = {'serial__iexact': value}\n"
        "Device.objects.filter(**lookup)\n"
        "other = dict(name=value)\n"
        "Device.objects.filter(**other)\n"
        "Q(**dict(device__serial=value))\n"
        "Device.objects.get_or_create(serial=value, defaults={'name': value})\n"
        "Module.objects.update_or_create(device=device, serial__iexact=value)\n"
        "Device.objects.update_or_create(name=value, defaults={'serial': value})\n"
        "annotated: dict = {'serial': value}\n"
        "Device.objects.filter(**annotated)\n"
        "named: dict = {'name': value}\n"
        "Device.objects.filter(**named)\n"
    )

    assert sorted(line for line, _form in _serial_bypasses(source)) == [1, 2, 3, 4, 5, 7, 8, 9, 12, 15, 16, 17, 20]


def test_the_guard_scan_resolves_a_lookup_dict_in_the_function_of_its_call():
    """The control: a payload in one function does not name the lookup of another function with the same name."""
    source = (
        "def payload(value):\n"
        "    lookup = {'serial': value}\n"
        "    return lookup\n"
        "def by_name(name):\n"
        "    lookup = {'name': name}\n"
        "    return Device.objects.filter(**lookup)\n"
        "def by_serial(value):\n"
        "    lookup = {'serial': value}\n"
        "    def run():\n"
        "        return Device.objects.filter(**lookup)\n"
        "    return run()\n"
    )

    assert _serial_bypasses(source) == [(10, "serial")]


def test_no_module_outside_the_owner_uses_a_replaced_helper_or_the_serial_column():
    from pathlib import Path

    package = Path(__file__).resolve().parents[1]
    offenders = {
        str(path.relative_to(package)): found
        for path in package.rglob("*.py")
        if not {"tests", "migrations"} & set(path.relative_to(package).parts)
        and path.name != "serial_identity.py"
        and (found := _serial_bypasses(path.read_text()))
    }

    assert offenders == {}


@transactional_db_with_all_apps()
def test_a_locked_lookup_keeps_a_holder_whose_device_type_changed_during_the_lock_wait():
    from dcim.models import Device
    from django.db import transaction

    from netbox_librenms_plugin.serial_identity import resolve_devices

    holder = _device_of(_manufacturer("lock-wait"), "lock-wait-holder", "LOCKWAIT-SN1")
    new_type = _device_of(_manufacturer("lock-wait-new"), "lock-wait-other", "").device_type
    _rules_only((r"^LOCKWAIT-(SN1)$", r"\1", new_type.manufacturer))
    pid = SimpleQueue()

    def locked_lookup():
        try:
            pid.put(backend_pid(connection))
            with transaction.atomic():
                return resolve_devices(["LOCKWAIT-SN1", "SN1"], lock=True)
        finally:
            connection.close()

    with second_connection() as other, bounded_executor(max_workers=1) as executor:
        with other.cursor() as cursor:
            cursor.execute(
                f'UPDATE "{Device._meta.db_table}" SET device_type_id = %s WHERE id = %s', [new_type.pk, holder.pk]
            )
        lookup = executor.submit(locked_lookup)
        wait_for_lock_wait(connection, pid.get(timeout=5))
        other.commit()
        found = lookup.result(timeout=10)

    # The holder still has the serial, and its context comes from the type that the other session committed.
    assert found["LOCKWAIT-SN1"].object.device_type == new_type
    assert found["SN1"].object == holder
