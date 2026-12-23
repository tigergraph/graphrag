"""Validation Utilities

Utilities to validate the generated output of LLMs.
Used to verify that the tools correctly mapped questions to valid schema elements, as well as generated valid function calls.
"""

import ast
import logging
from common.logs.log import req_id_cv
from common.logs.logwriter import LogWriter

logger = logging.getLogger(__name__)


class NoDocumentsFoundException(Exception):
    pass


class MapQuestionToSchemaException(Exception):
    pass


class InvalidFunctionCallException(Exception):
    pass


class NoRegisteredFunctionsException(Exception):
    """The embedding store has no pyTigerGraph functions registered, so no
    generated function call can pass validation."""


def validate_schema(conn, v_types, e_types, v_attrs, e_attrs):
    LogWriter.info(f"request_id={req_id_cv.get()} ENTRY validate_schema()")
    if v_types:
        vertices = conn.getVertexTypes()
        for v in v_types:
            logger.debug(
                f"request_id={req_id_cv.get()} validate_schema() validating vertex_type={v}"
            )
            if v in vertices:
                if v_attrs:
                    attrs = [x["AttributeName"] for x in conn.getVertexType(v)["Attributes"]]
                    for attr in v_attrs.get(v, []):
                        if attr not in attrs and attr != "":
                            if attr is None:
                                attr = "None"
                            raise MapQuestionToSchemaException(
                                f"{attr} is not found for {v} in the data schema. Run MapQuestionToSchema to validate schema."
                            )
            else:
                if v is None:
                    v = "None"
                raise MapQuestionToSchemaException(
                    f"{v} is not found in the data schema. Run MapQuestionToSchema to validate schema."
                )

    if e_types:
        edges = conn.getEdgeTypes()
        for e in e_types:
            logger.debug(
                f"request_id={req_id_cv.get()} validate_schema() validating edge_type={e}"
            )
            if e in edges:
                if e_attrs:
                    attrs = [x["AttributeName"] for x in conn.getEdgeType(e)["Attributes"]]
                    for attr in e_attrs.get(e, []):
                        if attr not in attrs and attr != "":
                            if attr is None:
                                attr = "None"
                            raise MapQuestionToSchemaException(
                                f"{attr} is not found for {e} in the data schema. Run MapQuestionToSchema to validate schema."
                            )
            else:
                if e is None:
                    e = "None"
                raise MapQuestionToSchemaException(
                    f"{e} is not found in the data schema. Run MapQuestionToSchema to validate schema."
                )
    LogWriter.info(f"request_id={req_id_cv.get()} EXIT validate_schema()")
    return True


_FEATURIZER = ("gds", "featurizer", "runAlgorithm")


def parse_function_call(call: str) -> tuple[tuple[str, ...], list, dict]:
    """The function path, arguments and keyword arguments of one connection
    call, such as ``getVertexCount("Person")``.

    The call comes from a model, so it is parsed, never run as code. Only a
    single call to a public connection function, or
    ``gds.featurizer().runAlgorithm``, with literal arguments is accepted.
    Raises InvalidFunctionCallException otherwise.
    """
    text = call.strip()
    if text.startswith("conn."):
        text = text[len("conn."):]
    try:
        node = ast.parse(text, mode="eval").body
    except SyntaxError:
        raise InvalidFunctionCallException(call + " is not a function call.")
    if not isinstance(node, ast.Call):
        raise InvalidFunctionCallException(call + " is not a function call.")
    func = node.func
    if isinstance(func, ast.Name):
        path = (func.id,)
    elif (isinstance(func, ast.Attribute) and isinstance(func.value, ast.Call)
          and not func.value.args and not func.value.keywords
          and isinstance(func.value.func, ast.Attribute)
          and isinstance(func.value.func.value, ast.Name)):
        path = (func.value.func.value.id, func.value.func.attr, func.attr)
    else:
        path = ()
    if not path or (path != _FEATURIZER and (len(path) != 1 or path[0].startswith("_"))):
        raise InvalidFunctionCallException(call + " is not an acceptable function.")
    try:
        args = [ast.literal_eval(a) for a in node.args]
        kwargs = {}
        for kw in node.keywords:
            if kw.arg is None:
                raise ValueError("** arguments")
            kwargs[kw.arg] = ast.literal_eval(kw.value)
    except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
        raise InvalidFunctionCallException(
            call + " has an argument that is not a literal value.")
    return path, args, kwargs


def run_function_call(conn, call: str):
    """Run a call that validate_function_call accepted, on ``conn``."""
    path, args, kwargs = parse_function_call(call)
    if path == _FEATURIZER:
        return conn.gds.featurizer().runAlgorithm(*args, **kwargs)
    return getattr(conn, path[0])(*args, **kwargs)


def validate_function_call(conn, generated_call: str, valid_functions: list) -> str:
    # handle installed queries
    LogWriter.info(f"request_id={req_id_cv.get()} ENTRY validate_function_call()")
    generated_call = generated_call.strip().strip("\n").strip("\t")
    if generated_call.startswith("conn."):
        generated_call = generated_call[len("conn."):]
    path, call_args, call_kwargs = parse_function_call(generated_call)
    # LogWriter.info(f"generated_call: {generated_call}")
    # LogWriter.info(f"valid_headers: {valid_headers}")
    endpoints = conn.getEndpoints(dynamic=True)  # installed queries in database
    installed_queries = [q.split("/")[-1] for q in endpoints if f"/{conn.graphname}/" in q]

    if path == ("runInstalledQuery",):
        LogWriter.info(f"request_id={req_id_cv.get()} validate_function_call() validating custom query")
        logger.debug_pii(f"request_id={req_id_cv.get()} validate_function_call() validating custom query {generated_call}")
        query_name = call_args[0] if call_args else call_kwargs.get("queryName", "")
        logger.debug(
            f"request_id={req_id_cv.get()} validate_function_call() validating query_name={query_name}"
        )
        logger.debug_pii(
            f"request_id={req_id_cv.get()} validate_function_call() validating query_call={generated_call}"
        )
        if query_name in valid_functions and query_name in installed_queries:
            LogWriter.info(
                f"request_id={req_id_cv.get()} EXIT validate_function_call()"
            )
            return generated_call
        elif query_name not in installed_queries:
            raise InvalidFunctionCallException(
                generated_call
                + " is not an installed function. Please select from the installed queries or install the query in the database."
            )
        else:
            raise InvalidFunctionCallException(
                generated_call
                + " is not an acceptable function. Please select from the retrieved functions."
            )
    elif path == _FEATURIZER:
        LogWriter.info(f"request_id={req_id_cv.get()} validate_function_call() validating featurizer")
        logger.debug(
            f"request_id={req_id_cv.get()} validate_function_call() validating function_call={generated_call}"
        )
        LogWriter.info(
            f"request_id={req_id_cv.get()} EXIT validate_function_call()"
        )
        return generated_call
    else:  # handle pyTG functions
        LogWriter.info(f"request_id={req_id_cv.get()} validate_function_call() validating function_call")
        func_header = path[0]
        if (
            func_header in valid_functions
        ):  # could do more type parsing for args and things here, but will let it be for now.
            logger.debug(
                f"request_id={req_id_cv.get()} validate_function_call() validating function_header={func_header}"
            )
            logger.debug_pii(
                f"request_id={req_id_cv.get()} validate_function_call() validating function_call={generated_call}"
            )
            LogWriter.info(
                f"request_id={req_id_cv.get()} EXIT validate_function_call()"
            )
            return generated_call
        else:
            raise InvalidFunctionCallException(
                generated_call
                + " is not an acceptable function. Please select from the retrieved functions."
            )
