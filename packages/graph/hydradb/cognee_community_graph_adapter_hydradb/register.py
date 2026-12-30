"""Register the HydraDB graph adapter.

Registration runs on import, so either of these is enough::

    import cognee_community_graph_adapter_hydradb
    from cognee_community_graph_adapter_hydradb import register
"""

from cognee.infrastructure.databases.graph import use_graph_adapter

from .hydradb_adapter import HydraDBAdapter


def register() -> None:
    """Register the ``hydradb`` graph provider."""
    use_graph_adapter("hydradb", HydraDBAdapter)


register()
