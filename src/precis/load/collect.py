"""Permanent worker entry point for existing service and sudoers commands."""

from precis_load.collect import (
    HOP_VENDORS,
    PROBE_RAISED,
    VENDORS,
    collect_probe_readings,
    main,
)

__all__ = ["HOP_VENDORS", "PROBE_RAISED", "VENDORS", "collect_probe_readings", "main"]

if __name__ == "__main__":
    raise SystemExit(main())
