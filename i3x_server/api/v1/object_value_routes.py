"""Value endpoints: related objects, last-known values, history queries, and the write and history
update paths. Bulk endpoints own the per-item diagnostics and status classification the
application service does not implement."""

from __future__ import annotations

import logging
from time import perf_counter

from asyncua.ua.status_codes import StatusCodes
from asyncua.ua.uaerrors import UaStatusCodeError
from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse

from i3x_server.api.v1.common_helpers import (
    _audit_principal,
    _good_no_data_vqt,
    _not_implemented,
    _raise_opcua_error,
    _resolve_model_nodes,
)
from i3x_server.api.v1.contracts import (
    VQT,
    BulkResponse,
    BulkResultItem,
    CurrentValueResult,
    GetObjectHistoryRequest,
    GetObjectValueRequest,
    GetRelatedObjectsRequest,
    HistoricalValueResult,
    HistoryWriteUnavailableResponse,
    HttpErrorResponse,
    RelatedObjectResult,
    ResponseDetail,
    UpdateObjectHistoryRequest,
    UpdateObjectValuesRequest,
    _bulk_response,
    _bulk_result_error,
    _bulk_result_success,
    _status_title,
)
from i3x_server.api.v1.object_helpers import (
    _build_related_objects_for_node,
    _composition_children_for_node,
    _find_model_node,
)
from i3x_server.api.v1.object_value_helpers import (
    TOTAL_BASE64_LIMIT_MESSAGE,
    _build_historical_value_result,
    _bytestring_payload_decoded_size,
    _classify_write_error,
    _collect_history_lookup_and_node_ids,
    _collect_value_component_nodes,
    _composition_traversal_limits,
    _is_opcua_bytestring_type,
    _parse_history_time_range,
    _vqt_from_data_value,
    _write_object_values_bulk,
)
from i3x_server.api.v1.objecttype_helpers import _get_object_endpoint_context
from i3x_server.api.v1.write_validation import WriteValidationError, WriteValueValidator
from i3x_server.application.dependencies import get_opcua_client, get_or_build_model
from i3x_server.application.ports.opcua import DataValueDTO, OpcUaClientProtocol
from i3x_server.config.settings import base64_total_decode_limit_bytes, writes_enabled
from i3x_server.logging_format import log_upstream_failure
from i3x_server.schemas.i3x import ModelNode
from i3x_server.schemas.state import BuildResult

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/v1")

_COMPOSITION_TRUNCATION_DETAIL = (
    "Server-imposed composition limits truncated the requested tree; issue follow-up requests "
    "targeting the remaining elementIds to fetch the composition data that was not returned."
)


def _composition_truncation_detail(response: Response) -> ResponseDetail:
    """Mark a partial composition result (spec IMPLEMENTATION_GUIDE.md:1113-1119).

    The status is set on the injected ``Response`` so the declared ``response_model`` is still
    validated, and the top-level ``responseDetail`` explains the limit (required by the conformance
    suite, ``i3X/conformance-tests/lib/tests/query.js:156-158``).
    """
    response.status_code = 206
    return ResponseDetail(title=_status_title(206), status=206, detail=_COMPOSITION_TRUNCATION_DETAIL)


@router.post(
    "/objects/related",
    tags=["Exploratory"],
    response_model=BulkResponse[list[RelatedObjectResult]],
    responses={502: {"model": HttpErrorResponse, "description": "Failed to read upstream OPC UA namespace metadata."}},
    summary="Query related objects",
    description=(
        "Return all objects related to the requested elements across all relationship planes: "
        "native hierarchy (`HasChildren`, `HasParent`), native composition (`HasComponent`, `ComponentOf`), "
        "and original OPC UA graph references. Set `relationshipPlane` to select one projection. "
        "Use `relationshipType` to filter results to a specific named relationship. "
        "Set `includeUnresolved` to opt into raw OPC UA edges without an in-scope object or registered namespace. "
        "Failing items include an item-level `responseDetail` alongside `error`."
    ),
)
async def query_related_objects_v1(
    request: Request,
    body: GetRelatedObjectsRequest,
    model: BuildResult = Depends(get_or_build_model),
    opcua_client: OpcUaClientProtocol = Depends(get_opcua_client),
) -> BulkResponse[list[RelatedObjectResult]]:
    (
        namespace_infos,
        object_type_element_ids_by_node_id,
        object_type_element_ids_by_source_type,
    ) = await _get_object_endpoint_context(request, model, opcua_client)

    results: list[BulkResultItem[list[RelatedObjectResult]]] = []
    for element_id, node in _resolve_model_nodes(model, body.elementIds):
        if node is None:
            results.append(_bulk_result_error(element_id, "Object not found"))
            continue
        related = _build_related_objects_for_node(
            model,
            node,
            body.relationshipType,
            body.includeMetadata,
            namespace_infos,
            object_type_element_ids_by_node_id,
            object_type_element_ids_by_source_type,
            body.relationshipPlane,
            body.includeUnresolved,
        )
        results.append(_bulk_result_success(element_id, related))
    return _bulk_response(results)


