"""An agent never exceeds its sponsor and never holds a SoD-1 permission (enterprise roles E01-S04).

``permissions.agent_effective_grants(registered, sponsor)`` over many random
registrations and sponsors (seeded, so a failure reproduces): the result is
inside the sponsor's grants, inside the AGENT base plus the registration, and
disjoint from ``AGENT_FORBIDDEN``; a condition on either side survives.
"""
from __future__ import annotations

import random

import pytest

from app.core.permissions import (
    AGENT_FORBIDDEN,
    LADDER,
    ROLE_PERMISSIONS,
    Permission,
    agent_effective_grants,
    effective_grants,
    grants_for,
)
from app.models.postgres import UserRole

ALL = list(Permission)
JOB_ROLES = [r for r in UserRole if r not in LADDER and r != UserRole.AGENT]


def _random_sponsor(rng: random.Random):
    instance = (rng.choice(LADDER), *rng.sample(JOB_ROLES, rng.randint(0, 2)))
    project = None if rng.random() < 0.2 else (rng.choice(LADDER), *rng.sample(JOB_ROLES, rng.randint(0, 2)))
    return effective_grants(instance, project, is_write=rng.random() < 0.5)


@pytest.mark.parametrize("seed", range(40))
def test_agent_effective_grants_stay_inside_the_sponsor_and_outside_forbidden(seed):
    rng = random.Random(seed)
    for _ in range(50):
        registered = rng.sample(ALL, rng.randint(0, len(ALL)))
        sponsor = _random_sponsor(rng)
        out = agent_effective_grants(registered, sponsor)
        assert out.keys() <= sponsor.keys()
        assert not out.keys() & AGENT_FORBIDDEN
        assert out.keys() <= set(registered) | ROLE_PERMISSIONS[UserRole.AGENT]
        for perm, conditions in out.items():
            assert sponsor[perm] <= conditions  # a sponsor's condition is never dropped


def test_an_admin_sponsor_and_every_permission_registered_still_leaves_forbidden_out():
    out = agent_effective_grants(ALL, grants_for((UserRole.ADMIN,)))
    assert set(out) == set(ALL) - AGENT_FORBIDDEN


def test_a_sponsor_with_nothing_gives_nothing():
    assert agent_effective_grants(ALL, {}) == {}
