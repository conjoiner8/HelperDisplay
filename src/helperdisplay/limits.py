"""Content limits shared by the config schema and (from Phase 3) the renderer.

The approved architecture leaves the exact fit limits to Phase 3, where they are
finalised against the real 648 x 480 layout. The values here are deliberately
generous enough for the documented example content and are the single source of
truth enforced by the Phase 1 validator and web drafts. If Phase 3 changes a
limit, change it here only.
"""

# Weather blocks and station headings.
MAX_LOCATION_LABEL_CHARS = 24
MAX_STATION_LABEL_CHARS = 24

# Children's rota grid.
MAX_CHILD_NAME_CHARS = 20
MAX_CHILD_ID_CHARS = 32
MAX_UNIFORM_CHARS = 48
MAX_ACTIVITY_CHARS = 36
MAX_ACTIVITIES_PER_SLOT = 3

# Bounded list sizes.
MAX_STATIONS = 2
MAX_DEPARTURES_PER_STATION = 2
MIN_DEPARTURES_PER_STATION = 1
MAX_CENTRAL_HUBS = 20
MIN_CENTRAL_HUBS = 1
MAX_CHILDREN = 2

# Bounded refresh settings (minutes).
MIN_FULL_REFRESH_MINUTES = 5
MAX_FULL_REFRESH_MINUTES = 60
MIN_WEATHER_REFRESH_MINUTES = 5
MAX_WEATHER_REFRESH_MINUTES = 180

# Weekdays in rota order (keys in config).
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
