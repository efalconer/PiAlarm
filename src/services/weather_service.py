"""Weather service for PiAlarm - fetches weather from WeatherAPI.com."""

import logging
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta

import requests

from src.config import get_config
from src.services.time_service import get_time_service

logger = logging.getLogger(__name__)

WEATHER_API_BASE = "https://api.weatherapi.com/v1"


@dataclass
class CurrentWeather:
    """Current weather data."""

    temp_f: float
    temp_c: float
    condition: str
    icon_url: str
    humidity: int
    wind_mph: float
    feels_like_f: float
    last_updated: datetime


@dataclass
class ForecastHour:
    """Hourly forecast data."""

    time: datetime
    temp_f: float
    temp_c: float
    condition: str
    icon_url: str
    chance_of_rain: int


@dataclass
class ForecastDay:
    """Daily forecast data."""

    date: datetime
    high_f: float
    low_f: float
    condition: str


class WeatherService:
    """Fetches and caches weather data from WeatherAPI.com."""

    def __init__(self):
        self.config = get_config()
        self.time_service = get_time_service()
        self._current_weather: CurrentWeather | None = None
        self._forecast: list[ForecastHour] = []
        self._forecast_high: float | None = None
        self._forecast_low: float | None = None
        self._5day_forecast: list[ForecastDay] = []
        self._last_fetch: datetime | None = None
        self._cache_duration = timedelta(hours=1)
        # Background-refresh state: a refresh runs on a daemon thread and
        # never blocks the main loop. _refresh_lock guards the two
        # _refreshing_* flags; _last_*_failure records the last failed
        # fetch so a failing endpoint is not retried more often than
        # _retry_backoff (a failed fetch must not spin the main loop).
        self._refresh_lock = threading.Lock()
        self._refreshing_current = False
        self._refreshing_forecast = False
        self._last_current_failure: datetime | None = None
        self._last_forecast_failure: datetime | None = None
        self._retry_backoff = timedelta(seconds=60)

    def _is_cache_valid(self) -> bool:
        """Check if cached data is still valid."""
        if self._last_fetch is None:
            return False
        return self.time_service.now() - self._last_fetch < self._cache_duration

    def _get_api_key(self) -> str | None:
        """Get API key from config."""
        key = self.config.weather_api_key
        if not key:
            logger.warning("Weather API key not configured")
        return key or None

    def _get_location(self) -> str | None:
        """Get location from config."""
        location = self.config.weather_location
        if not location:
            logger.warning("Weather location not configured")
        return location or None

    def fetch_current(self, force: bool = False) -> CurrentWeather | None:
        """Fetch current weather. Uses cache unless force=True.

        This is a blocking network call — only ever call it from a
        background thread (see refresh_current_async). Callers on the
        main loop must use get_current(), which returns cached data
        only and never touches the network.
        """
        if not force and self._is_cache_valid() and self._current_weather:
            return self._current_weather

        api_key = self._get_api_key()
        location = self._get_location()
        if not api_key or not location:
            return None

        try:
            response = requests.get(
                f"{WEATHER_API_BASE}/current.json",
                params={"key": api_key, "q": location},
                timeout=5,
            )
            response.raise_for_status()
            data = response.json()

            current = data["current"]
            self._current_weather = CurrentWeather(
                temp_f=current["temp_f"],
                temp_c=current["temp_c"],
                condition=current["condition"]["text"],
                icon_url="https:" + current["condition"]["icon"],
                humidity=current["humidity"],
                wind_mph=current["wind_mph"],
                feels_like_f=current["feelslike_f"],
                last_updated=self.time_service.now(),
            )
            self._last_fetch = self.time_service.now()
            self._last_current_failure = None
            logger.info(f"Weather updated: {self._current_weather.temp_f}°F, {self._current_weather.condition}")
            return self._current_weather

        except requests.RequestException as e:
            self._last_current_failure = self.time_service.now()
            logger.error(f"Failed to fetch weather: {e}")
            return self._current_weather  # Return cached data if available

    def refresh_current_async(self, force: bool = False) -> bool:
        """Start a background refresh of the current weather.

        Returns True if a refresh thread was started, False if one is
        already running, the cache is fresh, or a recent failure is
        still inside the retry backoff (unless force=True). Never
        blocks — the fetch happens on a daemon thread.
        """
        with self._refresh_lock:
            if self._refreshing_current:
                return False
            if not force and self._is_cache_valid() and self._current_weather:
                return False
            if (
                not force
                and self._last_current_failure is not None
                and self.time_service.now() - self._last_current_failure < self._retry_backoff
            ):
                return False
            self._refreshing_current = True
        threading.Thread(
            target=self._run_current_refresh, args=(force,), daemon=True
        ).start()
        return True

    def _run_current_refresh(self, force: bool) -> None:
        """Background-thread worker for refresh_current_async."""
        try:
            self.fetch_current(force=force)
        except Exception as e:
            logger.error(f"Background weather refresh failed: {e}")
        finally:
            with self._refresh_lock:
                self._refreshing_current = False

    def refresh_forecast_async(self) -> bool:
        """Start a background refresh of the forecast.

        Returns True if a refresh thread was started, False if one is
        already running or a recent failure is still inside the retry
        backoff. Never blocks.
        """
        with self._refresh_lock:
            if self._refreshing_forecast:
                return False
            if (
                self._last_forecast_failure is not None
                and self.time_service.now() - self._last_forecast_failure < self._retry_backoff
            ):
                return False
            self._refreshing_forecast = True
        threading.Thread(target=self._run_forecast_refresh, daemon=True).start()
        return True

    def _run_forecast_refresh(self) -> None:
        """Background-thread worker for refresh_forecast_async."""
        try:
            self.fetch_forecast()
        except Exception as e:
            logger.error(f"Background forecast refresh failed: {e}")
        finally:
            with self._refresh_lock:
                self._refreshing_forecast = False

    def fetch_forecast(self) -> list[ForecastHour]:
        """Fetch hourly forecast for rest of today."""
        api_key = self._get_api_key()
        location = self._get_location()
        if not api_key or not location:
            return []

        try:
            response = requests.get(
                f"{WEATHER_API_BASE}/forecast.json",
                params={"key": api_key, "q": location, "days": 5},
                timeout=5,
            )
            response.raise_for_status()
            data = response.json()

            forecast = []
            now = self.time_service.now()
            for hour_data in data["forecast"]["forecastday"][0]["hour"]:
                hour_time = datetime.strptime(hour_data["time"], "%Y-%m-%d %H:%M")
                # Compare naive-to-naive (strip tz from now) since API returns local time
                if hour_time > now.replace(tzinfo=None):
                    forecast.append(
                        ForecastHour(
                            time=hour_time,
                            temp_f=hour_data["temp_f"],
                            temp_c=hour_data["temp_c"],
                            condition=hour_data["condition"]["text"],
                            icon_url="https:" + hour_data["condition"]["icon"],
                            chance_of_rain=hour_data["chance_of_rain"],
                        )
                    )

            day_data = data["forecast"]["forecastday"][0].get("day", {})
            self._forecast_high = day_data.get("maxtemp_f")
            self._forecast_low = day_data.get("mintemp_f")

            self._5day_forecast = [
                ForecastDay(
                    date=datetime.strptime(entry["date"], "%Y-%m-%d"),
                    high_f=entry["day"]["maxtemp_f"],
                    low_f=entry["day"]["mintemp_f"],
                    condition=entry["day"]["condition"]["text"],
                )
                for entry in data["forecast"]["forecastday"]
            ]

            self._forecast = forecast
            self._last_forecast_failure = None
            logger.info(f"Forecast updated: {len(forecast)} hours, {len(self._5day_forecast)} days")
            return forecast

        except requests.RequestException as e:
            self._last_forecast_failure = self.time_service.now()
            logger.error(f"Failed to fetch forecast: {e}")
            return self._forecast  # Return cached data if available

    def get_current(self) -> CurrentWeather | None:
        """Get current weather from the cache only.

        Never fetches from the network: a slow or failing API must
        not block the main loop or the display. Use
        refresh_current_async() to fill the cache in the background.
        A stale cached reading is still returned (better than a blank
        display while a background refresh is in flight); only a
        complete absence of cached data returns None.
        """
        return self._current_weather

    def get_forecast(self) -> list[ForecastHour]:
        """Get the cached forecast (never fetches from the network).

        Use refresh_forecast_async() to fill the cache in the
        background; callers should show the cached data and let the
        next press / refresh pick up the new data.
        """
        return list(self._forecast)

    def get_forecast_high_low(self) -> tuple[float | None, float | None]:
        """Return today's forecast high and low in °F (None if not yet fetched)."""
        return self._forecast_high, self._forecast_low

    def get_5day_forecast(self) -> list[ForecastDay]:
        """Return the cached 5-day daily forecast."""
        return self._5day_forecast

    def get_display_data(self) -> dict | None:
        """Get weather data formatted for display."""
        current = self.get_current()
        if not current:
            return None
        return {
            "temp": f"{int(current.temp_f)}°",
            "condition": current.condition,
            "icon_url": current.icon_url,
            "humidity": f"{current.humidity}%",
            "feels_like": f"{int(current.feels_like_f)}°",
        }


# Global instance
_weather_service: WeatherService | None = None


def get_weather_service() -> WeatherService:
    """Get the global weather service instance."""
    global _weather_service
    if _weather_service is None:
        _weather_service = WeatherService()
    return _weather_service
