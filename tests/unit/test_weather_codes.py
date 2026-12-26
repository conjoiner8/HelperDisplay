"""Tests for WMO weather-code mapping (known and unknown codes)."""

from __future__ import annotations

import pytest

from helperdisplay.providers.weather_codes import (
    UNKNOWN_CONDITION,
    WeatherCondition,
    describe_weather_code,
)

KNOWN_CODES = [
    0,
    1,
    2,
    3,
    45,
    48,
    51,
    53,
    55,
    56,
    57,
    61,
    63,
    65,
    66,
    67,
    71,
    73,
    75,
    77,
    80,
    81,
    82,
    85,
    86,
    95,
    96,
    99,
]


@pytest.mark.parametrize("code", KNOWN_CODES)
def test_known_wmo_codes_have_description_and_icon(code):
    condition = describe_weather_code(code)
    assert isinstance(condition, WeatherCondition)
    assert condition is not UNKNOWN_CONDITION
    assert condition.text and condition.text != "Unknown conditions"
    assert condition.icon and condition.icon != "unknown"


@pytest.mark.parametrize(
    ("code", "text"),
    [
        (0, "Clear sky"),
        (3, "Overcast"),
        (45, "Fog"),
        (61, "Light rain"),
        (63, "Rain"),
        (71, "Light snow"),
        (80, "Light showers"),
        (95, "Thunderstorm"),
    ],
)
def test_representative_descriptions(code, text):
    assert describe_weather_code(code).text == text


@pytest.mark.parametrize("code", [-1, 4, 20, 42, 60, 100, 999, None, "61", True, False, 61.0])
def test_unknown_or_non_integer_codes_fall_back_to_generic_condition(code):
    condition = describe_weather_code(code)
    assert condition is UNKNOWN_CONDITION
    assert condition.text == "Unknown conditions"
    assert condition.icon == "unknown"
