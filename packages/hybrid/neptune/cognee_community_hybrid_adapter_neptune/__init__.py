"""Amazon Neptune adapters for Cognee.

``NeptuneGraphDB`` is the graph adapter; ``NeptuneAnalyticsAdapter`` extends it with
vector storage on the same Neptune Analytics graph. Import
``cognee_community_hybrid_adapter_neptune.register`` to make the ``neptune`` and
``neptune_analytics`` providers available to cognee, along with the
``neptune_analytics_graph`` and ``neptune_analytics_vector`` dataset database
handlers, which give each dataset its own graph under multi-user access control.
"""

from . import exceptions, neptune_utils
from .neptune_analytics_adapter import NeptuneAnalyticsAdapter
from .neptune_dataset_database_handler import (
    NeptuneAnalyticsVectorDatasetDatabaseHandler,
    NeptuneGraphDatasetDatabaseHandler,
)
from .neptune_graph_adapter import NeptuneGraphDB

__all__ = [
    "NeptuneAnalyticsAdapter",
    "NeptuneAnalyticsVectorDatasetDatabaseHandler",
    "NeptuneGraphDatasetDatabaseHandler",
    "NeptuneGraphDB",
    "exceptions",
    "neptune_utils",
]
