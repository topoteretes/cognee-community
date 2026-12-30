"""Connection helpers and small DataPoint models for the HydraDB tests."""

import os
import socket

from cognee.infrastructure.engine import DataPoint

from cognee_community_graph_adapter_hydradb import HydraDBAdapter

GRAPH_URL = os.environ.get("GRAPH_DATABASE_URL", "bolt://127.0.0.1:7687")
GRAPH_USERNAME = os.environ.get("GRAPH_DATABASE_USERNAME", "neo4j")
GRAPH_PASSWORD = os.environ.get("GRAPH_DATABASE_PASSWORD", "local-development-token-32-bytes")
GRAPH_ID = os.environ.get("HYDRADB_GRAPH_ID", "default")


def server_available() -> bool:
    host_port = GRAPH_URL.split("://", 1)[-1]
    host, _, port = host_port.rpartition(":")
    try:
        with socket.create_connection((host or "127.0.0.1", int(port)), timeout=2):
            return True
    except OSError:
        return False


def make_adapter() -> HydraDBAdapter:
    return HydraDBAdapter(
        graph_database_url=GRAPH_URL,
        graph_database_username=GRAPH_USERNAME,
        graph_database_password=GRAPH_PASSWORD,
        database_name=GRAPH_ID,
    )


class Person(DataPoint):
    name: str


class Project(DataPoint):
    name: str


class Company(DataPoint):
    name: str
