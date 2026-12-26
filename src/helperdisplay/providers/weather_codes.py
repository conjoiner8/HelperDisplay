"""WMO weather-code descriptions and built-in icon identifiers.

Unknown codes deliberately fall back to a generic description/icon instead of
showing raw numbers. Phase 3 maps the icon identifiers to monochrome vector
drawings; keeping the mapping here means the text and icon always agree.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class WeatherCondition:
    text: str
    icon: str


UNKNOWN_CONDITION = WeatherCondition("Unknown conditions", "unknown")

# Open-Meteo uses WMO weather interpretation codes.
_CONDITIONS: dict[int, WeatherCondition] = {
    0: WeatherCondition("Clear sky", "clear"),
    1: WeatherCondition("Mainly clear", "partly-cloudy"),
    2: WeatherCondition("Partly cloudy", "partly-cloudy"),
    3: WeatherCondition("Overcast", "cloudy"),
    45: WeatherCondition("Fog", "fog"),
    48: WeatherCondition("Freezing fog", "fog"),
    51: WeatherCondition("Light drizzle", "drizzle"),
    53: WeatherCondition("Drizzle", "drizzle"),
    55: WeatherCondition("Heavy drizzle", "drizzle"),
    56: WeatherCondition("Freezing drizzle", "drizzle"),
    57: WeatherCondition("Heavy freezing drizzle", "drizzle"),
    61: WeatherCondition("Light rain", "rain"),
    63: WeatherCondition("Rain", "rain"),
    65: WeatherCondition("Heavy rain", "rain"),
    66: WeatherCondition("Freezing rain", "rain"),
    67: WeatherCondition("Heavy freezing rain", "rain"),
    71: WeatherCondition("Light snow", "snow"),
    73: WeatherCondition("Snow", "snow"),
    75: WeatherCondition("Heavy snow", "snow"),
    77: WeatherCondition("Snow grains", "snow"),
    80: WeatherCondition("Light showers", "showers"),
    81: WeatherCondition("Rain showers", "showers"),
    82: WeatherCondition("Violent rain showers", "showers"),
    85: WeatherCondition("Light snow showers", "snow"),
    86: WeatherCondition("Heavy snow showers", "snow"),
    95: WeatherCondition("Thunderstorm", "thunderstorm"),
    96: WeatherCondition("Thunderstorm with hail", "thunderstorm"),
    99: WeatherCondition("Thunderstorm with heavy hail", "thunderstorm"),
}


def describe_weather_code(code: int) -> WeatherCondition:
    """Return the English description and icon id for a WMO code."""

    if isinstance(code, bool) or not isinstance(code, int):
        return UNKNOWN_CONDITION
    return _CONDITIONS.get(code, UNKNOWN_CONDITION)
