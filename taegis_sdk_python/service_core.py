"""service_core.py

Taegis ServiceCore manager.
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

import backoff
from gql import Client, GraphQLRequest
from gql.transport import AsyncTransport, Transport
from gql.transport.aiohttp import AIOHTTPTransport
from gql.transport.aiohttp_websockets import AIOHTTPWebsocketsTransport
from graphql import FieldNode, GraphQLError, GraphQLField, GraphQLSchema

from taegis_sdk_python._consts import DEFAULT_GATEWAY
from taegis_sdk_python.errors import InvalidGraphQLEndpoint
from taegis_sdk_python.middlewares.retry._default import (
    config_max_time,
    config_max_tries,
)
from taegis_sdk_python.utils import async_block, prepare_variables, remove_node

if TYPE_CHECKING:  # pragma: no cover
    from taegis_sdk_python.services import GraphQLService


log = logging.getLogger(__name__)


class SchemaCache:
    """Taegis GraphQL Schema Cache."""

    _lock = threading.RLock()

    def __init__(self, expires: int, schema: GraphQLSchema | None = None):
        self._expires = expires
        self._schema = schema
        self._inserted_at = datetime.now(timezone.utc)

    def is_expired(self) -> bool:
        """Returns if the schema is expired.

        Returns
        -------
        bool
            Is schema expired?
        """
        return self._inserted_at + timedelta(minutes=self._expires) <= datetime.now(
            timezone.utc
        )

    @property
    def schema(self) -> GraphQLSchema | None:
        """Get the schema.

        Returns
        -------
        Optional[GraphQLSchema]
        """
        log.debug(f"Schema is expired: {self.is_expired()}")

        return self._schema


class SchemaCacheMap:
    """Taegis Schema Cache Map.

    This is a singleton class that will cache the introspection schema for a given
    GraphQL server.  The schema will be cached for a given amount of time and will
    be retrieved from the transport if expired.
    """

    _instance = None
    _lock = threading.RLock()

    def __new__(cls, *args, **kwargs):
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super().__new__(cls)
                    cls._instance.__post_init__(*args, **kwargs)
        return cls._instance

    def __post_init__(self, expires: int = 5):
        self._map: dict[str, SchemaCache] = {}
        self._expires: int = expires

    def get(
        self, transport: Transport | AsyncTransport, introspection_args: dict[str, Any]
    ) -> GraphQLSchema:
        """Get the schema from the map.

        Retrieves new schema if expired, thread locks to prevent another service
        from retrieving the schema at the same time.

        Parameters
        ----------
        transport : Transport | AsyncTransport
            gql Transport
        introspection_args : Dict[str, Any]
            Introspection Query arguments

        Returns
        -------
        GraphQLSchema
        """
        if transport.url not in self._map or self._map[transport.url].is_expired():
            log.debug("Schema not in map or expired...")
            with self._lock:
                if (
                    transport.url not in self._map
                    or self._map[transport.url].is_expired()
                ):
                    self._map[transport.url] = SchemaCache(
                        expires=self._expires,
                        schema=self.retrieve_schema(transport, introspection_args),
                    )

        schema_map = self._map.get(transport.url)
        if not schema_map:
            raise ValueError(f"Schema not found for transport: {transport.url}")

        if schema_map.schema is None:
            raise ValueError(f"Schema not loaded for transport: {transport.url}")

        return schema_map.schema

    def clear(self, transport: Transport | AsyncTransport):
        """Clear the schema from the map.

        Parameters
        ----------
        transport : Transport | AsyncTransport
            gql Transport
        """
        if transport.url in self._map:
            with self._lock:
                if transport.url in self._map:
                    del self._map[transport.url]

    @staticmethod
    @async_block
    async def retrieve_schema(
        transport: Transport, introspection_args: dict[str, Any]
    ) -> GraphQLSchema:
        """Retrieve the schema from a gql Client with the provided transport and
        introspection query arguments.

        Parameters
        ----------
        transport : Transport
        introspection_args : Dict[str, Any]

        Returns
        -------
        GraphQLSchema
        """
        log.debug(f"Retrieving schema for {transport.url}...")

        client = Client(
            transport=transport,
            fetch_schema_from_transport=True,
            introspection_args=introspection_args,
        )

        async with client:
            schema = client.schema

        if schema is None:
            raise ValueError("Unable to retrieve GraphQL schema.")

        return schema


class ServiceCore:
    """Taegis GraphQL Service core functionality."""

    def __init__(self, service: GraphQLService):
        self.service = service

        self._urls = self.service._environments
        self._gateway = None
        self._input_value_deprecation = True

        self._cache_map = SchemaCacheMap(expires=self.service.schema_expiry)

        self._queries = None
        self._mutations = None
        self._subscriptions = None

    @property
    def sync_url(self) -> str:
        """Syncronous URL."""
        url = self.service.url or self._urls.get(self.service.environment)
        if url is None:
            raise ValueError(
                f"No URL configured for environment: {self.service.environment}"
            )
        return url

    @property
    def exclude_deprecated_output(self):
        """GraphQL Query Deprecated Output Fields in Schema."""
        return self.service.exclude_deprecated_output

    @property
    def wss_url(self) -> str:
        """WebSockets URL."""
        return self.sync_url.replace("https", "wss")

    @property
    def gateway(self) -> str:
        """GraphQL Gateway"""
        return self.service.gateway or self._gateway or DEFAULT_GATEWAY

    @property
    def query(self):  # pragma: no cover
        """Service Query calls."""
        raise NotImplementedError

    @property
    def mutation(self):  # pragma: no cover
        """Service Mutation calls."""
        raise NotImplementedError

    @property
    def subscription(self):  # pragma: no cover
        """Service Subscription calls."""
        raise NotImplementedError

    @property
    def sync_client(self) -> Client:
        """GraphQL Synchronous Transport with Client."""
        client_session_args = {
            "trust_env": self.service.trust_env,
            "middlewares": self.service.middlewares,
        }

        transport = AIOHTTPTransport(
            f"{self.sync_url}{self.gateway}",
            headers=self.service.headers,
            ssl=self.service.ssl,
            client_session_args=client_session_args,
        )

        client = Client(
            transport=transport,
            schema=self._cache_map.get(
                transport,
                introspection_args={
                    "input_value_deprecation": (
                        bool(self.service.input_value_deprecation)
                        if self.service.input_value_deprecation is not None
                        else self._input_value_deprecation
                    )
                },
            ),
            execute_timeout=self.service.execute_timeout,
        )

        return client

    @property
    def ws_client(self) -> Client:
        """GraphQL WebSockets Transport with Client."""
        subprotocols = [
            "graphql-ws",
            f"access-token-{self.service.access_token}",
        ]

        if self.service.tenant_id:
            subprotocols.append(f"x-tenant-context-{self.service.tenant_id}")

        client_session_args = {
            "trust_env": self.service.trust_env,
            "middlewares": self.service.middlewares,
        }

        transport = AIOHTTPWebsocketsTransport(
            f"{self.wss_url}{self.gateway}",
            headers=self.service.headers,
            subprotocols=subprotocols,
            ssl=self.service.ssl,
            client_session_args=client_session_args,
            proxy=self.service.proxy,
            proxy_auth=self.service.proxy_auth,
            proxy_headers=self.service.proxy_headers,
            connect_args={"max_msg_size": self.service.max_message_size},
        )

        client = Client(
            transport=transport,
            schema=self.schema,
            execute_timeout=self.service.execute_timeout,
        )

        return client

    @property
    def schema(self) -> GraphQLSchema:
        """Retrieves introspection schema from Synchronous endpoint.

        Returns
        -------
        GraphQLSchema
        """
        schema = self.sync_client.schema
        if schema is None:
            raise ValueError("Unable to retrieve GraphQL schema.")
        return schema

    def clear_schema(self):
        """Clears the introspection schema."""
        self._cache_map.clear(self.sync_client.transport)

    def get_sync_schema(self) -> GraphQLSchema | None:
        """Retrieves introspection schema from Synchronous endpoint.

        Returns
        -------
        GraphQLSchema
        """
        return self.schema

    @async_block
    async def get_ws_schema(self) -> GraphQLSchema | None:
        """Retrieves introspection schema from WebSockets endpoint.

        Returns
        -------
        GraphQLSchema
        """
        client = self.ws_client
        async with client:
            schema = client.schema
        return schema

    def execute_query(
        self, endpoint: str, output: str, variables: dict[str, Any] | None = None
    ) -> Any:
        """Execute a GraphQL Query.

        Parameters
        ----------
        endpoint : str
            GraphQL Query Endpoint
            example: 'alertsServiceSearch'
        output : str
            Requested output fields in the API result set.
            example: 'alerts { list { id metadata { title } } }'
            example: 'investigations { id description }'
            helper function:
                from taegis_sdk_python import build_output_string
                from taegis_sdk_python.services.alerts.types import AlertsReponse
                print(build_output_string(AlertsResponse))
        variables : Optional[Dict[str, Any]], optional
            Variables submitted to GraphQL Operation, by default None
            example: {'in': {'cql_query': 'FROM alert EARLIEST=-1d', 'offset': 0, 'limit': 10 } }

        Returns
        -------
        Any
            Query Results

        Raises
        ------
        InvalidGraphQLEndpoint
        """
        operation_type = "query"
        schema = self.get_sync_schema()
        if schema is None:
            raise InvalidGraphQLEndpoint("Unable to retrieve GraphQL schema.")
        root_type = schema.query_type
        if root_type is None:
            raise InvalidGraphQLEndpoint("Schema does not define a query type.")
        graphql_field = root_type.fields.get(endpoint)
        if not graphql_field:
            raise InvalidGraphQLEndpoint(message=f"{endpoint} not found in schema")

        if self.service.output:
            query_string = self._build_output_query(
                operation_type=operation_type,
                endpoint=endpoint,
                graphql_field=graphql_field,
                output=self.service.output,
            )
        else:
            query_string = self._build_validated_query(
                operation_type=operation_type,
                endpoint=endpoint,
                graphql_field=graphql_field,
                output=output,
            )

        return self.execute(query_string, variables)

    def execute_mutation(
        self, endpoint: str, output: str, variables: dict[str, Any] | None = None
    ) -> Any:
        """Execute a GraphQL Mutation.

        Parameters
        ----------
        endpoint : str
            GraphQL Mutation Endpoint
            example: 'alertsServiceSearch'
        output : str
            Requested output fields in the API result set.
            example: 'alerts { list { id metadata { title } } }'
            example: 'investigations { id description }'
            helper function:
                from taegis_sdk_python import build_output_string
                from taegis_sdk_python.services.alerts.types import AlertsReponse
                print(build_output_string(AlertsResponse))
        variables : Optional[Dict[str, Any]], optional
            Variables submitted to GraphQL Operation, by default None
            example: {'in': {'cql_query': 'FROM alert EARLIEST=-1d', 'offset': 0, 'limit': 10 } }

        Returns
        -------
        Any
            Mutation Results

        Raises
        ------
        InvalidGraphQLEndpoint
        """
        operation_type = "mutation"
        schema = self.get_sync_schema()
        if schema is None:
            raise InvalidGraphQLEndpoint("Unable to retrieve GraphQL schema.")
        root_type = schema.mutation_type
        if root_type is None:
            raise InvalidGraphQLEndpoint("Schema does not define a mutation type.")
        graphql_field = root_type.fields.get(endpoint)
        if not graphql_field:
            raise InvalidGraphQLEndpoint(message=f"{endpoint} not found in schema")

        if self.service.output:
            query_string = self._build_output_query(
                operation_type=operation_type,
                endpoint=endpoint,
                graphql_field=graphql_field,
                output=self.service.output,
            )
        else:
            query_string = self._build_validated_query(
                operation_type=operation_type,
                endpoint=endpoint,
                graphql_field=graphql_field,
                output=output,
            )

        return self.execute(query_string, variables)

    def execute_subscription(
        self, endpoint: str, output: str, variables: dict[str, Any] | None = None
    ) -> list[Any]:
        """Execute a GraphQL Subscription.

        Parameters
        ----------
        endpoint : str
            GraphQL Subscription Endpoint
            example: 'alertsServiceSearch'
        output : str
            Requested output fields in the API result set.
            example: 'alerts { list { id metadata { title } } }'
            example: 'investigations { id description }'
            helper function:
                from taegis_sdk_python import build_output_string
                from taegis_sdk_python.services.alerts.types import AlertsReponse
                print(build_output_string(AlertsResponse))
        variables : Optional[Dict[str, Any]], optional
            Variables submitted to GraphQL Operation, by default None
            example: {'in': {'cql_query': 'FROM alert EARLIEST=-1d', 'offset': 0, 'limit': 10 } }

        Returns
        -------
        List[Any]
            List of Subscription Results

        Raises
        ------
        InvalidGraphQLEndpoint
        """
        operation_type = "subscription"
        graphql_field = self.get_ws_schema().subscription_type.fields.get(endpoint)
        if not graphql_field:
            raise InvalidGraphQLEndpoint(message=f"{endpoint} not found in schema")

        if self.service.output:
            query_string = self._build_output_query(
                operation_type=operation_type,
                endpoint=endpoint,
                graphql_field=graphql_field,
                output=self.service.output,
            )
        else:
            query_string = self._build_validated_query(
                operation_type=operation_type,
                endpoint=endpoint,
                graphql_field=graphql_field,
                output=output,
            )

        return self.subscribe(query_string, variables)

    @backoff.on_exception(
        backoff.expo,
        GraphQLError,
        max_time=config_max_time,  # ty: ignore[invalid-argument-type]
        max_tries=config_max_tries,  # ty: ignore[invalid-argument-type]
        giveup=lambda e: isinstance(e.extensions, dict)
        and e.extensions.get("subcode") != "EVENTSx1203",
    )
    @async_block
    async def execute(
        self, query_string: str, variables: dict[str, Any] | None = None
    ) -> Any:
        """Execute a GraphQL string.

        Parameters
        ----------
        query_string : str
            GraphQL string
        variables : Optional[Dict[str, Any]], optional
            Variables for query/mutation, by default None

        Returns
        -------
        Any
            Query/Mutation results
        """
        extra_args = {}
        if self.service.proxy:
            extra_args.update(
                {
                    "proxy": self.service.proxy,
                    "proxy_auth": self.service.proxy_auth,
                    "proxy_headers": self.service.proxy_headers,
                }
            )

        graphql_request = GraphQLRequest(
            request=query_string,
            variable_values=prepare_variables(variables),
        )

        client = self.sync_client

        response = await client.execute_async(
            graphql_request,
            extra_args=extra_args,
        )

        self.service.response_headers = client.transport.response_headers

        return response

    @backoff.on_exception(
        backoff.expo,
        GraphQLError,
        max_time=config_max_time,  # ty: ignore[invalid-argument-type]
        max_tries=config_max_tries,  # ty: ignore[invalid-argument-type]
        giveup=lambda e: isinstance(e.extensions, dict)
        and e.extensions.get("subcode") != "EVENTSx1203",
    )
    @async_block
    async def subscribe(
        self, query_string: str, variables: dict[str, Any] | None = None
    ) -> list[Any]:
        """Execute a subsciption GraphQL string.

        Parameters
        ----------
        query_string : str
            GraphQL string
        variables : Optional[Dict[str, Any]], optional
            Variables for subscription, by default None

        Returns
        -------
        List[Any]
            List of subscription results
        """
        graphql_request = GraphQLRequest(
            request=query_string,
            variable_values=prepare_variables(variables),
        )

        results = []

        client = self.ws_client

        async with client as session:
            async for result in session.subscribe(graphql_request):
                results.append(result)

        self.service.response_headers = client.transport.response_headers

        return results[:-1]

    @async_block
    async def _build_validated_query(
        self,
        operation_type: str,
        endpoint: str,
        graphql_field: GraphQLField,
        output: str,
    ) -> str:
        """Build a validated output string.  This method is to be used only for default
        generated output strings.  It's purpose is to validate the output string against
        the introspected schema.  The primary purpose of this is remove invalid fields from
        generated graphql output strings where they may differ from the intended release.

        Parameters
        ----------
        operation_type : str
            query/mutation/subscription
        endpoint : str
            GraphQL Endpoint
        graphql_field : GraphQLField
            GraphQL Field (from endpoint in schema)
        output : str
            Output string

        Returns
        -------
        str
            GraphQL string
        """
        query_string = self._build_output_query(
            operation_type=operation_type,
            endpoint=endpoint,
            graphql_field=graphql_field,
            output=output,
        )
        query_string = " ".join(query_string.split())

        # open a connection for introspection and download schema
        async with self.sync_client as session:
            # if multiple fields are invalid, we want to iterate until the
            # output string is valid
            for _ in range(10000):
                try:
                    session.client.validate(GraphQLRequest(request=query_string))
                    break

                except GraphQLError as exc:
                    if (
                        "Cannot query field" in exc.message
                        or "Unknown type" in exc.message
                    ):
                        node = exc.nodes[0] if exc.nodes else None
                        if not isinstance(node, FieldNode) or not exc.locations:
                            raise
                        log.warning(
                            f"{self.service.environment} - field {node.name.value} not found.  Removing from query string..."
                        )
                        query_string = remove_node(query_string, node, exc.locations[0])
                    else:
                        raise

        return query_string

    @staticmethod
    def _build_output_query(
        operation_type: str,
        endpoint: str,
        graphql_field: GraphQLField,
        output: str,
    ) -> str:
        """Build out a GraphQL string.

        Parameters
        ----------
        operation_type : str
            query/mutation/subscription
        endpoint : str
            GraphQL Endpoint
        graphql_field : GraphQLField
            GraphQL Field (from endpoint in schema)
        output : str
            Output string

        Returns
        -------
        str
            GraphQL string
        """
        if graphql_field.args:
            directives = f"""({
                ", ".join(
                    f"${arg_name}: {arg_def.type}"
                    for arg_name, arg_def in graphql_field.args.items()
                )
            })"""
            definitions = f"""({
                ", ".join(f"{arg_name}: ${arg_name}" for arg_name in graphql_field.args)
            })"""
        else:
            directives = ""
            definitions = ""

        if output:
            output = f"""{{
                {output.strip()}
            }}"""

        query_string = f"""{operation_type} {endpoint}{directives}
        {{
            {endpoint}{definitions}
            {output}
        }}"""

        return query_string
