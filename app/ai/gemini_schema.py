"""Convert a Pydantic model's JSON Schema into the subset Gemini accepts.

The Gemini Developer API's `responseSchema` is an OpenAPI-style Schema object,
not full JSON Schema. Unknown keywords are rejected with 400 INVALID_ARGUMENT,
e.g. `additionalProperties`, which Pydantic emits for models with
extra="forbid". (google-genai 3.7.0 means to block that keyword in Developer
API mode, but its check tests truthiness, so `additionalProperties: false`
slips through to the API.)

This only shapes what is *sent* to Gemini. The Pydantic model itself is not
changed, and responses are still validated against it locally, so every rule
removed here (unknown fields, cross-field consistency) is still enforced.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel

# Fields of the Gemini Developer API Schema object, as listed in the official
# REST reference (ai.google.dev/api, "Schema"). minLength/maxLength and
# min/maxProperties are accepted there but ignored during generation.
GEMINI_SCHEMA_FIELDS = frozenset({
    "type", "format", "title", "description", "nullable", "enum", "items",
    "maxItems", "minItems", "properties", "required", "minProperties",
    "maxProperties", "minimum", "maximum", "minLength", "maxLength", "pattern",
    "example", "anyOf", "propertyOrdering", "default",
})

# JSON Schema references; the SDK inlines them before sending, so they never
# reach the API themselves but must survive until then.
_REFERENCE_KEYWORDS = frozenset({"$defs", "$ref"})

# Keywords whose value maps names to sub-schemas (the keys are names, not keywords).
_SCHEMA_MAPS = frozenset({"properties", "$defs"})
# Keywords whose value is a sub-schema or a list of sub-schemas.
_SUB_SCHEMAS = frozenset({"items", "anyOf"})


def _strip(schema: Any) -> Any:
    if not isinstance(schema, dict):
        return schema
    result: dict[str, Any] = {}
    for key, value in schema.items():
        if key not in GEMINI_SCHEMA_FIELDS and key not in _REFERENCE_KEYWORDS:
            continue  # e.g. additionalProperties, prefixItems, uniqueItems, const
        if key in _SCHEMA_MAPS:
            result[key] = {name: _strip(sub) for name, sub in value.items()}
        elif key in _SUB_SCHEMAS:
            result[key] = [_strip(s) for s in value] if isinstance(value, list) else _strip(value)
        else:
            result[key] = value
    return result


def to_gemini_response_schema(model: type[BaseModel]) -> dict[str, Any]:
    """The model's JSON Schema with every keyword Gemini does not accept removed."""
    return _strip(model.model_json_schema())
