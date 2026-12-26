"""Allow ``python -m helperdisplay`` to run the application."""

from .app import main

if __name__ == "__main__":  # pragma: no cover - exercised through the CLI in tests
    raise SystemExit(main())
