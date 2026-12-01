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

    def _on_button_pressed(self, button: Button) -> None:
        """Record a press and start hold detection."""
        stop_event = threading.Event()
        with self._lock:
            self._press_time[button] = time.monotonic()
            self._hold_fired[button] = False
            self._hold_stop[button] = stop_event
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
                self._hold_fired[button] = True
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
        """Handle release: short press only if the hold never fired."""
        with self._lock:
            stop_event = self._hold_stop.get(button)
            if stop_event is not None:
                stop_event.set()
            hold_fired = self._hold_fired.get(button, False)
            press_time = self._press_time.get(button)
        if press_time is None:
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
