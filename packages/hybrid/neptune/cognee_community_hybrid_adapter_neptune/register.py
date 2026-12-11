from cognee.infrastructure.databases.dataset_database_handler import use_dataset_database_handler
from cognee.infrastructure.databases.graph import use_graph_adapter
from cognee.infrastructure.databases.vector import use_vector_adapter

from .neptune_analytics_adapter import NeptuneAnalyticsAdapter
from .neptune_dataset_database_handler import (
    GRAPH_HANDLER_NAME,
    GRAPH_PROVIDERS,
    VECTOR_HANDLER_NAME,
    VECTOR_PROVIDER,
    NeptuneAnalyticsVectorDatasetDatabaseHandler,
    NeptuneGraphDatasetDatabaseHandler,
)
from .neptune_graph_adapter import NeptuneGraphDB

# Graph only: GRAPH_DATABASE_PROVIDER=neptune
use_graph_adapter("neptune", NeptuneGraphDB)

# Graph and vector on one Neptune Analytics graph:
# GRAPH_DATABASE_PROVIDER=neptune_analytics and VECTOR_DB_PROVIDER=neptune_analytics
use_graph_adapter("neptune_analytics", NeptuneAnalyticsAdapter)
use_vector_adapter("neptune_analytics", NeptuneAnalyticsAdapter)

# Multi-user access control (ENABLE_BACKEND_ACCESS_CONTROL=true): a Neptune Analytics
# graph per dataset.
# GRAPH_DATASET_DATABASE_HANDLER=neptune_analytics_graph
# VECTOR_DATASET_DATABASE_HANDLER=neptune_analytics_vector
use_dataset_database_handler(
    GRAPH_HANDLER_NAME, NeptuneGraphDatasetDatabaseHandler, GRAPH_PROVIDERS
)
use_dataset_database_handler(
    VECTOR_HANDLER_NAME, NeptuneAnalyticsVectorDatasetDatabaseHandler, VECTOR_PROVIDER
)
