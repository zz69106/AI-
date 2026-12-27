"""Config v1 正例 / 反例（路线图 §3.4）。"""

import pytest

import fixtures as F
from contracts.validator import ContractValidationError, validate


def test_valid_config_passes():
    validate(F.config())


def test_require_quote_must_be_true():
    with pytest.raises(ContractValidationError) as exc:
        validate(F.config(**_replace("invoice", "require_quote", False)))
    assert "SCHEMA_CONST" in F.rules(exc.value)
    assert "/invoice/require_quote" in F.pointers(exc.value)


def test_storage_mode_fixed_to_k1():
    with pytest.raises(ContractValidationError) as exc:
        validate(F.config(**_replace("storage", "mode", "K4")))
    assert "SCHEMA_CONST" in F.rules(exc.value)
    assert "/storage/mode" in F.pointers(exc.value)


def test_access_log_must_be_all_false():
    payload = F.config()
    F.deep_set(payload, "auth.ticket.access_log.uri", True)
    with pytest.raises(ContractValidationError) as exc:
        validate(payload)
    assert "SCHEMA_CONST" in F.rules(exc.value)
    assert "/auth/ticket/access_log/uri" in F.pointers(exc.value)


def test_alert_thresholds_must_match_capacity():
    payload = F.config()
    F.deep_set(payload, "ops.alert.disk_warn_pct", 25)
    with pytest.raises(ContractValidationError) as exc:
        validate(payload)
    assert "CONFIG_ALERT_THRESHOLD_MISMATCH" in F.rules(exc.value)
    assert "/ops/alert/disk_warn_pct" in F.pointers(exc.value)


def test_plaintext_secret_is_forbidden():
    payload = F.config()
    F.deep_set(payload, "wecom.secret", "plain-text-secret")
    with pytest.raises(ContractValidationError) as exc:
        validate(payload)
    assert "FORBIDDEN_SECRET_FIELD" in F.rules(exc.value)
    assert "/wecom/secret" in F.pointers(exc.value)


def test_plaintext_api_key_is_forbidden():
    payload = F.config()
    F.deep_set(payload, "model.api_key", "sk-demo")
    with pytest.raises(ContractValidationError) as exc:
        validate(payload)
    assert "FORBIDDEN_SECRET_FIELD" in F.rules(exc.value)
    assert "/model/api_key" in F.pointers(exc.value)


def test_secret_ref_is_allowed():
    payload = F.config()
    F.deep_set(payload, "wecom.secret_ref", "dpapi://wecom/secret-v2")
    validate(payload)


def test_limits_are_cent_integers():
    payload = F.config()
    F.deep_set(payload, "invoice.max_amount_per_invoice", 10000000.0)
    with pytest.raises(ContractValidationError) as exc:
        validate(payload)
    assert "AMOUNT_MUST_BE_CENT" in F.rules(exc.value)
    assert "/invoice/max_amount_per_invoice" in F.pointers(exc.value)


def test_missing_group_is_rejected():
    payload = F.config()
    del payload["storage"]
    with pytest.raises(ContractValidationError) as exc:
        validate(payload)
    assert "SCHEMA_REQUIRED" in F.rules(exc.value)
    assert "/storage" in F.pointers(exc.value)


def test_telemetry_defaults_false_but_can_be_enabled():
    payload = F.config()
    F.deep_set(payload, "ops.telemetry.enabled", True)
    validate(payload)


def test_alert_channel_is_wecom_robot():
    payload = F.config()
    F.deep_set(payload, "ops.alert.channel", "sms")
    with pytest.raises(ContractValidationError) as exc:
        validate(payload)
    assert "SCHEMA_CONST" in F.rules(exc.value)


def test_config_signature_must_be_hmac_sha256():
    payload = F.config()
    F.deep_set(payload, "security.config_signature.algo", "md5")
    with pytest.raises(ContractValidationError) as exc:
        validate(payload)
    assert "SCHEMA_CONST" in F.rules(exc.value)
    assert "/security/config_signature/algo" in F.pointers(exc.value)


def test_on_events_enum_is_closed():
    payload = F.config()
    F.deep_set(payload, "ops.alert.on_events", ["BACKUP_FAIL", "UNKNOWN_EVENT"])
    with pytest.raises(ContractValidationError) as exc:
        validate(payload)
    assert "SCHEMA_ENUM" in F.rules(exc.value)


def _replace(group: str, key: str, value):
    payload = F.config()
    payload[group][key] = value
    return {group: payload[group]}
