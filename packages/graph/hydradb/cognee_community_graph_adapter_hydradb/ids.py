"""Map Cognee's string ids onto HydraDB's integer ids.

HydraDB node and relationship ids are caller-supplied non-negative integers.
Cognee's ids are strings (``str(DataPoint.id)``, usually a UUID), so the
adapter hashes each string into the signed 64-bit range and keeps the
original on the vertex as ``cognee_id``.

The hash is 63 bits. A collision is unlikely and, when it happens, the later
write wins the integer id. Point reads compare ``cognee_id`` with the id the
caller asked for and treat a mismatch as a miss.
"""

import hashlib

_INT64_MASK = 2**63 - 1


def stable_int_id(*parts: str) -> int:
    """Non-negative int64 hash of ``parts``.

    Each part is length-prefixed, so ``("ab", "c")`` and ``("a", "bc")`` do
    not hash as the same bytes.
    """
    payload = bytearray()
    for part in parts:
        raw = str(part).encode("utf-8")
        payload.extend(len(raw).to_bytes(4, "big"))
        payload.extend(raw)
    digest = hashlib.sha256(payload).digest()[:8]
    return int.from_bytes(digest, "big") & _INT64_MASK


def node_int_id(cognee_id: str) -> int:
    """Integer id HydraDB stores for a Cognee node id."""
    return stable_int_id(str(cognee_id))


def edge_int_id(source_id: str, target_id: str, relationship_name: str) -> int:
    """Integer relationship id for ``(source, target, relationship_name)``.

    ``MERGE`` on this id is how a repeated write updates one edge instead of
    inserting another. HydraDB deduplicates a batched ``CREATE`` on
    ``(source, target, type)`` only, and every Cognee relationship is stored
    as the single type ``REL``, so the id has to carry the Cognee name.
    """
    return stable_int_id(str(source_id), str(target_id), str(relationship_name))


def cognee_ids_match(stored: str | None, requested: str) -> bool:
    """True when the vertex we addressed is the Cognee id we asked for."""
    return stored == requested
