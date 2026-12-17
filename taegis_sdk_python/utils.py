"""utils.py

Taegis SDK Python General Utilities"""

import asyncio
import concurrent.futures
import logging
from collections.abc import Callable
from dataclasses import fields as dc_fields
from dataclasses import is_dataclass
from enum import Enum
from types import NoneType, UnionType
from typing import Any, get_type_hints

from graphql.language.ast import FieldNode
from graphql.language.location import SourceLocation
from graphql.type import is_object_type, is_scalar_type, is_wrapping_type
from graphql.type import is_union_type as is_gql_union_type
from typing_inspect import get_args, get_origin, is_union_type

from taegis_sdk_python._consts import TaegisEnum

log = logging.getLogger(__name__)


def unwrap(t: Any) -> Any:
    """Unwarp the provided fields

        Example conversions:
            str | None -> str,
            list[str] | None -> str,
            TDRUser | None -> TDRUser,
            SubjectIdentity | None -> (TDRUser, Client),
            list[list[SubjectIdentity | str]] | None -> (TDRUser, Client, str)

        The legacy typing forms (Optional[...], Union[...], List[...]) are
        still supported.

    Parameters
    ----------
    t : Any
        DataClass Field type

    Returns
    -------
    Any
    """

    log.debug(f"Unwrapping {t=}")

    # NoneType are added to Optional types
    # TaegisEnum are SDK specific types to handle
    # unknown Enum values returned from the API
    #
    # Neither of these need to be included to
    # generate GraphQL strings sent to the server
    args = [arg for arg in get_args(t) if arg not in (NoneType, TaegisEnum)]

    # Unwrap List[type]
    if hasattr(t, "_name") and (
        t._name in ("list", "List")  # pylint: disable=protected-access
    ):
        log.debug(f"{t} is List...")
        return unwrap(args[0])

    origin = get_origin(t)
    if origin in (list, tuple):
        log.debug(f"{t} is {origin.__name__}...")
        return unwrap(args[0])

    if isinstance(t, UnionType) or is_union_type(t):
        log.debug(f"{t} is Union...")

        # Unwrap Optional Type
        if len(args) == 1:
            return unwrap(args[0])

        # Unwrap Full Union Type
        return tuple(unwrap(a) for a in args)

    log.debug(f"{t} is unwrapped...")
    return t


def build_output_dataclass(cls: Any, exclude_deprecated_output: bool = True) -> Any:
    """Build Output String from Dataclass

    Parameters
    ----------
    cls : Any
        Python Class

    Returns
    -------
    Any
    """
    output_fields = []

    # Modules using `from __future__ import annotations` store field types
    # as strings; resolve them to real types so unwrap() can inspect them.
    try:
        type_hints = get_type_hints(cls)
    except Exception:  # pylint: disable=broad-except
        log.debug(f"Unable to resolve type hints for {cls}", exc_info=True)
        type_hints = {}

    for field in dc_fields(cls):
        log.debug(f"{field=}")
        letter_case = field.metadata.get("dataclasses_json", {}).get("letter_case")
        if letter_case:
            field_name = letter_case(...)
        else:
            field_name = field.name

        if field.metadata.get("deprecated"):
            log.warning(
                f"Output field `{field_name}` is deprecated: "
                f"'{field.metadata.get('deprecation_reason')}', "
                "removing from default output..."
            )

            if exclude_deprecated_output:
                continue

        output_fields.append(field_name)

        type_ = unwrap(type_hints.get(field.name, field.type))
        log.debug(f"{type_=}")

        if is_dataclass(type_):
            log.debug("Dataclass type detected, generating output string...")
            output_fields.append(
                f"{{ {build_output_string(type_, exclude_deprecated_output)} }}"
            )
            log.debug("Generating output string.  Done...")

        else:
            output_fields.append(build_output_string(type_, exclude_deprecated_output))

    return output_fields


def build_output_string(cls, exclude_deprecated_output: bool = True) -> str:
    """
    Generate GraphQL output string from defined Dataclass.

    Parameters
    ----------
    dataclass : dataclass
        Dataclass class reference

    Returns
    -------
    str
        GraphQL Output
    """
    output_fields = []

    if is_dataclass(cls):
        log.debug(f"{cls} is dataclass...")
        output_fields.extend(build_output_dataclass(cls, exclude_deprecated_output))

    elif is_union_type(cls):
        log.debug(f"{cls} is union...")
        output_fields.append("__typename")
        for item in get_args(cls):
            if item == NoneType:
                continue
            output_string = build_output_string(item, exclude_deprecated_output)
            output_fields.append(f"... on {item.__name__} {{ {output_string} }}")

    elif isinstance(cls, (list, tuple)):
        if len(cls) == 1:
            return ""

        log.debug("List or Tuple type detected, generating output string...")
        output_fields.extend(("{", "__typename"))
        for item in cls:
            if item == NoneType:
                continue
            output_string = build_output_string(item, exclude_deprecated_output)
            output_fields.append(f"... on {item.__name__} {{ {output_string} }}")
        output_fields.append("}")
        log.debug("Generating output string.  Done...")

    else:
        log.debug(f"{cls} is scalar...")

        return ""

    log.debug(f"{output_fields=}...")

    output = " ".join(output_fields)

    return " ".join(output.split())


