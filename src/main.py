"""PiAlarm - Main application entry point."""

import logging
import math
import signal
import subprocess
import sys
import threading
import time

from src.config import get_config
from src.services.time_service import get_time_service
from src.services.weather_service import get_weather_service
from src.services.alarm_service import get_alarm_service
from src.services.audio_service import get_audio_service
from src.services.message_service import get_message_service
from src.services.wifi_service import get_wifi_service
from src.hardware.buttons import get_button_handler, Button
from src.hardware.display import get_display, set_display, DisplayData, ConsoleDisplay, WaveshareOLED
from src.web.app import run_web_server

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)

# Volume mode: hold Snooze this long to enter it, step size per press,
# and how long it stays on screen with no volume change before exiting.
VOLUME_HOLD_TIME = 0.8
VOLUME_STEP = 0.1
VOLUME_TIMEOUT_SECONDS = 5.0

# Alarm-nudge mode: same hold as volume mode, but only outside music
# mode. Bump step per Forecast/Messages press, and how long the alarm
# screen stays up with no button press before exiting.
ALARM_HOLD_TIME = 0.8
ALARM_BUMP_MINUTES = 15
ALARM_TIMEOUT_SECONDS = 10.0

# Safe shutdown: hold Snooze + Dismiss together this long to power
# the Pi off. Releasing either button before then cancels it.
SHUTDOWN_HOLD_TIME = 3.0

# Wi-Fi reset: hold Forecast + Messages together this long, in normal
# clock mode only, to run the nmcli recovery sequence. Releasing
# either button before then cancels it. How long the connected/failed
# result stays on screen before the normal clock returns.
WIFI_HOLD_TIME = 3.0
WIFI_RESULT_SECONDS = 5.0


