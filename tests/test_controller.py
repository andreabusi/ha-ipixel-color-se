"""Tests for the controller: state rules, reconnection, restore and errors."""

import asyncio
from collections.abc import Callable
import dataclasses
from datetime import timedelta
import logging
from pathlib import Path
from unittest.mock import patch

from bleak.exc import BleakError
from freezegun.api import FrozenDateTimeFactory
from homeassistant.const import (
    EVENT_HOMEASSISTANT_STARTED,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.ipixel_color_se import (
    connection as connection_module,
    protocol,
)
from custom_components.ipixel_color_se.const import (
    CONF_PRODUCT_ID,
    DOMAIN,
    MANUFACTURER_ID,
)
from custom_components.ipixel_color_se.controller import (
    RECONNECT_COOLDOWN,
    RESTORE_RETRY_DELAY,
    RSSI_WRITE_INTERVAL,
    IPixelController,
)
from custom_components.ipixel_color_se.state import (
    ClockSettings,
    DisplayState,
    ImageFit,
    ImageRef,
    Mode,
)

from .common import (
    ADAPTER,
    ADDRESS,
    INFO_FRAME,
    PRODUCT_ID,
    RSSI,
    FakePanel,
    ack,
    describe,
    gif,
    noise_gif,
    panel_date,
    panel_time,
    still,
)
from .test_init import setup_entry

CONNECTED = "binary_sensor.kitchen_pixel_connected"
POWER = "switch.kitchen_pixel_power"
PLAYER = "media_player.kitchen_pixel_image_player"
AUTO_RECONNECT = "switch.kitchen_pixel_auto_reconnect"
ORIENTATION = "select.kitchen_pixel_orientation"
MODE = "select.kitchen_pixel_mode"
CLOCK_STYLE = "select.kitchen_pixel_clock_style"

# Logged when the retry of a failed restore is due
RETRYING = "Retrying the restore of AA:BB:CC:DD:EE:FF"
# Warned when the panel is locked with a password
LOCKED = "AA:BB:CC:DD:EE:FF is locked with a password from the phone app"

# What a new connection sends when nothing was ever set
DEFAULT_RESTORE = ["set_time", "orientation 0", "power on"]
# The firmware read, after the restore on each connection (02-fixes plan §3.5)
FIRMWARE = "firmware"
# The clock with the default options
CLOCK = "clock 1 24h date"

CAT = ImageRef(media_id="/local/cat.gif", title="cat.gif")
# The image is the content, on the screen or not
SHOWING_CAT = DisplayState(mode=Mode.IMAGE, image=CAT)


def store_key(entry: MockConfigEntry) -> str:
    """Return the Store key of an entry."""
    return f"{DOMAIN}.{entry.entry_id}"


def save_state(hass_storage: dict, entry: MockConfigEntry, state: DisplayState) -> None:
    """Save a desired state as if HA had run before."""
    hass_storage[store_key(entry)] = {
        "version": 1,
        "minor_version": 1,
        "key": store_key(entry),
        "data": state.as_dict(),
    }


async def start(hass: HomeAssistant, entry: MockConfigEntry) -> IPixelController:
    """Set up a display and return its controller."""
    await setup_entry(hass, entry)
    return entry.runtime_data


async def settle(hass: HomeAssistant) -> None:
    """Wait for background connection attempts too."""
    await hass.async_block_till_done(wait_background_tasks=True)


async def fire_at(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, when: str
) -> None:
    """Move the clock to when and run what was scheduled until then."""
    freezer.move_to(when)
    async_fire_time_changed(hass, dt_util.utcnow())
    await settle(hass)


def ignore(name: str, panel: FakePanel) -> object:
    """Return a responder that doesn't answer the commands named name."""
    return lambda data: [] if describe(data).startswith(name) else panel.answer(data)


async def fire_after(hass: HomeAssistant, seconds: float) -> None:
    """Run what was scheduled for the next seconds, without freezing time."""
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
    await settle(hass)


async def wait_for(condition: Callable[[], bool]) -> None:
    """Wait until condition holds, letting the executor work meanwhile.

    Polls: what the condition waits for has no event to wait on.
    """
    async with asyncio.timeout(5):
        while not condition():  # noqa: ASYNC110
            await asyncio.sleep(0.005)


@pytest.fixture
def cat(config_dir: Path) -> Path:
    """Put a GIF in www, at /local/cat.gif."""
    path = config_dir / "www" / "cat.gif"
    path.write_bytes(gif())
    return path


@pytest.fixture
def no_ack_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail fast when the panel doesn't acknowledge."""
    monkeypatch.setattr(protocol, "ACK_TIMEOUT", 0.01)
    monkeypatch.setattr(protocol, "TRANSFER_ACK_TIMEOUT", 0.01)
    monkeypatch.setattr(connection_module, "RESPONSE_TIMEOUT", 0.01)


# Restore (F9, plan §4.3)


async def test_first_connection_restores_only_what_was_set(
    hass: HomeAssistant, mock_panel: FakePanel, mock_config_entry: MockConfigEntry
) -> None:
    """A brightness never set isn't sent: the panel keeps its own."""
    await start(hass, mock_config_entry)

    assert mock_panel.commands == [*DEFAULT_RESTORE, FIRMWARE]


async def test_restore_order(
    hass: HomeAssistant,
    hass_storage: dict,
    mock_panel: FakePanel,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Time, orientation, brightness, then the screen off."""
    save_state(
        hass_storage,
        mock_config_entry,
        DisplayState(power=False, brightness=40, orientation=2),
    )

    await start(hass, mock_config_entry)

    assert mock_panel.commands == [
        "set_time",
        "orientation 2",
        "brightness 40",
        "power off",
        FIRMWARE,
    ]
    assert not mock_panel.screen_on


@pytest.mark.freeze_time("2026-11-07 18:17:02+00:00")
async def test_restore_sends_ha_local_time(
    hass: HomeAssistant, mock_panel: FakePanel, mock_config_entry: MockConfigEntry
) -> None:
    """The panel gets HA's time zone, not the system's, which is UTC here (F6.4)."""
    await hass.config.async_set_time_zone("Europe/Rome")

    await start(hass, mock_config_entry)

    # 19:17:02, an hour ahead of UTC in November
    assert mock_panel.writes[0] == bytes.fromhex("08 00 01 80 13 11 02 00")


@pytest.mark.parametrize(
    ("power", "content"), [(True, "clock 4 12h"), (False, "power off")]
)
async def test_restore_shows_the_clock(
    hass: HomeAssistant,
    hass_storage: dict,
    mock_panel: FakePanel,
    mock_config_entry: MockConfigEntry,
    power: bool,
    content: str,
) -> None:
    """The clock comes back with its options, and turns the screen on; off stays off."""
    save_state(
        hass_storage,
        mock_config_entry,
        DisplayState(
            power=power,
            mode=Mode.CLOCK,
            clock=ClockSettings(style=4, format_24h=False, show_date=False),
        ),
    )

    await start(hass, mock_config_entry)

    assert mock_panel.commands == ["set_time", "orientation 0", content, FIRMWARE]
    assert mock_panel.screen_on is power


@pytest.mark.freeze_time("2026-11-07 23:30:00+00:00")
async def test_clock_shows_ha_local_date(
    hass: HomeAssistant,
    hass_storage: dict,
    mock_panel: FakePanel,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Past midnight in Rome it's still the 7th in UTC: the clock shows the 8th (F6.4)."""
    await hass.config.async_set_time_zone("Europe/Rome")
    save_state(hass_storage, mock_config_entry, DisplayState(mode=Mode.CLOCK))

    await start(hass, mock_config_entry)

    assert mock_panel.commands == ["set_time", "orientation 0", CLOCK, FIRMWARE]
    assert panel_time(mock_panel.writes[0]) == "00:30:00"
    assert panel_date(mock_panel.writes[2]) == "08/11/26 7"


async def test_power_cycle_turns_the_screen_off_again(
    hass: HomeAssistant,
    mock_panel: FakePanel,
    mock_config_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """After a power cycle the panel reconnects by itself and is restored (F9)."""
    controller = await start(hass, mock_config_entry)
    await controller.async_set_power(False)

    mock_panel.lose_power()
    await hass.async_block_till_done()
    assert hass.states.get(CONNECTED).state == STATE_OFF
    assert "Lost the connection to" in caplog.text

    mock_panel.writes.clear()
    mock_panel.power_on()
    assert mock_panel.screen_on  # it boots with the screen on
    await settle(hass)

    assert hass.states.get(CONNECTED).state == STATE_ON
    assert mock_panel.commands == ["set_time", "orientation 0", "power off", FIRMWARE]
    assert not mock_panel.screen_on
    assert hass.states.get(POWER).state == STATE_OFF
    assert "Reconnected to" in caplog.text


async def test_power_cycle_brings_the_clock_back(
    hass: HomeAssistant, mock_panel: FakePanel, mock_config_entry: MockConfigEntry
) -> None:
    """After a power cycle the clock is back, not the built-in GIFs (F9.4)."""
    controller = await start(hass, mock_config_entry)
    await controller.async_show_clock()
    await controller.async_set_clock(style=5)

    mock_panel.lose_power()
    await hass.async_block_till_done()
    mock_panel.writes.clear()
    mock_panel.power_on()
    await settle(hass)

    assert mock_panel.commands == [
        "set_time",
        "orientation 0",
        "clock 5 24h date",
        FIRMWARE,
    ]


@pytest.mark.usefixtures("no_ack_wait")
async def test_failed_restore_is_retried_before_the_next_command(
    hass: HomeAssistant,
    mock_panel: FakePanel,
    mock_config_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A command never reaches a panel that wasn't restored."""
    mock_panel.responder = ignore("orientation", mock_panel)
    controller = await start(hass, mock_config_entry)

    assert controller.connected
    assert "Restoring the state of AA:BB:CC:DD:EE:FF failed" in caplog.text

    mock_panel.responder = mock_panel.answer
    mock_panel.writes.clear()
    await controller.async_set_brightness(40)

    assert mock_panel.commands == [*DEFAULT_RESTORE, FIRMWARE, "brightness 40"]

    # Restored now: the next command goes alone
    mock_panel.writes.clear()
    await controller.async_set_brightness(50)
    assert mock_panel.commands == ["brightness 50"]


async def test_failed_restore_is_retried(
    hass: HomeAssistant,
    mock_panel: FakePanel,
    mock_config_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """With the panel still connected, a failed restore is tried again after 15 s.

    Until then the panel may show its built-in GIFs (check V14).
    """
    caplog.set_level(logging.DEBUG)
    mock_panel.write_error = BleakError("write failed")
    controller = await start(hass, mock_config_entry)
    assert controller.connected
    assert "Restoring the state of AA:BB:CC:DD:EE:FF failed: " in caplog.text

    mock_panel.write_error = None
    await fire_after(hass, RESTORE_RETRY_DELAY - 5)
    assert mock_panel.commands == []

    await fire_after(hass, RESTORE_RETRY_DELAY + 1)
    assert RETRYING in caplog.text
    assert mock_panel.commands == [*DEFAULT_RESTORE, FIRMWARE]
    assert "failed again" not in caplog.text


async def test_restore_is_retried_once(
    hass: HomeAssistant,
    mock_panel: FakePanel,
    mock_config_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """If the retry fails too, the restore waits for the next command (plan §4.3)."""
    mock_panel.write_error = BleakError("write failed")
    controller = await start(hass, mock_config_entry)

    await fire_after(hass, RESTORE_RETRY_DELAY + 1)
    assert "Restoring the state of AA:BB:CC:DD:EE:FF failed again" in caplog.text

    caplog.clear()
    await fire_after(hass, 3 * RESTORE_RETRY_DELAY)
    assert "failed" not in caplog.text

    mock_panel.write_error = None
    await controller.async_set_brightness(40)
    assert mock_panel.commands == [*DEFAULT_RESTORE, FIRMWARE, "brightness 40"]


async def test_restore_retry_after_a_command_restored_the_panel(
    hass: HomeAssistant, mock_panel: FakePanel, mock_config_entry: MockConfigEntry
) -> None:
    """A command that restored the panel first leaves the retry nothing to do."""
    mock_panel.write_error = BleakError("write failed")
    controller = await start(hass, mock_config_entry)
    mock_panel.write_error = None
    await controller.async_set_brightness(40)
    mock_panel.writes.clear()

    await fire_after(hass, RESTORE_RETRY_DELAY + 1)

    assert mock_panel.commands == []


async def test_restore_retry_never_takes_the_panel_back(
    hass: HomeAssistant,
    mock_panel: FakePanel,
    mock_config_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Disconnect during the wait cancels the retry: the panel stays free."""
    caplog.set_level(logging.DEBUG)
    mock_panel.write_error = BleakError("write failed")
    controller = await start(hass, mock_config_entry)
    mock_panel.write_error = None
    await controller.async_disconnect()

    await fire_after(hass, RESTORE_RETRY_DELAY + 1)

    assert RETRYING not in caplog.text
    assert not mock_panel.connected
    assert mock_panel.connect_attempts == 1
    assert mock_panel.commands == []


async def test_restore_after_a_drop_isnt_retried(
    hass: HomeAssistant,
    mock_panel: FakePanel,
    mock_config_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A restore cut by a dropped connection waits for the next connection."""
    caplog.set_level(logging.DEBUG)

    def drop(_data: bytes) -> list[bytes]:
        asyncio.get_running_loop().call_soon(mock_panel.client.drop)
        return []

    mock_panel.responder = drop
    await start(hass, mock_config_entry)
    assert "Restoring the state of AA:BB:CC:DD:EE:FF failed" in caplog.text
    mock_panel.responder = mock_panel.answer

    await fire_after(hass, RESTORE_RETRY_DELAY + 1)

    assert RETRYING not in caplog.text
    assert mock_panel.connect_attempts == 1
    assert mock_panel.commands == ["set_time"]


async def test_unloading_cancels_the_restore_retry(
    hass: HomeAssistant,
    mock_panel: FakePanel,
    mock_config_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Nothing is left to run after the entry is unloaded."""
    caplog.set_level(logging.DEBUG)
    mock_panel.write_error = BleakError("write failed")
    await start(hass, mock_config_entry)
    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)

    await fire_after(hass, RESTORE_RETRY_DELAY + 1)

    assert RETRYING not in caplog.text


async def test_commands_wait_for_the_restore(
    hass: HomeAssistant, mock_panel: FakePanel, mock_config_entry: MockConfigEntry
) -> None:
    """A command arriving during the restore is sent after it, not in between."""
    loop = asyncio.get_running_loop()

    def slow_orientation(data: bytes) -> list[bytes]:
        if describe(data).startswith("orientation"):
            loop.call_later(0.05, mock_panel.client.notify, ack(data))
            return []
        return mock_panel.answer(data)

    mock_panel.responder = slow_orientation
    mock_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await asyncio.sleep(0.01)
    assert mock_panel.commands == ["set_time", "orientation 0"]

    await mock_config_entry.runtime_data.async_set_brightness(40)

    assert mock_panel.commands == [*DEFAULT_RESTORE, FIRMWARE, "brightness 40"]


# Simple commands and the power rules (plan §5, F5.3)


async def test_commands_update_the_state(
    hass: HomeAssistant, mock_panel: FakePanel, mock_config_entry: MockConfigEntry
) -> None:
    """The state follows what the panel accepted."""
    controller = await start(hass, mock_config_entry)
    mock_panel.writes.clear()

    await controller.async_set_brightness(40)
    await controller.async_set_orientation(2)
    await controller.async_set_power(False)

    assert mock_panel.commands == ["brightness 40", "orientation 2", "power off"]
    assert controller.state == DisplayState(power=False, brightness=40, orientation=2)


@pytest.mark.parametrize(
    "command",
    [
        lambda controller: controller.async_set_brightness(40),
        lambda controller: controller.async_set_orientation(2),
        lambda controller: controller.async_sync_time(),
    ],
)
async def test_commands_that_turn_the_screen_on(
    hass: HomeAssistant,
    mock_panel: FakePanel,
    mock_config_entry: MockConfigEntry,
    command: object,
) -> None:
    """Brightness, orientation and set_time turn the screen on (V1, V7): Power follows (F5.4)."""
    controller = await start(hass, mock_config_entry)
    await controller.async_set_power(False)
    assert hass.states.get(POWER).state == STATE_OFF

    await command(controller)

    assert mock_panel.screen_on
    assert controller.state.power
    assert hass.states.get(POWER).state == STATE_ON


async def test_changes_are_saved_after_a_second(
    hass: HomeAssistant,
    hass_storage: dict,
    mock_panel: FakePanel,
    mock_config_entry: MockConfigEntry,
) -> None:
    """One Store per display, written a second after a change."""
    controller = await start(hass, mock_config_entry)

    await controller.async_set_power(False)
    assert store_key(mock_config_entry) not in hass_storage

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=2))
    await hass.async_block_till_done()

    assert hass_storage[store_key(mock_config_entry)]["data"] == {
        **DisplayState().as_dict(),
        "power": False,
    }


async def test_state_survives_a_restart(
    hass: HomeAssistant,
    mock_panel: FakePanel,
    mock_config_entry: MockConfigEntry,
) -> None:
    """After a restart HA starts from the saved state, and restores it (F5.3, T3)."""
    controller = await start(hass, mock_config_entry)
    await controller.async_set_brightness(40)
    await controller.async_set_power(False)
    await controller.async_set_auto_reconnect(False)

    assert await hass.config_entries.async_reload(mock_config_entry.entry_id)
    await settle(hass)

    controller = mock_config_entry.runtime_data
    assert controller.state == DisplayState(
        power=False, brightness=40, auto_reconnect=False
    )
    # Auto reconnect is off: no connection, so nothing sent
    assert not controller.connected
    assert hass.states.get(POWER).state == STATE_OFF


@pytest.mark.parametrize(
    ("setup_panel", "key"),
    [
        # The panel lost power, but HA's Bluetooth still remembers it
        (FakePanel.lose_power, "not_reachable"),
        # The panel doesn't acknowledge
        (lambda panel: setattr(panel, "responder", lambda _data: []), "command_failed"),
        # The panel rejects the command (check V13)
        (lambda panel: panel.rejecting.update(power=1), "command_failed"),
    ],
)
@pytest.mark.usefixtures("no_ack_wait")
async def test_failed_command_keeps_the_state(
    hass: HomeAssistant,
    mock_panel: FakePanel,
    mock_config_entry: MockConfigEntry,
    setup_panel: object,
    key: str,
) -> None:
    """A command the panel didn't accept raises a translated error (T2)."""
    controller = await start(hass, mock_config_entry)
    setup_panel(mock_panel)

    with pytest.raises(HomeAssistantError) as err:
        await controller.async_set_power(False)

    assert err.value.translation_domain == DOMAIN
    assert err.value.translation_key == key
    assert err.value.translation_placeholders["name"] == "Kitchen Pixel"
    assert controller.state.power
    assert controller.last_error


# Clock (F6, F7, D10)


async def test_show_clock(
    hass: HomeAssistant, mock_panel: FakePanel, mock_config_entry: MockConfigEntry
) -> None:
    """Mode Clock sends the clock and then HA's time, turning the screen on (F5.3)."""
    controller = await start(hass, mock_config_entry)
    await controller.async_set_power(False)
    assert hass.states.get(MODE).state == STATE_UNKNOWN
    mock_panel.writes.clear()

    await controller.async_show_clock()

    assert mock_panel.commands == [CLOCK, "set_time"]
    assert mock_panel.screen_on
    assert controller.state == DisplayState(mode=Mode.CLOCK)
    assert hass.states.get(MODE).state == "clock"
    assert hass.states.get(POWER).state == STATE_ON


@pytest.mark.parametrize(
    ("changes", "command"),
    [
        ({"style": 3}, "clock 3 24h date"),
        ({"format_24h": False}, "clock 1 12h date"),
        ({"show_date": False}, "clock 1 24h"),
    ],
)
async def test_clock_options_update_the_clock_shown(
    hass: HomeAssistant,
    mock_panel: FakePanel,
    mock_config_entry: MockConfigEntry,
    changes: dict,
    command: str,
) -> None:
    """While the clock is shown, a change to its options is sent at once (F6.3)."""
    controller = await start(hass, mock_config_entry)
    await controller.async_show_clock()
    mock_panel.writes.clear()

    await controller.async_set_clock(**changes)

    assert mock_panel.commands == [command]
    assert controller.state.clock == dataclasses.replace(ClockSettings(), **changes)


@pytest.mark.parametrize(
    "state",
    [
        DisplayState(),
        DisplayState(power=False),
        DisplayState(mode=Mode.CLOCK, power=False),
    ],
    ids=["unknown mode", "unknown mode, screen off", "clock, screen off"],
)
async def test_clock_options_wait_while_the_clock_is_hidden(
    hass: HomeAssistant,
    hass_storage: dict,
    mock_panel: FakePanel,
    mock_config_entry: MockConfigEntry,
    state: DisplayState,
) -> None:
    """Hidden, the clock isn't sent: it would replace the content or turn the screen on (D10)."""
    save_state(hass_storage, mock_config_entry, state)
    controller = await start(hass, mock_config_entry)
    screen_on = mock_panel.screen_on
    mock_panel.writes.clear()

    await controller.async_set_clock(style=3)

    assert mock_panel.commands == []
    assert mock_panel.screen_on is screen_on
    assert controller.state.clock.style == 3
    assert hass.states.get(CLOCK_STYLE).state == "planet_blue"


async def test_clock_options_show_when_the_screen_turns_on(
    hass: HomeAssistant,
    hass_storage: dict,
    mock_panel: FakePanel,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Power on shows the clock again, with the time and what changed while off."""
    save_state(
        hass_storage, mock_config_entry, DisplayState(mode=Mode.CLOCK, power=False)
    )
    controller = await start(hass, mock_config_entry)
    await controller.async_set_clock(style=3)
    mock_panel.writes.clear()

    await controller.async_set_power(True)

    assert mock_panel.commands == ["set_time", "clock 3 24h date"]
    assert mock_panel.screen_on
    assert hass.states.get(POWER).state == STATE_ON


@pytest.mark.parametrize(
    ("command", "sent"),
    [
        (lambda controller: controller.async_set_brightness(40), "brightness 40"),
        (lambda controller: controller.async_set_orientation(2), "orientation 2"),
    ],
)
async def test_waking_the_screen_refreshes_the_clock(
    hass: HomeAssistant,
    hass_storage: dict,
    mock_panel: FakePanel,
    mock_config_entry: MockConfigEntry,
    command: object,
    sent: str,
) -> None:
    """Brightness and orientation turn the screen on (check V1): the clock follows."""
    save_state(
        hass_storage, mock_config_entry, DisplayState(mode=Mode.CLOCK, power=False)
    )
    controller = await start(hass, mock_config_entry)
    await controller.async_set_clock(style=3)
    mock_panel.writes.clear()

    await command(controller)
    assert mock_panel.commands == [sent, "set_time", "clock 3 24h date"]
    assert controller.state.power

    # The clock was shown already: the next one goes alone
    mock_panel.writes.clear()
    await command(controller)
    assert mock_panel.commands == [sent]


async def test_clock_options_wait_for_the_connection(
    hass: HomeAssistant, mock_panel: FakePanel, mock_config_entry: MockConfigEntry
) -> None:
    """Disconnected, the options are saved without connecting; the restore sends them."""
    controller = await start(hass, mock_config_entry)
    await controller.async_show_clock()
    mock_panel.lose_power()
    await hass.async_block_till_done()
    attempts = mock_panel.connect_attempts

    await controller.async_set_clock(style=3)

    assert mock_panel.connect_attempts == attempts
    assert controller.state.clock.style == 3

    mock_panel.writes.clear()
    mock_panel.power_on()
    await settle(hass)
    assert mock_panel.commands == [
        "set_time",
        "orientation 0",
        "clock 3 24h date",
        FIRMWARE,
    ]


async def test_clock_options_dont_take_the_panel_back(
    hass: HomeAssistant, mock_panel: FakePanel, mock_config_entry: MockConfigEntry
) -> None:
    """After Disconnect, a clock option doesn't reconnect: it isn't a command (F3.6)."""
    controller = await start(hass, mock_config_entry)
    await controller.async_show_clock()
    await controller.async_disconnect()
    mock_panel.advertise()

    await controller.async_set_clock(style=3)

    assert not mock_panel.connected
    assert controller.state.clock.style == 3


@pytest.mark.usefixtures("no_ack_wait")
async def test_refused_clock_options_are_restored(
    hass: HomeAssistant, mock_panel: FakePanel, mock_config_entry: MockConfigEntry
) -> None:
    """Options the panel didn't accept are kept, and restored before the next command."""
    controller = await start(hass, mock_config_entry)
    await controller.async_show_clock()
    mock_panel.responder = ignore("clock", mock_panel)

    with pytest.raises(HomeAssistantError) as err:
        await controller.async_set_clock(style=3)

    assert err.value.translation_key == "command_failed"
    assert controller.state.clock.style == 3

    mock_panel.responder = mock_panel.answer
    mock_panel.writes.clear()
    await controller.async_set_brightness(40)
    assert mock_panel.commands == [
        "set_time",
        "orientation 0",
        "clock 3 24h date",
        "brightness 40",
    ]


# Time sync (F6.4 to F6.7)


@pytest.mark.parametrize(
    ("state", "commands"),
    [
        (DisplayState(), ["set_time"]),
        (DisplayState(mode=Mode.CLOCK), ["set_time", CLOCK]),
        # set_time turns the screen on (check V7), showing the clock
        (DisplayState(mode=Mode.CLOCK, power=False), ["set_time", CLOCK]),
    ],
    ids=["unknown mode", "clock", "clock, screen off"],
)
async def test_sync_time(
    hass: HomeAssistant,
    hass_storage: dict,
    mock_panel: FakePanel,
    mock_config_entry: MockConfigEntry,
    state: DisplayState,
    commands: list[str],
) -> None:
    """Sync time sends HA's time and, with the clock, the clock with its date."""
    save_state(hass_storage, mock_config_entry, state)
    controller = await start(hass, mock_config_entry)
    mock_panel.writes.clear()

    await controller.async_sync_time()

    assert mock_panel.commands == commands
    assert mock_panel.screen_on
    assert hass.states.get(POWER).state == STATE_ON


async def test_sync_time_connects(
    hass: HomeAssistant, mock_panel: FakePanel, mock_config_entry: MockConfigEntry
) -> None:
    """Like any command, Sync time opens the connection (F3.4)."""
    controller = await start(hass, mock_config_entry)
    await controller.async_disconnect()
    mock_panel.advertise()
    mock_panel.writes.clear()

    await controller.async_sync_time()

    assert mock_panel.connected
    assert mock_panel.commands == [*DEFAULT_RESTORE, FIRMWARE, "set_time"]


@pytest.mark.parametrize(
    ("state", "commands"),
    [
        (DisplayState(mode=Mode.CLOCK), ["set_time", CLOCK]),
        (DisplayState(), ["set_time"]),
        # Skipped: set_time would turn the screen on (check V7)
        (DisplayState(mode=Mode.CLOCK, power=False), []),
        (DisplayState(power=False), []),
    ],
    ids=["clock", "unknown mode", "clock, screen off", "unknown mode, screen off"],
)
@pytest.mark.freeze_time("2026-11-07 22:59:00+00:00")
async def test_midnight_sync(
    hass: HomeAssistant,
    hass_storage: dict,
    freezer: FrozenDateTimeFactory,
    mock_panel: FakePanel,
    mock_config_entry: MockConfigEntry,
    state: DisplayState,
    commands: list[str],
) -> None:
    """Just after midnight in HA's time zone, the time and the date are synced (F6.6).

    The system is in UTC, where it's still the 7th. A screen that's off is
    left alone.
    """
    await hass.config.async_set_time_zone("Europe/Rome")
    save_state(hass_storage, mock_config_entry, state)
    await start(hass, mock_config_entry)
    screen_on = mock_panel.screen_on
    mock_panel.writes.clear()

    await fire_at(hass, freezer, "2026-11-07 23:00:05+00:00")

    assert mock_panel.commands == commands
    if commands:
        assert panel_time(mock_panel.writes[0]) == "00:00:05"
    if len(commands) > 1:
        assert panel_date(mock_panel.writes[1]) == "08/11/26 7"
    assert mock_panel.screen_on is screen_on


@pytest.mark.freeze_time("2026-10-25 01:30:00+00:00")
async def test_sync_after_daylight_saving_change(
    hass: HomeAssistant,
    hass_storage: dict,
    freezer: FrozenDateTimeFactory,
    mock_panel: FakePanel,
    mock_config_entry: MockConfigEntry,
) -> None:
    """At 03:05 the time is synced again, after the clocks went back an hour (F6.5)."""
    await hass.config.async_set_time_zone("Europe/Rome")
    save_state(hass_storage, mock_config_entry, DisplayState(mode=Mode.CLOCK))
    await start(hass, mock_config_entry)
    mock_panel.writes.clear()

    await fire_at(hass, freezer, "2026-10-25 02:05:00+00:00")

    assert mock_panel.commands == ["set_time"]
    assert panel_time(mock_panel.writes[0]) == "03:05:00"


@pytest.mark.freeze_time("2026-11-07 22:59:00+00:00")
async def test_scheduled_syncs_dont_reconnect(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    mock_panel: FakePanel,
    mock_config_entry: MockConfigEntry,
) -> None:
    """With Auto reconnect off, a scheduled sync leaves the panel free (F3.4)."""
    await hass.config.async_set_time_zone("Europe/Rome")
    controller = await start(hass, mock_config_entry)
    await controller.async_disconnect()
    mock_panel.advertise()
    attempts = mock_panel.connect_attempts
    mock_panel.writes.clear()

    await fire_at(hass, freezer, "2026-11-07 23:00:05+00:00")
    await fire_at(hass, freezer, "2026-11-08 02:05:00+00:00")

    assert mock_panel.connect_attempts == attempts
    assert mock_panel.writes == []


@pytest.mark.freeze_time("2026-11-07 22:59:00+00:00")
async def test_failed_scheduled_sync_is_logged(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    mock_panel: FakePanel,
    mock_config_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Nobody waits for a scheduled sync: a failure is only logged."""
    await hass.config.async_set_time_zone("Europe/Rome")
    await start(hass, mock_config_entry)
    # Frozen time never lets an ACK wait expire: fail the write instead
    mock_panel.write_error = BleakError("write failed")

    await fire_at(hass, freezer, "2026-11-07 23:00:05+00:00")

    assert "Syncing the time of AA:BB:CC:DD:EE:FF failed" in caplog.text


@pytest.mark.freeze_time("2026-11-07 22:59:00+00:00")
async def test_unloading_stops_the_scheduled_syncs(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    mock_panel: FakePanel,
    mock_config_entry: MockConfigEntry,
) -> None:
    """An unloaded display gets nothing on schedule."""
    await start(hass, mock_config_entry)
    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)
    mock_panel.writes.clear()

    await fire_at(hass, freezer, "2026-11-08 08:00:05+00:00")

    assert mock_panel.writes == []


# Reconnection (F3)


async def test_reconnects_on_the_first_advertisement(
    hass: HomeAssistant, mock_panel: FakePanel, mock_config_entry: MockConfigEntry
) -> None:
    """The callback runs before HA records the advertisement: wait for it.

    Without the sleep(0) the panel couldn't be looked up yet.
    """
    mock_panel.present = False
    await start(hass, mock_config_entry)
    assert not mock_panel.clients

    mock_panel.advertise()
    await settle(hass)

    assert mock_panel.connected
    assert mock_panel.commands == [*DEFAULT_RESTORE, FIRMWARE]


async def test_ignores_advertisements_it_cant_connect_through(
    hass: HomeAssistant, mock_panel: FakePanel, mock_config_entry: MockConfigEntry
) -> None:
    """An advertisement heard by a passive scanner doesn't make the panel reachable."""
    mock_panel.present = False
    await start(hass, mock_config_entry)

    mock_panel.advertise(connectable=False)
    await settle(hass)

    assert not mock_panel.clients
    assert hass.states.get(POWER).state == STATE_UNAVAILABLE


async def test_pause_after_a_failed_attempt(
    hass: HomeAssistant,
    mock_panel: FakePanel,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """After a failed attempt, advertisements wait 30 s before the next (F3.3)."""
    mock_panel.connect_error = BleakError("no free slot")
    await start(hass, mock_config_entry)
    assert mock_panel.connect_attempts == 1

    mock_panel.advertise()
    await settle(hass)
    assert mock_panel.connect_attempts == 1

    mock_panel.connect_error = None
    freezer.tick(RECONNECT_COOLDOWN + 1)
    mock_panel.advertise()
    await settle(hass)

    assert mock_panel.connect_attempts == 2
    assert mock_panel.connected


async def test_a_command_connects_during_the_pause(
    hass: HomeAssistant, mock_panel: FakePanel, mock_config_entry: MockConfigEntry
) -> None:
    """The pause holds back only reconnecting by ourselves."""
    mock_panel.connect_error = BleakError("no free slot")
    controller = await start(hass, mock_config_entry)
    mock_panel.connect_error = None

    await controller.async_set_brightness(40)

    assert mock_panel.connect_attempts == 2
    assert mock_panel.commands == [*DEFAULT_RESTORE, FIRMWARE, "brightness 40"]


async def test_disconnect_frees_the_panel(
    hass: HomeAssistant, mock_panel: FakePanel, mock_config_entry: MockConfigEntry
) -> None:
    """Disconnect turns off Auto reconnect, so HA doesn't take the panel back (F3.6)."""
    controller = await start(hass, mock_config_entry)

    await controller.async_disconnect()
    mock_panel.advertise()
    await settle(hass)

    assert not mock_panel.connected
    assert not controller.state.auto_reconnect
    assert hass.states.get(AUTO_RECONNECT).state == STATE_OFF
    # Still in range, so a command can take it back
    assert hass.states.get(POWER).state == STATE_ON


async def test_disconnect_stops_a_connection_attempt(
    hass: HomeAssistant, mock_panel: FakePanel, mock_config_entry: MockConfigEntry
) -> None:
    """Disconnect doesn't wait for a slow attempt in the background."""

    async def never_connects(*_args: object, **_kwargs: object) -> None:
        await asyncio.Event().wait()

    mock_panel.establish_connection = never_connects
    mock_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    await mock_config_entry.runtime_data.async_disconnect()

    assert not mock_config_entry.runtime_data.state.auto_reconnect


async def test_command_reconnects_after_disconnect(
    hass: HomeAssistant, mock_panel: FakePanel, mock_config_entry: MockConfigEntry
) -> None:
    """With Auto reconnect off, a command opens the connection (F3.4)."""
    controller = await start(hass, mock_config_entry)
    await controller.async_disconnect()
    mock_panel.advertise()
    mock_panel.writes.clear()

    await controller.async_set_brightness(40)

    assert mock_panel.connected
    assert mock_panel.commands == [*DEFAULT_RESTORE, FIRMWARE, "brightness 40"]
    assert not controller.state.auto_reconnect


async def test_turning_auto_reconnect_on_reconnects(
    hass: HomeAssistant, mock_panel: FakePanel, mock_config_entry: MockConfigEntry
) -> None:
    """Turned back on, Auto reconnect connects at once, even during a pause (F3.5)."""
    controller = await start(hass, mock_config_entry)
    await controller.async_disconnect()
    mock_panel.advertise()
    # A failed command starts the pause
    mock_panel.connect_error = BleakError("no free slot")
    with pytest.raises(HomeAssistantError):
        await controller.async_set_power(False)
    mock_panel.connect_error = None

    await controller.async_set_auto_reconnect(True)
    await settle(hass)

    assert mock_panel.connected
    assert controller.state.auto_reconnect


async def test_auto_reconnect_off_waits_for_a_command(
    hass: HomeAssistant, mock_panel: FakePanel, mock_config_entry: MockConfigEntry
) -> None:
    """With Auto reconnect off, a power cycle leaves the panel alone (F3.4)."""
    controller = await start(hass, mock_config_entry)
    await controller.async_set_auto_reconnect(False)

    mock_panel.lose_power()
    mock_panel.power_on()
    await settle(hass)

    assert not mock_panel.connected
    assert mock_panel.connect_attempts == 1


# Availability (T1, check V4)


async def test_availability_follows_the_panel(
    hass: HomeAssistant, mock_panel: FakePanel, mock_config_entry: MockConfigEntry
) -> None:
    """Controls need the panel connected or advertising; settings don't."""
    await start(hass, mock_config_entry)

    # Connected, the panel doesn't advertise and HA's Bluetooth forgets it
    mock_panel.vanish()
    await hass.async_block_till_done()
    assert hass.states.get(POWER).state == STATE_ON

    mock_panel.lose_power()
    await hass.async_block_till_done()
    assert hass.states.get(POWER).state == STATE_UNAVAILABLE
    assert hass.states.get(CONNECTED).state == STATE_OFF
    assert hass.states.get(AUTO_RECONNECT).state == STATE_ON
    assert hass.states.get(ORIENTATION).state == "normal"

    mock_panel.power_on()
    await settle(hass)
    assert hass.states.get(POWER).state == STATE_ON
    assert hass.states.get(CONNECTED).state == STATE_ON


async def test_unavailable_once_hass_forgets_the_panel(
    hass: HomeAssistant, mock_panel: FakePanel, mock_config_entry: MockConfigEntry
) -> None:
    """After a drop, controls stay available until HA's Bluetooth forgets the panel."""
    await start(hass, mock_config_entry)

    mock_panel.lose_power()
    await hass.async_block_till_done()
    assert hass.states.get(POWER).state == STATE_ON

    mock_panel.vanish()
    await hass.async_block_till_done()
    assert hass.states.get(POWER).state == STATE_UNAVAILABLE


# Images (F7.2, F8, F9.4)


@pytest.mark.usefixtures("cat")
async def test_play_media(
    hass: HomeAssistant,
    hass_storage: dict,
    mock_panel: FakePanel,
    mock_config_entry: MockConfigEntry,
) -> None:
    """An image becomes the content and turns the screen on (F5.3); its source is saved."""
    controller = await start(hass, mock_config_entry)
    await controller.async_set_power(False)
    mock_panel.writes.clear()

    await controller.async_play_media(CAT.media_id)

    assert mock_panel.commands == ["gif"]
    assert mock_panel.screen_on
    assert controller.state == dataclasses.replace(SHOWING_CAT, power=True)
    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)
    assert hass_storage[store_key(mock_config_entry)]["data"]["image"] == {
        "media_id": "/local/cat.gif",
        "title": "cat.gif",
    }


async def test_large_images_go_in_windows(
    hass: HomeAssistant,
    config_dir: Path,
    mock_panel: FakePanel,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Each 12 KB window waits for its ACK, the last one for the end of the transfer."""
    (config_dir / "www" / "noise.gif").write_bytes(noise_gif(20))
    controller = await start(hass, mock_config_entry)
    mock_panel.writes.clear()

    await controller.async_play_media("/local/noise.gif")

    assert mock_panel.commands[0] == "gif"
    assert set(mock_panel.commands[1:]) == {"gif, continued"}
    assert len(mock_panel.commands) > 2
    assert mock_panel.shown.n_frames == 20


async def test_a_gif_sent_again_keeps_playing(
    hass: HomeAssistant,
    config_dir: Path,
    mock_panel: FakePanel,
    mock_config_entry: MockConfigEntry,
) -> None:
    """The panel has the file: its first window is enough, the rest would freeze it.

    Check V19, D24. Another GIF after it goes whole.
    """
    (config_dir / "www" / "noise.gif").write_bytes(noise_gif(20))
    (config_dir / "www" / "other.gif").write_bytes(noise_gif(21))
    controller = await start(hass, mock_config_entry)
    await controller.async_play_media("/local/noise.gif")
    mock_panel.writes.clear()

    await controller.async_play_media("/local/noise.gif")

    assert mock_panel.commands == ["gif"]
    assert not mock_panel.frozen
    assert mock_panel.shown.n_frames == 20
    assert hass.states.get(PLAYER).state == "playing"

    mock_panel.writes.clear()
    await controller.async_play_media("/local/other.gif")

    assert mock_panel.commands[0] == "gif"
    assert set(mock_panel.commands[1:]) == {"gif, continued"}
    assert mock_panel.shown.n_frames == 21


async def test_the_restore_sends_the_first_window_of_a_known_gif(
    hass: HomeAssistant,
    config_dir: Path,
    mock_panel: FakePanel,
    mock_config_entry: MockConfigEntry,
) -> None:
    """After a reconnection the panel still has the GIF: it isn't frozen (check V19)."""
    (config_dir / "www" / "noise.gif").write_bytes(noise_gif(20))
    controller = await start(hass, mock_config_entry)
    await controller.async_play_media("/local/noise.gif")

    await reconnect(hass, mock_panel)

    assert mock_panel.commands == ["set_time", "orientation 0", "gif", FIRMWARE]
    assert not mock_panel.frozen
    assert mock_panel.shown.n_frames == 20


async def test_show_image_without_one(
    hass: HomeAssistant, mock_panel: FakePanel, mock_config_entry: MockConfigEntry
) -> None:
    """Mode Image before any image asks to play one first (F7.2)."""
    controller = await start(hass, mock_config_entry)
    mock_panel.writes.clear()

    with pytest.raises(ServiceValidationError) as err:
        await controller.async_show_image()

    assert err.value.translation_key == "no_image"
    assert mock_panel.writes == []


@pytest.mark.usefixtures("cat")
async def test_show_image_reads_it_again(
    hass: HomeAssistant,
    hass_storage: dict,
    mock_panel: FakePanel,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Mode Image shows the last image, read again from its source (F8.7)."""
    save_state(
        hass_storage, mock_config_entry, DisplayState(mode=Mode.CLOCK, image=CAT)
    )
    controller = await start(hass, mock_config_entry)
    mock_panel.writes.clear()

    await controller.async_show_image()

    assert mock_panel.commands == ["gif"]
    assert controller.state.mode is Mode.IMAGE


@pytest.mark.parametrize(
    ("power", "content"), [(True, "gif"), (False, "power off")], ids=["on", "off"]
)
@pytest.mark.usefixtures("cat")
async def test_restore_shows_the_image(
    hass: HomeAssistant,
    hass_storage: dict,
    mock_panel: FakePanel,
    mock_config_entry: MockConfigEntry,
    power: bool,
    content: str,
) -> None:
    """The image comes back, read again from its source; off stays off (F9.4)."""
    save_state(
        hass_storage, mock_config_entry, dataclasses.replace(SHOWING_CAT, power=power)
    )

    await start(hass, mock_config_entry)

    assert mock_panel.commands == ["set_time", "orientation 0", content, FIRMWARE]
    assert mock_panel.screen_on is power


async def test_restore_falls_back_to_the_clock(
    hass: HomeAssistant,
    hass_storage: dict,
    config_dir: Path,
    mock_panel: FakePanel,
    mock_config_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """If the image can't be read any more, the clock comes back instead (F9.4)."""
    save_state(hass_storage, mock_config_entry, SHOWING_CAT)

    controller = await start(hass, mock_config_entry)

    assert mock_panel.commands == ["set_time", "orientation 0", CLOCK, FIRMWARE]
    assert controller.state.mode is Mode.CLOCK
    # Kept, for Play
    assert controller.state.image == CAT
    assert hass.states.get(PLAYER).state == "idle"
    assert "Can't show the image cat.gif on AA:BB:CC:DD:EE:FF" in caplog.text


@pytest.mark.usefixtures("cat")
async def test_restore_waits_for_ha_to_start(
    hass: HomeAssistant,
    hass_storage: dict,
    mock_panel: FakePanel,
    mock_config_entry: MockConfigEntry,
) -> None:
    """While HA starts, media sources may not work yet: the image follows the start."""
    save_state(hass_storage, mock_config_entry, SHOWING_CAT)
    hass.set_state(CoreState.starting)

    await start(hass, mock_config_entry)
    assert mock_panel.commands == ["set_time", "orientation 0", "power on", FIRMWARE]

    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await settle(hass)

    assert mock_panel.commands == [
        "set_time",
        "orientation 0",
        "power on",
        FIRMWARE,
        "gif",
    ]


@pytest.mark.usefixtures("cat")
async def test_failed_late_image_is_retried(
    hass: HomeAssistant,
    hass_storage: dict,
    mock_panel: FakePanel,
    mock_config_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The image left for after HA's start is tried again with the restore."""
    save_state(hass_storage, mock_config_entry, SHOWING_CAT)
    hass.set_state(CoreState.starting)
    await start(hass, mock_config_entry)
    mock_panel.write_error = BleakError("write failed")

    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await settle(hass)
    assert "Showing the image on AA:BB:CC:DD:EE:FF failed" in caplog.text

    mock_panel.write_error = None
    mock_panel.writes.clear()
    await fire_after(hass, RESTORE_RETRY_DELAY + 1)

    assert mock_panel.commands == ["set_time", "orientation 0", "gif"]
    assert mock_panel.image is not None


@pytest.mark.usefixtures("cat")
async def test_power_cycle_brings_the_image_back(
    hass: HomeAssistant, mock_panel: FakePanel, mock_config_entry: MockConfigEntry
) -> None:
    """After a power cycle the image is back, not the built-in GIFs (F9.4)."""
    controller = await start(hass, mock_config_entry)
    await controller.async_play_media(CAT.media_id)

    mock_panel.lose_power()
    await hass.async_block_till_done()
    mock_panel.writes.clear()
    mock_panel.image = None
    mock_panel.power_on()
    await settle(hass)

    assert mock_panel.commands == ["set_time", "orientation 0", "gif", FIRMWARE]
    assert mock_panel.image is not None


@pytest.mark.usefixtures("cat")
async def test_power_on_keeps_the_image(
    hass: HomeAssistant, mock_panel: FakePanel, mock_config_entry: MockConfigEntry
) -> None:
    """The panel keeps the image while the screen is off: on is enough."""
    controller = await start(hass, mock_config_entry)
    await controller.async_play_media(CAT.media_id)
    mock_panel.writes.clear()

    await controller.async_set_power(False)
    await controller.async_set_power(True)

    assert mock_panel.commands == ["power off", "power on"]
    assert hass.states.get(PLAYER).state == "playing"


@pytest.mark.usefixtures("cat")
async def test_power_on_after_a_power_cycle_sends_the_image(
    hass: HomeAssistant, mock_panel: FakePanel, mock_config_entry: MockConfigEntry
) -> None:
    """A power cycle with the screen off loses the image: on sends it again."""
    controller = await start(hass, mock_config_entry)
    await controller.async_play_media(CAT.media_id)
    await controller.async_set_power(False)

    mock_panel.lose_power()
    await hass.async_block_till_done()
    mock_panel.writes.clear()
    mock_panel.power_on()
    await settle(hass)
    assert mock_panel.commands == ["set_time", "orientation 0", "power off", FIRMWARE]
    assert not mock_panel.screen_on

    mock_panel.writes.clear()
    await controller.async_set_power(True)

    assert mock_panel.commands == ["gif"]
    assert mock_panel.screen_on


@pytest.mark.parametrize(
    ("command", "sent"),
    [
        (lambda controller: controller.async_set_brightness(40), "brightness 40"),
        (lambda controller: controller.async_set_orientation(2), "orientation 2"),
    ],
)
@pytest.mark.usefixtures("cat")
async def test_waking_the_screen_shows_the_image(
    hass: HomeAssistant,
    hass_storage: dict,
    mock_panel: FakePanel,
    mock_config_entry: MockConfigEntry,
    command: Callable,
    sent: str,
) -> None:
    """Woken by brightness or orientation (check V1), the panel gets the image it lacks."""
    save_state(
        hass_storage, mock_config_entry, dataclasses.replace(SHOWING_CAT, power=False)
    )
    controller = await start(hass, mock_config_entry)
    mock_panel.writes.clear()

    await command(controller)
    assert mock_panel.commands == [sent, "gif"]
    assert controller.state.power

    # The panel has it now, and keeps it while the screen is off
    await controller.async_set_power(False)
    mock_panel.writes.clear()
    await command(controller)
    assert mock_panel.commands == [sent]


async def test_power_on_falls_back_to_the_clock(
    hass: HomeAssistant,
    hass_storage: dict,
    config_dir: Path,
    mock_panel: FakePanel,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Turning on with an image that's gone shows the clock, as the restore does."""
    save_state(
        hass_storage, mock_config_entry, dataclasses.replace(SHOWING_CAT, power=False)
    )
    controller = await start(hass, mock_config_entry)
    mock_panel.writes.clear()

    await controller.async_set_power(True)

    assert mock_panel.commands == ["set_time", CLOCK]
    assert controller.state.mode is Mode.CLOCK
    assert controller.state.power


async def test_image_fit_sends_the_image_shown_again(
    hass: HomeAssistant,
    config_dir: Path,
    mock_panel: FakePanel,
    mock_config_entry: MockConfigEntry,
) -> None:
    """While the image is shown, a new fit sends it again at once (F8.4)."""
    (config_dir / "www" / "wide.png").write_bytes(still("PNG", (64, 32)))
    controller = await start(hass, mock_config_entry)
    await controller.async_play_media("/local/wide.png")
    assert mock_panel.shown.convert("RGB").getpixel((0, 0)) == (0, 255, 0)
    mock_panel.writes.clear()

    await controller.async_set_image_fit(ImageFit.FIT)

    assert mock_panel.commands == ["png"]
    assert mock_panel.shown.convert("RGB").getpixel((0, 0)) == (0, 0, 0)

    # The panel has it already
    mock_panel.writes.clear()
    await controller.async_set_image_fit(ImageFit.FIT)
    assert mock_panel.commands == []


@pytest.mark.parametrize(
    "state",
    [
        DisplayState(mode=Mode.CLOCK, image=CAT),
        dataclasses.replace(SHOWING_CAT, power=False),
    ],
    ids=["clock", "screen off"],
)
@pytest.mark.usefixtures("cat")
async def test_image_fit_waits_while_the_image_is_hidden(
    hass: HomeAssistant,
    hass_storage: dict,
    mock_panel: FakePanel,
    mock_config_entry: MockConfigEntry,
    state: DisplayState,
) -> None:
    """Hidden, the image isn't sent: it would replace the content or turn the screen on (D10)."""
    save_state(hass_storage, mock_config_entry, state)
    controller = await start(hass, mock_config_entry)
    mock_panel.writes.clear()

    await controller.async_set_image_fit(ImageFit.FIT)

    assert mock_panel.commands == []
    assert controller.state.image_fit is ImageFit.FIT


@pytest.mark.usefixtures("cat")
async def test_image_fit_waits_for_the_connection(
    hass: HomeAssistant, mock_panel: FakePanel, mock_config_entry: MockConfigEntry
) -> None:
    """Disconnected, the fit is saved without connecting; the restore uses it."""
    controller = await start(hass, mock_config_entry)
    await controller.async_play_media(CAT.media_id)
    mock_panel.lose_power()
    await hass.async_block_till_done()
    attempts = mock_panel.connect_attempts

    await controller.async_set_image_fit(ImageFit.FIT)

    assert mock_panel.connect_attempts == attempts
    mock_panel.writes.clear()
    mock_panel.power_on()
    await settle(hass)
    assert mock_panel.commands == ["set_time", "orientation 0", "gif", FIRMWARE]


async def test_image_fit_with_a_source_gone(
    hass: HomeAssistant,
    cat: Path,
    mock_panel: FakePanel,
    mock_config_entry: MockConfigEntry,
) -> None:
    """If the image can't be read any more, the error shows; the fit is kept."""
    controller = await start(hass, mock_config_entry)
    await controller.async_play_media(CAT.media_id)
    await hass.async_add_executor_job(cat.unlink)
    mock_panel.writes.clear()

    with pytest.raises(HomeAssistantError) as err:
        await controller.async_set_image_fit(ImageFit.FIT)

    assert err.value.translation_key == "image_unavailable"
    assert controller.state.image_fit is ImageFit.FIT
    assert controller.state.mode is Mode.IMAGE
    assert mock_panel.writes == []


@pytest.mark.usefixtures("cat")
async def test_commands_wait_for_a_transfer(
    hass: HomeAssistant, mock_panel: FakePanel, mock_config_entry: MockConfigEntry
) -> None:
    """A brightness change during a transfer goes right after it, without breaking it (F8.10)."""
    controller = await start(hass, mock_config_entry)
    mock_panel.writes.clear()
    loop = asyncio.get_running_loop()

    def slow_window(data: bytes) -> list[bytes]:
        if describe(data) == "gif":
            status = mock_panel.receive_window(data)
            loop.call_later(0.05, mock_panel.client.notify, ack(data, status))
            return []
        return mock_panel.answer(data)

    mock_panel.responder = slow_window
    play = asyncio.create_task(controller.async_play_media(CAT.media_id))
    await wait_for(lambda: mock_panel.commands == ["gif"])
    assert hass.states.get(PLAYER).state == "buffering"

    await controller.async_set_brightness(40)

    assert mock_panel.commands == ["gif", "brightness 40"]
    await play
    assert controller.state.mode is Mode.IMAGE


@pytest.mark.usefixtures("cat", "no_ack_wait")
async def test_failed_transfer_keeps_the_state(
    hass: HomeAssistant, mock_panel: FakePanel, mock_config_entry: MockConfigEntry
) -> None:
    """An image the panel doesn't acknowledge is a command error; nothing changes."""
    controller = await start(hass, mock_config_entry)
    mock_panel.responder = ignore("gif", mock_panel)

    with pytest.raises(HomeAssistantError) as err:
        await controller.async_play_media(CAT.media_id)

    assert err.value.translation_key == "command_failed"
    assert controller.state == DisplayState()
    assert hass.states.get(PLAYER).state == "idle"


@pytest.mark.parametrize(("rejections", "sent"), [(1, ["gif", "gif"]), (2, [])])
@pytest.mark.usefixtures("cat")
async def test_rejected_image_is_sent_again(
    hass: HomeAssistant,
    mock_panel: FakePanel,
    mock_config_entry: MockConfigEntry,
    rejections: int,
    sent: list[str],
) -> None:
    """A transfer the panel rejects gets one more try, then fails visibly (V13)."""
    controller = await start(hass, mock_config_entry)
    mock_panel.writes.clear()
    mock_panel.rejecting["gif"] = rejections

    if sent:
        await controller.async_play_media(CAT.media_id)
        assert controller.state.mode is Mode.IMAGE
    else:
        with pytest.raises(HomeAssistantError) as err:
            await controller.async_play_media(CAT.media_id)
        assert err.value.translation_key == "command_failed"
        assert "rejected image" in err.value.translation_placeholders["error"]
        assert controller.state == DisplayState()

    assert mock_panel.commands == ["gif", "gif"]
    assert (mock_panel.image is not None) == bool(sent)


async def test_media_source_image_survives_a_restart(
    hass: HomeAssistant,
    hass_storage: dict,
    config_dir: Path,
    mock_panel: FakePanel,
    mock_config_entry: MockConfigEntry,
) -> None:
    """A Media browser image comes back after a restart: its id is kept, not its URL."""
    (config_dir / "media" / "cat.gif").write_bytes(gif())
    controller = await start(hass, mock_config_entry)
    await controller.async_play_media(
        "media-source://media_source/local/cat.gif", PLAYER
    )

    assert await hass.config_entries.async_reload(mock_config_entry.entry_id)
    mock_panel.writes.clear()
    await settle(hass)

    assert hass_storage[store_key(mock_config_entry)]["data"]["image"] == {
        "media_id": "media-source://media_source/local/cat.gif",
        "title": "cat.gif",
    }
    assert mock_panel.commands == ["set_time", "orientation 0", "gif", FIRMWARE]


async def disconnected_controller(
    hass: HomeAssistant, entry: MockConfigEntry
) -> IPixelController:
    """Set up a display and free the panel, which then advertises (check V4)."""
    await setup_entry(hass, entry)
    controller: IPixelController = entry.runtime_data
    await controller.async_disconnect()
    await hass.async_block_till_done(wait_background_tasks=True)
    return controller


async def test_signal_strength_starts_from_the_bluetooth_history(
    hass: HomeAssistant, mock_panel: FakePanel, mock_config_entry: MockConfigEntry
) -> None:
    """The panel goes silent once connected: HA's history gives the value."""
    await setup_entry(hass, mock_config_entry)

    assert mock_config_entry.runtime_data.rssi == RSSI


async def test_signal_strength_unknown_without_a_history(
    hass: HomeAssistant, mock_panel: FakePanel, mock_config_entry: MockConfigEntry
) -> None:
    """Nothing is known about a panel HA's Bluetooth never heard."""
    mock_panel.present = False

    await setup_entry(hass, mock_config_entry)

    assert mock_config_entry.runtime_data.rssi is None


async def test_signal_strength_writes_are_limited(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    mock_panel: FakePanel,
    mock_config_entry: MockConfigEntry,
) -> None:
    """One write per interval, however much the RSSI swings (plan §4.2)."""
    controller = await disconnected_controller(hass, mock_config_entry)
    writes: list[int | None] = []
    controller.async_add_listener(lambda: writes.append(controller.rssi))

    # The first advertisement after a while is written at once
    mock_panel.advertise(rssi=-72)
    assert writes == [-72]

    writes.clear()
    for rssi in (-67, -72, -60, -73):
        mock_panel.advertise(rssi=rssi)
    assert writes == []
    assert controller.rssi == -72

    # The strongest value of the interval, not the latest
    freezer.tick(RSSI_WRITE_INTERVAL + 1)
    mock_panel.advertise(rssi=-74)
    assert writes == [-60]

    # The next interval starts over
    writes.clear()
    freezer.tick(RSSI_WRITE_INTERVAL + 1)
    mock_panel.advertise(rssi=-74)
    assert writes == [-74]

    # An unchanged value isn't written again
    writes.clear()
    freezer.tick(RSSI_WRITE_INTERVAL + 1)
    mock_panel.advertise(rssi=-74)
    assert writes == []


async def test_signal_strength_uses_the_strongest_scanner(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    mock_panel: FakePanel,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Each scanner reports its own RSSI: the strongest one counts."""
    controller = await disconnected_controller(hass, mock_config_entry)
    mock_panel.advertise(rssi=-80, source="adapter")

    mock_panel.advertise(rssi=-60, source="proxy")
    mock_panel.advertise(rssi=-80, source="adapter")
    freezer.tick(RSSI_WRITE_INTERVAL + 1)
    mock_panel.advertise(rssi=-80, source="adapter")
    assert controller.rssi == -60

    # The proxy went away: the adapter is all that's left
    freezer.tick(RSSI_WRITE_INTERVAL + 1)
    mock_panel.advertise(rssi=-80, source="adapter")
    assert controller.rssi == -80


async def test_signal_strength_ignores_scanners_that_cant_connect(
    hass: HomeAssistant, mock_panel: FakePanel, mock_config_entry: MockConfigEntry
) -> None:
    """A passive scanner isn't a path HA could connect through."""
    controller = await disconnected_controller(hass, mock_config_entry)

    mock_panel.advertise(rssi=-40, connectable=False)

    assert controller.rssi == RSSI


async def test_signal_strength_keeps_its_value_while_connected(
    hass: HomeAssistant, mock_panel: FakePanel, mock_config_entry: MockConfigEntry
) -> None:
    """The panel is silent while connected (check V4): the last value stays."""
    controller = await disconnected_controller(hass, mock_config_entry)
    mock_panel.advertise(rssi=-70)

    await controller.async_set_auto_reconnect(True)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert controller.connected
    assert controller.rssi == -70


async def test_adapter_is_kept_after_disconnecting(
    hass: HomeAssistant, mock_panel: FakePanel, mock_config_entry: MockConfigEntry
) -> None:
    """Diagnostics can tell which path a dropped connection used."""
    await setup_entry(hass, mock_config_entry)
    controller: IPixelController = mock_config_entry.runtime_data
    assert controller.adapter == ADAPTER

    mock_panel.lose_power()
    await hass.async_block_till_done(wait_background_tasks=True)

    assert not controller.connected
    assert controller.adapter == ADAPTER


# Panel identity (02-fixes plan §3.5-§3.7)


def device(hass: HomeAssistant, entry: MockConfigEntry) -> dr.DeviceEntry:
    """Return the display's device."""
    found = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, ADDRESS), entry.entry_id
    )
    assert found is not None
    return found


async def reconnect(hass: HomeAssistant, panel: FakePanel) -> None:
    """Cut the panel's power and give it back, waiting for the reconnection."""
    panel.lose_power()
    await hass.async_block_till_done()
    panel.writes.clear()
    panel.power_on()
    await settle(hass)


async def test_firmware_version_on_the_device_page(
    hass: HomeAssistant, mock_panel: FakePanel, mock_config_entry: MockConfigEntry
) -> None:
    """The firmware is read after the restore: the MCU version is the device's."""
    controller = await start(hass, mock_config_entry)

    assert mock_panel.commands == [*DEFAULT_RESTORE, FIRMWARE]
    assert controller.firmware == protocol.FirmwareVersions(mcu="11.03", wifi="7.02")
    assert device(hass, mock_config_entry).sw_version == "11.03"


async def test_firmware_is_read_once_per_connection(
    hass: HomeAssistant, mock_panel: FakePanel, mock_config_entry: MockConfigEntry
) -> None:
    """Another restore on the same connection skips it, a new connection reads it."""
    controller = await start(hass, mock_config_entry)
    await controller.async_show_clock()
    # A clock option the panel rejects calls for a restore before the next command
    mock_panel.rejecting = {"clock": 1}
    with pytest.raises(HomeAssistantError):
        await controller.async_set_clock(style=2)
    mock_panel.writes.clear()

    await controller.async_set_brightness(40)
    assert mock_panel.commands == [
        "set_time",
        "orientation 0",
        "clock 2 24h date",
        "brightness 40",
    ]

    mock_panel.firmware_frame = bytes.fromhex("08 00 05 80 0b 04 07 02")
    await reconnect(hass, mock_panel)
    assert mock_panel.commands[-1] == FIRMWARE
    assert device(hass, mock_config_entry).sw_version == "11.04"


@pytest.mark.usefixtures("no_ack_wait")
@pytest.mark.parametrize(
    "reply", [None, bytes.fromhex("06 00 05 80 0b 03")], ids=["none", "short"]
)
async def test_firmware_not_told_isnt_asked_again(
    hass: HomeAssistant,
    mock_panel: FakePanel,
    mock_config_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
    reply: bytes | None,
) -> None:
    """A panel that doesn't tell its versions costs the wait only once.

    The restore isn't affected: the screen already has its content.
    """
    caplog.set_level(logging.DEBUG)
    mock_panel.firmware_frame = reply
    controller = await start(hass, mock_config_entry)

    assert "doesn't tell its firmware versions, not asking again" in caplog.text
    assert controller.connected
    assert controller.last_error is None
    assert controller.firmware is None
    assert controller.firmware_frame == reply
    assert device(hass, mock_config_entry).sw_version is None

    await reconnect(hass, mock_panel)
    assert mock_panel.commands == DEFAULT_RESTORE


async def test_firmware_read_cut_by_a_drop_is_asked_again(
    hass: HomeAssistant, mock_panel: FakePanel, mock_config_entry: MockConfigEntry
) -> None:
    """A connection lost during the read leaves it to the next connection."""

    def drop_at_the_firmware_read(data: bytes) -> list[bytes]:
        if describe(data) != FIRMWARE:
            return mock_panel.answer(data)
        asyncio.get_running_loop().call_soon(mock_panel.client.drop)
        return []

    mock_panel.responder = drop_at_the_firmware_read
    controller = await start(hass, mock_config_entry)
    assert not controller.connected
    assert controller.firmware is None

    mock_panel.responder = mock_panel.answer
    mock_panel.writes.clear()
    mock_panel.advertise()
    await settle(hass)

    assert mock_panel.commands == [*DEFAULT_RESTORE, FIRMWARE]
    assert controller.firmware is not None


async def test_product_id_from_the_last_advertisement(
    hass: HomeAssistant, mock_panel: FakePanel, mock_config_entry: MockConfigEntry
) -> None:
    """An entry without the product id gets it at startup.

    The panel is silent once connected (check V4): HA's last advertisement
    has it.
    """
    assert CONF_PRODUCT_ID not in mock_config_entry.data

    controller = await start(hass, mock_config_entry)

    assert mock_config_entry.data[CONF_PRODUCT_ID] == PRODUCT_ID
    assert device(hass, mock_config_entry).model_id == PRODUCT_ID
    assert controller.advertised == protocol.AdvertisedIdentity(
        cid="0007", pid="02", device_type=0x81
    )


async def test_product_id_is_written_only_when_it_changes(
    hass: HomeAssistant, mock_panel: FakePanel, mock_config_entry: MockConfigEntry
) -> None:
    """Every advertisement is read, from any scanner: only a new id is saved."""
    await disconnected_controller(hass, mock_config_entry)

    with patch.object(
        hass.config_entries,
        "async_update_entry",
        wraps=hass.config_entries.async_update_entry,
    ) as update_entry:
        mock_panel.advertise()
        mock_panel.advertise(connectable=False)
        # Without one, the last product id stays
        mock_panel.advertise(manufacturer_data={})
        assert not update_entry.called

        mock_panel.advertise(
            connectable=False,
            manufacturer_data={MANUFACTURER_ID: bytes.fromhex("00 72 00 07 03 00 81")},
        )

    assert update_entry.call_count == 1
    assert mock_config_entry.data[CONF_PRODUCT_ID] == "000703"
    assert device(hass, mock_config_entry).model_id == "000703"


@pytest.mark.parametrize(
    ("flag", "warnings"), [(0, 0), (1, 1)], ids=["unlocked", "locked"]
)
async def test_password_flag(
    hass: HomeAssistant,
    mock_panel: FakePanel,
    mock_config_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
    flag: int,
    warnings: int,
) -> None:
    """A locked panel gets a warning per connection, and commands still go (D16)."""
    mock_panel.info_frame = INFO_FRAME[:10] + bytes([flag]) + INFO_FRAME[11:]
    controller = await start(hass, mock_config_entry)
    await controller.async_sync_time()
    await controller.async_set_brightness(40)

    assert controller.password_protected is bool(flag)
    assert caplog.text.count(LOCKED) == warnings
    assert controller.state.brightness == 40

    await reconnect(hass, mock_panel)
    assert caplog.text.count(LOCKED) == 2 * warnings
