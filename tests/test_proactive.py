"""IntentResolver tests and the seam-faithful SeamStore double.

The store-backed modules run against :class:`SeamStore` (tests.helpers), so
the tests exercise the store CONTRACT rather than a stub.
"""

from __future__ import annotations

import pytest

import engine.rng as rng_mod
from harness.domain import (
    AgendaItem,
    EpisodicMemory,
    Interest,
    MemoryKind,
)
from harness.proactive import (
    IntentResolver,
)
from tests.helpers import SeamStore

# fixtures + helpers

AGENDA_HOUR = 14.0  # a safe awake hour (quiet hours are 23..8)


def _agenda_item(item_id="a1", *, start=None, end=None, status="planned",
                 activity="pottery class", salience=0.7, source_type="arc",
                 source_id="arc_pottery"):
    start = AGENDA_HOUR if start is None else start
    end = AGENDA_HOUR + 2.0 if end is None else end
    return AgendaItem(
        id=item_id, start_t_h=start, end_t_h=end, activity=activity,
        source_type=source_type, source_id=source_id, salience=salience,
        status=status,
    )


def _episode(ep_id="e1", *, category=MemoryKind.SHARED_EPISODE, occurred=None,
             importance=0.6, tags=(), summary="we talked about the dog park"):
    occurred = AGENDA_HOUR - 5.0 if occurred is None else occurred
    return EpisodicMemory(
        id=ep_id, summary=summary, category=category,
        occurred_at_t_h=occurred, created_at_t_h=occurred,
        importance=importance, access_count=0, last_accessed_t_h=None,
        affect=None, source_session_id="s1", source_turn_ids=(1,),
        verbatim_anchors=(), tags=tuple(tags),
    )


def _interest(name="photography", bucket="exact", salience=0.8):
    return Interest(name=name, bucket=bucket, salience=salience)


@pytest.fixture
def store():
    return SeamStore()


@pytest.fixture
def resolver(store):
    return IntentResolver(store, rng=rng_mod.stream_rng(7))


# no grounded candidate resolves to None


# agenda candidates: current or recent


# completed agenda items become companion life events


# CALLBACK memories


def test_old_callback_memory_not_a_candidate(store, resolver):
    ep = _episode(category=MemoryKind.CALLBACK, occurred=AGENDA_HOUR - 200.0)
    store.insert_episode(ep)
    assert resolver.resolve(AGENDA_HOUR) is None


# shared-interest memories


# check-in context


# ranking and determinism


# intent shape


# SeamStore sanity checks
