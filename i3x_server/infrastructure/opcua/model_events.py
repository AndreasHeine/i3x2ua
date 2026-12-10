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
    def __init__(
        self,
        notify: Callable[[], Awaitable[None]],
        subscription_lost: Callable[[], Awaitable[None]],
    ) -> None:
        self._notify = notify
        self._subscription_lost = subscription_lost

    async def event_notification(self, event: Any) -> None:
        # The server-side filter selects relevant types, including subtypes. An overflow or
        # malformed event is also a reason to reconcile; no payload is required for a rebuild.
        await self._notify()

    async def status_change_notification(self, status: Any) -> None:
        # A bad subscription status means the local asyncua object may still look alive
        # even though the server stopped delivering events. Request explicit recreation.
        status_code = getattr(status, "Status", None)
        is_good = getattr(status_code, "is_good", None)
        if not callable(is_good) or not is_good():
            await self._subscription_lost()
        await self._notify()


def _event_filter() -> ua.EventFilter:
    # The handler treats every matching notification as an invalidation, so only
    # the mandatory EventType field is needed; minimizing clauses helps constrained servers.
    select = [
        ua.SimpleAttributeOperand(
            TypeDefinitionId=ua.NodeId(ua.Int32(ObjectIds.BaseEventType)),
            BrowsePath=[ua.QualifiedName("EventType", 0)],
            AttributeId=AttributeIds.Value,
        )
    ]
    # GeneralModelChangeEventType is a subtype of BaseModelChangeEventType, so the
    # standard OfType operator includes it and any vendor-defined subtypes. Keeping
    # the filter to three elements also accommodates servers with smaller where-clause
    # limits than the exact-type workaround this replaced.
    elements = [
        ua.ContentFilterElement(
            FilterOperator=ua.FilterOperator.Or,
            FilterOperands=[ua.ElementOperand(Index=1), ua.ElementOperand(Index=2)],
        )
    ]
    for event_type in (ObjectIds.BaseModelChangeEventType, ObjectIds.SemanticChangeEventType):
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
    client: OpcUaClient,
    notify: Callable[[], Awaitable[None]],
    subscription_lost: Callable[[], Awaitable[None]],
) -> OpcUaSubscriptionHandle:
    subscription = await client.raw_client.create_subscription(1000, _ModelEventHandler(notify, subscription_lost))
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
