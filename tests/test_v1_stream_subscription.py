from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator
from typing import cast

import pytest
from pydantic import ValidationError
from starlette.responses import StreamingResponse

from i3x_server.api.v1.contracts import StreamRequest
from i3x_server.api.v1.subscription_routes import stream_subscription_v1
from i3x_server.application.errors import ApplicationServiceError
from i3x_server.application.ports.subscription import SubscriptionServicePort
from i3x_server.application.services.subscription import SubscriptionAppService
from i3x_server.domain.ports.opcua import OpcUaNamespaceInfo, Quality
from i3x_server.infrastructure.subscriptions.state import SubscriptionSyncResult, SubscriptionUpdate
from i3x_server.schemas.state import BuildResult
from tests.opcua_fake import FakeOpcUaClient

# Namespace bodies the stream route resolves for subscription payloads.
_STREAM_NAMESPACE_INFOS = [
    OpcUaNamespaceInfo(uri="http://opcfoundation.org/UA/", display_name="UA"),
    OpcUaNamespaceInfo(uri="http://example.com/custom", display_name="Custom"),
]


class _FakeSubscriptionService:
    def __init__(self) -> None:
        self.activate_returns: list[int | None] = [1]
        self.sync_result: SubscriptionSyncResult | None = None
        self.active_sequence: list[bool] = [False]
        self.wait_returns: list[list[SubscriptionUpdate] | None] = []
        self.deactivated: list[tuple[str, int]] = []
        self.sync_acknowledgements: list[int | None] = []

    async def activate_stream(self, client_id: str | None, subscription_id: str) -> int | None:
        del client_id, subscription_id
        return self.activate_returns.pop(0) if self.activate_returns else None

    async def sync(
        self,
        client_id: str | None,
        subscription_id: str,
        acknowledge_sequence: int | None = None,
        allow_when_stream_active: bool = False,
    ) -> SubscriptionSyncResult | None:
        del client_id, subscription_id, allow_when_stream_active
        self.sync_acknowledgements.append(acknowledge_sequence)
        return self.sync_result

    async def is_stream_active(self, subscription_id: str, stream_generation: int) -> bool:
        del subscription_id, stream_generation
        return self.active_sequence.pop(0) if self.active_sequence else False

    async def wait_for_updates(
        self,
        client_id: str | None,
        subscription_id: str,
        after_sequence: int,
        timeout_seconds: float,
    ) -> list[SubscriptionUpdate] | None:
        del client_id, subscription_id, after_sequence, timeout_seconds
        return self.wait_returns.pop(0) if self.wait_returns else []

    async def deactivate_stream(self, subscription_id: str, stream_generation: int) -> None:
        self.deactivated.append((subscription_id, stream_generation))


class _ClosingSubscriptionService(_FakeSubscriptionService):
    def __init__(self) -> None:
        super().__init__()
        self.active_generation = 0
        self.release_event = asyncio.Event()

    async def activate_stream(self, client_id: str | None, subscription_id: str) -> int | None:
        del client_id, subscription_id
        self.active_generation += 1
        if self.active_generation > 1:
            self.release_event.set()
        return self.active_generation

    async def is_stream_active(self, subscription_id: str, stream_generation: int) -> bool:
        del subscription_id
        return self.active_generation == stream_generation

    async def wait_for_updates(
        self,
        client_id: str | None,
        subscription_id: str,
        after_sequence: int,
        timeout_seconds: float,
    ) -> list[SubscriptionUpdate] | None:
        del client_id, subscription_id, after_sequence, timeout_seconds
        await self.release_event.wait()
        self.release_event.clear()
        return []


def _stream_app_service(fake_service: _FakeSubscriptionService) -> SubscriptionAppService:
    empty_model = BuildResult(
        nodes_by_id={},
        root_ids=[],
        children_by_id={},
        instances_by_type_id={},
        property_to_node={},
        action_to_method={},
    )
    return SubscriptionAppService(
        opcua_client=FakeOpcUaClient(namespace_infos=_STREAM_NAMESPACE_INFOS),
        model=empty_model,
        subscription_service=cast(SubscriptionServicePort, fake_service),
    )


