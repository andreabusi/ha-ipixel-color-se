"""Bluetooth connection to an iPixel display, through Home Assistant's stack.

Going through HA's Bluetooth integration (rather than pypixelcolor's own
transport, which opens a BleakClient by itself) is what makes ESPHome proxies
work.
"""

import asyncio
from collections.abc import Callable
import logging
from time import monotonic

from bleak.backends.device import BLEDevice
from bleak.exc import BleakError
from bleak_retry_connector import BleakClientWithServiceCache, establish_connection
from homeassistant.components.bluetooth import async_ble_device_from_address
from homeassistant.core import HomeAssistant, callback

from .const import NOTIFY_UUID, WRITE_UUID
from .protocol import ACK_DONE, ACK_OK, ACK_REJECTED, SendPlan, ack_status

_LOGGER = logging.getLogger(__name__)

# How long to wait for a response, as pypixelcolor does. Each plan says how
# long to wait for its ACKs.
RESPONSE_TIMEOUT = 8.0


class IPixelError(Exception):
    """Base class for errors talking to a panel."""


class IPixelConnectionError(IPixelError):
    """The panel can't be reached, or the connection was lost."""


class IPixelCommandError(IPixelError):
    """A write failed, or the panel didn't answer it."""


class IPixelRejectedError(IPixelCommandError):
    """The panel rejected a command or a transfer: ACK status 0 (check V13)."""


