"""Автономный агент Киви: песочница, каталог скиллов, стоимость и аудит.

Публичные точки:
    AgentOrchestrator — состояния planning → awaiting_confirm → running →
    testing → review → applying → done | rolled_back | aborted.
    Worktree — git worktree только под data/agent_work.
    Catalog — whitelist скиллов и установка с проверкой sha256.
"""

from __future__ import annotations

from kivi.agent.audit import AuditLog
from kivi.agent.catalog import Catalog
from kivi.agent.cost import estimate
from kivi.agent.orchestrator import AgentConfig, AgentOrchestrator
from kivi.agent.worktree import PermissionDenied, Worktree

__all__ = [
    "AgentConfig",
    "AgentOrchestrator",
    "AuditLog",
    "Catalog",
    "PermissionDenied",
    "Worktree",
    "estimate",
]