@router.post(
    "/objects/value",
    tags=["Query"],
    response_model=BulkResponse[CurrentValueResult],
    responses={
        502: {"model": HttpErrorResponse, "description": "Upstream OPC UA value read failed."},
        200: {
            "content": {
                "application/json": {
                    "examples": {
                        "mixedResults": {
                            "summary": "A successful read and an unknown element (HTTP 200)",
                            "value": {
                                "success": False,
                                "results": [
                                    {
                                        "success": True,
                                        "elementId": "property-0123456789abcdef",
                                        "result": {
                                            "isComposition": False,
                                            "value": 23.5,
                                            "quality": "Good",
                                            "timestamp": "2026-10-14T06:00:00Z",
                                        },
                                    },
                                    {
                                        "success": False,
                                        "elementId": "unknown",
                                        "error": {
                                            "code": 404,
                                            "message": "Object not found",
                                        },
                                        "responseDetail": {
                                            "title": "Not Found",
                                            "status": 404,
                                            "detail": "Object not found",
                                        },
                                    },
                                ],
                            },
                        },
                    }
                }
            }
        },
        206: {
            "model": BulkResponse[CurrentValueResult],
            "description": (
                "Server composition limits truncated the requested tree. The body carries what could "
                "be fetched and the top-level `responseDetail` explains the imposed limit."
            ),
            "content": {
                "application/json": {
                    "examples": {
                        "partialComposition": {
                            "summary": "Server depth or node cap reached (HTTP 206)",
                            "value": {
                                "success": True,
                                "results": [
                                    {
                                        "success": True,
                                        "elementId": "machine-001",
                                        "result": {
                                            "isComposition": True,
                                            "value": 23.5,
                                            "quality": "Good",
                                            "timestamp": "2026-10-14T06:00:00Z",
                                            "components": {
                                                "spindle-001-rpm": {
                                                    "value": 12000,
                                                    "quality": "Good",
                                                    "timestamp": "2026-10-14T06:00:00Z",
                                                }
                                            },
                                        },
                                    },
                                ],
                                "responseDetail": {
                                    "title": "Partial Content",
                                    "status": 206,
                                    "detail": _COMPOSITION_TRUNCATION_DETAIL,
                                },
                            },
                        },
                    }
                }
            },
        },
    },
    summary="Query last known values",
    description=(
        "Return the last known value, quality, and timestamp for one or more objects. "
        "Quality and timestamp are sourced directly from the OPC UA server; quality values are "
        "`Good`, `Uncertain`, or `Bad`. "
        "A null value with `Good` or `Uncertain` quality is normalized to `GoodNoData`. "
        "When `maxDepth > 1`, component values are recursed using the **composition** adjacency only; "
        "hierarchy-only children are never included. "
        "Server-imposed composition limits (`I3X_COMPOSITION_MAX_DEPTH`, `I3X_COMPOSITION_MAX_NODES`) "
        "truncate deep trees and are reported as HTTP 206 with a top-level `responseDetail`. "
        "Failing items include an item-level `responseDetail` alongside `error`."
    ),
)
async def query_last_known_values_v1(
    body: GetObjectValueRequest,
    response: Response,
    model: BuildResult = Depends(get_or_build_model),
    opcua_client: OpcUaClientProtocol = Depends(get_opcua_client),
) -> BulkResponse[CurrentValueResult]:
    resolved_nodes = _resolve_model_nodes(model, body.elementIds)
    max_levels, max_nodes = _composition_traversal_limits()
    node_ids: list[str] = []
    component_nodes_by_element_id: dict[str, list[ModelNode]] = {}
    requested_depth = body.maxDepth
    truncated = False
    collected = 0
    for element_id, node in resolved_nodes:
        if node is None:
            continue
        if node.kind == "property":
            node_ids.append(node.source_node_id)
            collected += 1
        budget = None if max_nodes is None else max(0, max_nodes - collected)
        component_nodes, element_truncated = _collect_value_component_nodes(
            model, node, requested_depth, max_levels=max_levels, max_nodes=budget
        )
        truncated = truncated or element_truncated
        collected += len(component_nodes)
        component_nodes_by_element_id[element_id] = component_nodes
        node_ids.extend(item.source_node_id for item in component_nodes)

    values_by_node_id: dict[str, DataValueDTO] = {}
    if node_ids:
        # The same node can appear twice (repeated elementId, or a property that is also a
        # composition child of another requested element). Reading it twice doubles upstream
        # traffic for one shared value; history dedups the same way.
        unique_node_ids = list(dict.fromkeys(node_ids))
        try:
            raw_data_values = await opcua_client.read_data_values(unique_node_ids)
            if len(raw_data_values) != len(unique_node_ids):
                raise RuntimeError(
                    f"OPC UA read returned {len(raw_data_values)} values for {len(unique_node_ids)} requested nodes"
                )
            values_by_node_id = dict(zip(unique_node_ids, raw_data_values, strict=True))
        except Exception as exc:
            _raise_opcua_error("read values", exc)

    results: list[BulkResultItem[CurrentValueResult]] = []
    for element_id, node in resolved_nodes:
        if node is None:
            results.append(_bulk_result_error(element_id, f"Element not found: {element_id}"))
            continue

        root_vqt = (
            _vqt_from_data_value(values_by_node_id[node.source_node_id])
            if node.source_node_id in values_by_node_id
            else _good_no_data_vqt()
        )
        component_nodes = component_nodes_by_element_id.get(element_id, [])
        components: dict[str, VQT] = {}
        for component_node in component_nodes:
            comp_dv = values_by_node_id.get(component_node.source_node_id)
            components[component_node.id] = (
                _vqt_from_data_value(comp_dv) if comp_dv is not None else _good_no_data_vqt()
            )

        result = CurrentValueResult(
            isComposition=bool(_composition_children_for_node(model, node)),
            value=root_vqt.value,
            quality=root_vqt.quality,
            timestamp=root_vqt.timestamp,
            components=components or None,
        )
        results.append(_bulk_result_success(element_id, result))

    detail = _composition_truncation_detail(response) if truncated else None
    return _bulk_response(results, response_detail=detail)


