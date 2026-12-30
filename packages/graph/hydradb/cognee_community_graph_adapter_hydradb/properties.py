"""Property columns HydraDB can store, and the JSON payload Cognee needs.

HydraDB property values are integers, floats, booleans, and strings. Cognee
nodes carry lists, nested dicts, and UUIDs, and there is no ``properties(n)``
to read a map back. Each vertex keeps the filterable scalars in their own
columns (``cognee_id``, ``name``, ``type``) and the full property dict in
``props_json``. Relationships do the same in ``props_json``, with the Cognee
relationship name in ``relationship_name`` because the Bolt type is always
``REL``.
"""

import json
from typing import Any

from cognee.modules.storage.utils import JSONEncoder

from .ids import edge_int_id, node_int_id


def _column_string(value: Any) -> str:
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    return str(value)


def dumps_properties(properties: dict[str, Any]) -> str:
    return json.dumps(properties, cls=JSONEncoder, sort_keys=True)


def properties_from_json(raw: Any, cognee_id: str) -> dict[str, Any]:
    """Rebuild a node property dict. ``id`` is the Cognee string id."""
    properties: dict[str, Any] = {}
    if isinstance(raw, str) and raw:
        try:
            loaded = json.loads(raw)
        except ValueError:
            loaded = None
        if isinstance(loaded, dict):
            properties = loaded
    properties["id"] = str(cognee_id)
    return properties


def edge_properties_from_json(
    raw: Any, source_id: str, target_id: str, relationship_name: str
) -> dict[str, Any]:
    properties: dict[str, Any] = {}
    if isinstance(raw, str) and raw:
        try:
            loaded = json.loads(raw)
        except ValueError:
            loaded = None
        if isinstance(loaded, dict):
            properties = loaded
    properties.setdefault("source_node_id", str(source_id))
    properties.setdefault("target_node_id", str(target_id))
    properties["relationship_name"] = str(relationship_name)
    return properties


def node_row(cognee_id: str, properties: dict[str, Any], fallback_type: str) -> dict[str, Any]:
    """One ``$rows`` element for the vertex upsert."""
    cognee_id = str(cognee_id)
    body = dict(properties)
    body["id"] = cognee_id
    if not body.get("type"):
        body["type"] = fallback_type or ""
    return {
        "id": node_int_id(cognee_id),
        "cognee_id": cognee_id,
        "name": _column_string(body.get("name")),
        "type": _column_string(body.get("type")),
        "props_json": dumps_properties(body),
    }


def edge_row(
    source_id: str,
    target_id: str,
    relationship_name: str,
    properties: dict[str, Any] | None,
) -> dict[str, Any]:
    """One ``$rows`` element for the relationship upsert."""
    source_id = str(source_id)
    target_id = str(target_id)
    relationship_name = str(relationship_name)
    body = dict(properties or {})
    body["source_node_id"] = source_id
    body["target_node_id"] = target_id
    body["relationship_name"] = relationship_name
    return {
        "s": node_int_id(source_id),
        "d": node_int_id(target_id),
        "rid": edge_int_id(source_id, target_id, relationship_name),
        "rel": relationship_name,
        "props_json": dumps_properties(body),
    }
