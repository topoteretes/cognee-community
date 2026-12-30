"""Cypher the adapter sends.

The strings below were checked against HydraDB v0.5.0
(``ghcr.io/hydra-db/hydradb:latest``, image revision 58390740, built
2026-11-20) over Bolt. A few of them are narrower than ``cypher-compat.md``
or ``USING-HYDRADB.md``:

* Vertex upsert is ``UNWIND $rows AS row MERGE (n {id: row.id}) SET n:CogneeNode, ...``.
  A lone ``MERGE (n)`` without the batch form is rejected, and the ``SET``
  must assign the label.
* Edge upsert is ``UNWIND`` + labeled ``MATCH`` of both endpoints +
  ``MERGE (s)-[r:REL {id: row.rid}]->(d) SET ...``. ``USING-HYDRADB.md`` says
  a ``MERGE`` edge under ``UNWIND`` is rejected; on this image the labeled
  form succeeds and a second run does not add a parallel edge. Dropping the
  labels is rejected (``UNWIND MATCH CREATE endpoints require exactly one
  label``).
* ``RETURN r.id`` is rejected (``unbound variable r``). Other relationship
  properties (``r.relationship_name``, ``r.props_json``) project fine. The
  adapter recomputes the relationship id and does not read it back.
* ``UNWIND`` reads are not used. The only read shape the server accepted is
  ``RETURN row.id AS src, b.id AS dst``, and that shape collapsed two
  parallel ``REL`` edges into one row. Node-only ``UNWIND MATCH`` was
  rejected (``UNWIND batch supports one-hop relationships only``).
* Batched ``DETACH DELETE`` must not put a label on the node pattern
  (``UNWIND batch node patterns do not support labels``). The scan that
  *finds* ids is anchored on ``:CogneeNode``.
* ``[:REL*1..2]`` returns endpoint ids (one hop and two). Binding that
  relationship (``[r:REL*1..2]``) is rejected, so a neighborhood walks one
  hop at a time, where ``r.relationship_name`` can be read.
"""

import re

# Server cap is 1024 UNWIND rows. Stay under it.
BATCH_SIZE = 1000
PAGE_SIZE = 1000

LABEL = "CogneeNode"
RELATIONSHIP_TYPE = "REL"

NODE_UPSERT = """
UNWIND $rows AS row
MERGE (n {id: row.id})
SET n:CogneeNode,
    n.cognee_id = row.cognee_id,
    n.name = row.name,
    n.type = row.type,
    n.props_json = row.props_json
""".strip()

EDGE_UPSERT = """
UNWIND $rows AS row
MATCH (s:CogneeNode {id: row.s}), (d:CogneeNode {id: row.d})
MERGE (s)-[r:REL {id: row.rid}]->(d)
SET r.relationship_name = row.rel, r.props_json = row.props_json
""".strip()

# No label on the node pattern. See the module docstring.
NODE_DELETE = """
UNWIND $rows AS row
MATCH (n {id: row.id})
DETACH DELETE n
""".strip()

NODE_ID_PAGE = """
MATCH (n:CogneeNode)
RETURN n.id AS id
ORDER BY n.id
LIMIT $limit
""".strip()

NODE_PAGE = """
MATCH (n:CogneeNode)
RETURN n.id AS id,
       n.cognee_id AS cognee_id,
       n.name AS name,
       n.type AS type,
       n.props_json AS props_json
ORDER BY n.id
SKIP $skip LIMIT $limit
""".strip()

EDGE_PAGE = """
MATCH (s:CogneeNode)-[r:REL]->(d:CogneeNode)
RETURN s.cognee_id AS source,
       d.cognee_id AS target,
       r.relationship_name AS rel,
       r.props_json AS props_json
ORDER BY source, target, rel
SKIP $skip LIMIT $limit
""".strip()

NODE_BY_ID = """
MATCH (n:CogneeNode {id: $id})
RETURN n.cognee_id AS cognee_id,
       n.name AS name,
       n.type AS type,
       n.props_json AS props_json
""".strip()

NODE_BY_TYPE_AND_NAME = """
MATCH (n:CogneeNode)
WHERE n.type = $type AND n.name = $name
RETURN n.cognee_id AS cognee_id,
       n.name AS name,
       n.type AS type,
       n.props_json AS props_json
ORDER BY n.id
SKIP $skip LIMIT $limit
""".strip()

