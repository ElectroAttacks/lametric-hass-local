"""Device clients that only issue status GET requests during a local stream."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, TypeVar

from aiohttp import hdrs
from homeassistant.exceptions import HomeAssistantError
from lametric import (
    LaMetricDevice,
    LaMetricPrivateApiError,
    LaMetricPrivateDevice,
)
from lametric.private_api import JSONValue

_T = TypeVar("_T")

# The only device read a stream tolerates: the stream status itself. The full
# device state is paused while streaming - the device's HTTP API is busy with
# frames and slow to answer it, which piles up request-timeout warnings.
STREAM_SAFE_URIS = frozenset({"/api/v2/device/stream"})


def require_idle(streaming: bool) -> None:
    """Reject uncached reads while frames are being streamed."""
    if streaming:
        raise HomeAssistantError(
            "Device data is not cached; stop the stream before fetching it"
        )


@dataclass
class StreamingDevice(LaMetricDevice):
    """Allow only the stream status read of a throttled poll during a local stream."""

    is_streaming: Callable[[], bool] = lambda: False

    async def _handle_api_request(
        self,
        uri: str,
        method: str = hdrs.METH_GET,
        data: dict[str, Any] | None = None,
    ) -> Any:
        if method == hdrs.METH_GET and uri not in STREAM_SAFE_URIS:
            require_idle(self.is_streaming())
        return await super()._handle_api_request(uri, method, data)


@dataclass
class StreamingPrivateDevice(LaMetricPrivateDevice):
    """Prefer the device key, falling back to paired private credentials."""

    is_streaming: Callable[[], bool] = lambda: False
    paired_key: str | None = field(default=None, repr=False)
    paired_password: str = field(default="", repr=False)
    on_auth_failed: Callable[[], None] | None = field(default=None, repr=False)
    on_auth_ok: Callable[[], None] | None = field(default=None, repr=False)

    async def async_with_credentials(
        self, operation: Callable[[LaMetricPrivateDevice], Awaitable[_T]]
    ) -> _T:
        """Retry authentication failures with the separately paired credentials."""
        try:
            result = await operation(self)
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
                    result = await operation(paired)
                except LaMetricPrivateApiError as paired_error:
                    if paired_error.status not in (401, 403):
                        raise
                    if self.on_auth_failed is not None:
                        self.on_auth_failed()
                    raise
                if self.on_auth_ok is not None:
                    self.on_auth_ok()
                return result
            if self.on_auth_failed is not None:
                self.on_auth_failed()
            raise
        if self.on_auth_ok is not None:
            self.on_auth_ok()
        return result

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json: Any = None,
        authorised: bool = True,
    ) -> JSONValue:
        # Unauthorised reads are the login challenge of an explicit pairing.
        if method == hdrs.METH_GET and authorised:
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