@pytest.mark.asyncio
async def test_stream_subscription_raises_not_found_when_activation_fails() -> None:
    service = _FakeSubscriptionService()
    service.activate_returns = [None, None]
    service.sync_result = SubscriptionSyncResult(updates=[])
    body = StreamRequest(clientId="client-1", subscriptionId="sub-missing")

    with pytest.raises(ApplicationServiceError) as exc_info:
        await stream_subscription_v1(
            body,
            opcua_client=FakeOpcUaClient(namespace_infos=_STREAM_NAMESPACE_INFOS),
            subscription_app_service=_stream_app_service(service),
        )
    assert exc_info.value.status_code == 404


@pytest.mark.asyncio
async def test_stream_subscription_sends_initial_payload_then_close() -> None:
    service = _FakeSubscriptionService()
    service.activate_returns = [1]
    service.sync_result = SubscriptionSyncResult(
        updates=[
            SubscriptionUpdate(
                sequence_number=2,
                element_id="ns=1;i=42",
                node_id="ns=1;i=42",
                value={"k": "v"},
                quality=Quality.GOOD,
                timestamp="2026-01-01T00:00:00Z",
            )
        ]
    )
    service.active_sequence = [False]
    body = StreamRequest(clientId="client-1", subscriptionId="sub-1")

    response = await stream_subscription_v1(
        body,
        opcua_client=FakeOpcUaClient(namespace_infos=_STREAM_NAMESPACE_INFOS),
        subscription_app_service=_stream_app_service(service),
    )
    assert isinstance(response, StreamingResponse)

    chunks: list[str] = []
    async for chunk in response.body_iterator:
        chunks.append(str(chunk))

    data_chunks = [chunk for chunk in chunks if chunk.startswith("data: ")]
    assert data_chunks, "Expected at least one SSE data frame"
    assert all(chunk.endswith("\n\n") for chunk in data_chunks)
    assert all("\\n\\n" not in chunk for chunk in data_chunks)
    assert any(": connected" in chunk for chunk in chunks)
    assert any("data:" in chunk and "sequenceNumber" in chunk for chunk in chunks)
    assert any("event: close" in chunk for chunk in chunks)
    assert service.deactivated == [("sub-1", 1)]
    assert service.sync_acknowledgements == [None]


@pytest.mark.asyncio
async def test_stream_subscription_keepalive_and_update_flow() -> None:
    service = _FakeSubscriptionService()
    service.activate_returns = [7]
    service.sync_result = SubscriptionSyncResult(updates=[])
    service.active_sequence = [True, True, False]
    service.wait_returns = [
        [],
        [
            SubscriptionUpdate(
                sequence_number=5,
                element_id="ns=1;i=100",
                node_id="ns=1;i=100",
                value=123,
                quality=Quality.GOOD,
                timestamp="2026-01-01T00:01:00Z",
            )
        ],
    ]
    body = StreamRequest(clientId="client-1", subscriptionId="sub-2")

    response = await stream_subscription_v1(
        body,
        opcua_client=FakeOpcUaClient(namespace_infos=_STREAM_NAMESPACE_INFOS),
        subscription_app_service=_stream_app_service(service),
    )
    chunks: list[str] = []
    async for chunk in response.body_iterator:
        chunks.append(str(chunk))

    data_chunks = [chunk for chunk in chunks if chunk.startswith("data: ")]
    assert data_chunks, "Expected at least one SSE data frame"
    assert all(chunk.endswith("\n\n") for chunk in data_chunks)
    assert all("\\n\\n" not in chunk for chunk in data_chunks)
    assert any(": keepalive" in chunk for chunk in chunks)
    assert any("data:" in chunk and "nsu=http://example.com/custom;i=100" in chunk for chunk in chunks)
    assert any("event: close" in chunk for chunk in chunks)
    assert service.deactivated == [("sub-2", 7)]