OUTGOING = """
MATCH (s:CogneeNode {id: $id})-[r:REL]->(d:CogneeNode)
RETURN s.cognee_id AS source,
       d.cognee_id AS target,
       d.props_json AS target_props,
       r.relationship_name AS rel,
       r.props_json AS props_json
""".strip()

INCOMING = """
MATCH (s:CogneeNode)-[r:REL]->(d:CogneeNode {id: $id})
RETURN s.cognee_id AS source,
       s.props_json AS source_props,
       d.cognee_id AS target,
       r.relationship_name AS rel,
       r.props_json AS props_json
""".strip()

HAS_EDGE = """
MATCH (s:CogneeNode {id: $s})-[r:REL]->(d:CogneeNode {id: $d})
WHERE r.relationship_name = $rel
RETURN s.cognee_id AS source, d.cognee_id AS target, r.relationship_name AS rel
""".strip()

EMPTY_PROBE = """
MATCH (n:CogneeNode)
RETURN n.cognee_id AS cognee_id
LIMIT 1
""".strip()

# relTypes is inlined: a list parameter is only legal as UNWIND input.
DEGREE = """
CALL algo.degree({
  label: 'CogneeNode',
  relTypes: ['REL'],
  relDirection: 'both',
  limit: $k
})
YIELD node, degree
RETURN node.cognee_id AS cognee_id, degree
""".strip()

# Fragments this server rejects. Matched on our own query text so a later
# edit cannot smuggle one into a builder. ``query()`` does not use this:
# a caller's Cypher is sent as written.
_BANNED: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("IN", re.compile(r"\bIN\b")),
    ("CONTAINS", re.compile(r"\bCONTAINS\b")),
    ("ENDS WITH", re.compile(r"\bENDS\s+WITH\b")),
    ("IS NULL", re.compile(r"\bIS\s+NULL\b")),
    ("RETURN *", re.compile(r"\bRETURN\s+\*")),
    ("properties()", re.compile(r"\bproperties\s*\(")),
    ("labels()", re.compile(r"\blabels\s*\(")),
    ("type()", re.compile(r"\btype\s*\(")),
    ("count(DISTINCT", re.compile(r"\bcount\s*\(\s*DISTINCT\b", re.IGNORECASE)),
    ("min()", re.compile(r"\bmin\s*\(")),
    ("max()", re.compile(r"\bmax\s*\(")),
)

ADAPTER_QUERIES: tuple[str, ...] = (
    NODE_UPSERT,
    EDGE_UPSERT,
    NODE_DELETE,
    NODE_ID_PAGE,
    NODE_PAGE,
    EDGE_PAGE,
    NODE_BY_ID,
    NODE_BY_TYPE_AND_NAME,
    OUTGOING,
    INCOMING,
    HAS_EDGE,
    EMPTY_PROBE,
    DEGREE,
)


class UnsupportedHydraQueryError(ValueError):
    """Raised when a builder would emit Cypher HydraDB rejects."""


def ensure_supported(cypher: str) -> str:
    """Reject query text that uses dialect features HydraDB does not run."""
    found = [name for name, pattern in _BANNED if pattern.search(cypher)]
    if found:
        raise UnsupportedHydraQueryError(
            "HydraDB rejects " + ", ".join(found) + "; this adapter will not send that Cypher"
        )
    return cypher


def nodes_by_equality(keys: list[str]) -> str:
    """One equality per promoted column. ``IN`` is not available, so callers
    issue one of these per value combination."""
    allowed = {"name", "type"}
    if not keys or any(key not in allowed for key in keys):
        raise UnsupportedHydraQueryError(
            "only the name and type columns can be filtered in Cypher; "
            "other properties are filtered on the client"
        )
    clauses = [f"n.{key} = ${key}" for key in keys]
    cypher = f"""
MATCH (n:CogneeNode)
WHERE {" AND ".join(clauses)}
RETURN n.cognee_id AS cognee_id,
       n.name AS name,
       n.type AS type,
       n.props_json AS props_json
ORDER BY n.id
SKIP $skip LIMIT $limit
""".strip()
    return ensure_supported(cypher)


def checked(cypher: str) -> str:
    return ensure_supported(cypher)
