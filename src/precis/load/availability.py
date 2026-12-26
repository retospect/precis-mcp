"""Compatibility import for 10.x. Use precis_load.availability for new code."""

from precis_load.availability import *  # noqa: F403
from precis_load.availability import URGENCY_BAND as URGENCY_BAND
from precis_load.availability import URGENCY_DAMPING as URGENCY_DAMPING
from precis_load.availability import Admission as Admission
from precis_load.availability import Freshness as Freshness