def graphql_unwrap_field(field: Any) -> Any:
    """
    Unwrap GraphQL objects to the internal scalar/object.

    Parameters
    ----------
    field : Any
        Any GraphQL object.

    Returns
    -------
    Any
        The base GraphQL object.
    """
    if hasattr(field, "type"):
        field_type = field.type
    elif hasattr(field, "of_type"):
        field_type = field.of_type
    else:
        return field

    if is_wrapping_type(field_type):
        return graphql_unwrap_field(field_type.of_type)
    return field_type


def build_output_string_from_introspection(
    field: Any, exclude_deprecated_output: bool = True
) -> str:
    """
    Generate the fields string representation from a schema field.

    Parameters
    ----------
    field : Any
        A GraphQL schema field type.

    Returns
    -------
    str
        Output Fields
    """
    fields = []
    field = graphql_unwrap_field(field)

    if is_scalar_type(field):
        return ""

    if is_gql_union_type(field):
        fragments = ["__typename"]
        for gql_type in field.types:
            fragments.append(
                f"... on {gql_type.name} {{ {build_output_string_from_introspection(gql_type)} }}"
            )
        return "\n".join(fragments)

    for name, gql_type in field.fields.items():
        if gql_type.deprecation_reason is not None:
            log.warning(
                f"Output field `{name}` is deprecated: "
                f"'{gql_type.deprecation_reason}', "
                "removing from default output..."
            )

            if exclude_deprecated_output:
                continue

        fields.append(name)
        scalar = graphql_unwrap_field(gql_type)
        if is_object_type(scalar):
            fields.append(f"{{ {build_output_string_from_introspection(scalar)} }}")
    return " ".join(fields)


def async_block(coro: Callable):
    """Decorator for running async function synchronously in another thread.

    This is used to ensure that our async calls are called separately from IPython's
    async event loop.
    """

    def wrapper(*args, **kwargs):
        def run_async(coro, *args, **kwargs):
            return asyncio.run(coro(*args, **kwargs))

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(run_async, coro, *args, **kwargs)
            result = future.result()

        return result

    return wrapper


def prepare_input(value: Any) -> Any:  # pylint: disable=too-many-return-statements
    """Prepare input objects for submitting to GraphQL.

    Parameters
    ----------
    value : Any
        Input value

    Returns
    -------
    Any
        _description_
    """
    if is_dataclass(value):
        log.debug("Value is dataclass...")
        for field in dc_fields(value):
            letter_case = field.metadata.get("dataclasses_json", {}).get("letter_case")
            if letter_case:
                field_name = letter_case(...)
            else:
                field_name = field.name

            if field.metadata.get("deprecated"):
                log.warning(
                    f"Input field `{field_name}` is deprecated: "
                    f"'{field.metadata.get('deprecation_reason')}'"
                )

        # return Dict[str. Any] where Any is not None
        return {
            key: prepare_input(val)
            for key, val in value.to_dict(encode_json=True).items()
            if val is not None and val != TaegisEnum.UNKNOWN.value
        }
    # return value of Enum instead of the object
    if isinstance(value, Enum):
        log.debug("Value is Enum...")
        if value is TaegisEnum.UNKNOWN:
            log.error(
                "Input is of value TaegisEnum.UNKNOWN, "
                "this is a placeholder that does not represent "
                "a valid value to submit to Taegis APIs."
            )
            return None
        return value.value

    if isinstance(value, list):
        log.debug("Value is List...")
        return [prepare_input(item) for item in value]

    if isinstance(value, dict):
        log.debug("Value is Dict...")
        # return Dict[str. Any] where Any is not None
        return {
            key: prepare_input(val)
            for key, val in value.items()
            if val is not None and val != TaegisEnum.UNKNOWN.value
        }

    if value == TaegisEnum.UNKNOWN.value:
        log.error(
            "Input is of value TaegisEnum.UNKNOWN, "
            "this is a placeholder that does not represent "
            "a valid value to submit to Taegis APIs."
        )
        return None

    log.debug(f"Value is other type({type(value)})...")
    return value