@router.post(
    "/objects/history",
    tags=["Query"],
    response_model=BulkResponse[HistoricalValueResult],
    responses={
        502: {"model": HttpErrorResponse, "description": "Upstream OPC UA history read failed."},
        206: {
            "model": BulkResponse[HistoricalValueResult],
            "description": (
                "Server composition limits truncated the requested tree. The body carries what could "
                "be fetched and the top-level `responseDetail` explains the imposed limit."
            ),
        },
    },
    summary="Query historical values",
    description=(
        "Return historical values for one or more objects within the specified time range. "
        "Values are ordered by source timestamp ascending. "
        "Component recursion follows the **composition** adjacency only; hierarchy-only children are excluded. "
        "A range without stored samples is answered with a single `GoodNoData` record, not an error. "
        "Server-imposed composition limits (`I3X_COMPOSITION_MAX_DEPTH`, `I3X_COMPOSITION_MAX_NODES`) "
        "truncate deep trees and are reported as HTTP 206 with a top-level `responseDetail`. "
        "Failing items include an item-level `responseDetail` alongside `error`."
    ),
)
async def query_historical_values_v1(
    body: GetObjectHistoryRequest,
    response: Response,
    model: BuildResult = Depends(get_or_build_model),
    opcua_client: OpcUaClientProtocol = Depends(get_opcua_client),
) -> BulkResponse[HistoricalValueResult]:
    started = perf_counter()
    resolved_nodes = _resolve_model_nodes(model, body.elementIds)
    start_time, end_time = _parse_history_time_range(body)
    max_depth = body.maxDepth
    max_levels, max_nodes = _composition_traversal_limits()

    lookup, node_ids, truncated = _collect_history_lookup_and_node_ids(
        model, resolved_nodes, max_depth, max_levels=max_levels, max_nodes=max_nodes
    )

    values_by_node_id: dict[str, list[DataValueDTO]] = {}
    unique_node_ids: list[str] = []
    if node_ids:
        unique_node_ids = list(dict.fromkeys(node_ids))
        try:
            values_by_node_id = await opcua_client.read_history_values(
                node_ids=unique_node_ids,
                start_time=start_time,
                end_time=end_time,
            )
        except Exception as exc:
            _raise_opcua_error("read historical values", exc)

    lookup_by_element_id = {
        element_id: (node, root_source_nodes, component_nodes)
        for element_id, node, root_source_nodes, component_nodes in lookup
    }

    results: list[BulkResultItem[HistoricalValueResult]] = []
    for element_id in body.elementIds:
        match = lookup_by_element_id.get(element_id)
        if match is None:
            results.append(_bulk_result_error(element_id, "Object not found"))
            continue

        node, root_source_nodes, component_nodes = match
        # A missing history is a platform condition, not an API error: the endpoint is a MUST and
        # answers the requested range with GoodNoData (spec :1294). Only unknown elementIds fail.
        result = _build_historical_value_result(
            model, node, root_source_nodes, component_nodes, values_by_node_id, end_time
        )
        results.append(_bulk_result_success(element_id, result))

    logger.info(
        "OPC UA history query finished requested_elements=%d resolved_nodes=%d values=%d success_items=%d "
        "error_items=%d duration_s=%.3f",
        len(body.elementIds),
        len(unique_node_ids),
        sum(len(item) for item in values_by_node_id.values()),
        sum(1 for item in results if item.success),
        sum(1 for item in results if not item.success),
        perf_counter() - started,
    )

    detail = _composition_truncation_detail(response) if truncated else None
    return _bulk_response(results, response_detail=detail)