@pytest.mark.asyncio
async def test_stream_subscription_second_stream_closes_existing_stream() -> None:
    service = _ClosingSubscriptionService()
    service.sync_result = SubscriptionSyncResult(updates=[])

    first_body = StreamRequest(clientId="client-1", subscriptionId="sub-1")
    first_response = await stream_subscription_v1(
        first_body,
        opcua_client=FakeOpcUaClient(namespace_infos=_STREAM_NAMESPACE_INFOS),
        subscription_app_service=_stream_app_service(service),
    )
    # The SSE body is an async generator, so its iterator really is closeable. Starlette types
    # ``body_iterator`` as a plain ``AsyncIterator``, hence the narrow cast that makes
    # ``aclose`` callable for both streams.
    first_iterator: AsyncGenerator[str | bytes, None] = cast(
        AsyncGenerator[str | bytes, None], first_response.body_iterator
    )
    assert await first_iterator.__anext__() == ": connected\n\n"

    second_body = StreamRequest(clientId="client-1", subscriptionId="sub-1")
    second_response = await stream_subscription_v1(
        second_body,
        opcua_client=FakeOpcUaClient(namespace_infos=_STREAM_NAMESPACE_INFOS),
        subscription_app_service=_stream_app_service(service),
    )
    second_iterator: AsyncGenerator[str | bytes, None] = cast(
        AsyncGenerator[str | bytes, None], second_response.body_iterator
    )
    assert await second_iterator.__anext__() == ": connected\n\n"

    assert await first_iterator.__anext__() == "event: close\ndata: {}\n\n"

    await first_iterator.aclose()
    await second_iterator.aclose()


@pytest.mark.asyncio
async def test_stream_subscription_raises_not_found_when_ack_sync_missing() -> None:
    service = _FakeSubscriptionService()
    service.activate_returns = [2]
    service.sync_result = None
    body = StreamRequest(clientId="client-1", subscriptionId="sub-3")

    with pytest.raises(ApplicationServiceError) as exc_info:
        await stream_subscription_v1(
            body,
            opcua_client=FakeOpcUaClient(namespace_infos=_STREAM_NAMESPACE_INFOS),
            subscription_app_service=_stream_app_service(service),
        )
    assert exc_info.value.status_code == 404


@pytest.mark.asyncio
async def test_stream_subscription_emits_dropped_event_for_sequence_gap() -> None:
    """Queue overflow gaps are surfaced as an additive named `event: dropped` frame."""
    service = _FakeSubscriptionService()
    service.activate_returns = [3]
    service.sync_result = SubscriptionSyncResult(updates=[])
    service.active_sequence = [True, True, False]
    service.wait_returns = [
        [
            SubscriptionUpdate(
                sequence_number=1,
                element_id="ns=1;i=100",
                node_id="ns=1;i=100",
                value=1,
                quality=Quality.GOOD,
                timestamp="2026-01-01T00:01:00Z",
            )
        ],
        [
            SubscriptionUpdate(
                sequence_number=4,
                element_id="ns=1;i=100",
                node_id="ns=1;i=100",
                value=2,
                quality=Quality.GOOD,
                timestamp="2026-01-01T00:02:00Z",
            )
        ],
    ]
    body = StreamRequest(clientId="client-1", subscriptionId="sub-4")

    response = await stream_subscription_v1(
        body,
        opcua_client=FakeOpcUaClient(namespace_infos=_STREAM_NAMESPACE_INFOS),
        subscription_app_service=_stream_app_service(service),
    )
    chunks = [str(chunk) async for chunk in response.body_iterator]

    dropped_chunks = [chunk for chunk in chunks if chunk.startswith("event: dropped")]
    assert len(dropped_chunks) == 1
    payload = json.loads(dropped_chunks[0].split("data: ", 1)[1])
    assert payload == {"droppedFromSequence": 2, "droppedToSequence": 3}
    assert any("event: close" in chunk for chunk in chunks)


def test_stream_request_does_not_accept_acknowledgement_fields() -> None:
    with pytest.raises(ValidationError):
        StreamRequest.model_validate(
            {
                "clientId": "client-1",
                "subscriptionId": "sub-1",
                "acknowledgeSequence": 1,
            }
        )
