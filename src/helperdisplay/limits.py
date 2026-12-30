"""Content limits shared by the config validator and the 648 x 480 renderer.

Finalised in Phase 3B against the real dashboard layout. Character bounds are a
first gate; ``render/fit.py`` then checks the exact pixel width/wrapping of the
text in its column, so any config accepted by the schema renders without
truncation or overlap. Change a limit here only, and re-run the golden and
schema tests if the layout itself changes.
"""

# Weather blocks and station headings (single line).
MAX_LOCATION_LABEL_CHARS = 24
MAX_STATION_LABEL_CHARS = 24

# Children's rota grid (up to KIDS_MAX_LINES wrapped lines per cell).
MAX_CHILD_NAME_CHARS = 16
MAX_CHILD_ID_CHARS = 32
MAX_UNIFORM_CHARS = 28
MAX_ACTIVITY_CHARS = 22
MAX_ACTIVITIES_PER_SLOT = 3
KIDS_MAX_LINES = 2
KIDS_LINE_HEIGHT = 16
KIDS_CELL_PADDING = 4

# Bounded list sizes.
MAX_STATIONS = 2
# The trains zone fits four departure lines in total across enabled stations.
# A single enabled station can use all four; the per-station bound only caps
# how many one station may request.
MAX_DEPARTURES_PER_STATION = 4
MAX_TOTAL_DEPARTURES = 4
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