def prepare_variables(
    variables: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """
    Remove None values from a dictionary.

    Parameters
    ----------
    variables : Optional[Dict[str, Any]]
        Variables

    Returns
    -------
    Union[None, Dict[str, Any]]
        Variables
    """
    if variables is None:
        return None

    for key, value in variables.items():
        if value is TaegisEnum.UNKNOWN or value == TaegisEnum.UNKNOWN.value:
            raise ValueError(
                f"{key} is of value TaegisEnum.UNKNOWN, "
                "this is a placeholder that does not represent "
                "a valid value to submit to Taegis APIs."
            )

    return {key: value for key, value in variables.items() if value is not None}


def parse_union_result(union, result: list[dict[str, Any]] | dict[str, Any]) -> Any:
    """
    Coerse result into a type from union.

    Parameters
    ----------
    union : UnionType
        UnionType object
    result : Dict[str, Any]
        Result object

    Returns
    -------
    Any
        Union of union types or result object
    """
    if isinstance(result, list):
        return [parse_union_result(union, item) for item in result]
    for item in get_args(union):
        if result.get("__typename") == item.__name__:
            return item.from_dict(result)
    return result


def remove_node(query: str, node: FieldNode, location: SourceLocation) -> str:
    """Remove a GraphQL node with subnodes.

    Parameters
    ----------
    query : str
        GraphQL Query string
    node : FieldNode
        GraphQL Node
    location : SourceLocation
        GraphQL Node Location

    Returns
    -------
    str
        GraphQL Query string without erroring node (and subnodes)
    """
    key = node.name.value
    start_idx = location.column - 1
    node_start_idx = start_idx
    fragment_prefix = "... on "
    fragment_start_idx = node_start_idx - len(fragment_prefix)
    if query[fragment_start_idx:node_start_idx] == fragment_prefix:
        start_idx = fragment_start_idx
    end_idx = None

    brackets_found = 0
    for idx, char in enumerate(query):
        if idx < node_start_idx + len(key):
            continue

        if char == " ":
            continue

        if brackets_found == 0 and char != "{":
            end_idx = idx
            break

        if char == "{":
            brackets_found += 1

        elif char == "}":
            brackets_found -= 1

        end_idx = idx

    return query[:start_idx] + query[end_idx:]


def remove_output_node(
    output: str, node: str, start: int | None = None, end: int | None = None
) -> str:
    """Remove a GraphQL Output node from the output string.

    Parameters
    ----------
    output : str
        GraphQL output string
    node : str
        Node identifier
    start : Optional[int], optional
        index to start node search useful for nodes sharing a name, by default None
    end : Optional[int], optional
        index to end node search useful for nodes sharing a name, by default None

    Returns
    -------
    str
        Modified output string
    """
    try:
        start_idx = output.index(f" {node} ", start, end) + 1
    except ValueError:
        return output

    node_start_idx = start_idx
    fragment_prefix = "... on "
    fragment_start_idx = node_start_idx - len(fragment_prefix)
    if output[fragment_start_idx:node_start_idx] == fragment_prefix:
        start_idx = fragment_start_idx

    end_idx = None

    brackets_found = 0
    for idx, char in enumerate(output):
        if idx < node_start_idx + len(node):
            continue

        if char == " ":
            continue

        if brackets_found == 0 and char != "{":
            end_idx = idx
            break

        if char == "{":
            brackets_found += 1

        elif char == "}":
            brackets_found -= 1

        end_idx = idx + 1

    return output[:start_idx] + output[end_idx:]


def encode_enum(value: Any) -> Any:
    """Encode Enum to string value.

    Parameters
    ----------
    value : Any
        Enum Object

    Returns
    -------
    str
        Enum Value
    """
    if isinstance(value, list):
        return [encode_enum(v) for v in value]
    if isinstance(value, Enum):
        return value.value
    return value


def decode_enum(type_: type[Enum], value: str):
    """Decode Enum from string value.

    Parameters
    ----------
    type_ : type[Enum]
        Enum Type
    value : str
        Enum Value

    Returns
    -------
    Enum
        Enum Object
    """
    if isinstance(value, list):
        return [decode_enum(type_, v) for v in value]
    try:
        return type_(value)
    except ValueError:
        return TaegisEnum.UNKNOWN


__all__ = [
    "async_block",
    "build_output_string",
    "build_output_string_from_introspection",
    "parse_union_result",
    "prepare_input",
    "prepare_variables",
    "remove_node",
]
