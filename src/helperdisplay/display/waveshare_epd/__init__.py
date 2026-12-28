"""Vendored Waveshare 5.83" e-Paper HAT V2 Python driver.

Pinned upstream revision:
``https://github.com/waveshareteam/e-Paper`` commit
``6781b6af588ba5c8b82e3861220b699b6f1dafcf`` (2025-12-11), files
``RaspberryPi_JetsonNano/python/lib/waveshare_epd/epd5in83_V2.py`` and
``epdconfig.py``. Kept verbatim; see ``LICENSE.txt`` for the upstream MIT
permission notice.

This package is imported only by ``display/waveshare_5in83_v2.py``, lazily on
``initialize()``, because ``epdconfig.py`` probes the host at import time and
imports ``spidev``/``gpiozero``.
"""

from __future__ import annotations