class PiAlarm:
    """Main application controller."""

    def __init__(self):
        self.config = get_config()
        self.time_service = get_time_service()
        self.weather_service = get_weather_service()
        self.alarm_service = get_alarm_service()
        self.audio_service = get_audio_service()
        self.message_service = get_message_service()
        self.wifi_service = get_wifi_service()
        self.button_handler = get_button_handler()
        self.display = self._init_display()

        self._running = False
        self._web_thread: threading.Thread | None = None
        self._audio_thread: threading.Thread | None = None
        self._time_thread: threading.Thread | None = None
        self._last_weather_update = 0
        self._last_alarm_check = -1
        self._forecast_page = 0  # 0=off, 1=hourly, 2=5-day
        self._showing_message = False
        self._music_mode = False
        self._volume_mode = False
        self._volume_until: float = 0
        self._alarm_mode = False
        self._alarm_until: float = 0
        self._alarm_list: list = []
        self._alarm_index = 0
        self._shutdown_mode = False
        self._shutdown_until: float = 0
        self._shutting_down = False
        self._shutdown_invoked = False
        self._wifi_thread: threading.Thread | None = None
        self._wifi_lock = threading.Lock()
        self._wifi_mode = False  # combo held, countdown on screen
        self._wifi_until: float = 0
        self._wifi_reset_running = False
        self._wifi_status: str = "resetting"
        self._wifi_ip: str | None = None
        self._wifi_result_until: float = 0
        self._no_messages_until: float = 0
        self._review_mode = False
        self._review_messages: list = []
        self._review_index = 0

    def _init_display(self):
        """Initialize the appropriate display based on config."""
        display_type = self.config.display_type

        if display_type == "console":
            logger.info("Using console display")
            display = ConsoleDisplay()
            set_display(display)
            return display

        if display_type == "oled" or display_type == "auto":
            # Try to initialize OLED
            try:
                display = WaveshareOLED(
                    interface=self.config.display_interface,
                    spi_device=self.config.display_spi_device,
                    gpio_dc=self.config.display_gpio_dc,
                    gpio_rst=self.config.display_gpio_rst,
                )
                set_display(display)
                logger.info("Using Waveshare OLED display")
                return display
            except Exception as e:
                if display_type == "oled":
                    logger.error(f"Failed to create OLED display: {e}")
                else:
                    logger.info(f"OLED not available, falling back to console: {e}")

        # Fall back to console
        logger.info("Using console display")
        display = ConsoleDisplay()
        set_display(display)
        return display

    def _draw_base_display(self) -> None:
        """Draw the base clock display immediately.

        Time/date only, from the system clock — no weather, no alarm
        state, no network. Called as soon as the display is up, before
        any slow step (NTP sync, audio init, weather), so the screen
        is never blank while startup waits on something else. Never
        raises: a failed draw must not stop startup.
        """
        try:
            time_data = self.time_service.get_display_data()
            data = DisplayData(
                time=time_data["time"],
                date=time_data["date"],
                hour=time_data["hour"],
                weekday_name=time_data["weekday_name"],
                weather_temp=None,
                weather_condition=None,
                alarm_active=False,
                alarm_label=None,
                alarm_display_text="Wake up Claire!",
                has_unread_messages=self.message_service.has_unread(),
            )
            self.display.update(data)
            logger.info("Base display drawn")
        except Exception as e:
            logger.warning(f"Failed to draw base display: {e}")

    def _init_audio_background(self) -> None:
        """Background-thread worker: init audio, then apply the saved
        volume. AudioService.initialize() is thread-safe, and play()
        lazily initialises anyway, so a slow ALSA/I2S init here only
        delays sound, never the display. Logs on failure; never
        raises."""
        try:
            if self.audio_service.initialize():
                self.audio_service.set_volume(self.config.volume)
            else:
                logger.warning("Audio service failed to initialize")
        except Exception as e:
            logger.warning(f"Background audio init failed: {e}")

    def _sync_time_background(self) -> None:
        """Background-thread worker: NTP sync. Logs its result; never
        raises, and never blocks startup or the display."""
        try:
            synced = self.time_service.sync_time()
            logger.info(f"NTP sync finished: {'ok' if synced else 'failed'}")
        except Exception as e:
            logger.warning(f"Background NTP sync failed: {e}")

    def initialize(self) -> bool:
        """Initialize all services.

        Startup order is deliberate — the display must be visible
        before anything slow runs:
          1. Display init + base clock draw (no network, no audio).
          2. Buttons + callbacks (local GPIO only).
          3. Audio init, NTP sync and weather fetch, all on background
             daemon threads — they fill in later and can never hold
             the screen blank.
        Each step logs with a timestamp, so a future slow start can be
        pinpointed in `journalctl -u pialarm` by the gap between log
        lines.
        """
        logger.info("Initializing PiAlarm...")

        # 1. Display first, and draw the base clock immediately.
        if not self.display.initialize():
            logger.warning("Display failed to initialize")
        else:
            self.display.set_brightness(self.config.display_brightness)
        logger.info("Display initialized")
        self._draw_base_display()

        # 2. Buttons (local only — no network, no audio).
        if not self.button_handler.initialize():
            logger.warning("Button handler failed to initialize")

        # Set up button callbacks
        self.button_handler.set_callback(Button.SNOOZE, self._on_snooze)
        self.button_handler.set_callback(Button.DISMISS, self._on_dismiss)
        self.button_handler.set_callback(Button.FORECAST, self._on_forecast)
        self.button_handler.set_callback(Button.MESSAGES, self._on_messages)
        self.button_handler.set_callback(Button.MUSIC, self._on_music)

        # Hold Snooze in music mode to enter volume mode (fires once,
        # never repeats while held, and never also fires the short press)
        self.button_handler.set_hold_callback(
            Button.SNOOZE, self._on_snooze_hold, hold_time=VOLUME_HOLD_TIME
        )

        # Hold Snooze + Dismiss together for a safe OS shutdown. The
        # combo is suppressed while an alarm is ringing (guard), so
        # Snooze/Dismiss keep working for snooze/dismiss then.
        self.button_handler.set_combo_hold_callback(
            (Button.SNOOZE, Button.DISMISS),
            on_start=self._on_shutdown_combo_start,
            on_complete=self._on_shutdown_combo_complete,
            on_cancel=self._on_shutdown_combo_cancel,
            hold_time=SHUTDOWN_HOLD_TIME,
            guard=lambda: not self.alarm_service.is_alarm_active,
        )

        # Hold Forecast + Messages together to reset Wi-Fi. Normal
        # clock mode only: the guard blocks it in music mode (where
        # they skip tracks), in volume/alarm-nudge mode (where they
        # adjust volume/alarms), and while an alarm is ringing.
        self.button_handler.set_combo_hold_callback(
            (Button.FORECAST, Button.MESSAGES),
            on_start=self._on_wifi_combo_start,
            on_complete=self._on_wifi_combo_complete,
            on_cancel=self._on_wifi_combo_cancel,
            hold_time=WIFI_HOLD_TIME,
            guard=self._wifi_combo_allowed,
        )
        logger.info("Buttons initialized")

        # 3. Slow work in the background. Set the saved volume now so
        # the field is correct even before the mixer is up; the
        # background init applies it to the mixer once it is ready.
        self.audio_service.set_volume(self.config.volume)
        self._audio_thread = threading.Thread(
            target=self._init_audio_background, daemon=True
        )
        self._audio_thread.start()
        self._time_thread = threading.Thread(
            target=self._sync_time_background, daemon=True
        )
        self._time_thread.start()
        logger.info("Background audio init and NTP sync started")

        # Weather fills the cache in the background; the display shows
        # the clock (no weather) until the first fetch lands, and the
        # main loop never blocks on a fetch. Mark this hour as already
        # refreshed so the first main-loop tick does not re-trigger it.
        self.weather_service.refresh_current_async()
        self.weather_service.refresh_forecast_async()
        self._last_weather_update = self.time_service.now().hour
        logger.info("Background weather refresh started")

        logger.info("PiAlarm initialized")
        return True

    def shutdown(self) -> None:
        """Shutdown all services."""
        logger.info("Shutting down PiAlarm...")
        self._running = False

        self.audio_service.shutdown()
        self.button_handler.shutdown()
        self.display.shutdown()

        logger.info("PiAlarm shutdown complete")

    def _on_snooze(self) -> None:
        """Handle snooze button press. Priority: ringing alarm >
        alarm-nudge mode (toggle) > volume mode (exit) > snooze."""
        logger.info("Snooze button pressed")
        if self.alarm_service.is_alarm_active:
            self.alarm_service.snooze()
            return
        if self._alarm_mode:
            self._toggle_nudge_alarm()
            return
        if self._volume_mode:
            self._exit_volume_mode()
            return
        self.alarm_service.snooze()

    def _on_snooze_hold(self) -> None:
        """Handle holding Snooze (~0.8s). While an alarm is active, a
        hold snoozes exactly like a short press. In music mode with no
        alarm active, enter volume mode. Outside music mode with no
        alarm active, enter alarm-nudge mode. Fires once, does not
        repeat, and never also fires the short press."""
        if self.alarm_service.is_alarm_active:
            logger.info("Snooze held — snoozing alarm")
            self.alarm_service.snooze()
            return
        if self._music_mode:
            self._enter_volume_mode()
        else:
            self._enter_alarm_mode()

    # --- Safe shutdown (Snooze + Dismiss held together) ---

    def _shutdown_remaining(self) -> int:
        """Whole seconds left on the shutdown countdown (3, 2, 1)."""
        return max(0, math.ceil(self._shutdown_until - time.monotonic()))

    def _update_shutdown_display(self) -> None:
        """Draw the shutdown countdown screen."""
        self.display.show_shutdown(self._shutdown_remaining())

    def _on_shutdown_combo_start(self) -> None:
        """Both shutdown buttons are held: clear any mode, show the
        3-2-1 countdown, and wait. Releasing either button cancels
        (via _on_shutdown_combo_cancel); completing the hold powers
        the Pi off. Never starts while an alarm is ringing — the
        combo guard already blocks that, and this re-checks."""
        if self.alarm_service.is_alarm_active:
            self.button_handler.abort_combo()
            return
        self._exit_volume_mode()
        self._exit_alarm_mode()
        self._forecast_page = 0
        self._showing_message = False
        self._no_messages_until = 0
        self._review_mode = False
        self._review_messages = []
        self._review_index = 0
        self.display.clear_message()
        self._shutdown_mode = True
        self._shutdown_until = time.monotonic() + SHUTDOWN_HOLD_TIME
        logger.info("Shutdown combo started — hold both buttons 3s to power off")
        self._update_shutdown_display()

    def _on_shutdown_combo_cancel(self) -> None:
        """A shutdown button was released before the hold finished:
        cancel, clear the countdown, and return to the normal clock.
        No snooze, dismiss, volume, or alarm-nudge side effects —
        the button handler suppresses those for combo presses."""
        if not self._shutdown_mode:
            return
        self._shutdown_mode = False
        logger.info("Shutdown cancelled — button released before 3s")
        self.display.clear_message()

    def _on_shutdown_combo_complete(self) -> None:
        """Both buttons held for the full 3s: show the final screen
        and invoke a real OS poweroff. If the OS command fails, log
        it and return to the normal clock instead of hanging on a
        dead screen."""
        if self._shutdown_invoked:
            return
        self._shutdown_mode = False
        self._shutting_down = True
        logger.info("Shutdown combo complete — powering off")
        try:
            self.display.show_shutdown(0)
        except Exception as e:
            logger.warning(f"Failed to draw final shutdown screen: {e}")
        if self._invoke_os_shutdown():
            self._shutdown_invoked = True
            return
        self._shutting_down = False
        logger.error("OS shutdown command failed — returning to normal clock")
        self.display.clear_message()

    def _invoke_os_shutdown(self) -> bool:
        """Invoke a real OS poweroff so the filesystem is synced
        before power is cut. Tries `shutdown -h now`, then
        `systemctl poweroff` if shutdown is unavailable. The service
        runs as root, so no sudo is needed. Returns True if a command
        was accepted (the system is going down, or the command is
        still running past its timeout), False if every attempt
        failed."""
        for cmd in (["shutdown", "-h", "now"], ["systemctl", "poweroff"]):
            try:
                result = subprocess.run(
                    cmd, capture_output=True, text=True, timeout=15
                )
            except FileNotFoundError:
                logger.warning(f"Shutdown command not found: {cmd[0]}")
                continue
            except subprocess.TimeoutExpired:
                # The command is still running past 15s — the system
                # is almost certainly shutting down already.
                logger.info(f"OS shutdown invoked via {' '.join(cmd)} (timed out waiting)")
                return True
            except Exception as e:
                logger.warning(f"Shutdown via {' '.join(cmd)} failed: {e}")
                continue
            if result.returncode == 0:
                logger.info(f"OS shutdown invoked via {' '.join(cmd)}")
                return True
            logger.warning(
                f"Shutdown via {' '.join(cmd)} failed "
                f"(rc={result.returncode}): {result.stderr.strip()}"
            )
        return False

    # --- Wi-Fi reset (Forecast + Messages held together) ---

    def _wifi_combo_allowed(self) -> bool:
        """Guard for the Wi-Fi reset combo: normal clock mode only.
        Not in music mode, volume mode, or alarm-nudge mode, and not
        while an alarm is ringing — Forecast/Messages already have
        jobs in all of those."""
        return (
            not self.alarm_service.is_alarm_active
            and not self._music_mode
            and not self._volume_mode
            and not self._alarm_mode
            and not self._wifi_reset_running
        )

    def _wifi_remaining(self) -> int:
        """Whole seconds left on the Wi-Fi reset countdown (3, 2, 1)."""
        return max(0, math.ceil(self._wifi_until - time.monotonic()))

    def _update_wifi_display(self) -> None:
        """Draw the Wi-Fi reset screen for the current phase:
        countdown while the combo is held, "resetting" while the
        background reset runs, then the result (connected + IP,
        failed, or no saved connection)."""
        with self._wifi_lock:
            running = self._wifi_reset_running
            status = self._wifi_status
            ip = self._wifi_ip
        if self._wifi_mode:
            self.display.show_wifi_reset(self._wifi_remaining(), "countdown")
        elif running:
            self.display.show_wifi_reset(0, "resetting")
        else:
            self.display.show_wifi_reset(0, status, ip)

    def _on_wifi_combo_start(self) -> None:
        """Both Wi-Fi buttons are held: clear any mode, show the
        3-2-1 countdown, and wait. Releasing either button cancels
        (via _on_wifi_combo_cancel); completing the hold runs the
        reset in the background. Re-checks the guard — modes may
        have changed since the combo was registered."""
        if not self._wifi_combo_allowed():
            self.button_handler.abort_combo((Button.FORECAST, Button.MESSAGES))
            return
        self._exit_volume_mode()
        self._exit_alarm_mode()
        self._forecast_page = 0
        self._showing_message = False
        self._no_messages_until = 0
        self._review_mode = False
        self._review_messages = []
        self._review_index = 0
        self.display.clear_message()
        self._wifi_mode = True
        self._wifi_until = time.monotonic() + WIFI_HOLD_TIME
        logger.info("Wi-Fi reset combo started — hold both buttons 3s to reset Wi-Fi")
        self._update_wifi_display()

    def _on_wifi_combo_cancel(self) -> None:
        """A Wi-Fi button was released before the hold finished:
        cancel, clear the countdown, and return to the normal clock.
        No reset, no forecast, no message — the button handler
        suppresses those for combo presses."""
        if not self._wifi_mode:
            return
        self._wifi_mode = False
        logger.info("Wi-Fi reset cancelled — button released before 3s")
        self.display.clear_message()

    def _on_wifi_combo_complete(self) -> None:
        """Both buttons held for the full 3s: start the reset on a
        background daemon thread so the clock keeps ticking while
        nmcli runs. The result is drawn by the main loop."""
        if self._wifi_reset_running:
            return
        self._wifi_mode = False
        with self._wifi_lock:
            self._wifi_reset_running = True
            self._wifi_status = "resetting"
            self._wifi_ip = None
        logger.info("Wi-Fi reset combo complete — resetting Wi-Fi in background")
        self._update_wifi_display()
        self._wifi_thread = threading.Thread(
            target=self._run_wifi_reset_background, daemon=True
        )
        self._wifi_thread.start()

    def _run_wifi_reset_background(self) -> None:
        """Background-thread worker: run the recovery sequence, then
        record the result for the main loop to display for a few
        seconds. Never raises. On success, also kick off a weather
        refresh so the display fills in once the network is back."""
        try:
            success, ip, reason = self.wifi_service.reset_wifi()
        except Exception as e:
            logger.error(f"Wi-Fi reset crashed: {e}")
            success, ip, reason = False, None, "no_ip"
        with self._wifi_lock:
            self._wifi_reset_running = False
            self._wifi_ip = ip
            # Map the service's reason onto a display status:
            # "connected", "no_saved", or "failed" (everything else —
            # nmcli missing, connection-up failed, no IP — is a
            # failure the buttons cannot fix; a reboot is next).
            if success:
                self._wifi_status = "connected"
            elif reason == "no_saved_connection":
                self._wifi_status = "no_saved"
            else:
                self._wifi_status = "failed"
            self._wifi_result_until = time.monotonic() + WIFI_RESULT_SECONDS
        if success:
            logger.info(f"Wi-Fi reset succeeded — IP {ip}")
            try:
                self.weather_service.refresh_current_async()
                self.weather_service.refresh_forecast_async()
            except Exception as e:
                logger.warning(f"Weather refresh after Wi-Fi reset failed: {e}")
        else:
            logger.warning(f"Wi-Fi reset failed ({reason}) — try reboot")

    # --- Alarm-nudge mode ---

    def _current_nudge_alarm(self):
        """The alarm currently shown in alarm-nudge mode, or None."""
        if not self._alarm_list:
            return None
        if 0 <= self._alarm_index < len(self._alarm_list):
            return self._alarm_list[self._alarm_index]
        return None

    def _enter_alarm_mode(self) -> None:
        """Enter alarm-nudge mode, showing the next alarm. The list is
        ordered by next occurrence; the first enabled alarm is shown,
        or the first alarm if none are enabled, or "No alarms" if
        there are none at all."""
        if self._music_mode or self.alarm_service.is_alarm_active:
            return
        self._exit_volume_mode()
        self._alarm_list = self.alarm_service.get_ordered_alarms()
        next_alarm = self.alarm_service.get_next_alarm()
        if next_alarm is not None:
            self._alarm_index = self._alarm_list.index(next_alarm)
        else:
            self._alarm_index = 0
        self._alarm_mode = True
        self._alarm_until = time.monotonic() + ALARM_TIMEOUT_SECONDS
        self._forecast_page = 0
        self._showing_message = False
        self._no_messages_until = 0
        self._review_mode = False
        self._review_messages = []
        self._review_index = 0
        self.display.clear_message()
        logger.info("Alarm-nudge mode entered")
        self._update_alarm_display()

    def _exit_alarm_mode(self) -> None:
        """Exit alarm-nudge mode (back to the normal clock display)."""
        if self._alarm_mode:
            logger.info("Exiting alarm-nudge mode")
        self._alarm_mode = False
        self._alarm_list = []
        self._alarm_index = 0

    def _reset_alarm_timeout(self) -> None:
        """Reset the alarm-mode timeout after a button press/change."""
        self._alarm_until = time.monotonic() + ALARM_TIMEOUT_SECONDS

    def _update_alarm_display(self) -> None:
        """Update display while in alarm-nudge mode."""
        alarm = self._current_nudge_alarm()
        self.display.show_next_alarm(alarm, self._alarm_index + 1, len(self._alarm_list))

    def _bump_nudge_alarm(self, minutes_delta: int) -> None:
        """Bump the shown alarm by +/- minutes and save immediately."""
        alarm = self._current_nudge_alarm()
        if alarm is None:
            return
        updated = self.alarm_service.bump_alarm(alarm, minutes_delta)
        if updated is not None:
            self._alarm_list[self._alarm_index] = updated
        self._reset_alarm_timeout()
        self._update_alarm_display()

    def _toggle_nudge_alarm(self) -> None:
        """Toggle the shown alarm on/off and save immediately."""
        alarm = self._current_nudge_alarm()
        if alarm is None:
            return
        alarm.enabled = not alarm.enabled
        self.alarm_service.update(alarm)
        logger.info(f"Alarm {alarm.id} {'enabled' if alarm.enabled else 'disabled'}")
        self._reset_alarm_timeout()
        self._update_alarm_display()

    def _cycle_nudge_alarm(self) -> None:
        """Cycle to the next alarm in chronological order (wraps)."""
        if not self._alarm_list:
            return
        self._alarm_index = (self._alarm_index + 1) % len(self._alarm_list)
        self._reset_alarm_timeout()
        self._update_alarm_display()

    def _enter_volume_mode(self) -> None:
        """Enter volume mode and show the current volume."""
        if not self._music_mode or self.alarm_service.is_alarm_active:
            return
        self._exit_alarm_mode()
        self._volume_mode = True
        self._volume_until = time.monotonic() + VOLUME_TIMEOUT_SECONDS
        logger.info(f"Volume mode — {int(self.audio_service.get_volume() * 100)}%")
        self._update_volume_display()

    def _exit_volume_mode(self) -> None:
        """Exit volume mode (music keeps playing)."""
        if self._volume_mode:
            logger.info("Exiting volume mode")
        self._volume_mode = False

    def _change_volume(self, delta: float) -> None:
        """Step the volume, persist it, and reset the volume-mode timeout."""
        new_volume = self.audio_service.change_volume(delta)
        self.config.set("volume", new_volume)
        self._volume_until = time.monotonic() + VOLUME_TIMEOUT_SECONDS
        logger.info(f"Volume set to {int(new_volume * 100)}%")
        self._update_volume_display()

    def _on_dismiss(self) -> None:
        """Handle dismiss button press — always returns to main screen."""
        logger.info("Dismiss button pressed")
        if self._alarm_mode:
            # Exit alarm-nudge mode only; dismiss/stop nothing else.
            self._exit_alarm_mode()
            self._forecast_page = 0
            self._showing_message = False
            self._no_messages_until = 0
            self._review_mode = False
            self._review_messages = []
            self._review_index = 0
            self.display.clear_message()
            return
        if self._volume_mode:
            # Exit volume mode only; music keeps playing.
            self._exit_volume_mode()
            self._forecast_page = 0
            self._showing_message = False
            self._no_messages_until = 0
            self._review_mode = False
            self._review_messages = []
            self._review_index = 0
            self.display.clear_message()
            return
        if self._music_mode:
            self.audio_service.stop()
            self._music_mode = False
        elif self.alarm_service.is_alarm_active:
            self.alarm_service.dismiss()
        self._forecast_page = 0
        self._showing_message = False
        self._no_messages_until = 0
        self._review_mode = False
        self._review_messages = []
        self._review_index = 0
        self.display.clear_message()

    def _on_forecast(self) -> None:
        """Handle forecast button press - bump alarm down in
        alarm-nudge mode, volume down in volume mode, otherwise cycle
        forecast pages, or previous track in music mode."""
        if self._alarm_mode:
            logger.info("Forecast button pressed — bump alarm -15 min")
            self._bump_nudge_alarm(-ALARM_BUMP_MINUTES)
            return
        if self._volume_mode:
            logger.info("Forecast button pressed — volume down")
            self._change_volume(-VOLUME_STEP)
            return
        if self._music_mode:
            logger.info("Forecast button pressed — previous track")
            self.audio_service.previous_track()
        else:
            self._forecast_page = (self._forecast_page + 1) % 3
            logger.info(f"Forecast button pressed — page {self._forecast_page}")
            if self._forecast_page == 1:
                self._showing_message = False
                self._show_forecast()
            elif self._forecast_page == 2:
                self._show_5day_forecast()

    def _show_forecast(self) -> None:
        """Display the hourly forecast.

        Uses the cached forecast only (get_forecast() never touches
        the network) and kicks off a background refresh, so pressing
        the button can never block for up to 5s on a slow API. If the
        cache is still empty, nothing is drawn this press — the next
        press shows the data once the background fetch has landed.
        """
        self.weather_service.refresh_forecast_async()
        forecast = self.weather_service.get_forecast()
        if forecast:
            high, low = self.weather_service.get_forecast_high_low()
            forecast_data = [
                {
                    "time": h.time.strftime("%I%p").lstrip("0"),
                    "temp": f"{int(h.temp_f)}°",
                    "condition": h.condition,
                    "hour": h.time.hour,
                    "high": f"{int(high)}°" if high is not None else None,
                    "low": f"{int(low)}°" if low is not None else None,
                }
                for h in forecast[:4]
            ]
            self.display.show_forecast(forecast_data)

    def _show_5day_forecast(self) -> None:
        """Display the 5-day daily forecast."""
        days = self.weather_service.get_5day_forecast()
        if not days:
            self._forecast_page = 0
            return
        days_data = [
            {
                "day": d.date.strftime("%a").upper(),
                "high": f"{int(d.high_f)}°",
                "low": f"{int(d.low_f)}°",
                "condition": d.condition,
            }
            for d in days[:5]
        ]
        self.display.show_5day_forecast(days_data)

    def _on_messages(self) -> None:
        """Handle messages button press - bump alarm up in alarm-nudge
        mode, volume up in volume mode, otherwise next track in music
        mode, otherwise cycle messages."""
        if self._alarm_mode:
            logger.info("Messages button pressed — bump alarm +15 min")
            self._bump_nudge_alarm(ALARM_BUMP_MINUTES)
            return
        if self._volume_mode:
            logger.info("Messages button pressed — volume up")
            self._change_volume(VOLUME_STEP)
            return
        if self._music_mode:
            logger.info("Messages button pressed — next track")
            self.audio_service.next_track()
            return

        logger.info("Messages button pressed")

        # Cycle through recent messages when already in review mode
        if self._review_mode and self._review_messages:
            self._review_index = (self._review_index + 1) % len(self._review_messages)
            msg = self._review_messages[self._review_index]
            self.display.show_message(msg.text)
            self._showing_message = True
            return

        message = self.message_service.get_next_unread()
        if message:
            self.message_service.mark_as_read(message.id)
            self.display.show_message(message.text)
            self._showing_message = True
            self._forecast_page = 0
            return

        # No unread messages — if the "no new messages" prompt is still showing,
        # the second press enters review mode for messages from the last 2 days.
        if self._no_messages_until:
            self._no_messages_until = 0
            recent = self.message_service.get_recent_messages(days=2)
            if recent:
                self._review_mode = True
                self._review_messages = recent
                self._review_index = 0
                self.display.show_message(recent[0].text)
                logger.info(f"Entering review mode with {len(recent)} recent message(s)")
            else:
                self.display.show_message("No recent messages")
                self._no_messages_until = time.time() + 3
            self._showing_message = True
            return

        # First press with no unread — prompt the user to press again
        self.display.show_message("No new messages. Press again to review recent.")
        self._showing_message = True
        self._no_messages_until = time.time() + 5

    def _on_music(self) -> None:
        """Handle music button press - cycle alarms in alarm-nudge
        mode, otherwise start music player with all uploaded tracks."""
        logger.info("Music button pressed")
        if self._alarm_mode:
            self._cycle_nudge_alarm()
            return
        tracks = self.audio_service.get_available_sounds(exclude_alarm_only=True)
        if not tracks:
            logger.warning("No music files found in music directory")
            return
        self._forecast_page = 0
        self._showing_message = False
        self._volume_mode = False
        self._alarm_mode = False
        self._music_mode = True
        self.audio_service.play_playlist(tracks, start_index=0)
        logger.info(f"Music player started with {len(tracks)} track(s)")

    def _update_music_display(self) -> None:
        """Update display while in music player mode."""
        track_name = self.audio_service.current_file or "Unknown"
        track_num, total_tracks = self.audio_service.playlist_position
        elapsed_ms = self.audio_service.get_position_ms()
        duration_ms = self.audio_service.get_track_duration_ms()
        self.display.show_music_player(
            track_name,
            track_num,
            total_tracks,
            elapsed_ms,
            duration_ms,
            volume=self.audio_service.get_volume(),
        )

    def _update_volume_display(self) -> None:
        """Update display while in volume mode."""
        self.display.show_volume(self.audio_service.get_volume())

    def _update_display(self) -> None:
        """Update display with current data."""
        # Shutdown countdown takes priority over the normal clock,
        # but never over a ringing alarm: if an alarm starts while
        # the combo is held, abort the shutdown and let the alarm
        # through. Once the OS shutdown is invoked, hold the final
        # screen and draw nothing else.
        if self._shutting_down:
            return
        if self._shutdown_mode:
            if self.alarm_service.is_alarm_active:
                self.button_handler.abort_combo()
                self._shutdown_mode = False
                self.display.clear_message()
            else:
                self._update_shutdown_display()
                return
        # Wi-Fi reset countdown / running / result takes priority over
        # the normal clock, but never over a ringing alarm: if an
        # alarm starts while the combo is held or the reset is
        # running, abort the combo and let the alarm through (the
        # background reset thread, if any, still finishes harmlessly).
        with self._wifi_lock:
            wifi_running = self._wifi_reset_running
            wifi_result_until = self._wifi_result_until
        if self._wifi_mode or wifi_running or time.monotonic() < wifi_result_until:
            if self.alarm_service.is_alarm_active:
                self.button_handler.abort_combo((Button.FORECAST, Button.MESSAGES))
                self._wifi_mode = False
                self.display.clear_message()
            else:
                self._update_wifi_display()
                return
        # Alarm takes priority over everything
        if self.alarm_service.is_alarm_active:
            self._forecast_page = 0
            self._showing_message = False
            self._music_mode = False
            self._volume_mode = False
            self._alarm_mode = False
            self._review_mode = False
            self._review_messages = []
            self._review_index = 0
        elif self._alarm_mode:
            # Alarm-nudge mode: exit on timeout, otherwise show the
            # alarm screen instead of the normal clock display.
            if time.monotonic() >= self._alarm_until:
                self._exit_alarm_mode()
            else:
                self._update_alarm_display()
                return
        elif self.audio_service.is_playlist_mode and not self._music_mode:
            # Playlist started from web or other source — enter music mode
            self._music_mode = True
            self._alarm_mode = False
            self._forecast_page = 0
            self._showing_message = False
        elif self._music_mode:
            # Exit music mode automatically when the playlist finishes
            if not self.audio_service.is_playlist_mode and not self.audio_service.has_active_playback():
                self._music_mode = False
                self._volume_mode = False
                self._alarm_mode = False
            elif self._volume_mode:
                # Volume mode: exit on timeout, otherwise show the volume
                # screen instead of the Now Playing screen.
                if time.monotonic() >= self._volume_until:
                    self._exit_volume_mode()
                    self._update_music_display()
                else:
                    self._update_volume_display()
                return
            else:
                self._update_music_display()
                return
        elif self._forecast_page > 0 or self._showing_message:
            if self._no_messages_until and time.time() >= self._no_messages_until:
                self._showing_message = False
                self._no_messages_until = 0
                self._forecast_page = 0
                self.display.clear_message()
            else:
                return  # Don't overwrite forecast/message display

        time_data = self.time_service.get_display_data()
        weather_data = self.weather_service.get_display_data()

        # Compute snooze countdown when alarm is snoozed
        snooze_remaining = None
        snooze_until_time = None
        if self.alarm_service.is_snoozed:
            snoozed_until = self.alarm_service.snoozed_until
            remaining = snoozed_until - self.time_service.now()
            total_secs = max(0, int(remaining.total_seconds()))
            mins, secs = divmod(total_secs, 60)
            snooze_remaining = f"{mins}:{secs:02d}"
            snooze_until_time = snoozed_until.strftime("%I:%M %p").lstrip("0")

        active_alarm = self.alarm_service.active_alarm
        data = DisplayData(
            time=time_data["time"],
            date=time_data["date"],
            hour=time_data["hour"],
            weekday_name=time_data["weekday_name"],
            weather_temp=weather_data["temp"] if weather_data else None,
            weather_condition=weather_data["condition"] if weather_data else None,
            alarm_active=self.alarm_service.is_alarm_active,
            alarm_label=active_alarm.label if active_alarm else None,
            alarm_display_text=active_alarm.display_text if active_alarm else "Wake up Claire!",
            has_unread_messages=self.message_service.has_unread(),
            snooze_remaining=snooze_remaining,
            snooze_until_time=snooze_until_time,
        )
        self.display.update(data)

    def _check_weather_refresh(self) -> None:
        """Check if weather should be refreshed (hourly).

        Triggers background refreshes only — returns immediately, so
        a slow or failing API can never stall the main loop or the
        display. The refresh helpers de-duplicate (no stacking) and
        back off after failures.
        """
        current_hour = self.time_service.now().hour
        if current_hour != self._last_weather_update:
            self._last_weather_update = current_hour
            self.weather_service.refresh_current_async(force=True)
            self.weather_service.refresh_forecast_async()

    def _check_alarms(self) -> None:
        """Check for triggered alarms (once per minute)."""
        current_minute = self.time_service.now().minute
        if current_minute != self._last_alarm_check:
            self._last_alarm_check = current_minute
            self.alarm_service.check_alarms()

    def _start_web_server(self) -> None:
        """Start web server in background thread."""
        self._web_thread = threading.Thread(target=run_web_server, daemon=True)
        self._web_thread.start()
        logger.info(f"Web server started on port {self.config.web_port}")

    def run(self) -> None:
        """Main application loop."""
        if not self.initialize():
            logger.error("Failed to initialize, exiting")
            return

        self._running = True
        self._start_web_server()

        logger.info("PiAlarm running. Press Ctrl+C to exit.")

        try:
            while self._running:
                self._check_weather_refresh()
                self._check_alarms()
                self._update_display()
                self.audio_service.check_playlist_advance()
                time.sleep(1)
        except KeyboardInterrupt:
            logger.info("Interrupted by user")
        finally:
            self.shutdown()


def main():
    """Entry point."""
    app = PiAlarm()

    # Handle signals for clean shutdown
    def signal_handler(signum, frame):
        logger.info(f"Received signal {signum}")
        app.shutdown()
        sys.exit(0)

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    app.run()


if __name__ == "__main__":
    main()
