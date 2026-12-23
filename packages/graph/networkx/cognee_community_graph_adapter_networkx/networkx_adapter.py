import asyncio
import json
import os
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import aiofiles
import aiofiles.os as aiofiles_os
import networkx as nx
import numpy as np
from cognee.infrastructure.databases.graph.graph_db_interface import (
    GraphDBInterface,
)
from cognee.infrastructure.engine import DataPoint
from cognee.infrastructure.engine.utils import parse_id
from cognee.modules.storage.utils import JSONEncoder
from cognee.shared.logging_utils import get_logger

logger = get_logger()


class NetworkXAdapter(GraphDBInterface):
    """
    Manage a singleton instance of a graph database interface, utilizing the NetworkX
    library. Handles graph data access and manipulation, including nodes and edges
    management, persistence, and auxiliary functionalities.
    """

    _instances: dict = {}
    graph = None

    #:TODO: Since networkx is not a real database these params dont make sense but they are
    #:TODO: needed for now because of cognee third party graph db interface handling.
    #:TODO: We have to find a better solution
    def __new__(
        cls,
        graph_database_url=None,
        graph_database_username=None,
        graph_database_password=None,
        database_name="",
        **kwargs,
    ):
        # One live handle per configured store: constructing a handle for a
        # different database must not retarget existing handles, and
        # reconstructing the same store must not reset its graph.
        key = database_name if database_name else "cognee_graph"
        if key not in cls._instances:
            instance = super().__new__(cls)
            instance._initialized = False
            cls._instances[key] = instance
        return cls._instances[key]

    def __init__(
        self,
        graph_database_url=None,
        graph_database_username=None,
        graph_database_password=None,
        database_name="",
        **kwargs,
    ):
        if getattr(self, "_initialized", False):
            return
        self._initialized = True
        self.database_name = database_name if database_name else "cognee_graph"
        self.filename = f"{self.database_name}.pkl"
        self.graph = nx.MultiDiGraph()
        self.graph_database_url = graph_database_url
        self.graph_database_username = graph_database_username
        self.graph_database_password = graph_database_password

    async def get_graph_data(self):
        """
        Retrieve graph data including nodes and edges.

        Returns:
        --------

            A tuple containing a list of node data and a list of edge data.
        """
        await self.load_graph_from_file()
        return (
            list(self.graph.nodes(data=True)),
            list(self.graph.edges(data=True, keys=True)),
        )

    async def query(self, query: str, params: dict):
        """
        Execute a query against the graph data. The specifics of the query execution need to be
        implemented.

        Parameters:
        -----------

            - query (str): The query string to run against the graph.
            - params (dict): Parameters for the query, if necessary.
        """
        pass

    async def has_node(self, node_id: str | UUID) -> bool:
        """
        Determine if a specific node exists in the graph.

        Parameters:
        -----------

            - node_id (UUID): The identifier of the node to check.

        Returns:
        --------

            - bool: True if the node exists, otherwise False.
        """
        return self.graph.has_node(node_id)

    async def add_node(self, node: DataPoint) -> None:
        """
        Add a node to the graph and persist the graph state to the file.

        Parameters:
        -----------

            - node (DataPoint): The node to be added, represented as a DataPoint object.
        """
        self.graph.add_node(node.id, **node.model_dump())

        await self.save_graph_to_file(self.filename)

    async def add_nodes(
        self,
        nodes: list[DataPoint],
        source_ref_key: str | None = None,
        pipeline_run_id: str | None = None,
        *,
        replace: bool = False,
    ) -> None:
        """
        Bulk add multiple nodes to the graph and persist the graph state to the file.

        Parameters:
        -----------

            - nodes (list[DataPoint]): A list of DataPoint objects defining the nodes to be
              added.
            - source_ref_key / pipeline_run_id: provenance markers passed by cognee's
              add_data_points task; this adapter does not store provenance in-graph.
        """
        nodes = [(node.id, node.model_dump()) for node in nodes]
        self.graph.add_nodes_from(nodes)
        await self.save_graph_to_file(self.filename)

    async def get_graph(self):
        """
        Retrieve the current state of the graph.

        Returns:
        --------

            The current graph instance.
        """
        return self.graph

    async def has_edge(self, from_node: str, to_node: str, edge_label: str) -> bool:
        """
        Check for the existence of a specific edge in the graph.

        Parameters:
        -----------

            - from_node (str): The identifier of the source node.
            - to_node (str): The identifier of the target node.
            - edge_label (str): The label of the edge to check.

        Returns:
        --------

            - bool: True if the edge exists, otherwise False.
        """
        return self.graph.has_edge(from_node, to_node, key=edge_label)

    async def has_edges(self, edges):
        """
        Check for the existence of multiple edges in the graph.

        Parameters:
        -----------

            - edges: A list of edges to check, defined as tuples of (from_node, to_node,
              edge_label).

        Returns:
        --------

            A list of edges that exist in the graph.
        """
        result = []

        for from_node, to_node, edge_label in edges:
            if self.graph.has_edge(from_node, to_node, edge_label):
                result.append((from_node, to_node, edge_label))

        return result

    async def add_edge(
        self,
        from_node: str,
        to_node: str,
        relationship_name: str,
        edge_properties: dict[str, Any] = None,
    ) -> None:
        """
        Add a single edge to the graph and persist the graph state to the file.

        Parameters:
        -----------

            - from_node (str): The identifier of the source node for the edge.
            - to_node (str): The identifier of the target node for the edge.
            - relationship_name (str): The label for the relationship as the edge is created.
            - edge_properties (Dict[str, Any]): Additional properties for the edge, if any.
              (default {})
        """
        if edge_properties is None:
            edge_properties = {}
        edge_properties["updated_at"] = datetime.now(UTC)
        self.graph.add_edge(
            from_node,
            to_node,
            key=relationship_name,
            **(edge_properties if edge_properties else {}),
        )

        await self.save_graph_to_file(self.filename)

    async def add_edges(
        self,
        edges: list[tuple[str, str, str, dict]],
        source_ref_key: str | None = None,
        pipeline_run_id: str | None = None,
    ) -> None:
        """
        Bulk add multiple edges to the graph and persist the graph state to the file.

        Parameters:
        -----------

            - edges (list[tuple[str, str, str, dict]]): A list of edges defined as tuples
              containing (from_node, to_node, relationship_name, edge_properties).
            - source_ref_key / pipeline_run_id: provenance markers passed by cognee's
              add_data_points task; this adapter does not store provenance in-graph.
        """
        if not edges:
            logger.debug("No edges to add")
            return

        try:
            # Validate edge format and convert UUIDs to strings
            processed_edges = []
            for edge in edges:
                if len(edge) < 3 or len(edge) > 4:
                    raise ValueError(
                        f"Invalid edge format: {edge}. Expected (from_node, to_node, "
                        f"relationship_name[, properties])"
                    )

                # Convert UUIDs to strings if needed
                from_node = str(edge[0]) if isinstance(edge[0], UUID) else edge[0]
                to_node = str(edge[1]) if isinstance(edge[1], UUID) else edge[1]
                relationship_name = edge[2]

                if not all(isinstance(x, str) for x in [from_node, to_node, relationship_name]):
                    raise ValueError(
                        f"First three elements of edge must be strings or UUIDs: {edge}"
                    )

                # Process edge with updated_at timestamp
                processed_edge = (
                    from_node,
                    to_node,
                    relationship_name,
                    {
                        **(edge[3] if len(edge) == 4 else {}),
                        "updated_at": datetime.now(UTC),
                    },
                )
                processed_edges.append(processed_edge)

            # Add edges to graph
            self.graph.add_edges_from(processed_edges)
            logger.debug(f"Added {len(processed_edges)} edges to graph")

            # Save changes
            await self.save_graph_to_file(self.filename)
        except Exception as e:
            logger.error(f"Failed to add edges: {e}")
            raise

    async def get_edges(self, node_id: str | UUID):
        """
        Retrieve edges connected to a specific node.

        Parameters:
        -----------

            - node_id (UUID): The identifier of the node whose edges are to be retrieved.

        Returns:
        --------

            A list of edges connected to the specified node.
        """
        return list(self.graph.in_edges(node_id, data=True)) + list(
            self.graph.out_edges(node_id, data=True)
        )

    async def delete_node(self, node_id: str | UUID) -> None:
        """
        Remove a node and its associated edges from the graph, then persist the changes.

        Parameters:
        -----------

            - node_id (UUID): The identifier of the node to delete.
        """

        if self.graph.has_node(node_id):
            # First remove all edges connected to the node
            for edge in list(self.graph.edges(node_id, data=True)):
                source, target, data = edge
                self.graph.remove_edge(source, target, key=data.get("relationship_name"))

            # Then remove the node itself
            self.graph.remove_node(node_id)

            # Save the updated graph state
            await self.save_graph_to_file(self.filename)
        else:
            logger.error(f"Node {node_id} not found in graph")

    async def delete_nodes(self, node_ids: list[str | UUID]) -> None:
        """
        Bulk delete nodes from the graph and persist the changes.

        Parameters:
        -----------

            - node_ids (List[UUID]): A list of node identifiers to delete.
        """
        self.graph.remove_nodes_from(node_ids)
        await self.save_graph_to_file(self.filename)

    async def get_disconnected_nodes(self) -> list[str]:
        """
        Identify nodes that are not connected to any other nodes in the graph.

        Returns:
        --------

            - List[str]: A list of identifiers for disconnected nodes.
        """
        connected_components = list(nx.weakly_connected_components(self.graph))

        disconnected_nodes = []
        biggest_subgraph = max(connected_components, key=len)

        for component in connected_components:
            if component != biggest_subgraph:
                disconnected_nodes.extend(list(component))

        return disconnected_nodes

    async def extract_node(self, node_id: str | UUID) -> dict:
        """
        Retrieve data for a specific node based on its identifier.

        Parameters:
        -----------

            - node_id (UUID): The identifier of the node to retrieve.

        Returns:
        --------

            - dict: The data of the specified node, or None if not found.
        """
        if self.graph.has_node(node_id):
            return self.graph.nodes[node_id]

        return None

    async def extract_nodes(self, node_ids: list[str | UUID]) -> list[dict]:
        """
        Retrieve data for multiple nodes based on their identifiers.

        Parameters:
        -----------

            - node_ids (List[UUID]): A list of node identifiers to retrieve data.

        Returns:
        --------

            - List[dict]: A list of data for each node identified that exists in the graph.
        """
        return [self.graph.nodes[node_id] for node_id in node_ids if self.graph.has_node(node_id)]

    async def get_predecessors(self, node_id: str | UUID, edge_label: str = None) -> list:
        """
        Retrieve the predecessor nodes of a specified node according to a specific edge label.

        Parameters:
        -----------

            - node_id (UUID): The identifier of the node for which to find predecessors.
            - edge_label (str): The label for the edges connecting to predecessors; if None, all
              predecessors are retrieved. (default None)

        Returns:
        --------

            - list: A list of predecessor nodes.
        """
        if self.graph.has_node(node_id):
            if edge_label is None:
                return [
                    self.graph.nodes[predecessor]
                    for predecessor in list(self.graph.predecessors(node_id))
                ]

            nodes = []

            for predecessor_id in list(self.graph.predecessors(node_id)):
                if self.graph.has_edge(predecessor_id, node_id, edge_label):
                    nodes.append(self.graph.nodes[predecessor_id])

            return nodes

    async def get_successors(self, node_id: str | UUID, edge_label: str = None) -> list:
        """
        Retrieve the successor nodes of a specified node according to a specific edge label.

        Parameters:
        -----------

            - node_id (UUID): The identifier of the node for which to find successors.
            - edge_label (str): The label for the edges connecting to successors; if None, all
              successors are retrieved. (default None)

        Returns:
        --------

            - list: A list of successor nodes.
        """
        if self.graph.has_node(node_id):
            if edge_label is None:
                return [
                    self.graph.nodes[successor]
                    for successor in list(self.graph.successors(node_id))
                ]

            nodes = []

            for successor_id in list(self.graph.successors(node_id)):
                if self.graph.has_edge(node_id, successor_id, edge_label):
                    nodes.append(self.graph.nodes[successor_id])

            return nodes

    async def get_neighbors(self, node_id: str | UUID) -> list:
        """
        Get the neighboring nodes of a specified node, including both predecessors and
        successors.

        Parameters:
        -----------

            - node_id (UUID): The identifier of the node whose neighbors are to be retrieved.

        Returns:
        --------

            - list: A list of neighboring nodes.
        """
        if not self.graph.has_node(node_id):
            return []

        predecessors, successors = await asyncio.gather(
            self.get_predecessors(node_id),
            self.get_successors(node_id),
        )

        neighbors = predecessors + successors

        return neighbors

    async def get_connections(self, node_id: str | UUID) -> list:
        """
        Get the connections of a specified node to its neighbors.

        Parameters:
        -----------

            - node_id (Union[str, UUID]): The identifier of the node for which to get connections.

        Returns:
        --------

            - list: A list of connections involving the specified node and its neighbors.
        """
        if not self.graph.has_node(node_id):
            return []

        node = self.graph.nodes[node_id]

        if "id" not in node:
            return []

        predecessors, successors = await asyncio.gather(
            self.get_predecessors(node_id),
            self.get_successors(node_id),
        )

        connections = []

        # Handle None values for predecessors and successors
        if predecessors is not None:
            for neighbor in predecessors:
                if "id" in neighbor:
                    edge_data = self.graph.get_edge_data(neighbor["id"], node["id"])
                    if edge_data is not None:
                        for edge_properties in edge_data.values():
                            connections.append((neighbor, edge_properties, node))

        if successors is not None:
            for neighbor in successors:
                if "id" in neighbor:
                    edge_data = self.graph.get_edge_data(node["id"], neighbor["id"])
                    if edge_data is not None:
                        for edge_properties in edge_data.values():
                            connections.append((node, edge_properties, neighbor))

        return connections

    async def remove_connection_to_predecessors_of(
        self, node_ids: list[str | UUID], edge_label: str
    ) -> None:
        """
        Remove connections to predecessors of specified nodes based on an edge label and persist
        changes.

        Parameters:
        -----------

            - node_ids (list[Union[str, UUID]]): A list of node identifiers whose
              predecessor connections need to be removed.
            - edge_label (str): The label of the edges to remove.
        """
        for node_id in node_ids:
            if self.graph.has_node(node_id):
                for predecessor_id in list(self.graph.predecessors(node_id)):
                    if self.graph.has_edge(predecessor_id, node_id, edge_label):
                        self.graph.remove_edge(predecessor_id, node_id, edge_label)

        await self.save_graph_to_file(self.filename)

    async def remove_connection_to_successors_of(
        self, node_ids: list[str | UUID], edge_label: str
    ) -> None:
        """
        Remove connections to successors of specified nodes based on an edge label and persist
        changes.

        Parameters:
        -----------

            - node_ids (list[Union[str, UUID]]): A list of node identifiers whose
              successor connections need to be removed.
            - edge_label (str): The label of the edges to remove.
        """
        for node_id in node_ids:
            if self.graph.has_node(node_id):
                for successor_id in list(self.graph.successors(node_id)):
                    if self.graph.has_edge(node_id, successor_id, edge_label):
                        self.graph.remove_edge(node_id, successor_id, edge_label)

        await self.save_graph_to_file(self.filename)

    async def create_empty_graph(self, file_path: str) -> None:
        """
        Initialize an empty graph and save it to a specified file path.

        Parameters:
        -----------

            - file_path (str): The file path where the empty graph should be saved.
        """
        self.graph = nx.MultiDiGraph()

        # Only create directory if file_path contains a directory
        file_dir = os.path.dirname(file_path)
        if file_dir and not os.path.exists(file_dir):
            os.makedirs(file_dir, exist_ok=True)

        await self.save_graph_to_file(file_path)

    async def save_graph_to_file(self, file_path: str = None) -> None:
        """
        Save the graph data asynchronously to a specified file in JSON format.

        Parameters:
        -----------

            - file_path (str): The file path to save the graph data; if None, saves to the
              default filename. (default None)
        """
        if not file_path:
            file_path = self.filename

        graph_data = nx.readwrite.json_graph.node_link_data(self.graph, edges="links")

        async with aiofiles.open(file_path, "w") as file:
            json_data = json.dumps(graph_data, cls=JSONEncoder)
            await file.write(json_data)

    async def load_graph_from_file(self, file_path: str = None):
        """
        Load graph data asynchronously from a specified file in JSON format.

        Parameters:
        -----------

            - file_path (str): The file path from which to load the graph data; if None, loads
              from the default filename. (default None)
        """
        if not file_path:
            file_path = self.filename
        try:
            if os.path.exists(file_path):
                async with aiofiles.open(file_path) as file:
                    graph_data = json.loads(await file.read())
                    for node in graph_data["nodes"]:
                        try:
                            if not isinstance(node["id"], UUID):
                                try:
                                    node["id"] = UUID(node["id"])
                                except Exception:
                                    # If conversion fails, keep the original id
                                    pass
                        except Exception as e:
                            logger.error(e)
                            raise e

                        if isinstance(node.get("updated_at"), int):
                            node["updated_at"] = datetime.fromtimestamp(
                                node["updated_at"] / 1000, tz=UTC
                            )
                        elif isinstance(node.get("updated_at"), str):
                            node["updated_at"] = datetime.strptime(
                                node["updated_at"], "%Y-%m-%dT%H:%M:%S.%f%z"
                            )

                    for edge in graph_data["links"]:
                        try:
                            if not isinstance(edge["source"], UUID):
                                source_id = parse_id(edge["source"])
                            else:
                                source_id = edge["source"]

                            if not isinstance(edge["target"], UUID):
                                target_id = parse_id(edge["target"])
                            else:
                                target_id = edge["target"]

                            edge["source"] = source_id
                            edge["target"] = target_id
                            edge["source_node_id"] = source_id
                            edge["target_node_id"] = target_id
                        except Exception as e:
                            logger.error(e)
                            raise e

                        if isinstance(
                            edge.get("updated_at"), int
                        ):  # Handle timestamp in milliseconds
                            edge["updated_at"] = datetime.fromtimestamp(
                                edge["updated_at"] / 1000, tz=UTC
                            )
                        elif isinstance(edge.get("updated_at"), str):
                            edge["updated_at"] = datetime.strptime(
                                edge["updated_at"], "%Y-%m-%dT%H:%M:%S.%f%z"
                            )

                    self.graph = nx.readwrite.json_graph.node_link_graph(graph_data, edges="links")

                    for node_id, node_data in self.graph.nodes(data=True):
                        node_data["id"] = node_id
            else:
                # Log that the file does not exist and an empty graph is initialized
                logger.warning("File %s not found. Initializing an empty graph.", file_path)
                await self.create_empty_graph(file_path)

        except Exception:
            logger.error("Failed to load graph from file: %s", file_path)

            await self.create_empty_graph(file_path)

    async def delete_graph(self, file_path: str = None):
        """
        Delete the graph file from the filesystem asynchronously.

        Parameters:
        -----------

            - file_path (str): The file path of the graph to delete; if None, deletes the
              default graph file. (default None)
        """
        if file_path is None:
            file_path = (
                self.filename
            )  # Assuming self.filename is defined elsewhere and holds the default graph file path
        try:
            if os.path.exists(file_path):
                await aiofiles_os.remove(file_path)

            # self.graph = None
            logger.info("Graph deleted successfully.")
        except Exception as error:
            logger.error("Failed to delete graph: %s", error)
            raise error

    async def get_neighborhood(
        self,
        node_ids: list[str],
        depth: int = 1,
        edge_types: list[str] | None = None,
    ) -> tuple[list[tuple[str, dict]], list[tuple[str, str, str, dict]]]:
        """
        Get the k-hop neighborhood subgraph around a set of seed nodes.

        Starting from each seed in ``node_ids``, traverse up to ``depth`` hops following
        both incoming and outgoing edges. If ``edge_types`` is provided, only edges whose
        relationship type (the MultiDiGraph edge key) is in that list are traversed.

        Returns all nodes and edges within ``depth`` hops of any seed node, in the SAME
        format as ``get_graph_data()``: nodes as ``(node_id, data)`` tuples and edges as
        ``(source, target, key, data)`` tuples.

        Parameters:
        -----------

            - node_ids (List[str]): Seed node identifiers to start traversal from.
            - depth (int): Number of hops to traverse from each seed node. (default 1)
            - edge_types (Optional[List[str]]): If provided, only traverse edges of these
              relationship types. (default None)
        """
        await self.load_graph_from_file()

        if not node_ids:
            logger.warning("No node IDs provided for neighborhood retrieval.")
            return [], []

        edge_type_set = set(edge_types) if edge_types else None

        # BFS over both in and out edges, collecting visited nodes within `depth` hops.
        visited = set()
        frontier = set()
        for seed in node_ids:
            # The loaded graph is keyed by UUID, while cognee passes ids as strings.
            if not self.graph.has_node(seed):
                seed = parse_id(str(seed))
            if self.graph.has_node(seed):
                visited.add(seed)
                frontier.add(seed)

        for _ in range(max(depth, 0)):
            next_frontier = set()
            for current in frontier:
                # Outgoing edges: current -> successor
                for _src, target, key in self.graph.out_edges(current, keys=True):
                    if edge_type_set is not None and key not in edge_type_set:
                        continue
                    if target not in visited:
                        visited.add(target)
                        next_frontier.add(target)
                # Incoming edges: predecessor -> current
                for source, _tgt, key in self.graph.in_edges(current, keys=True):
                    if edge_type_set is not None and key not in edge_type_set:
                        continue
                    if source not in visited:
                        visited.add(source)
                        next_frontier.add(source)
            if not next_frontier:
                break
            frontier = next_frontier

        nodes = [
            (node_id, data) for node_id, data in self.graph.nodes(data=True) if node_id in visited
        ]

        # Edges where both endpoints are in the visited set, honoring edge_types filter.
        edges = [
            (source, target, key, data)
            for source, target, key, data in self.graph.edges(data=True, keys=True)
            if source in visited
            and target in visited
            and (edge_type_set is None or key in edge_type_set)
        ]

        logger.info(
            "Neighborhood retrieval (%d-hop): %d nodes and %d edges",
            depth,
            len(nodes),
            len(edges),
        )

        return nodes, edges

    async def get_nodeset_subgraph(
        self,
        node_type: type[Any],
        node_name: list[str],
        node_name_filter_operator: str = "OR",
    ) -> tuple[list[tuple[int, dict]], list[tuple[int, int, str, dict]]]:
        """
        Obtain a subgraph based on specific node types and names, together with their
        immediate neighbors and the edges among the selected nodes.

        Primary nodes are those whose ``type`` attribute equals ``node_type.__name__`` and
        which match ``node_name`` according to ``node_name_filter_operator``:

            - "OR": the node's ``name`` is one of ``node_name`` OR the node's
              ``belongs_to_set`` list contains ANY of the requested names.
            - "AND": the node's ``belongs_to_set`` list contains ALL of the requested
              names (a single ``name`` cannot satisfy more than one requested value).

        Returns nodes as ``(node_id, data)`` tuples and edges as
        ``(source, target, type, data)`` tuples, matching the interface format.

        Parameters:
        -----------

            - node_type (Type[Any]): The type of nodes to include in the subgraph.
            - node_name (List[str]): A list of node names to filter by.
            - node_name_filter_operator (str): "OR" (any) or "AND" (all). (default "OR")
        """
        await self.load_graph_from_file()

        type_name = node_type.__name__
        wanted = list(node_name) if node_name else []
        wanted_set = set(wanted)

        def _matches(data: dict) -> bool:
            if data.get("type") != type_name:
                return False
            if not wanted:
                return False
            belongs_to_set = data.get("belongs_to_set") or []
            if not isinstance(belongs_to_set, (list, tuple, set)):
                belongs_to_set = [belongs_to_set]
            belongs_set = set(belongs_to_set)
            if node_name_filter_operator == "AND":
                return wanted_set.issubset(belongs_set)
            # OR: match by node name or any membership in belongs_to_set
            return data.get("name") in wanted_set or bool(wanted_set & belongs_set)

        # Collect primary matching nodes plus their immediate neighbors.
        primary = {node_id for node_id, data in self.graph.nodes(data=True) if _matches(data)}

        subgraph_nodes = set(primary)
        for node_id in primary:
            for _src, target in self.graph.out_edges(node_id):
                subgraph_nodes.add(target)
            for source, _tgt in self.graph.in_edges(node_id):
                subgraph_nodes.add(source)

        nodes = [
            (node_id, data)
            for node_id, data in self.graph.nodes(data=True)
            if node_id in subgraph_nodes
        ]

        edges = [
            (source, target, key, data)
            for source, target, key, data in self.graph.edges(data=True, keys=True)
            if source in subgraph_nodes and target in subgraph_nodes
        ]

        return nodes, edges

    async def get_filtered_graph_data(
        self,
        attribute_filters: list[dict[str, list[str | int]]],
        *,
        include_edges: bool = True,
    ):
        """
        Fetch nodes and relationships filtered by specified attributes.

        Parameters:
        -----------

            - attribute_filters (List[Dict[str, List[Union[str, int]]]]): A list of dictionaries
              defining attributes to filter on.

        Returns:
        --------

            A tuple containing filtered nodes and edges based on the specified attributes.
        """
        # Create filters for nodes based on the attribute filters
        # Values compare as text: the graph holds ids as UUID objects, while cognee
        # filters by the string ids it read back (``{"id": [...]}``).
        where_clauses = []
        for attribute, values in attribute_filters[0].items():
            where_clauses.append((attribute, {str(value) for value in values}))

        def matches(data) -> bool:
            return all(
                data.get(attr) is not None and str(data.get(attr)) in values
                for attr, values in where_clauses
            )

        # Filter nodes
        filtered_nodes = [
            (node, data) for node, data in self.graph.nodes(data=True) if matches(data)
        ]

        if not include_edges:
            return filtered_nodes, []

        # Filter edges where both source and target nodes satisfy the filters
        filtered_edges = [
            (source, target, data.get("relationship_type", "UNKNOWN"), data)
            for source, target, data in self.graph.edges(data=True)
            if matches(self.graph.nodes[source]) and matches(self.graph.nodes[target])
        ]

        return filtered_nodes, filtered_edges

    async def get_graph_metrics(self, include_optional=False):
        """
        Calculate various metrics related to the graph, optionally including optional metrics.

        Parameters:
        -----------

            - include_optional: Indicates whether optional metrics should be included in the
              calculation. (default False)

        Returns:
        --------

            A dictionary containing the calculated graph metrics.
        """
        graph = self.graph

        def _get_mean_degree(graph):
            degrees = [d for _, d in graph.degree()]
            return np.mean(degrees) if degrees else 0

        def _get_edge_density(graph):
            num_nodes = graph.number_of_nodes()
            num_edges = graph.number_of_edges()
            num_possible_edges = num_nodes * (num_nodes - 1)
            edge_density = num_edges / num_possible_edges if num_possible_edges > 0 else 0
            return edge_density

        def _get_diameter(graph):
            try:
                return nx.diameter(nx.DiGraph(graph.to_undirected()))
            except Exception as e:
                logger.warning("Failed to calculate diameter: %s", e)
                return None

        def _get_avg_shortest_path_length(graph):
            try:
                return nx.average_shortest_path_length(nx.DiGraph(graph.to_undirected()))
            except Exception as e:
                logger.warning("Failed to calculate average shortest path length: %s", e)
                return None

        def _get_avg_clustering(graph):
            try:
                return nx.average_clustering(nx.DiGraph(graph.to_undirected()))
            except Exception as e:
                logger.warning("Failed to calculate clustering coefficient: %s", e)
                return None

        mandatory_metrics = {
            "num_nodes": graph.number_of_nodes(),
            "num_edges": graph.number_of_edges(),
            "mean_degree": _get_mean_degree(graph),
            "edge_density": _get_edge_density(graph),
            "num_connected_components": nx.number_weakly_connected_components(graph),
            "sizes_of_connected_components": [
                len(c) for c in nx.weakly_connected_components(graph)
            ],
        }

        if include_optional:
            optional_metrics = {
                "num_selfloops": sum(1 for u, v in graph.edges() if u == v),
                "diameter": _get_diameter(graph),
                "avg_shortest_path_length": _get_avg_shortest_path_length(graph),
                "avg_clustering": _get_avg_clustering(graph),
            }
        else:
            optional_metrics = {
                "num_selfloops": -1,
                "diameter": -1,
                "avg_shortest_path_length": -1,
                "avg_clustering": -1,
            }

        return mandatory_metrics | optional_metrics

    async def get_document_subgraph(self, content_hash: str):
        """
        Retrieve all relevant nodes when a document is being deleted, including chunks and
        orphaned entities.

        Parameters:
        -----------

            - content_hash (str): The hash identifying the content of the document to fetch
              related nodes for.

        Returns:
        --------

            A dictionary containing the document, its chunks, orphan entities, made from nodes,
            and orphan types.
        """
        # Ensure graph is loaded
        if self.graph is None:
            await self.load_graph_from_file()

        # Find the document node by looking for content_hash in the name field
        document = None
        document_node_id = None
        for node_id, attrs in self.graph.nodes(data=True):
            if (
                attrs.get("type") in ["TextDocument", "PdfDocument"]
                and attrs.get("name") == f"text_{content_hash}"
            ):
                document = {
                    "id": str(node_id),
                    **attrs,
                }  # Convert UUID to string for consistency
                document_node_id = node_id  # Keep the original UUID
                break

        if not document:
            return None

        # Find chunks connected via is_part_of (chunks point TO document)
        chunks = []
        for source, _target, edge_data in self.graph.in_edges(document_node_id, data=True):
            if edge_data.get("relationship_name") == "is_part_of":
                chunks.append({"id": source, **self.graph.nodes[source]})  # Keep as UUID object

        # Find entities connected to chunks (chunks point TO entities via contains)
        entities = []
        for chunk in chunks:
            chunk_id = chunk["id"]  # Already a UUID object
            for _source, target, edge_data in self.graph.out_edges(chunk_id, data=True):
                if edge_data.get("relationship_name") == "contains":
                    entities.append(
                        {"id": target, **self.graph.nodes[target]}
                    )  # Keep as UUID object

        # Find orphaned entities (entities only connected to chunks we're deleting)
        orphan_entities = []
        for entity in entities:
            entity_id = entity["id"]  # Already a UUID object
            # Get all chunks that contain this entity
            containing_chunks = []
            for source, _target, edge_data in self.graph.in_edges(entity_id, data=True):
                if edge_data.get("relationship_name") == "contains":
                    containing_chunks.append(source)  # Keep as UUID object

            # Check if all containing chunks are in our chunks list
            chunk_ids = [chunk["id"] for chunk in chunks]
            if containing_chunks and all(c in chunk_ids for c in containing_chunks):
                orphan_entities.append(entity)

        # Find orphaned entity types
        orphan_types = []
        seen_types = set()  # Track seen types to avoid duplicates
        for entity in orphan_entities:
            entity_id = entity["id"]  # Already a UUID object
            for _, target, edge_data in self.graph.out_edges(entity_id, data=True):
                if edge_data.get("relationship_name") in ["is_a", "instance_of"]:
                    # Check if this type is only connected to entities we're deleting
                    type_node = self.graph.nodes[target]
                    if type_node.get("type") == "EntityType" and target not in seen_types:
                        is_orphaned = True
                        # Get all incoming edges to this type node
                        for source, _, edge_data in self.graph.in_edges(target, data=True):
                            if edge_data.get("relationship_name") in [
                                "is_a",
                                "instance_of",
                            ]:
                                # Check if the source entity is not in our orphan_entities list
                                if source not in [e["id"] for e in orphan_entities]:
                                    is_orphaned = False
                                    break
                        if is_orphaned:
                            orphan_types.append({"id": target, **type_node})  # Keep as UUID object
                            seen_types.add(target)  # Mark as seen

        # Find nodes connected via made_from (chunks point TO summaries)
        made_from_nodes = []
        for chunk in chunks:
            chunk_id = chunk["id"]  # Already a UUID object
            for source, _target, edge_data in self.graph.in_edges(chunk_id, data=True):
                if edge_data.get("relationship_name") == "made_from":
                    made_from_nodes.append(
                        {"id": source, **self.graph.nodes[source]}
                    )  # Keep as UUID object

        # Return UUIDs directly without string conversion
        return {
            "document": [
                {
                    "id": document["id"],
                    **{k: v for k, v in document.items() if k != "id"},
                }
            ]
            if document
            else [],
            "chunks": [
                {"id": chunk["id"], **{k: v for k, v in chunk.items() if k != "id"}}
                for chunk in chunks
            ],
            "orphan_entities": [
                {"id": entity["id"], **{k: v for k, v in entity.items() if k != "id"}}
                for entity in orphan_entities
            ],
            "made_from_nodes": [
                {"id": node["id"], **{k: v for k, v in node.items() if k != "id"}}
                for node in made_from_nodes
            ],
            "orphan_types": [
                {
                    "id": type_node["id"],
                    **{k: v for k, v in type_node.items() if k != "id"},
                }
                for type_node in orphan_types
            ],
        }

    async def get_degree_one_nodes(self, node_type: str):
        """
        Retrieve nodes that have only a single connection, filtered by node type.

        Parameters:
        -----------

            - node_type (str): Type of nodes to filter by ('Entity' or 'EntityType').

        Returns:
        --------

            A list of nodes that have a single connection of the specified type.
        """
        if not node_type or node_type not in ["Entity", "EntityType"]:
            raise ValueError("node_type must be either 'Entity' or 'EntityType'")

        nodes = []
        for node_id, node_data in self.graph.nodes(data=True):
            if node_data.get("type") == node_type:
                # Count both incoming and outgoing edges
                degree = self.graph.degree(node_id)
                if degree == 1:
                    nodes.append(node_data)
        return nodes

    async def get_node(self, node_id: str | UUID) -> dict:
        """
        Retrieve the details of a specific node identified by its identifier.

        Parameters:
        -----------

            - node_id (UUID): The identifier of the node to retrieval.

        Returns:
        --------

            - dict: The data of the specified node if found, otherwise None.
        """
        if self.graph.has_node(node_id):
            return self.graph.nodes[node_id]
        return None

    async def get_nodes(self, node_ids: list[str | UUID] = None) -> list[dict]:
        """
        Retrieve data for multiple nodes by their identifiers, or all nodes if no identifiers
        are provided.

        Parameters:
        -----------

            - node_ids (List[UUID]): List of node identifiers to fetch data for; if None,
              retrieves all nodes in the graph. (default None)

        Returns:
        --------

            - List[dict]: A list of node data for each found node.
        """
        if node_ids is None:
            return [{"id": node_id, **data} for node_id, data in self.graph.nodes(data=True)]
        return [
            {"id": node_id, **self.graph.nodes[node_id]}
            for node_id in node_ids
            if self.graph.has_node(node_id)
        ]

    async def is_empty(self):
        return self.graph.number_of_nodes() == 0 and self.graph.number_of_edges() == 0