class IPixelConnection:
    """One BLE connection to a panel.

    The panel accepts a single connection. Commands are sent one at a time, in
    the order they arrive. Notifications are enabled once per connection, and
    one handler routes every frame to the command in progress.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        address: str,
        name: str,
        *,
        on_connected: Callable[[], None] | None = None,
        on_disconnected: Callable[[bool], None] | None = None,
    ) -> None:
        """Set up the connection, without connecting.

        on_disconnected gets True when the disconnect was asked for, False
        when the connection dropped.
        """
        self._hass = hass
        self._address = address
        self._name = name
        self._on_connected = on_connected
        self._on_disconnected = on_disconnected
        self._client: BleakClientWithServiceCache | None = None
        self._connect_lock = asyncio.Lock()
        self._send_lock = asyncio.Lock()
        # Frames for the command in progress; None means the connection is gone
        self._frames: asyncio.Queue[bytes | None] | None = None

    @property
    def connected(self) -> bool:
        """Return whether the connection is up."""
        return self._client is not None and self._client.is_connected

    @property
    def adapter(self) -> str | None:
        """Return the name of the adapter or proxy of this connection, if known.

        The panel is silent while connected (check V4), so the last
        advertisement can't tell, and HA picks the path itself, among all the
        scanners that hear the panel. It has no public way to ask which one
        it chose: this reads its client wrapper, and a test catches a change.
        """
        scanner = getattr(self._client, "_connected_scanner", None)
        return None if scanner is None else scanner.name

    async def async_connect(self) -> None:
        """Connect, unless already connected.

        Serialized, so a background reconnect and a command can't open two
        connections.
        """
        async with self._connect_lock:
            if self.connected:
                return
            device = async_ble_device_from_address(
                self._hass, self._address, connectable=True
            )
            if device is None:
                raise IPixelConnectionError(
                    f"{self._address} isn't in range of a connectable adapter or proxy"
                )

            def latest_device() -> BLEDevice:
                """Return the freshest BLEDevice for retries: the proxy may change."""
                return (
                    async_ble_device_from_address(
                        self._hass, self._address, connectable=True
                    )
                    or device
                )

            _LOGGER.debug("Connecting to %s", self._address)
            try:
                client = await establish_connection(
                    BleakClientWithServiceCache,
                    device,
                    self._name,
                    disconnected_callback=self._handle_disconnect,
                    ble_device_callback=latest_device,
                )
            except (BleakError, TimeoutError) as err:
                raise IPixelConnectionError(
                    f"Can't connect to {self._address}: {err}"
                ) from err
            try:
                await client.start_notify(NOTIFY_UUID, self._handle_notification)
            except (BleakError, TimeoutError) as err:
                await self._async_close(client)
                raise IPixelConnectionError(
                    f"Can't enable notifications on {self._address}: {err}"
                ) from err
            self._client = client
            _LOGGER.debug("Connected to %s", self._address)
            if self._on_connected:
                self._on_connected()

    async def async_disconnect(self) -> None:
        """Close the connection on purpose."""
        async with self._connect_lock:
            client, self._client = self._client, None
            if client is None:
                return
            self._wake_sender()
            await self._async_close(client)
            _LOGGER.debug("Disconnected from %s", self._address)
            if self._on_disconnected:
                self._on_disconnected(True)

    async def async_send(self, plan: SendPlan) -> None:
        """Send a plan, waiting for every ACK it asks for."""
        await self._async_run(plan)

    async def async_request(self, plan: SendPlan) -> bytes:
        """Send a plan and return the panel's response frame."""
        if not plan.response:
            raise ValueError(f"{plan.name} doesn't expect a response")
        if (response := await self._async_run(plan)) is None:
            raise IPixelCommandError(f"No response to {plan.name}")
        return response

    async def _async_run(self, plan: SendPlan) -> bytes | None:
        """Write a plan's windows, wait for its ACKs and maybe a response.

        A transfer the panel rejects is sent once more, from its first
        window: the panel checks the file only at the end, and takes it when
        it's sent again (check V13). A simple command isn't, because a value
        the panel rejects stays rejected.
        """
        async with self._send_lock:
            client = self._client
            if client is None or not client.is_connected:
                raise IPixelConnectionError(f"Not connected to {self._address}")
            # Created before the first write: the panel can answer before the
            # write itself is confirmed
            self._frames = frames = asyncio.Queue()
            try:
                try:
                    return await self._async_attempt(client, frames, plan)
                except IPixelRejectedError as err:
                    if not plan.final_ack:
                        raise
                    _LOGGER.debug("%s, sending it again", err)
                return await self._async_attempt(client, frames, plan)
            finally:
                self._frames = None

    async def _async_attempt(
        self,
        client: BleakClientWithServiceCache,
        frames: asyncio.Queue[bytes | None],
        plan: SendPlan,
    ) -> bytes | None:
        """Send a plan once. Log how long each window of a transfer took.

        For each window, the time spent writing and then waiting for its ACK,
        which can arrive before the writes return (check V9).

        A transfer ends at the first window the panel acknowledges with
        status 3. Before the last window, that means the panel already has
        the file: it plays it from the start, and windows written after that
        3 stop the GIF on the frame it's showing (check V19, D24).
        """
        _LOGGER.debug("Sending %s to %s", plan.name, self._address)
        started = monotonic()
        status: int | None = None
        sent = len(plan.windows)
        for number, window in enumerate(plan.windows, 1):
            self._discard_stale(frames)
            window_started = monotonic()
            await self._async_write(client, window.data, plan.chunk_size)
            written = monotonic()
            if not window.ack:
                continue
            status = await self._async_wait_ack(frames, plan, window.data)
            if plan.final_ack:
                _LOGGER.debug(
                    "Window %d/%d of %s to %s: %d bytes written in %.2f s, "
                    "ACK %d %.3f s later",
                    number,
                    len(plan.windows),
                    plan.name,
                    self._address,
                    len(window.data),
                    written - window_started,
                    status,
                    monotonic() - written,
                )
                if status == ACK_DONE and number < len(plan.windows):
                    sent = number
                    _LOGGER.debug(
                        "%s already has this %s: skipping %d of its %d windows",
                        self._address,
                        plan.name,
                        len(plan.windows) - number,
                        len(plan.windows),
                    )
                    break
        if plan.final_ack and status != ACK_DONE:
            waiting = monotonic()
            await self._async_wait_ack(frames, plan, plan.windows[-1].data, done=True)
            _LOGGER.debug(
                "End of %s acknowledged by %s %.3f s after the last window's ACK",
                plan.name,
                self._address,
                monotonic() - waiting,
            )
        response = None
        if plan.response:
            response = await self._async_wait_response(frames, plan.name)
        if plan.final_ack:
            _LOGGER.debug(
                "Sent %s to %s: %d bytes in %d of %d windows, %.1f s",
                plan.name,
                self._address,
                sum(len(window.data) for window in plan.windows[:sent]),
                sent,
                len(plan.windows),
                monotonic() - started,
            )
        return response

    async def _async_write(
        self, client: BleakClientWithServiceCache, data: bytes, chunk_size: int
    ) -> None:
        """Write one window in chunks."""
        try:
            for start in range(0, len(data), chunk_size):
                await client.write_gatt_char(
                    WRITE_UUID, data[start : start + chunk_size], response=True
                )
        except (BleakError, TimeoutError) as err:
            raise IPixelCommandError(
                f"Writing to {self._address} failed: {err}"
            ) from err

    async def _async_wait_ack(
        self,
        frames: asyncio.Queue[bytes | None],
        plan: SendPlan,
        window: bytes,
        *,
        done: bool = False,
    ) -> int:
        """Wait for a window ACK, or for the end-of-transfer ACK if done.

        Only an ACK that echoes the window's command counts: a late ACK of
        another command can't let the next window go too early. Raise
        IPixelRejectedError at once if the panel rejects it.
        """
        wanted = {ACK_DONE} if done else {ACK_OK, ACK_DONE}
        try:
            async with asyncio.timeout(plan.ack_timeout):
                while True:
                    frame = await self._async_next_frame(frames)
                    status = ack_status(frame, window)
                    if status == ACK_REJECTED:
                        raise IPixelRejectedError(
                            f"{self._address} rejected {plan.name}"
                        )
                    if status in wanted:
                        return status
                    _LOGGER.debug("Ignored %s while waiting for an ACK", frame.hex(" "))
        except TimeoutError as err:
            raise IPixelCommandError(
                f"{self._address} didn't acknowledge {plan.name} "
                f"within {plan.ack_timeout} s"
            ) from err

    async def _async_wait_response(
        self, frames: asyncio.Queue[bytes | None], name: str
    ) -> bytes:
        """Wait for the first frame that isn't an ACK."""
        try:
            async with asyncio.timeout(RESPONSE_TIMEOUT):
                while True:
                    frame = await self._async_next_frame(frames)
                    if ack_status(frame) is None:
                        return frame
                    _LOGGER.debug(
                        "Ignored %s while waiting for a response", frame.hex(" ")
                    )
        except TimeoutError as err:
            raise IPixelCommandError(
                f"{self._address} didn't answer {name} within {RESPONSE_TIMEOUT} s"
            ) from err

    async def _async_next_frame(self, frames: asyncio.Queue[bytes | None]) -> bytes:
        """Return the next frame, or raise if the connection is gone."""
        if (frame := await frames.get()) is None:
            raise IPixelConnectionError(f"Lost the connection to {self._address}")
        return frame

    def _discard_stale(self, frames: asyncio.Queue[bytes | None]) -> None:
        """Drop frames left over from the previous window."""
        while not frames.empty():
            if (frame := frames.get_nowait()) is None:
                raise IPixelConnectionError(f"Lost the connection to {self._address}")
            _LOGGER.debug("Discarded stale frame %s", frame.hex(" "))

    def _wake_sender(self) -> None:
        """Tell the command in progress, if any, that the connection is gone."""
        if self._frames is not None:
            self._frames.put_nowait(None)

    async def _async_close(self, client: BleakClientWithServiceCache) -> None:
        """Disconnect a client, ignoring errors: it's going away anyway."""
        try:
            await client.disconnect()
        except (BleakError, TimeoutError) as err:
            _LOGGER.debug("Error disconnecting from %s: %s", self._address, err)

    @callback
    def _handle_notification(self, _sender: object, data: bytearray) -> None:
        """Route a frame from the panel to the command in progress."""
        frame = bytes(data)
        _LOGGER.debug("Received %s from %s", frame.hex(" "), self._address)
        if self._frames is not None:
            self._frames.put_nowait(frame)

    @callback
    def _handle_disconnect(self, client: BleakClientWithServiceCache) -> None:
        """Handle the connection dropping.

        Ignored for clients we already let go, which includes our own
        async_disconnect.
        """
        if client is not self._client:
            return
        self._client = None
        self._wake_sender()
        _LOGGER.debug("Connection to %s dropped", self._address)
        # The link is down, but the client still holds its D-Bus connection,
        # and BlueZ restores that connection's notification sessions on the
        # next connection: every frame would arrive once more per dropped
        # connection. Disconnecting closes it.
        self._hass.async_create_background_task(
            self._async_close(client), f"close dropped client of {self._address}"
        )
        if self._on_disconnected:
            self._on_disconnected(False)
