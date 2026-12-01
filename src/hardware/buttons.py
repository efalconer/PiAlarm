"""Button handler for PiAlarm - GPIO button input with debouncing and long-press."""

import logging
import threading
import time
from typing import Callable
from enum import Enum

logger = logging.getLogger(__name__)

# Long-press (hold) detection: a press held this long counts as a hold.
DEFAULT_HOLD_TIME = 0.8
# While a button is held past the threshold, a repeating hold callback
# fires this often. Non-repeating holds (the default) fire once only.
HOLD_REPEAT_INTERVAL = 0.3

# Try to import gpiozero, fall back to mock for development
try:
    from gpiozero import Button as GPIOButton
    from gpiozero.exc import BadPinFactory
    GPIO_AVAILABLE = True
except ImportError:
    GPIO_AVAILABLE = False
    logger.warning("gpiozero not available - buttons will be simulated")


class Button(Enum):
    """Available physical buttons."""

    SNOOZE = 17
    DISMISS = 27
    FORECAST = 22
    MESSAGES = 23
    MUSIC = 5


class ButtonHandler:
    """Handles physical button input via GPIO."""

    def __init__(self):
        self._callbacks: dict[Button, Callable[[], None]] = {}
        self._hold_callbacks: dict[Button, Callable[[], None]] = {}
        self._hold_times: dict[Button, float] = {}
        self._hold_repeat: dict[Button, bool] = {}
        self._buttons: dict[Button, "GPIOButton"] = {}
        self._initialized = False
        # Hold tracking (guarded by _lock): press time, whether the hold
        # callback has fired for the current press, and a stop event for
        # the hold thread.
        self._lock = threading.Lock()
        self._press_time: dict[Button, float] = {}
        self._hold_fired: dict[Button, bool] = {}
        self._hold_stop: dict[Button, threading.Event] = {}
        self._pressed: set[Button] = set()
        # Two-button combo holds (e.g. Snooze + Dismiss = safe
        # shutdown, Forecast + Messages = Wi-Fi reset). Several
        # combos may be registered at once, each with its own state,
        # so a second combo never overwrites the first. While a combo
        # is in progress, the individual holds of its buttons must
        # not fire and neither button's short press may fire on
        # release — a cancelled combo is a complete no-op.
        # key: frozenset(buttons) -> state dict
        self._combos: dict[frozenset, dict] = {}
        # Buttons currently suppressed because they belong to a combo
        # that started (kept until each button is released).
        self._combo_suppress: set[Button] = set()

    def initialize(self) -> bool:
        """Initialize GPIO for button input."""
        if not GPIO_AVAILABLE:
            logger.info("Button handler running in simulation mode")
            self._initialized = True
            return True

        try:
            for button in Button:
                gpio_button = GPIOButton(
                    button.value,
                    pull_up=True,
                    bounce_time=0.1,
                )
                gpio_button.when_pressed = lambda b=button: self._on_button_pressed(b)
                gpio_button.when_released = lambda b=button: self._on_button_released(b)
                self._buttons[button] = gpio_button

            self._initialized = True
            logger.info("Button handler initialized")
            return True
        except BadPinFactory as e:
            logger.info("Button handler running in simulation mode (no GPIO available)")
            self._initialized = True
            return True
        except Exception as e:
            logger.error(f"Failed to initialize buttons: {e}")
            return False

    def shutdown(self) -> None:
        """Clean up GPIO resources."""
        if self._buttons:
            for gpio_button in self._buttons.values():
                gpio_button.close()
            self._buttons.clear()
            logger.info("Button handler shutdown")
        self._initialized = False

    def set_callback(self, button: Button, callback: Callable[[], None]) -> None:
        """Set callback for a button press."""
        self._callbacks[button] = callback

    def set_hold_callback(
        self,
        button: Button,
        callback: Callable[[], None],
        hold_time: float = DEFAULT_HOLD_TIME,
        repeat: bool = False,
    ) -> None:
        """Set callback for a long-press (hold) on a button.

        The callback fires once the button has been held for hold_time.
        With repeat=True it then repeats every HOLD_REPEAT_INTERVAL
        while the button stays held; with repeat=False (default) it
        fires once only. A hold never also fires the short-press
        callback.
        """
        self._hold_callbacks[button] = callback
        self._hold_times[button] = hold_time
        self._hold_repeat[button] = repeat

    def set_combo_hold_callback(
        self,
        buttons,
        on_start: Callable[[], None] | None = None,
        on_complete: Callable[[], None] | None = None,
        on_cancel: Callable[[], None] | None = None,
        hold_time: float = 3.0,
        guard: Callable[[], bool] | None = None,
    ) -> None:
        """Register a two-(or more-)button combo hold.

        When every button in `buttons` is held at the same time,
        `on_start` fires immediately (so the caller can show a
        countdown / cancel prompt), `on_complete` fires once they
        have all been held for `hold_time`, and `on_cancel` fires if
        any of them is released first. `guard`, if given, is checked
        when the combo would start — returning False means the combo
        does not start at all and the buttons behave individually
        (used to forbid shutdown while an alarm is ringing, or
        Wi-Fi reset in music/volume/alarm-nudge mode).

        Several combos may be registered; each keeps its own state.
        While a combo is in progress, the individual hold callbacks
        of its buttons are suppressed, and releasing any combo button
        never fires its short-press callback.
        """
        key = frozenset(buttons)
        self._combos[key] = {
            "on_start": on_start,
            "on_complete": on_complete,
            "on_cancel": on_cancel,
            "hold_time": hold_time,
            "guard": guard,
            "active": False,
            "fired": False,
            "stop": None,
        }

    def abort_combo(self, buttons=None) -> None:
        """Abort an in-progress combo (e.g. an alarm started ringing
        mid-hold). The combo thread reports the cancel; releases of
        the combo buttons stay suppressed. With no `buttons`, aborts
        every active combo."""
        with self._lock:
            keys = [frozenset(buttons)] if buttons else list(self._combos)
            stops = [
                self._combos[k]["stop"]
                for k in keys
                if k in self._combos and self._combos[k]["stop"] is not None
            ]
        for stop_event in stops:
            stop_event.set()

    def _start_combo(self, key: frozenset) -> None:
        """Begin combo tracking and fire on_start. Called with the
        combo buttons all currently pressed."""
        stop_event = threading.Event()
        with self._lock:
            state = self._combos.get(key)
            if state is None or state["active"]:
                return
            state["active"] = True
            state["fired"] = False
            state["stop"] = stop_event
            self._combo_suppress |= set(key)
        if state["on_start"]:
            try:
                state["on_start"]()
            except Exception as e:
                logger.error(f"Error in combo start callback: {e}")
        threading.Thread(
            target=self._combo_loop,
            args=(key, stop_event),
            daemon=True,
        ).start()

    def _combo_loop(self, key: frozenset, stop_event: threading.Event) -> None:
        """Wait out the combo hold time, then complete — or cancel
        if any combo button is released first. Only this thread
        calls on_complete / on_cancel, exactly once."""
        with self._lock:
            state = self._combos.get(key)
            hold_time = state["hold_time"] if state else 3.0
        deadline = time.monotonic() + hold_time
        while time.monotonic() < deadline:
            if stop_event.wait(timeout=0.05):
                self._combo_cancel(key)
                return
            with self._lock:
                if not key <= self._pressed:
                    self._combo_cancel(key)
                    return
        # Hold time reached — but a release at the same instant wins.
        if stop_event.is_set():
            self._combo_cancel(key)
            return
        with self._lock:
            if not key <= self._pressed:
                self._combo_cancel(key)
                return
            state = self._combos.get(key)
            if state is None:
                return
            state["fired"] = True
            state["active"] = False
            state["stop"] = None
        if state["on_complete"]:
            try:
                state["on_complete"]()
            except Exception as e:
                logger.error(f"Error in combo complete callback: {e}")

    def _combo_cancel(self, key: frozenset) -> None:
        """Report a cancelled combo once, and clear combo state.
        The per-button release suppression is kept separately in
        _combo_suppress, so each button's release still stays a
        no-op even though the combo is over."""
        with self._lock:
            state = self._combos.get(key)
            if state is None or not state["active"]:
                return
            state["active"] = False
            state["stop"] = None
        if state["on_cancel"]:
            try:
                state["on_cancel"]()
            except Exception as e:
                logger.error(f"Error in combo cancel callback: {e}")

    def _in_active_combo(self, button: Button) -> bool:
        """True if `button` belongs to a combo currently in progress."""
        return any(
            state["active"] and button in key
            for key, state in self._combos.items()
        )

    def _on_button_pressed(self, button: Button) -> None:
        """Record a press and start hold detection."""
        stop_event = threading.Event()
        with self._lock:
            self._pressed.add(button)
            self._press_time[button] = time.monotonic()
            self._hold_fired[button] = False
            self._hold_stop[button] = stop_event
            ready = [
                key
                for key, state in self._combos.items()
                if key <= self._pressed and not state["active"]
            ]
        for key in ready:
            # Guard runs outside the lock: it may read app state.
            guard = self._combos[key]["guard"]
            if guard is not None and not guard():
                continue
            self._start_combo(key)
        if button in self._hold_callbacks:
            threading.Thread(
                target=self._hold_loop,
                args=(button, stop_event),
                daemon=True,
            ).start()

    def _hold_loop(self, button: Button, stop_event: threading.Event) -> None:
        """Fire the hold callback once past the threshold, then either
        wait for release (repeat=False) or repeat while held."""
        hold_time = self._hold_times.get(button, DEFAULT_HOLD_TIME)
        if stop_event.wait(timeout=hold_time):
            return
        while True:
            # Atomically check we are still held and mark the hold as fired,
            # so the release handler knows not to fire the short-press action.
            with self._lock:
                if stop_event.is_set():
                    return
                # A combo involving this button is in progress (e.g. the
                # other combo button was pressed while this one was held):
                # the individual hold must not fire — no volume,
                # alarm-nudge, forecast or message while a combo
                # countdown is up. Mark the hold as fired so the
                # release stays a no-op, then just wait for the release.
                if self._in_active_combo(button):
                    self._hold_fired[button] = True
                    combo_suppressed = True
                else:
                    self._hold_fired[button] = True
                    combo_suppressed = False
            if combo_suppressed:
                stop_event.wait()
                return
            callback = self._hold_callbacks.get(button)
            if callback:
                try:
                    callback()
                except Exception as e:
                    logger.error(f"Error in button hold callback: {e}")
            if not self._hold_repeat.get(button, False):
                # Fire once only; block until the button is released.
                stop_event.wait()
                return
            if stop_event.wait(timeout=HOLD_REPEAT_INTERVAL):
                return

    def _on_button_released(self, button: Button) -> None:
        """Handle release: short press only if the hold never fired
        and the button was not part of a combo hold (a cancelled
        combo is a complete no-op — no snooze, no dismiss, no
        forecast, no message)."""
        with self._lock:
            stop_event = self._hold_stop.get(button)
            if stop_event is not None:
                stop_event.set()
            # Releasing a combo button also stops the combo wait, so
            # the cancel fires promptly (the loop's pressed-set check
            # is the backstop).
            for key, state in self._combos.items():
                if button in key and state["stop"] is not None:
                    state["stop"].set()
            hold_fired = self._hold_fired.get(button, False)
            press_time = self._press_time.get(button)
            self._pressed.discard(button)
            in_combo = button in self._combo_suppress
            if in_combo:
                self._combo_suppress.discard(button)
        if press_time is None:
            return
        if in_combo:
            return
        if not hold_fired:
            self._handle_press(button)

    def _handle_press(self, button: Button) -> None:
        """Handle a button press event."""
        logger.debug(f"Button pressed: {button.name}")
        callback = self._callbacks.get(button)
        if callback:
            try:
                callback()
            except Exception as e:
                logger.error(f"Error in button callback: {e}")

    def simulate_press(self, button: Button, hold_seconds: float = 0.0) -> None:
        """Simulate a button press (for testing/web interface).

        hold_seconds > 0 simulates holding the button that long, which
        exercises the same hold path as a real long-press.
        """
        self._on_button_pressed(button)
        if hold_seconds > 0:
            time.sleep(hold_seconds)
        self._on_button_released(button)


# Global instance
_button_handler: ButtonHandler | None = None


def get_button_handler() -> ButtonHandler:
    """Get the global button handler instance."""
    global _button_handler
    if _button_handler is None:
        _button_handler = ButtonHandler()
    return _button_handler