@router.put(
    "/objects/value",
    tags=["Update"],
    response_model=BulkResponse[None],
    responses={501: {"model": HttpErrorResponse, "description": "Current value writes are disabled."}},
    summary="Update current values",
    description=(
        "Write current values for one or more objects using a bulk request. "
        "Each item returns success or an item-level error, preserving request order."
    ),
)
async def update_object_values_v1(
    request: Request,
    body: UpdateObjectValuesRequest,
    model: BuildResult = Depends(get_or_build_model),
    opcua_client: OpcUaClientProtocol = Depends(get_opcua_client),
) -> BulkResponse[None]:
    if not writes_enabled():
        _not_implemented("Current value updates")

    results: list[BulkResultItem[None]] = []
    schema_validator = WriteValueValidator(request, model, opcua_client)
    for element_id, ok, status_code, message in await _write_object_values_bulk(
        model=model,
        opcua_client=opcua_client,
        updates=body.updates,
        schema_validator=schema_validator,
    ):
        if ok:
            results.append(_bulk_result_success(element_id, None))
        else:
            results.append(_bulk_result_error(element_id, message, code=status_code))

    return _bulk_response(results)


@router.put(
    "/objects/history",
    tags=["Update"],
    response_model=BulkResponse[None],
    responses={
        501: {
            "model": HttpErrorResponse | HistoryWriteUnavailableResponse,
            "description": "Writes disabled (error envelope), or upstream HistoryUpdate unsupported "
            "(bulk results with responseDetail).",
        }
    },
    summary="Update historical values",
    description=(
        "Insert or replace historical records by source timestamp for Variable-backed property elements. "
        "Requires I3X_ENABLE_WRITES and HistoryWrite permission on the OPC UA server. "
        "Each item requires a complete VQT; current values are not changed. "
        "Results preserve request order, including repeated element IDs. Mutations are not automatically retried."
    ),
)
async def update_historical_values_v1(
    request: Request,
    body: UpdateObjectHistoryRequest,
    model: BuildResult = Depends(get_or_build_model),
    opcua_client: OpcUaClientProtocol = Depends(get_opcua_client),
) -> BulkResponse[None] | JSONResponse:
    if not writes_enabled():
        _not_implemented("Historical value updates")

    results: list[BulkResultItem[None]] = []
    schema_validator = WriteValueValidator(request, model, opcua_client)
    service_unsupported = opcua_client.history_update_supported() is False
    # ``x-principal`` is only honored when explicitly trusted (I3X_TRUST_PRINCIPAL_HEADER);
    # otherwise a caller could forge the audit identity of a historical write.
    principal = _audit_principal(request)
    total_decoded_bytes = 0
    total_decode_limit = base64_total_decode_limit_bytes()
    for update in body.updates:
        node = _find_model_node(model, update.elementId)
        status_code, message = 200, "ok"
        history_update_attempted = False
        if node is None:
            status_code, message = 404, f"Element not found: {update.elementId}"
        elif node.kind != "property":
            status_code, message = 400, "Historical writes require a Variable-backed property element"
        else:
            try:
                await schema_validator.validate(node, update.value.value)
                if service_unsupported:
                    status_code, message = 501, "OPC UA HistoryUpdate service is unavailable"
                else:
                    writable, user_writable = await opcua_client.read_history_write_access(node.source_node_id)
                    if not writable or not user_writable:
                        status_code, message = 403, "Target does not permit historical writes"
                    else:
                        decoded_size = 0
                        if _is_opcua_bytestring_type(node.type):
                            decoded_size = _bytestring_payload_decoded_size(update.value.value)
                        if total_decoded_bytes + decoded_size > total_decode_limit:
                            status_code, message = 413, TOTAL_BASE64_LIMIT_MESSAGE
                        else:
                            total_decoded_bytes += decoded_size
                            history_update_attempted = True
                            await opcua_client.write_history_value(
                                node.source_node_id,
                                update.value.value,
                                update.value.quality,
                                update.value.timestamp,
                            )
            except WriteValidationError as exc:
                status_code, message = exc.status_code, str(exc)
            except ValueError as exc:
                status_code, message = 400, str(exc)
            except UaStatusCodeError as exc:
                if exc.code in {
                    StatusCodes.BadHistoryOperationUnsupported,
                    StatusCodes.BadNotImplemented,
                } or (exc.code == StatusCodes.BadServiceUnsupported and history_update_attempted):
                    if exc.code == StatusCodes.BadServiceUnsupported:
                        service_unsupported = True
                    status_code, message = 501, "OPC UA historical writes unsupported"
                elif exc.code == StatusCodes.BadNodeIdUnknown:
                    status_code, message = 404, "OPC UA historical write target node not found"
                elif exc.code in {
                    StatusCodes.BadHistoryOperationInvalid,
                    StatusCodes.BadInvalidArgument,
                    StatusCodes.BadTimestampNotSupported,
                }:
                    status_code, message = 400, "OPC UA historical write rejected by the server"
                else:
                    status_code, message = _classify_write_error(exc)
                # The status code is the diagnostic; upstream wording is not exposed.
                log_upstream_failure("OpcUaHistoryWriteError", message, exc)
            except Exception as exc:
                status_code, message = _classify_write_error(exc)
                log_upstream_failure("OpcUaHistoryWriteError", message, exc)
        logger.log(
            logging.INFO if status_code == 200 else logging.WARNING,
            "History write audit principal=%s element_id=%s node_id=%s timestamp=%s decision=%s detail=%s",
            principal,
            update.elementId,
            node.source_node_id if node is not None else None,
            update.value.timestamp.isoformat(),
            "allow" if status_code == 200 else "deny",
            message,
        )
        results.append(
            _bulk_result_success(update.elementId, None)
            if status_code == 200
            else _bulk_result_error(update.elementId, message, code=status_code)
        )
    response = _bulk_response(results)
    if service_unsupported and not any(item.success for item in results):
        return JSONResponse(
            status_code=501,
            content={
                **response.model_dump(),
                "responseDetail": {
                    "title": "Not Implemented",
                    "status": 501,
                    "detail": "The upstream OPC UA server does not support the HistoryUpdate service",
                },
            },
        )
    return response
