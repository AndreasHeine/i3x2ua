"""asyncua adapter for the gateway's internal model-change event subscription."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from asyncua import ua
from asyncua.ua.attribute_ids import AttributeIds
from asyncua.ua.object_ids import ObjectIds

from i3x_server.domain.ports.opcua import OpcUaSubscriptionHandle

if TYPE_CHECKING:
    from i3x_server.infrastructure.opcua.client import OpcUaClient


class _ModelEventHandler:
    def __init__(self, notify: Callable[[], Awaitable[None]]) -> None:
        self._notify = notify

    async def event_notification(self, event: Any) -> None:
        # The server-side filter selects relevant types, including subtypes. An overflow or
        # malformed event is also a reason to reconcile; no payload is required for a rebuild.
        await self._notify()

    async def status_change_notification(self, status: Any) -> None:
        # A subscription status change can indicate that events were missed.
        await self._notify()


def _event_filter() -> ua.EventFilter:
    select = []
    for name in ("EventType", "SourceNode"):
        select.append(
            ua.SimpleAttributeOperand(
                TypeDefinitionId=ua.NodeId(ua.Int32(ObjectIds.BaseEventType)),
                BrowsePath=[ua.QualifiedName(name, 0)],
                AttributeId=AttributeIds.Value,
            )
        )
    # The additional General clause is redundant on compliant servers, but supports
    # servers whose OfType implementation mistakenly matches only the exact type.
    elements = [
        ua.ContentFilterElement(
            FilterOperator=ua.FilterOperator.Or,
            FilterOperands=[ua.ElementOperand(Index=1), ua.ElementOperand(Index=2)],
        ),
        ua.ContentFilterElement(
            FilterOperator=ua.FilterOperator.Or,
            FilterOperands=[ua.ElementOperand(Index=3), ua.ElementOperand(Index=4)],
        ),
    ]
    for event_type in (
        ObjectIds.BaseModelChangeEventType,
        ObjectIds.GeneralModelChangeEventType,
        ObjectIds.SemanticChangeEventType,
    ):
        elements.append(
            ua.ContentFilterElement(
                FilterOperator=ua.FilterOperator.OfType,
                FilterOperands=[
                    ua.LiteralOperand(Value=ua.Variant(ua.NodeId(ua.Int32(event_type)), ua.VariantType.NodeId))
                ],
            )
        )
    return ua.EventFilter(SelectClauses=select, WhereClause=ua.ContentFilter(Elements=elements))


async def create_model_change_subscription(
    client: OpcUaClient, notify: Callable[[], Awaitable[None]]
) -> OpcUaSubscriptionHandle:
    subscription = await client.raw_client.create_subscription(1000, _ModelEventHandler(notify))
    try:
        await subscription.subscribe_events(sourcenode=ObjectIds.Server, evfilter=_event_filter(), queuesize=100)
    except BaseException:
        with suppress(Exception):
            await subscription.delete()
        raise
    return subscription


def model_change_subscription_alive(subscription: OpcUaSubscriptionHandle) -> bool:
    if getattr(subscription, "is_deleted", False) or getattr(subscription, "subscription_id", None) is None:
        return False
    for item in getattr(subscription, "_monitored_items", {}).values():
        node = getattr(item, "node", None)
        if (
            node is not None
            and node.nodeid == ua.NodeId(ua.Int32(ObjectIds.Server))
            and isinstance(getattr(item, "mfilter", None), ua.EventFilter)
            and isinstance(getattr(item, "server_handle", None), int)
        ):
            return True
    return False
