"""Payload JSON Schemas derived from the manifest (src/automation/payload_validation.py)."""

import pytest
from jsonschema import Draft202012Validator

from src.automation import spec
from src.automation.payload_validation import (
    RESERVED_PAYLOAD_KEYS,
    payload_schema,
    schema_from_fields,
    validate_payload,
)

GENERIC = [s.job_type for s in spec.REGISTRY.values() if not s.custom_ui]
BESPOKE = [s.job_type for s in spec.REGISTRY.values() if s.custom_ui]


def _f(**kw):
    return {"name": "x", "type": "text", "label": "X", "required": False, "default": None,
            "min": None, "max": None, "help": "", "options": [], **kw}


@pytest.mark.parametrize("ftype,expected", [
    ("text", "string"), ("textarea", "string"), ("url", "string"), ("select", "string"),
    ("number", "number"), ("checkbox", "boolean"), ("weird", "string"),
])
def test_field_type_mapping(ftype, expected):
    schema = schema_from_fields([_f(type=ftype)])
    assert schema["properties"]["x"]["type"] == expected


def test_number_range_default_required_and_enum():
    schema = schema_from_fields([
        _f(name="n", type="number", min=1, max=5, default=3, required=True, help="how many"),
        _f(name="s", type="select", options=[["a", "A"], ["b", "B"]]),
    ])
    n = schema["properties"]["n"]
    assert (n["minimum"], n["maximum"], n["default"], n["description"]) == (1, 5, 3, "how many")
    assert schema["required"] == ["n"]
    assert schema["properties"]["s"]["enum"] == ["a", "b", ""]  # "" = cleared optional


def test_reserved_keys_always_present():
    props = schema_from_fields([])["properties"]
    assert set(RESERVED_PAYLOAD_KEYS) == {"llm_provider", "llm_model", "max_retries"}
    assert props["llm_provider"]["type"] == props["llm_model"]["type"] == "string"
    assert props["max_retries"] == {**props["max_retries"], "type": "integer", "minimum": 0}


def test_strict_accepts_executor_reserved_keys():
    # executor._execute_run pops max_retries too, so a token caller may send it.
    ok = {"llm_provider": "openai", "llm_model": "gpt-x", "max_retries": 2}
    assert validate_payload("hacker_news_digest", ok, strict=True) == []
    errs = validate_payload("hacker_news_digest", {"max_retries": -1}, strict=True)
    assert errs and errs[0]["path"] == "max_retries"


@pytest.mark.parametrize("job_type", GENERIC)
def test_every_generic_spec_has_a_valid_schema(job_type):
    schema = payload_schema(job_type)
    assert schema is not None
    Draft202012Validator.check_schema(schema)


@pytest.mark.parametrize("job_type", GENERIC)
def test_defaults_pass_their_own_schema_strictly(job_type):
    sample = {"number": 1, "checkbox": True, "url": "https://example.com"}
    payload = {}
    for f in spec.REGISTRY[job_type].fields:
        if f.default is not None:
            payload[f.name] = f.default
        elif f.required:
            payload[f.name] = f.options[0][0] if f.options else sample.get(f.type, "x")
    payload.update(llm_provider="openai", llm_model="gpt-x")
    assert validate_payload(job_type, payload, strict=True) == []


@pytest.mark.parametrize("job_type", BESPOKE)
def test_bespoke_forms_have_no_schema_yet(job_type):
    assert payload_schema(job_type) is None
    assert validate_payload(job_type, {"anything": 1}, strict=True) == []


def test_unknown_type_has_no_schema():
    assert payload_schema("no_such_type") is None


def test_strict_rejects_unknown_keys_lenient_does_not():
    errs = validate_payload("hacker_news_digest", {"bogus": 1}, strict=True)
    assert errs and errs[0]["path"] == "(payload)" and "bogus" in errs[0]["message"]
    assert validate_payload("hacker_news_digest", {"bogus": 1}, strict=False) == []


def test_type_and_range_errors_have_paths():
    num = next(f for f in spec.REGISTRY["hacker_news_digest"].fields if f.type == "number")
    errs = validate_payload("hacker_news_digest", {num.name: "ten"}, strict=False)
    assert errs == [{"path": num.name, "message": "'ten' is not of type 'number'"}]
    if num.max is not None:
        errs = validate_payload("hacker_news_digest", {num.name: num.max + 1}, strict=True)
        assert errs and errs[0]["path"] == num.name


def test_required_field_missing():
    s = next(s for s in spec.REGISTRY.values()
             if not s.custom_ui and any(f.required for f in s.fields))
    errs = validate_payload(s.job_type, {}, strict=True)
    assert any("required" in e["message"] for e in errs)
