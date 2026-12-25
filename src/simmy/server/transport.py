"""Zero-copy in-process WebSocket-compatible transport.

Eliminates desktop self-loopback TCP/WebSocket overhead while keeping
`Hub.websocket(ws)` and `Session` unchanged and preserving wire-level
protocol parity.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field

from websockets.exceptions import ConnectionClosedOK


class _CloseSentinel:
    """Internal queue sentinel signalling transport closure."""


_CLOSE_SENTINEL = _CloseSentinel()


@dataclass
class _RequestMeta:
    """Minimal request metadata matching `websockets`'s `ws.request` attribute."""

    path: str = "/v1/session"
    headers: dict[str, str] = field(default_factory=dict)


class _SharedTransportState:
    """Closure state shared between the two endpoints of an in-process pair."""

    __slots__ = ("closed", "close_code", "close_reason", "closed_event")

    def __init__(self) -> None:
        self.closed: bool = False
        self.close_code: int = 1000
        self.close_reason: str = ""
        self.closed_event: asyncio.Event = asyncio.Event()


class InProcessEndpoint:
    """One side of a zero-copy in-process pair duck-typing a `websockets` connection."""

    def __init__(
        self,
        *,
        path: str,
        in_queue: asyncio.Queue[str | bytes | _CloseSentinel],
        state: _SharedTransportState,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.request = _RequestMeta(path=path, headers=dict(headers) if headers else {})
        self._in_q: asyncio.Queue[str | bytes | _CloseSentinel] = in_queue
        self._peer: InProcessEndpoint | None = None
        self._state: _SharedTransportState = state
        self._sent_text: int = 0
        self._sent_binary: int = 0
        self._recv_text: int = 0
        self._recv_binary: int = 0

    def _bind_peer(self, peer: InProcessEndpoint) -> None:
        self._peer = peer

    @property
    def closed(self) -> bool:
        return self._state.closed

    @property
    def close_code(self) -> int | None:
        return self._state.close_code if self._state.closed else None

    @property
    def close_reason(self) -> str:
        return self._state.close_reason if self._state.closed else ""

    @property
    def stats(self) -> dict[str, int]:
        return {
            "sent_text": self._sent_text,
            "sent_binary": self._sent_binary,
            "recv_text": self._recv_text,
            "recv_binary": self._recv_binary,
        }

    async def send(self, message: str | bytes | bytearray | memoryview) -> None:
        """Enqueue `message` directly onto the peer queue without copying `str`/`bytes`."""
        payload: str | bytes
        if isinstance(message, (str, bytes)):
            payload = message
        elif isinstance(message, (bytearray, memoryview)):
            payload = bytes(message)
        else:
            raise TypeError(f"expected str, bytes, bytearray, or memoryview, got {type(message).__name__}")
        if self._state.closed or self._peer is None:
            raise ConnectionClosedOK(None, None)

        peer_q = self._peer._in_q
        try:
            peer_q.put_nowait(payload)
        except asyncio.QueueFull:
            put_task: asyncio.Task[None] = asyncio.create_task(peer_q.put(payload))
            closed_task: asyncio.Task[bool] = asyncio.create_task(self._state.closed_event.wait())
            try:
                done, pending = await asyncio.wait(
                    {put_task, closed_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
            except BaseException:
                put_task.cancel()
                closed_task.cancel()
                for t in (put_task, closed_task):
                    try:
                        await t
                    except BaseException:
                        pass
                raise
            for pending_task in pending:
                pending_task.cancel()
                try:
                    await pending_task
                except BaseException:
                    pass
            # If the item was already enqueued before concurrent close, succeed rather than
            # falsely raising ConnectionClosedOK for a delivered frame.
            if put_task.done() and not put_task.cancelled():
                put_task.result()
            else:
                raise ConnectionClosedOK(None, None) from None

        if isinstance(payload, str):
            self._sent_text += 1
        else:
            self._sent_binary += 1

    async def recv(self) -> str | bytes:
        """Receive the next message from this endpoint's queue without cancellation drops."""
        item: str | bytes | _CloseSentinel
        try:
            item = self._in_q.get_nowait()
        except asyncio.QueueEmpty:
            if self._state.closed:
                raise ConnectionClosedOK(None, None) from None
            item = await self._in_q.get()

        if isinstance(item, _CloseSentinel):
            # Keep the close sentinel available for any concurrent/subsequent recv() callers.
            try:
                self._in_q.put_nowait(_CLOSE_SENTINEL)
            except asyncio.QueueFull:
                pass
            raise ConnectionClosedOK(None, None)
        if isinstance(item, str):
            self._recv_text += 1
        else:
            self._recv_binary += 1
        return item

    def __aiter__(self) -> InProcessEndpoint:
        return self

    async def __anext__(self) -> str | bytes:
        try:
            return await self.recv()
        except ConnectionClosedOK:
            raise StopAsyncIteration from None

    async def close(self, code: int = 1000, reason: str = "") -> None:
        """Idempotently close both ends without deadlocking even when queues are full."""
        if self._state.closed:
            return
        self._state.closed = True
        self._state.close_code = int(code)
        self._state.close_reason = str(reason)
        self._state.closed_event.set()
        for q in (self._in_q, self._peer._in_q if self._peer is not None else None):
            if q is None:
                continue
            try:
                q.put_nowait(_CLOSE_SENTINEL)
            except asyncio.QueueFull:
                # Queue already holds unread frames; once drained, recv() observes
                # `self._state.closed` and raises ConnectionClosedOK cleanly.
                pass

    async def __aenter__(self) -> InProcessEndpoint:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()


class InProcessTransport:
    """Factory for connected zero-copy `(client_end, server_end)` endpoint pairs."""

    @classmethod
    def pair(
        cls,
        path: str = "/v1/session",
        *,
        maxsize: int = 256,
        headers: dict[str, str] | None = None,
    ) -> tuple[InProcessEndpoint, InProcessEndpoint]:
        """Create a paired `(client_end, server_end)` over bounded asyncio queues."""
        state = _SharedTransportState()
        client_in: asyncio.Queue[str | bytes | _CloseSentinel] = asyncio.Queue(maxsize=maxsize)
        server_in: asyncio.Queue[str | bytes | _CloseSentinel] = asyncio.Queue(maxsize=maxsize)
        client_end = InProcessEndpoint(path=path, in_queue=client_in, state=state, headers=headers)
        server_end = InProcessEndpoint(path=path, in_queue=server_in, state=state, headers=headers)
        client_end._bind_peer(server_end)
        server_end._bind_peer(client_end)
        return client_end, server_end
