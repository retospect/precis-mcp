"""``precis.todocore.gripe_rules``: the moved constants and the copied values.

todocore may not import the layers five of its values come from, so they are
copies; each must equal its origin.
"""

from __future__ import annotations

from precis.plans.todo_chain import FACTORY_BUILD_TAG
from precis.todo import (
    BLOCKER_TERMINAL_STATUSES,
    TERMINAL_TODO_STATUSES,
    blocker_terminal_sql,
)
from precis.todocore import gripe_rules
from precis.workers import gripe_dispatch as gd
from precis.workers import release_test_fixes
from precis.workers.job_types.ci_watch import WORKER_PRINCIPAL


def test_the_copied_values_equal_their_origins() -> None:
    assert gripe_rules.TERMINAL_TODO_STATUSES == TERMINAL_TODO_STATUSES
    assert gripe_rules.BLOCKER_TERMINAL_STATUSES == BLOCKER_TERMINAL_STATUSES
    assert blocker_terminal_sql() == gripe_rules.BLOCKER_TERMINAL_SQL
    assert gripe_rules.FACTORY_BUILD_TAG == FACTORY_BUILD_TAG
    assert gripe_rules.CI_WATCH_PRINCIPAL == WORKER_PRINCIPAL
    assert gripe_rules.TEST_GRIPE_SQL == release_test_fixes.TEST_GRIPE_SQL


def test_the_worker_names_what_it_moved_by_its_old_names() -> None:
    assert gd.FIX_CLASS_TAGS is gripe_rules.FIX_CLASS_TAGS
    assert gd.HOLD_TAGS is gripe_rules.HOLD_TAGS
    assert gd.CI_SIGNATURE_TAGS is gripe_rules.CI_SIGNATURE_TAGS
    assert gd.MOOT_RECHECK_META == gripe_rules.MOOT_RECHECK_META
    assert gd.WAIVER_TAG_PREFIX == gripe_rules.WAIVER_TAG_PREFIX
    assert gd._DISPATCH_STATUSES is gripe_rules.DISPATCH_STATUSES
    assert gd._WAIVER_SQL == gripe_rules.WAIVER_SQL
    assert gd._CI_SIGNATURE_SQL == gripe_rules.CI_SIGNATURE_SQL
    assert gd._MOOT_SINCE_TRIAGE_SQL == gripe_rules.MOOT_SINCE_TRIAGE_SQL
    assert gd._MOOT_RECHECK_DUE_SQL == gripe_rules.MOOT_RECHECK_DUE_SQL
    assert gd._RELATED_HOLD_SQL == gripe_rules.RELATED_HOLD_SQL
