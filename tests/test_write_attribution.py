"""Writer labels on existing revision records."""

from __future__ import annotations

from typing import Any

import pytest

from precis.filing_origin import writer_label


@pytest.mark.parametrize(
    ("writer", "label"),
    [
        ({"model": "m", "model_source": "self"}, "m (self)"),
        ({"model": "m", "model_source": "env"}, "m (env)"),
        ({"model": "m", "model_source": "agentlog", "source": "dream"}, "m, dream"),
        ({"actor": "agent", "client": "claude-code/2.1"}, "agent, claude-code"),
        (
            {
                "model": "m",
                "model_source": "self",
                "human": "reto",
                "human_via": "mediated",
            },
            "human reto via m (self)",
        ),
        (
            {"actor": "user:rs", "human": "user:rs", "human_via": "direct"},
            "human user:rs",
        ),
    ],
)
def test_writer_label(writer: dict[str, Any], label: str) -> None:
    assert writer_label(writer) == label
