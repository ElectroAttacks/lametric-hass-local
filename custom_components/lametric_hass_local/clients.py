"""Device clients that never issue GET requests during a local stream."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, TypeVar

from aiohttp import hdrs
from homeassistant.exceptions import HomeAssistantError
from lametric import (
    LaMetricDevice,
    LaMetricPrivateApiError,
    LaMetricPrivateDevice,
    StreamState,
)
from lametric.private_api import JSONValue

_T = TypeVar("_T")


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
    """Prefer the device key, falling back to paired private credentials."""

    is_streaming: Callable[[], bool] = lambda: False
    paired_key: str | None = field(default=None, repr=False)
    paired_password: str = field(default="", repr=False)
    on_auth_failed: Callable[[], None] | None = field(default=None, repr=False)

    async def async_with_credentials(
        self, operation: Callable[[LaMetricPrivateDevice], Awaitable[_T]]
    ) -> _T:
        """Retry authentication failures with the separately paired credentials."""
        try:
            return await operation(self)
        except LaMetricPrivateApiError as error:
            if error.status not in (401, 403):
                raise
            if self.paired_key:
                paired = LaMetricPrivateDevice(
                    host=self.host,
                    key=self.paired_key,
                    password=self.paired_password,
                    request_timeout=self.request_timeout,
                    session=self.session,
                )
                try:
                    return await operation(paired)
                except LaMetricPrivateApiError as paired_error:
                    if paired_error.status not in (401, 403):
                        raise
                    if self.on_auth_failed is not None:
                        self.on_auth_failed()
                    raise
            if self.on_auth_failed is not None:
                self.on_auth_failed()
            raise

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
        if not authorised:
            return await super()._request(method, path, json=json, authorised=False)

        async def request(client: LaMetricPrivateDevice) -> JSONValue:
            if method == hdrs.METH_GET:
                require_idle(self.is_streaming())
            return await LaMetricPrivateDevice._request(
                client, method, path, json=json, authorised=True
            )

        return await self.async_with_credentials(request)

    async def download(self, url: str, max_bytes: int = 512 * 1024) -> bytes:
        async def download(client: LaMetricPrivateDevice) -> bytes:
            require_idle(self.is_streaming())
            return await LaMetricPrivateDevice.download(client, url, max_bytes)

        return await self.async_with_credentials(download)
