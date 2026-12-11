"""The in-app roadmap must not claim unfinished phases are complete."""

from __future__ import annotations

from backend.core.roadmap import PHASES, completed_phase_numbers


def test_only_completed_phases_are_marked_complete() -> None:
    assert completed_phase_numbers() == {0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12}
    assert all(phase.state == "not_started" for phase in PHASES if phase.number > 12)
