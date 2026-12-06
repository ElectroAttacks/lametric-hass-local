"""Device clients that never issue GET requests during a local stream."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from aiohttp import hdrs
from homeassistant.exceptions import HomeAssistantError
from lametric import LaMetricDevice, LaMetricPrivateDevice, StreamState
from lametric.private_api import JSONValue


def require_idle(streaming: bool) -> None:
    """Reject uncached reads while frames are being streamed."""
    if streaming:
        raise HomeAssistantError(
            "Device data is not cached; stop the stream before fetching it"
        )


@dataclass
class StreamingDevice(LaMetricDevice):
    """Use cached stream metadata and block all other GET requests."""

    is_streaming: Callable[[], bool] = lambda: False
    cached_stream_state: StreamState | None = None

    async def _request(self, uri: str, method: str, data: dict[str, Any] | None) -> Any:
        if method == hdrs.METH_GET:
            require_idle(self.is_streaming())
        return await super()._request(uri, method, data)

    @property
    async def stream_state(self) -> StreamState:
        """Serve the metadata fetched before start, including the library's read."""
        if self.is_streaming():
            if self.cached_stream_state is None:
                raise HomeAssistantError("Stream canvas information is unavailable")
            return self.cached_stream_state
        return await super().stream_state


@dataclass
class StreamingPrivateDevice(LaMetricPrivateDevice):
    """Block private API GETs, including reads hidden inside write operations."""

    is_streaming: Callable[[], bool] = lambda: False

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json: Any = None,
        authorised: bool = True,
    ) -> JSONValue:
        if method == hdrs.METH_GET:
            require_idle(self.is_streaming())
        return await super()._request(method, path, json=json, authorised=authorised)

    async def download(self, url: str, max_bytes: int = 512 * 1024) -> bytes:
        require_idle(self.is_streaming())
        return await super().download(url, max_bytes)
