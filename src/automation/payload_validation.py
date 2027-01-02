"""Payload JSON Schemas derived from the automation manifest, and validation.

``payload_schema(job_type)`` turns the declared run-form ``fields`` of a spec (or of
a custom automation) into a Draft 2020-12 JSON Schema, so an API caller (the MCP
server, a script) can learn — and is held to — the same inputs the UI form
collects. Bespoke-form (``custom_ui``) types declare no fields yet, so their schema
is ``None`` and their payload is accepted as before.

Validation modes (doc/mcp-server-design.md §4.2):

* **strict** (API-token requests): type / required / range / enum errors **and
  unknown keys** are errors.
* **lenient** (browser sessions): errors are returned for logging only — the UI
  keeps working while the warnings show whether it can be made strict later.
"""

from __future__ import annotations

from typing import Any

from jsonschema import Draft202012Validator

# Keys every payload may carry regardless of the job type: the model choice the UI
# sends with each run and the retry budget, all popped by the executor
# (executor._execute_run) before the flow sees the payload.
_RESERVED_SCHEMAS: dict[str, dict] = {
    "llm_provider": {"type": "string", "description": "LLM override for this run"},
    "llm_model": {"type": "string", "description": "LLM override for this run"},
    "max_retries": {"type": "integer", "minimum": 0,
                    "description": "Extra attempts when a run fails or fails validation"},
}
RESERVED_PAYLOAD_KEYS: tuple[str, ...] = tuple(_RESERVED_SCHEMAS)

_TYPE_MAP = {
    "text": "string",
    "textarea": "string",
    "url": "string",
    "select": "string",
    "number": "number",
    "checkbox": "boolean",
}


def _field_schema(f: dict) -> dict:
    ftype = f.get("type") or "text"
    out: dict[str, Any] = {"type": _TYPE_MAP.get(ftype, "string")}
    if ftype == "url":
        out["format"] = "uri"  # annotation only: the UI sends "" to clear a default
    title = (f.get("label") or f.get("name") or "").strip()
    if title:
        out["title"] = title
    if f.get("help"):
        out["description"] = f["help"]
    if f.get("default") is not None:
        out["default"] = f["default"]
    if ftype == "number":
        if f.get("min") is not None:
            out["minimum"] = f["min"]
        if f.get("max") is not None:
            out["maximum"] = f["max"]
    if ftype == "select" and f.get("options"):
        values = [o[0] for o in f["options"]]
        # The UI sends "" for a cleared optional select that has a default.
        if not f.get("required") and "" not in values:
            values.append("")
        out["enum"] = values
    return out


def schema_from_fields(fields: list[dict], *, title: str = "") -> dict:
    """JSON Schema for a manifest entry's ``fields`` (list of field dicts)."""
    props: dict[str, Any] = {f["name"]: _field_schema(f) for f in fields if f.get("name")}
    for key, sub in _RESERVED_SCHEMAS.items():
        props.setdefault(key, dict(sub))
    schema: dict[str, Any] = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": props,
        "required": [f["name"] for f in fields if f.get("name") and f.get("required")],
    }
    if title:
        schema["title"] = title
    return schema


def manifest_entry(job_type: str) -> dict | None:
    """The manifest entry (built-in spec or enabled custom automation) for a type."""
    from src import custom_automations, settings_store
    from src.automation import spec

    if custom_automations.is_custom(job_type):
        entries = custom_automations.manifest_entries()
    else:
        entries = settings_store.with_tailor_defaults(spec.manifest())
    return next((e for e in entries if e["job_type"] == job_type), None)


def payload_schema(job_type: str) -> dict | None:
    """The payload schema for ``job_type``; None for unknown and ``custom_ui`` types."""
    entry = manifest_entry(job_type)
    if entry is None or entry.get("custom_ui"):
        return None
    return schema_from_fields(entry.get("fields") or [], title=entry.get("name", ""))


def _path(err) -> str:
    return "/".join(str(p) for p in err.absolute_path) or "(payload)"


def validate_payload(job_type: str, payload: Any, *, strict: bool) -> list[dict]:
    """Errors as ``[{path, message}]`` (empty = valid). No schema ⇒ no errors."""
    schema = payload_schema(job_type)
    if schema is None:
        return []
    if strict:
        schema = {**schema, "additionalProperties": False}
    validator = Draft202012Validator(schema)
    errors = sorted(validator.iter_errors(payload), key=lambda e: (_path(e), e.message))
    return [{"path": _path(e), "message": e.message} for e in errors]
