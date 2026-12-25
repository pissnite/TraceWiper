"""Allow ``python -m tracewiper`` to launch the GUI."""

from .gui.app import main

if __name__ == "__main__":
    raise SystemExit(main())
