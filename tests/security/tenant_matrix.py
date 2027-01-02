"""Cross-workspace isolation over every workspace-scoped resource type (PT-13, FR-023; #189).

Every :class:`~scf_db.base.WorkspaceScopedModel` subclass is mapped here: in
:data:`ROUTES`, :data:`NAMED`, :data:`LISTS` or :data:`SERVED_UNDER` through the routes
that read, list, change or delete it, or in :data:`NO_API_SURFACE` with the reviewed
reason it has none (:func:`coverage`). ``check_tenant_isolation_matrix`` in
``matrix_checks.py`` seeds one of each in workspace A (:data:`SEEDS`), then has workspace
B's admin name A's identifiers on every route that takes one, in its path, query or body,
and on the MCP server's tools (:func:`run`). Defects not yet fixed are in
:data:`OPEN_DEFECTS`.
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any
from unittest import mock

from fastapi.testclient import TestClient

from scf_spec import spec_id_for_key, task_id_for

WORKSPACE_A = uuid.UUID("00000000-0000-0000-0000-0000000000aa")
WORKSPACE_B = uuid.UUID("00000000-0000-0000-0000-0000000000bb")
ADMIN_A = uuid.UUID("00000000-0000-0000-0000-00000000a0a0")
ADMIN_B = uuid.UUID("00000000-0000-0000-0000-00000000b0b0")
NOW = datetime(2026, 1, 1, tzinfo=UTC)
_DATES = {"start_date": "2026-01-01", "end_date": "2026-01-14"}
_RULE = {
    "name": "a-rule",
    "trigger": {"type": "workflow_state_changed", "config": {"to_state": "merged"}},
    "actions": [{"type": "send_workflow_event", "event": "close"}],
}

#: A board route's rule, sent to the caller's own repository connection.
_ROUTE = {"priority": 0, "targets": [{"repository_connection_id": "{RepositoryConnection}"}]}

_WORLD_RULE = {
    "class": "a_class",
    "when": {"conditions": [{"field": "known_as", "op": "is_null"}]},
    "then": {"label": "a"},
}

#: How workspace A's instance of each resource type is made, in order: a create route
#: called by A's admin (the id is read from the response's ``id``), or a model whose row
#: is inserted with these columns. ``"{Type}"`` stands for A's instance of that type.
SEEDS: list[tuple[str, str, dict[str, Any]]] = [
    ("Workspace", "=workspace", {}),
    ("User", "=admin", {}),
    ("Project", "Project", {"name": "Apollo", "key": "APO"}),
    ("PlatformAPIKey", "POST /auth/api-keys", {"name": "a-key"}),
    ("Secret", "POST /auth/secrets", {"name": "a-secret", "secret": "sk-a"}),
    ("Epic", "POST /board/epics", {"title": "a-epic", "project_id": "{Project}"}),
    ("Sprint", "POST /projects/{Project}/sprints", {**_DATES, "name": "a-sprint"}),
    ("Sprint2", "POST /projects/{Project}/sprints", {**_DATES, "name": "a-next"}),
    ("SprintOld", "POST /projects/{Project}/sprints", {**_DATES, "name": "a-old"}),
    ("SprintOldStarted", "POST /sprints/{SprintOld}/start", {}),
    ("SprintOldDone", "POST /sprints/{SprintOld}/complete", {"carryover": "backlog"}),
    ("SprintStarted", "POST /sprints/{Sprint}/start", {}),
    ("Milestone", "POST /board/milestones", {"name": "a-ms", "project_id": "{Project}"}),
    ("Incident", "POST /board/incidents", {"title": "a-inc", "project_id": "{Project}"}),
    (
        "Task",
        "POST /board/tasks",
        {
            "title": "a-task",
            "project_id": "{Project}",
            "epic_id": "{Epic}",
            "sprint_id": "{Sprint}",
            "assignee_id": "{User}",
        },
    ),
    ("Team", "POST /teams", {"key": "ateam", "name": "A team"}),
    ("ProjectTeamAccess", "POST /projects/{Project}/team-access", {"team_id": "{Team}"}),
    ("EstimationScale", "POST /estimation-scales", {"name": "a-scale"}),
    (
        "EstimationScaleOfProject",
        "POST /estimation-scales",
        {"name": "a-project-scale", "project_id": "{Project}"},
    ),
    ("PMConnection", "POST /integrations/pm/connections", {"project_id": "{Project}"}),
    ("MCPConnection", "POST /mcp/connections", {"id": "a-conn", "name": "a-conn"}),
    ("MarketplaceRegistry", "POST /marketplace/registries", {"name": "a-reg", "url": "x"}),
    ("WorldConversation", "POST /world/conversations", {"title": "a-conversation"}),
    ("WorldScenario", "POST /world/scenarios", {"name": "a-scenario"}),
    (
        "WorldDatabase",
        "WorldDatabase",
        {
            "name": "a-database",
            "host": "db.example.test",
            "port": 5432,
            "database": "x",
            "username": "x",
            "secret_ref": str(uuid.UUID(int=0)),
            "tls": "verify-full",
        },
    ),
    ("WorldClass", "POST /world/ontology/classes", {"key": "a_class", "label": "A"}),
    ("ClassKey", "=a_class", {}),
    ("WorldProposal", "POST /world/proposals", {"phrase": "a proposal"}),
    ("WorldDecision", "POST /world/decisions", {"title": "a-decision", "fact_ids": []}),
    (
        "AutomationRule",
        "POST /projects/{Project}/automations",
        _RULE,
    ),
    ("AgentRun", "AgentRun", {"status": "succeeded"}),
    ("WorkflowRun", "WorkflowRun", {"task_id": "{Task}"}),
    (
        "ChangeOutcome",
        "ChangeOutcome",
        {
            "agent_run_id": "{AgentRun}",
            "repo_full_name": "a/repo",
            "pr_number": 1,
            "outcome": "landed",
            "outcome_at": datetime(2026, 1, 2, tzinfo=UTC),
        },
    ),
    (
        "ApprovalRequest",
        "ApprovalRequest",
        {
            "gate": "spec",
            "workflow_run_id": "{WorkflowRun}",
            "project_id": "{Project}",
            "agent_run_id": "{AgentRun}",
        },
    ),
    ("ChangeAudit", "ChangeAudit", {"workflow_run_id": "{WorkflowRun}", "reason": "sampled"}),
    (
        "LinePathClaim",
        "LinePathClaim",
        {
            "workflow_run_id": "{WorkflowRun}",
            "repo": "acme/a",
            "path": "a.py",
            "lease_expires_at": datetime(2999, 1, 1, tzinfo=UTC),
        },
    ),
    (
        "RedTeamRecord",
        "RedTeamRecord",
        {"workflow_run_id": "{WorkflowRun}", "verdict": "pass", "kind": "a", "evidence": {}},
    ),
    (
        "TaskStatusEvent",
        "TaskStatusEvent",
        {
            "task_id": "{Task}",
            "project_id": "{Project}",
            "from_status": "in_progress",
            "to_status": "done",
            "changed_at": NOW,
        },
    ),
    (
        "CostEvent",
        "CostEvent",
        {
            "project_id": "{Project}",
            "task_id": "{Task}",
            "kind": "completion",
            "provider": "a",
            "model": "a",
            "cost_usd": 1,
            "request_id": "a",
            "occurred_at": NOW,
        },
    ),
    (
        "RoleConfigOfProject",
        "AgentRoleConfig",
        {"project_id": "{Project}", "role": "coder", "model_or_tier": "x", "effort": "low"},
    ),
    ("Gate", "=spec", {}),
    ("Revision", "=1", {}),
    ("SpecVersion", "=1", {}),
    (
        "SpecKey",
        "POST /spec/specs",
        {"epic_id": "{Epic}", "name": "a-spec", "requirements": [{"id": "R1", "text": "x"}]},
    ),
    # A spec's id derives from its key, which each workspace numbers from SPEC-1.
    ("Spec", f"={spec_id_for_key('SPEC-1')}", {}),
    # A spec's generated task, under the key-derived id it had before #452 (still resolved).
    ("SpecTask", f"={task_id_for('SPEC-1', 'SPEC-1-T1')}", {}),
    ("Constitution", "POST /spec/constitution", {"project_id": "{Project}"}),
    ("AgentRunLive", "AgentRun", {"status": "running"}),
    ("ExternalRunner", "ExternalRunner", {"owner_user_id": "{User}", "name": "a-runner"}),
    ("AgentRunParked", "AgentRun", {"inputs": {"objective": "a"}}),
    ("ExternalRun", "ExternalRun", {"agent_run_id": "{AgentRunParked}", "started_by": "{User}"}),
    (
        "RunRecording",
        "RunRecording",
        {"agent_run_id": "{AgentRun}", "cassette": {}, "content_hash": "0" * 64},
    ),
    ("RunTrace", "POST /observability/runs/{AgentRun}/trace", {}),
    ("WorldEntity", "WorldEntity", {"label": "a-entity"}),
    ("WorldEntity2", "WorldEntity", {"label": "a-entity-2"}),
    (
        "WorldExtractionDrop",
        "WorldExtractionDrop",
        {"source_ref": "a.md", "chunk_index": 0, "reason": "malformed_item"},
    ),
    (
        "WorldFact",
        "POST /world/facts",
        {"subject_id": "{WorldEntity}", "phrase": "is", "value": "x"},
    ),
    (
        "WorldFact2",
        "POST /world/facts",
        {"subject_id": "{WorldEntity}", "phrase": "uses", "object_id": "{WorldEntity2}"},
    ),
    (
        "WorldEntityMerge",
        "POST /world/merges",
        {"survivor_id": "{WorldEntity}", "merged_id": "{WorldEntity2}"},
    ),
    ("WorldRelation", "POST /world/ontology/relations", {"key": "a_rel", "label": "A"}),
    (
        "WorldPhraseLink",
        "WorldPhraseLink",
        {
            "kind": "relation",
            "phrase_norm": "a phrase",
            "target_key": "a_rel",
            "target_fingerprint": "f",
            "decided_by": "scf:link",
        },
    ),
    (
        "WorldTableLink",
        "WorldTableLink",
        {
            "database_id": "{WorldDatabase}",
            "table_name": "public.a",
            "type_key": "a_kind",
            "key_column": "name",
            "decided_by": "user:a",
        },
    ),
    ("RelationKey", "=a_rel", {}),
    (
        "WorldVocabularyImport",
        "WorldVocabularyImport",
        {"name": "a-vocabulary", "content_hash": "0" * 64},
    ),
    (
        "WorldRule",
        "POST /world/rules",
        {
            "key": "a_rule",
            "name": "A",
            "definition": _WORLD_RULE,
        },
    ),
    ("RuleKey", "=a_rule", {}),
    ("WorkflowDefinition", "POST /workflow/editor/definitions#name", {"name": "a_flow"}),
    ("RegistrySlug", "=a-reg", {}),
    (
        "MarketplaceListing",
        "MarketplaceListing",
        {
            "registry_id": "{MarketplaceRegistry}",
            "kind": "mcp_connector",
            "slug": "a-listing",
            "name": "A",
            "summary": "A",
            "latest_version": "1.0.0",
            "cached_at": NOW,
        },
    ),
    ("ListingSlug", "=a-listing", {}),
    (
        "MarketplaceInstallation",
        "MarketplaceInstallation",
        {
            "registry_slug": "a-reg",
            "listing_slug": "a-listing",
            "kind": "mcp_connector",
            "installed_version": "1.0.0",
            "target_kind": "workspace",
            "content_hash": "sha256:0",
            "verification_status": "verified",
        },
    ),
    (
        "MarketplaceAuditLog",
        "MarketplaceAuditLog",
        {"actor": "a", "operation": "install", "result_status": "ok"},
    ),
    (
        "BenchmarkSuite",
        "BenchmarkSuite",
        {
            "slug": "a-suite",
            "version": "1.0",
            "title": "A",
            "task_count": 1,
            "content_hash": "sha256:0",
            "private": True,
        },
    ),
    ("SuiteSlug", "=a-suite", {}),
    (
        "BenchmarkSubmission",
        "BenchmarkSubmission",
        {
            "benchmark_suite_id": "{BenchmarkSuite}",
            "suite_content_hash": "sha256:0",
            "submitter_name": "a",
            "model_label": "a",
        },
    ),
    (
        "FailedTask",
        "FailedTask",
        {
            "task_name": "scf.pm.resume_dispatch",
            "task_id": "a-task-id",
            "fingerprint": "a",
            "arguments": {"args": ["a"], "kwargs": {}},
            "error": "a",
            "first_failed_at": NOW,
            "last_failed_at": NOW,
        },
    ),
    ("RepositoryConnection", "RepositoryConnection", {"repo_id": "a/repo", "name": "a-repo"}),
    ("BoardRoute", "POST /integration/routes", {"pm_connection_id": "{PMConnection}", **_ROUTE}),
    ("PolicyProfile", "PolicyProfile", {"name": "a-policy"}),
    (
        "Attestation",
        "Attestation",
        {
            "subject_digest": "sha256:0",
            "predicate_type": "https://example.com/p",
            "envelope": {"payloadType": "application/json", "payload": "e30=", "signatures": []},
            "payload_hash": "0" * 64,
            "keyid": "a",
            "workflow_run_id": "{WorkflowRun}",
            "agent_run_id": "{AgentRun}",
        },
    ),
    ("HeldOutScenario", "POST /tasks/{Task}/held-out-scenarios", {}),
    ("AuditLog", "AuditLog", {"action": "a.action", "actor_id": "{User}", "target_id": "{Task}"}),
    (
        "GateOpinion",
        "AuditLog",
        {
            "action": "autonomy.gate_opinion",
            "target_id": "{ApprovalRequest}",
            "details": {
                "gate": "spec",
                "repository": "a-only/repo",
                "decider": "policy:a@sha256:" + "0" * 64,
                "reasons": [],
            },
        },
    ),
    ("JudgedRepository", "=a-only/repo", {}),
    ("DeclaredIncident", "POST /incidents", {"project_id": "{Project}", "title": "a-inc"}),
    ("Remediation", "POST /incidents/{DeclaredIncident}/remediation", {}),
    ("Budget", "Budget", {"name": "a-budget", "amount": 10}),
    ("Pipeline", "PUT /projects/{Project}/pipeline", {}),
    ("Deployment", "POST /projects/{Project}/deployments", {}),
    ("TeamMember", "POST /teams/{Team}/members", {"user_id": "{User}"}),
    (
        "RoleGrant",
        "RoleGrant",
        {
            "principal_type": "user",
            "principal_id": "{User}",
            "scope_type": "project",
            "scope_id": "{Project}",
            "role": "viewer",
        },
    ),
    ("ScimToken", "ScimToken", {"name": "a", "token_hash": "a" * 64, "token_prefix": "a"}),
    (
        "SsoConfiguration",
        "SsoConfiguration",
        {
            "idp_entity_id": "e",
            "idp_sso_url": "u",
            "idp_x509_certs": ["c"],
            "sp_entity_id": "e",
            "sp_private_key_encrypted": b"k",
            "sp_cert_pem": "c",
        },
    ),
    (
        "OidcConfiguration",
        "OidcConfiguration",
        {
            "issuer": "i",
            "client_id": "c",
            "client_secret_ref": "r",
            "client_secret_encrypted": b"s",
        },
    ),
    ("Users", "POST /scim/v2/Users", {"userName": "scim-a@example.com"}),
    ("Groups", "POST /scim/v2/Groups", {"displayName": "A group"}),
    (
        "RiskClassification",
        "RiskClassification",
        {
            "commit_sha": "a" * 40,
            "agent_run_id": "{AgentRun}",
            "workflow_run_id": "{WorkflowRun}",
            "derived_class": "low",
            "final_class": "low",
            "enforcement_mode": "shadow",
        },
    ),
    (
        "RiskGateObservation",
        "RiskGateObservation",
        {
            "classification_id": "{RiskClassification}",
            "gate_name": "a_only_gate",
            "actual_decision": "approved",
            "risk_decision": "approved",
            "agreed": True,
        },
    ),
    ("RiskGate", "=a_only_gate", {}),
    ("FeatureFlag", "POST /flags", {"key": "a_only_flag", "enabled": True}),
    ("KnowledgeSource", "KnowledgeSource", {"kind": "document", "name": "a", "uri": "a.md"}),
    (
        "WorldDocument",
        "WorldDocument",
        {
            "knowledge_source_id": "{KnowledgeSource}",
            "source_ref": "a",
            "version": 1,
            "content_hash": "a",
        },
    ),
    (
        "RetrievalChunk",
        "RetrievalChunk",
        {
            "knowledge_source_id": "{KnowledgeSource}",
            "chunk_type": "markdown",
            "weight": 1.0,
            "content": "a",
            "path": "a.md",
            "content_hash": "a",
            "metadata": {},
            "token_count": 1,
        },
    ),
    (
        "PolicyRuleEvaluation",
        "PolicyRuleEvaluation",
        {
            "action": "a",
            "base_effect": "allow",
            "final_effect": "allow",
            "agent_run_id": "{AgentRun}",
        },
    ),
    ("AgentRoleConfig", "PUT /ao/role-config/coder", {}),
    (
        "RepositoryAutonomy",
        "RepositoryAutonomy",
        {
            "repository_connection_id": "{RepositoryConnection}",
            "path_area": "",
            "level": "supervised",
            "level_since": NOW,
            "history": [],
        },
    ),
    (
        "FactoryPause",
        "FactoryPause",
        {
            "repository_connection_id": "{RepositoryConnection}",
            "reason": "a",
            "paused_by": "a",
            "paused_at": NOW,
            "cancel_in_flight": False,
        },
    ),
]

#: Every route that takes a resource's identifier in its path, and the resource types
#: its path parameters name, in order.
ROUTES: dict[str, tuple[str, ...]] = {
    "DELETE /auth/api-keys/{key_id}": ("PlatformAPIKey",),
    **dict.fromkeys(
        [
            "POST /auth/secrets/{secret_id}/check",
            "POST /auth/secrets/{secret_id}/rotate",
            "DELETE /auth/secrets/{secret_id}",
        ],
        ("Secret",),
    ),
    **{
        f"{method} /board/{kind}s/{{{kind}_id}}": (kind.title(),)
        for kind in ("task", "epic", "sprint", "milestone", "incident")
        for method in ("GET", "PATCH", "DELETE")
    },
    "POST /board/tasks/{task_id}/status": ("Task",),
    **dict.fromkeys(
        ("GET /flags/{flag_id}", "PATCH /flags/{flag_id}", "POST /flags/{flag_id}/archive"),
        ("FeatureFlag",),
    ),
    "POST /board/tasks/{task_id}/dependencies": ("Task",),
    **dict.fromkeys(
        [
            "GET /spec/specs/{spec_id}",
            "PUT /spec/specs/{spec_id}",
            "GET /spec/specs/{spec_id}/markdown",
            "PUT /spec/specs/{spec_id}/markdown",
            "GET /spec/specs/{spec_id}/manifest",
            "PUT /spec/specs/{spec_id}/manifest",
            "POST /spec/specs/{spec_id}/clarify",
            "POST /spec/specs/{spec_id}/plan",
            "POST /spec/specs/{spec_id}/approve",
            "POST /spec/specs/{spec_id}/reject",
            "POST /spec/specs/{spec_id}/request-changes",
            "POST /spec/specs/{spec_id}/tasks",
            "GET /spec/specs/{spec_id}/versions",
            "GET /spec/specs/{spec_id}/facts",
        ],
        ("Spec",),
    ),
    "GET /spec/specs/{spec_id}/versions/{version_number}": ("Spec", "SpecVersion"),
    "GET /spec/specs/{spec_id}/versions/{from_version}/diff/{to_version}": (
        "Spec",
        "SpecVersion",
        "SpecVersion",
    ),
    "POST /spec/tasks/{task_id}/validate": ("SpecTask",),
    "GET /spec/constitution/{project_id}": ("Project",),
    "GET /projects/{project_id}/specs": ("Project",),
    "GET /world/entities/{entity_id}": ("WorldEntity",),
    "PATCH /world/entities/{entity_id}": ("WorldEntity",),
    "GET /world/entities/{entity_id}/changes": ("WorldEntity",),
    "GET /world/facts/{fact_id}/feedback": ("WorldFact",),
    "GET /world/facts/{fact_id}/why": ("WorldFact",),
    "POST /world/facts/{fact_id}/supersede": ("WorldFact",),
    "POST /world/facts/{fact_id}/retract": ("WorldFact",),
    "POST /world/facts/{fact_id}/confirm": ("WorldFact",),
    "GET /world/facts/{fact_id}/removal": ("WorldFact",),
    "POST /world/facts/{fact_id}/removal": ("WorldFact",),
    "GET /world/conversations/{conversation_id}": ("WorldConversation",),
    "PATCH /world/conversations/{conversation_id}": ("WorldConversation",),
    "DELETE /world/conversations/{conversation_id}": ("WorldConversation",),
    "GET /world/scenarios/{scenario_id}": ("WorldScenario",),
    "PATCH /world/scenarios/{scenario_id}": ("WorldScenario",),
    "DELETE /world/scenarios/{scenario_id}": ("WorldScenario",),
    "DELETE /runner/registrations/{runner_id}": ("ExternalRunner",),
    "PUT /world/scenarios/{scenario_id}/changes": ("WorldScenario",),
    "GET /world/scenarios/{scenario_id}/result": ("WorldScenario",),
    "POST /world/scenarios/{scenario_id}/suggest": ("WorldScenario",),
    "GET /world/databases/{database_id}": ("WorldDatabase",),
    "PATCH /world/databases/{database_id}": ("WorldDatabase",),
    "DELETE /world/databases/{database_id}": ("WorldDatabase",),
    "GET /world/databases/{database_id}/catalogue": ("WorldDatabase",),
    "GET /world/databases/{database_id}/links": ("WorldDatabase",),
    "PUT /world/databases/{database_id}/links": ("WorldDatabase",),
    "DELETE /world/databases/{database_id}/links/{link_id}": ("WorldDatabase", "WorldTableLink"),
    "POST /world/databases/{database_id}/ask": ("WorldDatabase",),
    "GET /world/documents/{document_id}": ("WorldDocument",),
    "GET /world/documents/{document_id}/versions": ("WorldDocument",),
    "DELETE /world/documents/{document_id}": ("WorldDocument",),
    "PUT /world/documents/{document_id}/speakers/{label}": ("WorldDocument", "=Speaker 1"),
    "POST /world/documents/{document_id}/restore": ("WorldDocument",),
    "POST /knowledge/documents/{document_id}/statements": ("WorldDocument",),
    "POST /knowledge/documents/{document_id}/retry": ("WorldDocument",),
    "POST /world/proposals/{proposal_id}/decision": ("WorldProposal",),
    "DELETE /world/links/{link_id}": ("WorldPhraseLink",),
    # The other kinds of jobs: test_world_router.py.
    "POST /world/jobs/{kind}/{job_id}/retry": ("=document", "WorldDocument"),
    "POST /world/jobs/{kind}/{job_id}/cancel": ("=document", "WorldDocument"),
    "POST /world/merges/{merge_id}/revert": ("WorldEntityMerge",),
    "PUT /world/ontology/classes/{key}": ("ClassKey",),
    "DELETE /world/ontology/classes/{key}": ("ClassKey",),
    "PUT /world/ontology/relations/{key}": ("RelationKey",),
    "DELETE /world/ontology/relations/{key}": ("RelationKey",),
    "PUT /world/rules/{key}": ("RuleKey",),
    "DELETE /world/rules/{key}": ("RuleKey",),
    "GET /world/rules/{key}/matches": ("RuleKey",),
    "DELETE /world/ontology/imports/{import_id}": ("WorldVocabularyImport",),
    "GET /world/decisions/{decision_id}": ("WorldDecision",),
    "GET /world/decisions/{decision_id}/drift": ("WorldDecision",),
    **dict.fromkeys(
        [
            "GET /workflow/runs/{run_id}",
            "POST /workflow/runs/{run_id}/transition",
            "GET /workflow/runs/{run_id}/stations",
            "GET /workflow/runs/{run_id}/evidence",
            "GET /workflow/runs/{run_id}/red-team",
            "POST /workflow/runs/{run_id}/red-team",
        ],
        ("WorkflowRun",),
    ),
    "POST /workflow/runs/{run_id}/gates/{gate}/sync": ("WorkflowRun", "=spec"),
    **dict.fromkeys(
        [
            "GET /workflow/editor/definitions/{name}",
            "POST /workflow/editor/definitions/{name}/fork",
            "PUT /workflow/editor/definitions/{name}/draft",
            "POST /workflow/editor/definitions/{name}/draft/validate",
            "POST /workflow/editor/definitions/{name}/publish",
            "GET /workflow/editor/definitions/{name}/revisions",
            "GET /workflow/editor/definitions/{name}/diff",
            "POST /workflow/editor/definitions/{name}/rollback",
            "POST /workflow/editor/definitions/{name}/archive",
            "GET /workflow/editor/definitions/{name}/export",
        ],
        ("WorkflowDefinition",),
    ),
    "GET /workflow/editor/definitions/{name}/revisions/{revision}": (
        "WorkflowDefinition",
        "Revision",
    ),
    **dict.fromkeys(
        [
            "GET /agent/runs/{run_id}",
            "GET /agent/runs/{run_id}/events",
            "GET /agent/runs/{run_id}/pull-request",
            "GET /agent/runs/{run_id}/branch-bundle",
            "GET /observability/runs/{run_id}/trace",
            "POST /observability/runs/{run_id}/trace",
        ],
        ("AgentRun",),
    ),
    **dict.fromkeys(
        [
            "GET /mcp/connections/{connection_id}/resources",
            "GET /mcp/connections/{connection_id}/resources/read",
            "POST /mcp/connections/{connection_id}/tools/call",
            "GET /mcp/connections/{connection_id}/prompts",
            "POST /mcp/connections/{connection_id}/prompts/get",
            "GET /mcp/connections/{connection_id}/audit",
            "PATCH /mcp/connections/{connection_id}",
            "POST /mcp/connections/{connection_id}/index/reindex",
            "GET /mcp/connections/{connection_id}/index",
        ],
        ("MCPConnection",),
    ),
    **dict.fromkeys(
        [
            "PATCH /marketplace/registries/{registry_id}",
            "DELETE /marketplace/registries/{registry_id}",
            "POST /marketplace/registries/{registry_id}/sync",
        ],
        ("MarketplaceRegistry",),
    ),
    "GET /marketplace/listings/{registry_slug}/{slug}": ("RegistrySlug", "ListingSlug"),
    # The run id these take is a run recording's.
    "POST /agent/runs/{run_id}/replay": ("RunRecording",),
    "POST /agent/runs/{run_id}/fork": ("RunRecording",),
    **dict.fromkeys(
        [
            "POST /marketplace/installations/{installation_id}/update",
            "PATCH /marketplace/installations/{installation_id}",
            "DELETE /marketplace/installations/{installation_id}",
        ],
        ("MarketplaceInstallation",),
    ),
    **dict.fromkeys(
        [
            "GET /benchmarks/submissions/{submission_id}",
            "POST /benchmarks/submissions/{submission_id}/verify",
            "POST /benchmarks/submissions/{submission_id}/publish",
            "POST /benchmarks/submissions/{submission_id}/flag",
        ],
        ("BenchmarkSubmission",),
    ),
    **dict.fromkeys(
        [
            "GET /benchmarks/{slug}/{version}",
            "POST /benchmarks/{slug}/{version}/submissions",
            "GET /benchmarks/{slug}/{version}/submissions",
        ],
        # A version names a release of the suite the slug names, not a resource.
        ("SuiteSlug", "=1.0"),
    ),
    **dict.fromkeys(
        [
            "POST /integration/github/repos/{connection_id}/sync",
            "GET /integration/repositories/{connection_id}",
            "PATCH /integration/repositories/{connection_id}",
            "DELETE /integration/repositories/{connection_id}",
            "GET /repositories/{connection_id}/readiness",
            "GET /repositories/{connection_id}/autonomy",
            "PUT /repositories/{connection_id}/autonomy",
            "PUT /repositories/{connection_id}/autonomy/security-work",
        ],
        ("RepositoryConnection",),
    ),
    **dict.fromkeys(
        ["PATCH /integration/routes/{route_id}", "DELETE /integration/routes/{route_id}"],
        ("BoardRoute",),
    ),
    **dict.fromkeys(
        [
            "GET /approvals/{approval_id}",
            "GET /approvals/{approval_id}/context",
            "GET /approvals/{approval_id}/decisions",
            "POST /approvals/{approval_id}/decision",
            "GET /approvals/{approval_id}/attestation",
        ],
        ("ApprovalRequest",),
    ),
    "PUT /change-audits/{audit_id}": ("ChangeAudit",),
    "GET /cost/changes/{change_id}": ("ChangeOutcome",),
    "GET /attestations/{attestation_id}": ("Attestation",),
    "GET /attestations/{attestation_id}/envelope": ("Attestation",),
    **dict.fromkeys(
        [
            "POST /tasks/{task_id}/held-out-scenarios",
            "GET /tasks/{task_id}/held-out-scenarios",
            "GET /tasks/{task_id}/held-out-scenarios/results",
            "GET /tasks/{task_id}/cost",
            "GET /tasks/{task_id}/estimate-history",
        ],
        ("Task",),
    ),
    **dict.fromkeys(
        [
            "POST /tasks/{task_id}/held-out-scenarios/{scenario_id}/approve",
            "POST /tasks/{task_id}/held-out-scenarios/{scenario_id}/reject",
            "DELETE /tasks/{task_id}/held-out-scenarios/{scenario_id}",
        ],
        ("Task", "HeldOutScenario"),
    ),
    "GET /audit/{entry_id}": ("AuditLog",),
    **dict.fromkeys(
        [
            "GET /incidents/{incident_id}",
            "GET /incidents/{incident_id}/timeline",
            "POST /incidents/{incident_id}/events",
            "PUT /incidents/{incident_id}/deployment",
            "POST /incidents/{incident_id}/remediation",
            "GET /incidents/{incident_id}/remediation",
            "GET /incidents/{incident_id}/postmortem",
            "POST /incidents/{incident_id}/postmortem/publish",
        ],
        ("DeclaredIncident",),
    ),
    "GET /observability/analytics/budgets/{budget_id}/status": ("Budget",),
    "PUT /observability/analytics/budgets/{budget_id}": ("Budget",),
    "POST /failed-tasks/{failed_task_id}/retry": ("FailedTask",),
    "POST /failed-tasks/{failed_task_id}/discard": ("FailedTask",),
    "DELETE /observability/analytics/budgets/{budget_id}": ("Budget",),
    **dict.fromkeys(
        [
            "GET /integrations/pm/connections/{connection_id}",
            "PATCH /integrations/pm/connections/{connection_id}",
            "DELETE /integrations/pm/connections/{connection_id}",
            "POST /integrations/pm/connections/{connection_id}/test",
            "POST /integrations/pm/connections/{connection_id}/webhook-secret",
            "PUT /integrations/pm/connections/{connection_id}/webhook-secret",
            "POST /integrations/pm/connections/{connection_id}/webhook-setup",
            "GET /integrations/pm/connections/{connection_id}/links",
            "GET /integrations/pm/connections/{connection_id}/queue",
        ],
        ("PMConnection",),
    ),
    **dict.fromkeys(
        [
            "POST /projects/{project_id}/automations",
            "GET /projects/{project_id}/automations",
            "GET /projects/{project_id}/pipeline",
            "PUT /projects/{project_id}/pipeline",
            "POST /projects/{project_id}/deployments",
            "GET /projects/{project_id}/deployments",
            "POST /projects/{project_id}/sprints",
            "GET /projects/{project_id}/sprints",
            "GET /projects/{project_id}/velocity",
            "GET /projects/{project_id}/velocity/export",
            "GET /projects/{project_id}/cfd",
            "GET /projects/{project_id}/cycle-lead-time",
            "GET /projects/{project_id}/access",
            "PUT /projects/{project_id}/visibility",
            "GET /projects/{project_id}/team-access",
            "POST /projects/{project_id}/team-access",
        ],
        ("Project",),
    ),
    "DELETE /projects/{project_id}/team-access/{team_id}": ("Project", "Team"),
    **dict.fromkeys(
        [
            "GET /automations/{rule_id}",
            "PATCH /automations/{rule_id}",
            "POST /automations/{rule_id}/enable",
            "POST /automations/{rule_id}/disable",
            "DELETE /automations/{rule_id}",
            "POST /automations/{rule_id}/test",
            "GET /automations/{rule_id}/executions",
        ],
        ("AutomationRule",),
    ),
    **dict.fromkeys(
        [
            "GET /deployments/{deployment_id}",
            "GET /deployments/{deployment_id}/gate",
            "GET /deployments/{deployment_id}/rollout",
            "POST /deployments/{deployment_id}/decision",
            "POST /deployments/{deployment_id}/cancel",
            "POST /deployments/{deployment_id}/rollback",
            "POST /deployments/{deployment_id}/freeze-override",
        ],
        ("Deployment",),
    ),
    **dict.fromkeys(
        [
            "GET /sprints/{sprint_id}",
            "PATCH /sprints/{sprint_id}",
            "POST /sprints/{sprint_id}/start",
            "POST /sprints/{sprint_id}/complete",
            "POST /sprints/{sprint_id}/cancel",
            "POST /sprints/{sprint_id}/recompute",
            "GET /sprints/{sprint_id}/burndown",
            "GET /sprints/{sprint_id}/report",
            "GET /sprints/{sprint_id}/capacity",
            "PUT /sprints/{sprint_id}/capacity",
            "GET /sprints/{sprint_id}/goal-alignment",
        ],
        ("Sprint",),
    ),
    "PATCH /estimation-scales/{scale_id}": ("EstimationScale",),
    **dict.fromkeys(
        [
            "GET /teams/{team_id}",
            "PATCH /teams/{team_id}",
            "POST /teams/{team_id}/archive",
            "GET /teams/{team_id}/members",
            "POST /teams/{team_id}/members",
        ],
        ("Team",),
    ),
    "PATCH /teams/{team_id}/members/{user_id}": ("Team", "User"),
    "DELETE /teams/{team_id}/members/{user_id}": ("Team", "User"),
    "DELETE /access/grants/{grant_id}": ("RoleGrant",),
    "GET /knowledge/sources/{source_id}/sync": ("KnowledgeSource",),
    "GET /knowledge/sources/{source_id}/reading": ("KnowledgeSource",),
    "PUT /knowledge/sources/{source_id}/reading": ("KnowledgeSource",),
    "DELETE /knowledge/sources/{source_id}": ("KnowledgeSource",),
    "PATCH /knowledge/sources/{source_id}": ("KnowledgeSource",),
    "PUT /knowledge/sources/{source_id}/key": ("KnowledgeSource",),
    "PUT /ao/role-config/{role}": ("=coder",),
    "DELETE /ao/role-config/{role}": ("=coder",),
    **dict.fromkeys(
        [
            "GET /workspaces/{workspace_id}/sso",
            "PUT /workspaces/{workspace_id}/sso",
            "GET /workspaces/{workspace_id}/oidc",
            "PUT /workspaces/{workspace_id}/oidc",
            "POST /workspaces/{workspace_id}/sso/enable",
            "POST /workspaces/{workspace_id}/sso/disable",
            "DELETE /workspaces/{workspace_id}/sso",
            "POST /workspaces/{workspace_id}/sso/test",
            "GET /workspaces/{workspace_id}/scim/tokens",
            "POST /workspaces/{workspace_id}/scim/tokens",
        ],
        ("Workspace",),
    ),
    "DELETE /workspaces/{workspace_id}/scim/tokens/{token_id}": ("Workspace", "ScimToken"),
    **{
        f"{method} /scim/v2/{kind}/{{scim_id}}": (kind,)
        for kind in ("Users", "Groups")
        for method in ("GET", "PUT", "PATCH", "DELETE")
    },
}

#: Query or body parameters naming a resource: ``"METHOD /path param"`` -> its type.
NAMED: dict[str, str] = {
    # Before B makes a spec of its own (B's SPEC-1 has the same id as A's).
    "POST /context/assemble spec_ids": "Spec",
    "POST /context/assemble agent_run_id": "AgentRunLive",
    "POST /runner/leases runner_id": "ExternalRunner",
    "POST /runner/leases run_id": "AgentRunParked",
    "GET /board/tasks project_id": "Project",
    "GET /board/tasks epic_id": "Epic",
    "GET /board/tasks sprint_id": "Sprint",
    "POST /board/tasks project_id": "Project",
    "POST /board/tasks epic_id": "Epic",
    "POST /board/tasks sprint_id": "Sprint",
    "POST /board/tasks milestone_id": "Milestone",
    "POST /board/tasks/bulk sprint_id": "Sprint",
    "POST /board/tasks/bulk task_id": "Task",
    "GET /board/epics project_id": "Project",
    "POST /board/epics project_id": "Project",
    "GET /board/sprints project_id": "Project",
    "POST /board/sprints project_id": "Project",
    "POST /board/sprints task_ids": "Task",
    "GET /board/milestones project_id": "Project",
    "POST /board/milestones project_id": "Project",
    "GET /board/incidents project_id": "Project",
    "POST /board/incidents project_id": "Project",
    "POST /spec/constitution project_id": "Project",
    "POST /spec/specs epic_id": "Epic",
    "POST /knowledge/index source_id": "KnowledgeSource",
    "POST /knowledge/sync source_id": "KnowledgeSource",
    "POST /knowledge/sources repository_connection_id": "RepositoryConnection",
    "POST /knowledge/sources pm_connection_id": "PMConnection",
    "GET /knowledge/document source": "KnowledgeSource",
    "POST /world/facts subject_id": "WorldEntity",
    "POST /world/facts object_id": "WorldEntity",
    "POST /world/proposals subject_id": "WorldEntity",
    "POST /world/proposals/decisions decisions[].proposal_id": "WorldProposal",
    "POST /world/merges survivor_id": "WorldEntity",
    "POST /world/merges merged_id": "WorldEntity2",
    "POST /world/decisions fact_ids": "WorldFact",
    "POST /spec/specs/{spec_id}/approve fact_ids": "WorldFact",
    "GET /world/documents source": "KnowledgeSource",
    "GET /world/facts subject": "WorldEntity",
    "GET /world/facts object": "WorldEntity",
    "GET /world/facts/{fact_id}/removal also_fact_ids": "WorldFact",
    "POST /world/facts/{fact_id}/removal also_fact_ids": "WorldFact",
    "GET /board/tasks assignee_id": "User",
    "GET /audit actor_id": "User",
    "GET /audit target_id": "Task",
    "GET /tasks/{task_id}/held-out-scenarios/results workflow_run_id": "WorkflowRun",
    "POST /board/tasks assignee_id": "User",
    "POST /board/tasks/bulk assignee_id": "User",
    "POST /board/tasks/{task_id}/dependencies depends_on_id": "Task",
    "PATCH /board/tasks/{task_id} assignee_id": "User",
    "PATCH /board/tasks/{task_id} epic_id": "Epic",
    "PATCH /board/tasks/{task_id} milestone_id": "Milestone",
    "PATCH /board/tasks/{task_id} project_id": "Project",
    "PATCH /board/tasks/{task_id} sprint_id": "Sprint",
    "PATCH /integration/repositories/{connection_id} policy_profile_id": "PolicyProfile",
    "PATCH /board/epics/{epic_id} project_id": "Project",
    "PATCH /board/sprints/{sprint_id} project_id": "Project",
    "PATCH /board/sprints/{sprint_id} task_ids": "Task",
    "PATCH /board/milestones/{milestone_id} project_id": "Project",
    "PATCH /board/incidents/{incident_id} project_id": "Project",
    "PATCH /teams/{team_id} parent_team_id": "Team",
    "POST /approvals subject_id": "Task",
    "POST /incidents commander_id": "User",
    "POST /incidents repo_id": "RepositoryConnection",
    "POST /factory/pause repository_id": "RepositoryConnection",
    "POST /factory/resume repository_id": "RepositoryConnection",
    "POST /incidents deployment_id": "Deployment",
    "PUT /incidents/{incident_id}/deployment deployment_id": "Deployment",
    "POST /integrations/alerts/manual deployment_id": "Deployment",
    "POST /sprints/{sprint_id}/complete next_sprint_id": "Sprint2",
    "POST /world/facts/{fact_id}/supersede subject_id": "WorldEntity",
    "POST /world/facts/{fact_id}/supersede object_id": "WorldEntity",
    "POST /world/proposals object_id": "WorldEntity2",
    "PUT /world/scenarios/{scenario_id}/changes changes[].fact_id": "WorldFact",
    "PUT /world/scenarios/{scenario_id}/changes changes[].statement.subject_id": "WorldEntity",
    "PUT /world/scenarios/{scenario_id}/changes changes[].statement.object_id": "WorldEntity2",
    "PUT /spec/specs/{spec_id} epic_id": "Epic",
    "POST /workflow/runs task_id": "Task",
    "POST /agent/runs task_id": "Task",
    "GET /policy/rule-evaluations agent_run_id": "AgentRun",
    "GET /marketplace/listings registry_id": "MarketplaceRegistry",
    "POST /marketplace/publish registry_id": "MarketplaceRegistry",
    "POST /marketplace/preview registry_id": "MarketplaceRegistry",
    "POST /marketplace/install registry_id": "MarketplaceRegistry",
    "POST /approvals project_id": "Project",
    "POST /approvals task_id": "Task",
    "POST /approvals agent_run_id": "AgentRun",
    "POST /approvals workflow_run_id": "WorkflowRun",
    "GET /approvals agent_run_id": "AgentRun",
    "GET /approvals project_id": "Project",
    "GET /attestations agent_run_id": "AgentRun",
    "GET /attestations workflow_run_id": "WorkflowRun",
    "POST /observability/analytics/budgets project_id": "Project",
    "PUT /observability/analytics/budgets/{budget_id} project_id": "Project",
    "GET /cost/summary scope_id": "Project",
    "GET /cost/timeseries scope_id": "Project",
    "GET /cost/changes project_id": "Project",
    "POST /incidents project_id": "Project",
    "GET /incidents project_id": "Project",
    "GET /incidents/reliability project_id": "Project",
    "POST /integrations/alerts/manual project_id": "Project",
    "GET /observability/audit run_id": "AgentRun",
    "GET /observability/analytics/incidents/reliability project_id": "Project",
    "GET /observability/analytics/dora project_id": "Project",
    "GET /observability/analytics/coverage/trend project_id": "Project",
    "POST /integrations/pm/connections project_id": "Project",
    "POST /automations/{rule_id}/test task_id": "Task",
    "POST /projects/{project_id}/deployments agent_run_id": "AgentRun",
    "POST /projects/{project_id}/deployments workflow_run_id": "WorkflowRun",
    "POST /estimation-scales project_id": "Project",
    "GET /estimation-scales project_id": "Project",
    "PUT /sprints/{sprint_id}/capacity member_id": "User",
    "GET /portfolio/velocity project_ids": "Project",
    "POST /teams parent_team_id": "Team",
    "POST /teams/{team_id}/members user_id": "User",
    "GET /access/grants principal_id": "User",
    "GET /access/grants scope_id": "Project",
    "GET /access/effective principal_id": "User",
    "GET /access/effective project_id": "Project",
    "PUT /projects/{project_id}/visibility owner_team_id": "Team",
    "POST /projects/{project_id}/team-access team_id": "Team",
    "GET /ao/role-config project_id": "Project",
    "GET /risk/classifications agent_run_id": "AgentRun",
    "GET /risk/classifications workflow_run_id": "WorkflowRun",
    "PUT /ao/role-config/{role} project_id": "Project",
    "DELETE /ao/role-config/{role} project_id": "Project",
    "POST /mcp/connections id": "MCPConnection",
    "POST /integration/routes pm_connection_id": "PMConnection",
    "POST /integration/routes project_id": "Project",
    "POST /integration/routes targets[].repository_connection_id": "RepositoryConnection",
    "PATCH /integration/routes/{route_id} targets[].repository_connection_id": (
        "RepositoryConnection"
    ),
    "POST /access/grants principal.id": "User",
    "POST /access/grants scope.id": "Project",
    "PUT /projects/{project_id}/pipeline environments[].gate_config.approver_user_ids": "User",
    "PUT /projects/{project_id}/pipeline environments[].gate_config.approver_team_ids": "Team",
    "POST /projects/{project_id}/automations actions[].assignee_id": "User",
    "PATCH /automations/{rule_id} actions[].assignee_id": "User",
}

#: Routes listing the caller's resources, and the types whose instances they list.
LISTS: dict[str, tuple[str, ...]] = {
    "GET /auth/api-keys": ("PlatformAPIKey",),
    "GET /integration/repositories": ("RepositoryConnection",),
    "GET /integration/routes/map": ("BoardRoute",),
    "GET /auth/secrets": ("Secret",),
    "GET /board/tasks": ("Task",),
    "GET /board/epics": ("Epic",),
    "GET /board/sprints": ("Sprint",),
    "GET /board/milestones": ("Milestone",),
    "GET /board/incidents": ("Incident",),
    "GET /knowledge/sources": ("KnowledgeSource",),
    "GET /spec/specs": ("SpecKey",),
    "GET /world/entities": ("WorldEntity",),
    "GET /world/conversations": ("WorldConversation",),
    "GET /world/scenarios": ("WorldScenario",),
    "GET /world/databases": ("WorldDatabase",),
    "GET /world/documents": ("WorldDocument",),
    "GET /world/drops": ("WorldExtractionDrop",),
    "GET /world/jobs": ("WorldDocument",),
    "GET /world/activity": ("WorldEntity",),
    "GET /world/merges": ("WorldEntityMerge",),
    "GET /world/facts": ("WorldFact",),
    "GET /world/links": ("WorldPhraseLink",),
    "GET /world/rules": ("WorldRule",),
    "GET /world/proposals": ("WorldProposal",),
    "GET /world/ontology/classes": ("WorldClass",),
    "GET /world/ontology/relations": ("WorldRelation",),
    "GET /world/ontology/imports": ("WorldVocabularyImport",),
    "GET /workflow/editor/definitions": ("WorkflowDefinition",),
    "GET /workflow/claims": ("LinePathClaim",),
    "GET /workflow/runs": ("WorkflowRun",),
    "GET /policy/rule-evaluations": ("PolicyRuleEvaluation",),
    "GET /mcp/connections": ("MCPConnection",),
    "GET /marketplace/registries": ("MarketplaceRegistry",),
    "GET /failed-tasks": ("FailedTask",),
    "GET /marketplace/listings": ("MarketplaceListing",),
    "GET /marketplace/installations": ("MarketplaceInstallation",),
    "GET /marketplace/audit": ("MarketplaceAuditLog",),
    "GET /approvals": ("ApprovalRequest",),
    "GET /change-audits": ("ChangeAudit",),
    "GET /attestations": ("Attestation",),
    "GET /changes": ("ChangeOutcome",),
    "GET /cost/changes": ("ChangeOutcome",),
    "GET /audit": ("AuditLog",),
    "GET /agent/runs": ("AgentRun",),
    "GET /incidents": ("DeclaredIncident",),
    "GET /observability/analytics/budgets": ("Budget",),
    "GET /integrations/pm/connections": ("PMConnection",),
    "GET /estimation-scales": ("EstimationScale",),
    "GET /teams": ("Team",),
    "GET /access/grants": ("RoleGrant",),
    "GET /projects": ("Project",),
    "GET /benchmarks": ("SuiteSlug",),
    "GET /risk/classifications": ("RiskClassification",),
    "GET /flags": ("FeatureFlag",),
    # Per-gate counts only: a gate only A observed must not appear in B's.
    "GET /risk/agreement": ("RiskGate",),
    # A repository only A has had gates judged on must not appear in B's.
    "GET /autonomy/agreement": ("JudgedRepository",),
    "GET /scim/v2/Users": ("Users",),
    "GET /scim/v2/Groups": ("Groups",),
    "GET /workspace/export": ("Task", "AgentRun", "KnowledgeSource", "AuditLog", "BoardRoute"),
}

#: Bodies for writes, so a call reaches its handler (others are built from the schema).
#: ``"{Type}"`` stands for the caller's own instance of that type.
#: A key ``"METHOD /path param"`` gives the body for naming ``param`` there.
BODIES: dict[str, Any] = {
    "PUT /repositories/{connection_id}/autonomy": {"level": "supervised", "reason": "x"},
    "PUT /repositories/{connection_id}/autonomy/security-work": {"open": False},
    "POST /board/tasks/bulk": [{"task_id": "{Task}"}],
    "PUT /observability/analytics/budgets/{budget_id}": {"name": "x", "amount": 1},
    "POST /observability/analytics/budgets project_id": {
        "name": "x",
        "amount": 1,
        "scope": "project",
    },
    "PUT /observability/analytics/budgets/{budget_id} project_id": {
        "name": "x",
        "amount": 1,
        "scope": "project",
    },
    **dict.fromkeys(
        ["POST /integration/routes pm_connection_id", "POST /integration/routes project_id"],
        _ROUTE,
    ),
    "POST /integration/routes targets[].repository_connection_id": {
        "pm_connection_id": "{PMConnection}",
        "priority": 0,
        "targets": [{}],
    },
    "PATCH /integration/routes/{route_id} targets[].repository_connection_id": {"targets": [{}]},
    "POST /world/facts subject_id": {"phrase": "x", "value": "x"},
    "POST /world/facts object_id": {"phrase": "x", "subject_id": "{WorldEntity}"},
    "POST /world/facts/{fact_id}/retract": {"reason": "other"},
    "PUT /world/databases/{database_id}/links": {
        "table": "public.a",
        "type_key": "a_kind",
        "key_column": "name",
    },
    "POST /world/databases/{database_id}/ask": {"question": "x", "query": {"table": "x"}},
    "POST /world/facts/{fact_id}/supersede subject_id": {"phrase": "x", "value": "x"},
    "POST /world/facts/{fact_id}/supersede object_id": {
        "phrase": "x",
        "subject_id": "{WorldEntity}",
    },
    "POST /world/proposals object_id": {"phrase": "x", "subject_id": "{WorldEntity}"},
    "PUT /world/scenarios/{scenario_id}/changes changes[].fact_id": {
        "changes": [{"action": "withdraw"}]
    },
    "PUT /world/scenarios/{scenario_id}/changes changes[].statement.subject_id": {
        "changes": [{"action": "add", "statement": {"phrase": "x", "value": "x"}}]
    },
    "PUT /world/scenarios/{scenario_id}/changes changes[].statement.object_id": {
        "changes": [{"action": "add", "statement": {"phrase": "x", "subject_id": "{WorldEntity}"}}]
    },
    "POST /sprints/{sprint_id}/complete": {"carryover": "next_sprint"},
    "PUT /world/rules/{key}": {"name": "x", "definition": _WORLD_RULE},
    "POST /world/proposals/decisions decisions[].proposal_id": {"decisions": [{"accept": True}]},
    "POST /world/merges": {"survivor_id": "{WorldEntity}", "merged_id": "{WorldEntity2}"},
    "POST /agent/runs": {"objective": "x"},
    "POST /runner/leases run_id": {"runner_id": "{ExternalRunner}"},
    "POST /approvals": {"gate_type": "spec", "subject_type": "task"},
    # The caller's own project, so the commander and repository are what decide the answer.
    "POST /incidents": {"title": "x", "project_id": "{Project}"},
    "POST /integrations/alerts/manual deployment_id": {"title": "x", "project_id": "{Project}"},
    "POST /projects/{project_id}/automations": _RULE,
    "POST /projects/{project_id}/team-access": {"team_id": "{Team}", "access_level": "read"},
    "POST /teams/{team_id}/members": {"user_id": "{User}"},
    "POST /access/grants": {
        "principal": {"type": "user", "id": "{User}"},
        "scope": {"type": "project", "id": "{Project}"},
        "role": "viewer",
    },
    "PUT /projects/{project_id}/pipeline": {
        "repo_id": "x",
        "environments": [{"name": "dev", "rank": 0, "gate_config": {}}],
    },
    "POST /projects/{project_id}/automations actions[].assignee_id": {
        **_RULE,
        "actions": [{"type": "set_assignee"}],
    },
    "PATCH /automations/{rule_id} actions[].assignee_id": {
        **_RULE,
        "actions": [{"type": "set_assignee"}],
        "version": 1,
    },
    "POST /workflow/editor/definitions/{name}/fork": {"name": "b_fork", "title": "B"},
    "PUT /spec/specs/{spec_id}": {"id": "SPEC-1", "name": "x"},
    "PUT /spec/specs/{spec_id}/manifest": {"content": "id: SPEC-1\nname: x\n"},
}

#: Writes that create the caller's own resource at an identifier it names, each with why.
#: B naming A's identifier there must answer as naming one of nothing and leave A's alone;
#: they run after every other call, so what they make cannot answer another check.
UPSERTS: dict[str, str] = {
    **dict.fromkeys(
        ["PUT /spec/specs/{spec_id}", "PUT /spec/specs/{spec_id}/manifest"],
        "Create or update a spec in the caller's own spec root: a spec's id derives from "
        "its key, which each workspace numbers from SPEC-1",
    ),
    "POST /mcp/connections id": "A connection's id is a name its workspace chooses",
    "POST /observability/runs/{run_id}/trace": "Records the caller's own trace for a run id; "
    "traces are kept per workspace",
}

#: Upserts whose body must name the resource in the path (#680): any other identifier is
#: refused (422) before a lookup, whatever A holds, so B's answer for an identifier of
#: nothing cannot be the one for A's; that A's resource is left alone is still checked.
KEYED_UPSERTS = frozenset({"PUT /spec/specs/{spec_id}", "PUT /spec/specs/{spec_id}/manifest"})

#: Writes that answer 200 with a result for each item, and what a refused item says there:
#: B naming A's must get exactly that, as naming nothing does.
REFUSED_PER_ITEM: dict[str, str] = {
    "POST /world/proposals/decisions decisions[].proposal_id": '"decided":false',
}

#: OPEN DEFECTS the matrix found and this change did not fix (PT-13, #189), each with the
#: behaviour required. Every entry must still fail: once fixed, it must be removed here.
OPEN_DEFECTS: dict[str, str] = {}

#: Reads whose answer for A's own resource the matrix cannot make differ from one for
#: nothing, each with why. B's answer must still match the one for nothing.
NOT_SEEDED: dict[str, str] = {
    "GET /world/databases/{database_id}/catalogue": "The seeded database has no server to "
    "answer; test_database_questions.py asks one of another workspace",
    "GET /incidents/{incident_id}/postmortem": "A postmortem exists only once an incident "
    "is resolved through its lifecycle; the read answers 'no postmortem' otherwise",
    "GET /tasks/{task_id}/held-out-scenarios/results workflow_run_id": "Results exist only "
    "once a run has executed the held-out scenarios",
    "GET /observability/audit run_id": "The observability audit trail fills only from a "
    "running agent's events",
    "GET /agent/runs/{run_id}/pull-request": "A run has a pull request only once its "
    "finalizer opens one on GitHub; the read answers 404 otherwise",
    "GET /agent/runs/{run_id}/branch-bundle": "A run has a branch to bundle only once it "
    "commits in a worker's mirror; the read answers 404 otherwise",
}

#: Query parameters a route needs, so a call reaches its handler.
QUERIES: dict[str, dict[str, Any]] = {
    "GET /projects/{project_id}/cfd": {"start": "2026-01-01", "end": "2026-02-01"},
    "GET /workflow/editor/definitions/{name}/diff": {"from": 1, "to": 1},
    "GET /mcp/connections/{connection_id}/resources/read": {
        "uri": "confluence://engineering/page-2"
    },
    "PATCH /marketplace/installations/{installation_id}": {"pinned": True},
    "GET /cost/summary": {"scope": "project"},
    "GET /cost/timeseries": {"scope": "project"},
    "GET /knowledge/document": {"path": "a.md"},
}

#: The types workspace B makes too, so B's own calls name B's parents. Types a workspace
#: names itself (spec key, definition name, connection id, slug) are left out.
B_SEEDS = {
    "ExternalRunner",
    "Project",
    "MarketplaceRegistry",
    "RegistrySlug",
    "Workspace",
    "User",
    "Gate",
    "Revision",
    "SpecVersion",
    "Epic",
    "Sprint",
    "Sprint2",
    "SprintStarted",
    "Milestone",
    "Incident",
    "DeclaredIncident",
    "Task",
    "Team",
    "EstimationScale",
    "AutomationRule",
    "WorldDatabase",
    "WorldEntity",
    "WorldEntity2",
    "WorldFact",
    "WorldScenario",
    "Spec",
    "AgentRun",
    "RunRecording",
    "WorkflowRun",
    "Pipeline",
    "RepositoryConnection",
    "PMConnection",
    "BoardRoute",
    "Budget",
}

#: Models the API serves only under a parent's identifier (swept in :data:`ROUTES`) or for
#: the caller's own workspace with no identifier at all, and the routes that serve them.
SERVED_UNDER: dict[str, tuple[str, ...]] = {
    "AoWorkspaceSettings": ("GET /ao/settings", "PUT /ao/settings"),
    "SlackDigestSetting": ("GET /integration/slack/digest", "PUT /integration/slack/digest"),
    "PagingSetting": ("GET /integration/slack/paging", "PUT /integration/slack/paging"),
    "WorkspaceRetention": ("GET /workspace/retention", "PUT /workspace/retention"),
    "AgentRoleConfig": ("PUT /ao/role-config/{role}", "DELETE /ao/role-config/{role}"),
    "AgentRunEvent": ("GET /agent/runs/{run_id}/events",),
    "ApprovalDecision": ("GET /approvals/{approval_id}/decisions",),
    "PolicyOverrideGrant": ("POST /approvals/{approval_id}/decision",),
    "AutomationExecution": ("GET /automations/{rule_id}/executions",),
    "CostEvent": ("GET /tasks/{task_id}/cost", "GET /cost/summary", "GET /cost/timeseries"),
    "CoverageSnapshot": ("GET /observability/analytics/coverage/trend",),
    "SkillProfileSnapshot": ("GET /observability/analytics/coverage/rollup",),
    "DeploymentApproval": ("POST /deployments/{deployment_id}/decision",),
    "DeploymentTransition": ("GET /deployments/{deployment_id}",),
    "DeploymentCheckResult": ("GET /deployments/{deployment_id}/gate",),
    "Environment": ("GET /projects/{project_id}/pipeline",),
    "EnvironmentPipeline": ("GET /projects/{project_id}/pipeline",),
    "ExternalIdentity": ("GET /scim/v2/Users/{scim_id}",),
    "ScimGroup": ("GET /scim/v2/Groups/{scim_id}",),
    "ScimGroupMember": ("GET /scim/v2/Groups/{scim_id}",),
    "SsoConfiguration": ("GET /workspaces/{workspace_id}/sso",),
    "SsoDomain": ("GET /workspaces/{workspace_id}/sso",),
    "OidcConfiguration": ("GET /workspaces/{workspace_id}/oidc",),
    "KnowledgeSyncRun": (
        "GET /mcp/connections/{connection_id}/index",
        "GET /knowledge/sources/{source_id}/sync",
    ),
    "MCPIndexedResource": ("GET /mcp/connections/{connection_id}/index",),
    "RetrievalChunk": ("POST /knowledge/search", "GET /knowledge/document"),
    "RetrievalChunkPast": ("POST /knowledge/search", "GET /knowledge/document"),
    "RetrievalTermStat": ("POST /knowledge/search",),
    "RetrievalWorkspaceStat": ("POST /knowledge/search",),
    "PMTaskLink": ("GET /integrations/pm/connections/{connection_id}/links",),
    "PMDispatchQueueEntry": ("GET /integrations/pm/connections/{connection_id}/queue",),
    # The caller's own workspace's pause, no identifier taken.
    "PMDispatchPause": ("GET /integrations/pm/dispatch", "POST /integrations/pm/dispatch/resume"),
    "FactoryPause": ("GET /factory/status", "POST /factory/pause", "POST /factory/resume"),
    "RepositoryAutonomy": (
        "GET /repositories/{connection_id}/autonomy",
        "PUT /repositories/{connection_id}/autonomy",
        "PUT /repositories/{connection_id}/autonomy/security-work",
    ),
    "ProjectTeamAccess": ("GET /projects/{project_id}/team-access",),
    "RedTeamRecord": ("GET /workflow/runs/{run_id}/red-team",),
    "SkillProfile": ("GET /marketplace/installations",),
    "SprintBurndownSnapshot": ("GET /sprints/{sprint_id}/burndown",),
    "SprintMemberCapacity": ("GET /sprints/{sprint_id}/capacity",),
    "SprintScopeEvent": ("GET /sprints/{sprint_id}/report",),
    "SprintVelocity": ("GET /projects/{project_id}/velocity",),
    "TaskDependency": ("POST /board/tasks/{task_id}/dependencies",),
    "TaskEstimateEvent": ("GET /tasks/{task_id}/estimate-history",),
    "TaskStatusEvent": ("GET /projects/{project_id}/cfd",),
    "TeamMember": ("GET /teams/{team_id}/members",),
    # Swept as DeclaredIncident: an incident's own rows, reached by the incident's id.
    "IncidentEvent": ("GET /incidents/{incident_id}/timeline",),
    "RemediationPlan": ("GET /incidents/{incident_id}/remediation",),
    "Postmortem": ("GET /incidents/{incident_id}/postmortem",),
    "PostmortemActionItem": ("GET /incidents/{incident_id}/postmortem",),
    # An alert attaches to an open incident of its own workspace only.
    "IncidentAlert": ("POST /integrations/alerts/manual",),
    "WorkflowDefinitionRevision": ("GET /workflow/editor/definitions/{name}/revisions",),
    "WorkflowStationVisit": ("GET /workflow/runs/{run_id}/stations",),
    "WorldDerivation": ("POST /world/derive",),
    "WorldDecisionDue": ("GET /spec/specs/{spec_id}/facts",),
    "WorldAllowance": ("GET /knowledge/sources/{source_id}/reading",),
    "WorldDocument": ("POST /world/ingest",),
    "WorldScenarioChange": ("GET /world/scenarios/{scenario_id}",),
    "WorldMessage": ("GET /world/conversations/{conversation_id}",),
    "WorldEntityPast": ("PATCH /world/entities/{entity_id}", "GET /world/entities"),
    "WorldEvidence": ("GET /world/entities/{entity_id}",),
    "WorldExtractionDrop": ("POST /world/ingest",),
    "WorldFactFeedback": ("GET /world/facts",),
    "WorldFactLink": ("GET /world/facts",),
    # What was decided about a phrase: written with the decision, and listed nowhere.
    "WorldCheck": ("POST /world/proposals/{proposal_id}/decision",),
    "WorldJob": ("PUT /world/settings/upkeep",),
    "WorldAutoAccept": ("GET /world/settings/auto-accept", "PUT /world/settings/auto-accept"),
    # What a thing is like, to compare it: made and read by the upkeep only, in one workspace
    # (test_postgres.py proves the search stays in it).
    "WorldEntityVector": ("GET /world/proposals",),
    "WorldOpinion": ("GET /world/proposals", "GET /world/agreement"),
    "WorldRemoval": ("GET /world/facts", "POST /world/facts/{fact_id}/removal"),
    "RiskGateObservation": ("GET /risk/agreement",),
    # Counted, never listed, in the caller's own factory metrics (no identifier taken).
    "ChangeOutcome": (
        "GET /observability/analytics/factory",
        "GET /observability/analytics/lead-time",
        "GET /observability/analytics/outcomes",
    ),
    "ExternalRun": ("POST /runner/leases",),
    "ExternalRunnerOptIn": ("GET /runner/opt-in", "PUT /runner/opt-in"),
    "ChangeVerdict": ("GET /observability/analytics/outcomes",),
    "RunIntervention": ("GET /observability/analytics/factory",),
    # The caller's own marks, for the caller's own workspace and user (no identifier taken).
    "InboxItemState": ("GET /inbox", "GET /inbox/count", "PUT /inbox/items/{item_id}/state"),
}

#: Workspace-scoped models with no API surface, each with the reviewed reason.
NO_API_SURFACE: dict[str, str] = {
    "WorldSpeaker": "Read and written only through the recording it belongs to, whose routes are "
    "swept as WorldDocument",
    "WorldDatabaseQuestion": "Written when a database is asked and blanked by a removal, both in "
    "the caller's own workspace; no route serves it",
    "KnowledgeUpload": "The bytes of an added file until the worker has read them; written with "
    "the caller's own document, and no route serves them",
    "LineIntegrationSlot": "Taken and given up only by a line run's update_branch service "
    "body, for its own run's repository; no route serves it",
    "AutomationTrigger": "Written by the producer of a trigger in its own workspace and read by "
    "the worker's evaluation and sweep (#415); no route serves it",
    "HeldAutomationAction": "Read only by the release hook of its approval request, in that "
    "request's workspace (swept as ApprovalRequest); no route serves it",
    "IntegrationQueueEntry": "Written and read only by the worker's automatic integration "
    "queue (#195), keyed by the entry's own workspace; no route serves it",
    **dict.fromkeys(
        ["AgentRepoWorkspace", "PRGroup"],
        "Written and read only by the worker inside a run over several repositories (#381); no "
        "route reads it or takes its identifier",
    ),
    **dict.fromkeys(
        ["SandboxInstance", "SpecDocument"],
        "No code outside its model and migrations reads or writes this table",
    ),
    "APIKey": "No code reads or writes this table; the API keeps its keys in platform_api_key",
    "Constitution": "The spec engine keeps a project's constitution in the workspace's own spec "
    "root (swept through GET /spec/constitution/{project_id}); no code reads this table",
    "AuditChainHead": "The head of a workspace's audit hash chain, kept by the audit writer; "
    "no route reads or names it",
    "OAuthAccount": "Written and read only while its own person signs in through OAuth; no "
    "route names it",
    "SignInLink": "Redeemed by its one-time secret (GET /auth/sign-in-link), never by an id",
    "SubAgentRun": "Written and read only by the multi-agent coordinator inside a run",
    "SlackDigestDelivery": "The once-a-day key of the Slack digest, written and read only by "
    "the worker's slack.post_daily_digests task; no route reads it or takes its identifier",
    "Page": "A page to send: GET /inbox lists the caller's workspace's as items; no route takes "
    "its identifier",
    **dict.fromkeys(
        ["TraceabilityCriterionLink", "TraceabilitySpecRollup"],
        "The traceability projection: written and read by the projection and attestation "
        "services inside a run; no route reads it or takes its identifier",
    ),
}

#: Routes taking a path parameter that the matrix does not sweep, each with why.
NOT_AN_IDENTIFIER: dict[str, str] = {
    "PUT /inbox/items/{item_id}/state": "An inbox item id (``approval:<id>``, "
    "``run:<id>:<n>``, ``deploy:<id>``...) is looked up only among the caller's own "
    "workspace's waiting items; any other id is 404 and nothing is stored",
    "WS /ws/spec/{spec_id}": "A WebSocket: the spec room resolves the spec in the caller's own "
    "spec root, as the spec routes swept here do",
    "POST /benchmarks/{slug}/{version}/baseline": "The slug and version name a shared suite, "
    "no stored resource: the route accepts the newest check of the caller's own workspace "
    "(test_benchmark_schedule.py)",
    "POST /world/conflicts/{key}/dismiss": "The key of a contradiction is looked up only among "
    "those the caller's own facts have now; any other key is 404 and nothing is stored",
    "POST /integrations/alerts/{provider}/webhook": "Webhook (a non-goal of #189): the provider "
    "names no stored resource; check_workspace_selector_scoped probes its workspace selector",
    **dict.fromkeys(
        [
            "PUT /integrations/alerts/{provider}/webhook-secret",
            "DELETE /integrations/alerts/{provider}/webhook-secret",
        ],
        "The provider names no stored resource: the route acts on the caller's own workspace",
    ),
    **dict.fromkeys(
        [
            "GET /agent/runs/{run_id}/record/inputs",
            "POST /agent/runs/{run_id}/record/events",
            "POST /agent/runs/{run_id}/record/steps",
            "POST /agent/runs/{run_id}/record/handoff",
            "POST /agent/runs/{run_id}/record/usage",
            "GET /agent/runs/{run_id}/record/spend-cap",
        ],
        "Run token only (require_run_token): every credential but the live token of the run "
        "in the path gets the same 401, so B's admin is refused whatever it names; "
        "test_run_token.py refuses another workspace's run token alike for any run id",
    ),
    **dict.fromkeys(
        [
            "POST /runner/runs/{run_id}/renew",
            "POST /runner/runs/{run_id}/events",
            "POST /runner/runs/{run_id}/result",
        ],
        "Lease token only (require_lease): every credential but the live lease token of the "
        "run in the path gets the same 401 (test_runner_protocol.py)",
    ),
    "GET /integrations/pm/webhooks/{provider}/{connection_id}": (
        "The same empty answer for every id: nothing is looked up"
    ),
    "POST /integrations/pm/webhooks/{provider}/{connection_id}": (
        "Webhook (a non-goal of #189): authenticated by the connection's own shared secret"
    ),
    **dict.fromkeys(
        [
            "GET /auth/saml/{slug}/metadata",
            "GET /auth/saml/{slug}/login",
            "POST /auth/saml/{slug}/acs",
            "POST /auth/saml/{slug}/slo",
            "GET /auth/saml/{slug}/slo",
            "GET /auth/oidc/{slug}/login",
            "GET /auth/oidc/{slug}/callback",
        ],
        "Pre-authentication sign-in (a non-goal of #189): the slug selects whose identity "
        "provider a person signs in with",
    ),
    **dict.fromkeys(
        [
            "GET /public/leaderboard/{slug}/{version}",
            "GET /public/leaderboard/{slug}/{version}/submissions/{submission_id}",
            "GET /public/leaderboard/{slug}/{version}/submissions/{submission_id}/bundles",
        ],
        "Public by design: serves only published, public suites and submissions",
    ),
}

#: Query or body parameters named like an identifier that name no workspace resource of
#: another workspace, each with why (every other one is in :data:`NAMED`).
NOT_NAMED: dict[str, str] = {
    "POST /approvals/{approval_id}/decision fact_ids": "Read only for the spec gate of a run "
    "whose task has a spec, which no run here has; test_spec_facts.py names another "
    "workspace's fact at one and is refused",
    **dict.fromkeys(
        [
            "POST /board/tasks id",
            "PATCH /board/tasks/{task_id} id",
            "POST /board/tasks last_run.run_id",
            "POST /board/tasks last_run.workflow_run_id",
            "PATCH /board/tasks/{task_id} last_run.run_id",
            "PATCH /board/tasks/{task_id} last_run.workflow_run_id",
            "POST /board/epics id",
            "PATCH /board/epics/{epic_id} id",
            "POST /board/sprints id",
            "PATCH /board/sprints/{sprint_id} id",
            "POST /board/milestones id",
            "PATCH /board/milestones/{milestone_id} id",
            "POST /board/incidents id",
            "PATCH /board/incidents/{incident_id} id",
            "PUT /spec/specs/{spec_id} id",
            "POST /scim/v2/Users id",
            "PUT /scim/v2/Users/{scim_id} id",
            "POST /scim/v2/Groups id",
            "PUT /scim/v2/Groups/{scim_id} id",
        ],
        "A response field echoed in the request model; the handler ignores it",
    ),
    **dict.fromkeys(
        [
            *(f"POST /board/{kind}s spec_id" for kind in ("task", "epic")),
            *(f"PATCH /board/{kind}s/{{{kind}_id}} spec_id" for kind in ("task", "epic")),
        ],
        "A spec's id derives from its key, which each workspace numbers from SPEC-1: it "
        "names the caller's own spec",
    ),
    **dict.fromkeys(
        ["POST /world/chat conversation_id", "POST /world/chat retry_of"],
        "Refused before any lookup in the matrix: chat needs a model provider. "
        "apps/api/tests/test_world_chat.py asks in someone else's conversation",
    ),
    **dict.fromkeys(
        ["POST /spec/draft epic_id", "POST /spec/draft project_id"],
        "Refused before any lookup in the matrix: drafting needs a model provider",
    ),
    **dict.fromkeys(
        [
            "GET /observability/analytics/coverage/trend repo_id",
            "PUT /projects/{project_id}/pipeline repo_id",
        ],
        "A repository's name, matched inside the project named alongside it",
    ),
    "PUT /workspaces/{workspace_id}/oidc client_id": "The identity provider's client id",
    "POST /agent/runs/{run_id}/record/handoff run_id": "Replaced by the run token's own run "
    "(test_the_handoff_is_stored_under_its_own_run_whatever_the_body_says)",
    "POST /agent/runs/{run_id}/record/handoff task_id": "Kept only in the run's own handoff; "
    "close-out acts on the task in the run's stored objective, never on this field",
    "POST /runner/runs/{run_id}/events events[].event_id": "The runner's own idempotency key, "
    "scoped to its leased run",
    "POST /agent/runs/{run_id}/record/usage request_id": "The call's own idempotency key, "
    "unique only inside the run token's workspace; the ledger keys are the token's run",
    "GET /observability/audit connection_id": "An MCP connection's id: a name its workspace "
    "chooses, matched inside the caller's own audit trail",
    "POST /integrations/alerts/{provider}/webhook project_id": "Webhook (a non-goal of #189)",
    "POST /integrations/alerts/{provider}/webhook deployment_id": "Webhook (a non-goal of "
    "#189); still refused unless the workspace its secret verified holds it (#483)",
    **dict.fromkeys(
        [
            "POST /board/tasks acceptance_criteria[].id",
            "PATCH /board/tasks/{task_id} acceptance_criteria[].id",
            "POST /agent/runs acceptance_criteria[].id",
            "POST /agent/runs/{run_id}/replay objective.acceptance_criteria[].id",
            "POST /agent/runs/{run_id}/fork objective.acceptance_criteria[].id",
            "POST /agent/runs/{run_id}/record/handoff unmet_criteria[].id",
            "POST /spec/specs requirements[].id",
            *(
                f"PUT /spec/specs/{{spec_id}} {part}[].id"
                for part in (
                    "acceptance_criteria",
                    "constraints",
                    "decisions",
                    "non_goals",
                    "open_questions",
                    "requirements",
                )
            ),
            *(
                f"{route} graph.{part}[].id"
                for route in (
                    "POST /workflow/editor/definitions",
                    "PUT /workflow/editor/definitions/{name}/draft",
                )
                for part in ("nodes", "edges")
            ),
            *(
                f"POST /policy/{op} policy.{part}[].id"
                for op in ("evaluate", "simulate", "test")
                for part in ("rules", "risk_rules.derive")
            ),
            "POST /risk/classify rules.derive[].id",
            "POST /incidents/{incident_id}/remediation steps[].id",
            "POST /benchmarks/{slug}/{version}/submissions bundles[].case_id",
            "POST /benchmarks/{slug}/{version}/submissions bundles[].output_ids",
        ],
        "A key local to the document it is part of (a criterion, requirement, graph node, "
        "rule, step or benchmark case), not a resource of the workspace",
    ),
    **dict.fromkeys(
        [
            "POST /board/tasks knowledge_scope.workspace_id",
            "PATCH /board/tasks/{task_id} knowledge_scope.workspace_id",
            "POST /agent/runs knowledge_scope.workspace_id",
            "POST /agent/runs/{run_id}/replay objective.knowledge_scope.workspace_id",
            "POST /agent/runs/{run_id}/fork objective.knowledge_scope.workspace_id",
            "POST /board/tasks knowledge_scope.source_ids",
            "PATCH /board/tasks/{task_id} knowledge_scope.source_ids",
            "POST /agent/runs knowledge_scope.source_ids",
            "POST /agent/runs/{run_id}/replay objective.knowledge_scope.source_ids",
            "POST /agent/runs/{run_id}/fork objective.knowledge_scope.source_ids",
        ],
        "Stored with the task or run and copied to its sub-runs; no retrieval reads it "
        "(POST /knowledge/search replaces it with the caller's workspace)",
    ),
    **dict.fromkeys(
        [
            "POST /workflow/editor/definitions graph.autonomy_policy.id",
            "PUT /workflow/editor/definitions/{name}/draft graph.autonomy_policy.id",
        ],
        "A policy's name kept in the caller's own definition (#608); nothing looks it up",
    ),
    "POST /knowledge/search scope.workspace_id": "Replaced with the caller's workspace "
    "before the search (routers/knowledge.py)",
    "POST /knowledge/search scope.source_ids": "Narrows a search that already stays in the "
    "caller's workspace; another workspace's source finds nothing "
    "(test_search_narrows_by_source_path_and_date_in_the_tool_as_over_rest)",
    **dict.fromkeys(
        [
            *(f"POST /policy/{op} action.connection_id" for op in ("evaluate", "simulate")),
            "POST /policy/test suite.cases[].tool_call.connection_id",
            "POST /observability/runs/{run_id}/trace steps[].tool_call.connection_id",
            "POST /agent/runs/{run_id}/record/handoff steps[].tool_call.connection_id",
            "POST /agent/runs/{run_id}/record/steps tool_call.connection_id",
        ],
        "An MCP connection's id: a name its workspace chooses, evaluated or recorded as "
        "text, never looked up",
    ),
    **dict.fromkeys(
        [
            *(f"POST /policy/{op} context.repo_id" for op in ("evaluate", "simulate")),
            *(f"POST /policy/{op} policy.repo_id" for op in ("evaluate", "simulate", "test")),
            "POST /policy/test suite.cases[].context.repo_id",
        ],
        "A repository's name inside a policy document evaluated as given; nothing is read from it",
    ),
    **dict.fromkeys(
        [
            f"{route}decision.conditional_matches[].rule_id"
            for route in (
                "POST /observability/runs/{run_id}/trace steps[].",
                "POST /agent/runs/{run_id}/record/handoff steps[].",
                "POST /agent/runs/{run_id}/record/steps ",
            )
        ],
        "A policy rule's key recorded in the caller's own trace",
    ),
    **dict.fromkeys(
        [
            "POST /agent/runs/{run_id}/fork objective.task_id",
            "POST /agent/runs/{run_id}/replay objective.task_id",
        ],
        "The objective a recording is replayed with, run in memory: neither looked up nor "
        "stored (routers/agent.py)",
    ),
    "PUT /workspaces/{workspace_id}/sso idp.entity_id": "The identity provider's entity id",
    "PUT /workspaces/{workspace_id}/sso oidc.client_id": "The identity provider's client id",
}


def workspace_scoped_models() -> set[str]:
    import scf_db.models  # noqa: F401  (registers every model)
    from scf_db.base import WorkspaceScopedModel

    found: set[str] = set()
    stack = list(WorkspaceScopedModel.__subclasses__())
    while stack:
        cls = stack.pop()
        stack.extend(cls.__subclasses__())
        if not cls.__dict__.get("__abstract__"):
            found.add(cls.__name__)
    return found


def coverage() -> list[str]:
    """Every workspace-scoped model, and every identifier a route takes, is accounted for."""
    from route_matrix import routes

    from scf_api.main import create_app
    from scf_api.settings import Settings

    app = create_app(Settings(public_leaderboard_enabled=True, runner_protocol_enabled=True))
    spec = app.openapi()
    wrong: list[str] = []
    models = workspace_scoped_models()
    named = {t for ts in (*ROUTES.values(), *LISTS.values()) for t in ts} | set(NAMED.values())
    mapped = (named & models) | SERVED_UNDER.keys()
    unmapped = models - mapped - NO_API_SURFACE.keys()
    wrong += [f"workspace-scoped model with no route or reason: {m}" for m in sorted(unmapped)]
    wrong += [f"not a workspace-scoped model: {m}" for m in sorted(NO_API_SURFACE.keys() - models)]
    wrong += [
        f"mapped and without API surface: {m}" for m in sorted(NO_API_SURFACE.keys() & mapped)
    ]
    seeded = {name for name, _, _ in SEEDS}
    wrong += [f"named but never seeded: {t}" for t in sorted(named - seeded) if t[0] != "="]

    walked = {f"{method} {path}" for method, path, _ in routes(app)}
    taking = {key for key in walked if "{" in key} - {k for k in walked if "/workspaces/" in k}
    listed = ROUTES.keys() | NOT_AN_IDENTIFIER.keys() | {k for k in ROUTES if "/workspaces/" in k}
    wrong += [f"route taking an identifier, not swept: {k}" for k in sorted(taking - listed)]
    served = {route for routes_ in SERVED_UNDER.values() for route in routes_}
    tables = served | listed | LISTS.keys() | {e.rsplit(" ", 1)[0] for e in NAMED} | UPSERTS.keys()
    stale = {k.rsplit(" ", 1)[0] if k.count(" ") > 1 else k for k in tables} - walked
    wrong += [f"route the app does not serve: {k}" for k in sorted(stale)]

    found: set[str] = set()
    taken: set[str] = set()
    for path, operations in spec["paths"].items():
        for method, operation in operations.items():
            key = f"{method.upper()} {path}"
            params = [p["name"] for p in operation.get("parameters", []) if p["in"] == "query"]
            body = operation.get("requestBody", {}).get("content", {}).get("application/json", {})
            params += sorted(set(_fields(spec, body.get("schema", {}))))
            taken |= {f"{key} {p}" for p in params}
            leaves = {p: p.rsplit(".", 1)[-1] for p in params}
            found |= {
                f"{key} {p}"
                for p, leaf in leaves.items()
                if leaf == "id" or leaf.endswith(("_id", "_ids"))
            }
    # Workspace selectors are check_workspace_selector_scoped's.
    found -= {k for k in found if k.endswith(" workspace_id")}
    accounted = NAMED.keys() | NOT_NAMED.keys()
    wrong += [f"identifier parameter, not swept: {k}" for k in sorted(found - accounted)]
    wrong += [f"parameter the app does not take: {k}" for k in sorted(accounted - taken)]
    return wrong


def _fields(spec: dict[str, Any], schema: dict[str, Any]) -> Iterator[str]:
    """Every field a request schema takes, nested ones as dotted names (``a[].b.c``).

    A body that is a list takes its items' fields undotted, as the handler reads them. A
    schema that contains itself is walked once along each path.
    """
    components = spec.get("components", {}).get("schemas", {})

    def walk(schema: dict[str, Any], prefix: str, within: frozenset[str]) -> Iterator[str]:
        if "$ref" in schema:
            name = schema["$ref"].rsplit("/", 1)[-1]
            if name not in within:
                yield from walk(components[name], prefix, within | {name})
            return
        for key in ("allOf", "anyOf", "oneOf"):
            for option in schema.get(key, []):
                yield from walk(option, prefix, within)
        if "items" in schema:
            yield from walk(schema["items"], f"{prefix}[]" if prefix else prefix, within)
        for name, sub in schema.get("properties", {}).items():
            path = f"{prefix}.{name}" if prefix else name
            yield path
            yield from walk(sub, path, within)

    yield from walk(schema, "", frozenset())


_BACKENDS = (
    "BOARD",
    "AUDIT",
    "APPROVAL",
    "APIKEY",
    "PROJECTION",
    "POLICY_AUDIT",
    "PM_LINK",
    "OVERRIDE_GRANT",
    "SECRET",
)


def _clear_cached_services() -> None:
    """Drop every cached settings object and service, so they are built against this env."""
    for name, module in list(sys.modules.items()):
        if name.startswith("scf_"):
            for value in list(vars(module).values()):
                if callable(getattr(value, "cache_clear", None)):
                    value.cache_clear()


class Tenants:
    """Two workspaces with an admin each, on one app and one SQLite database."""

    def __init__(self, client: TestClient, factory: Any, database: str = "") -> None:
        self.client = client
        self.factory = factory
        self.database = database
        self.spec: dict[str, Any] = client.app.openapi()  # type: ignore[attr-defined]
        self.ids: dict[uuid.UUID, dict[str, Any]] = {WORKSPACE_A: {}, WORKSPACE_B: {}}
        self.workspace = WORKSPACE_A

    def act_as(self, workspace: uuid.UUID) -> None:
        self.workspace = workspace

    def principal(self) -> Any:
        from scf_api.deps import Principal
        from scf_contracts import UserRole

        return Principal(
            user_id=ADMIN_A if self.workspace == WORKSPACE_A else ADMIN_B,
            workspace_id=self.workspace,
            role=UserRole.ADMIN,
            email="tenant@example.com",
            auth_method="session_jwt",
            scopes=["*"],
            decides=True,
        )


@contextmanager
def tenants() -> Iterator[Tenants]:
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session, sessionmaker

    from scf_api.auth.service import get_authenticated_principal
    from scf_api.deps import get_current_principal
    from scf_api.main import create_app
    from scf_api.routers.agent import get_agent_enqueue
    from scf_api.routers.factory import get_wake_worker
    from scf_api.routers.integration import (
        get_github_client,
        get_slack_notifier,
    )
    from scf_api.routers.mcp import get_mcp_manager
    from scf_api.routers.repositories import get_readiness_check, get_risk_rules_fetch
    from scf_api.routers.scim import require_scim_token
    from scf_api.settings import Settings
    from scf_contracts import SlackDeliveryResult
    from scf_db.base import Base
    from scf_db.models import RoleGrant, ScimToken, User, Workspace
    from scf_mcp.manager import MCPConnectionManager
    from scf_mcp.testing import FakeTransport

    with tempfile.TemporaryDirectory() as tmp:
        url = f"sqlite:///{tmp}/tenants.db"
        env = {
            "SCF_DATABASE_URL": url,
            "SCF_SECRET_KEY": "tenant-matrix-master-key-0123456789",
            "SCF_SPEC_ROOT": f"{tmp}/specs",
            "SCF_RATELIMIT_ENABLED": "false",
            "SCF_ALLOW_SCRIPTED_AGENT": "true",
            "SCF_DEV_INSECURE": "1",
            "SCF_RUNNER_PROTOCOL_ENABLED": "true",
            **{f"SCF_{name}_BACKEND": "db" for name in _BACKENDS},
        }
        engine = create_engine(url)
        Base.metadata.create_all(engine)
        factory = sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
        with factory() as session:
            for ws, user, slug in ((WORKSPACE_A, ADMIN_A, "a"), (WORKSPACE_B, ADMIN_B, "b")):
                # Each tenant has one admin who both saves and approves specs.
                session.add(
                    Workspace(
                        id=ws,
                        name=slug.upper(),
                        slug=f"tenant-{slug}",
                        settings={"approvals": {"requester_may_decide": True}},
                    )
                )
                session.flush()
                session.add(User(id=user, workspace_id=ws, email=f"{slug}@example.com"))
                session.add(
                    RoleGrant(
                        workspace_id=ws,
                        principal_type="user",
                        principal_id=user,
                        scope_type="workspace",
                        scope_id=ws,
                        role="admin",
                    )
                )
            session.commit()
        # Triggers fire no Celery task: the sweep needs no broker.
        with (
            mock.patch.dict(os.environ, env),
            mock.patch("scf_api.services.automations.ApiAutomationDispatcher.dispatch"),
            # Module-global services: built against this env, the process's restored on exit.
            mock.patch("scf_api.auth.service._default_service", None),
            mock.patch("scf_api.observability.service._default_service", None),
        ):
            # The live GitHub gate's settings would send this app's lookups to the real server.
            for name in [n for n in os.environ if n.startswith("SCF_GITHUB_")]:
                del os.environ[name]
            _clear_cached_services()
            try:
                app = create_app(Settings())
                with TestClient(app, raise_server_exceptions=False) as client:
                    world = Tenants(client, factory, f"{tmp}/tenants.db")
                    app.dependency_overrides[get_current_principal] = world.principal
                    app.dependency_overrides[get_authenticated_principal] = world.principal
                    # SCIM authenticates a workspace's SCIM token, not a principal.
                    app.dependency_overrides[require_scim_token] = lambda: ScimToken(
                        workspace_id=world.workspace, name="t", token_hash="", token_prefix="t"
                    )
                    # Live servers stand in, so a call gets past "not configured" to its lookup.
                    manager = MCPConnectionManager(transport_factory=lambda *_: FakeTransport())
                    app.dependency_overrides[get_mcp_manager] = lambda: manager
                    app.dependency_overrides[get_github_client] = lambda: mock.Mock()
                    app.dependency_overrides[get_agent_enqueue] = lambda: lambda _objective: None
                    app.dependency_overrides[get_wake_worker] = lambda: lambda _resumed: None
                    app.dependency_overrides[get_readiness_check] = lambda: lambda *_: []
                    app.dependency_overrides[get_risk_rules_fetch] = lambda: lambda *_: None
                    notifier = mock.Mock()
                    notifier.notify_approval.return_value = SlackDeliveryResult(ok=False)
                    app.dependency_overrides[get_slack_notifier] = lambda: notifier
                    yield world
            finally:
                _clear_cached_services()
                engine.dispose()


def _schema_body(spec: dict[str, Any], method: str, path: str) -> Any:
    """A minimal body the route's request schema accepts (required fields only)."""
    components = spec.get("components", {}).get("schemas", {})

    def build(schema: dict[str, Any]) -> Any:
        if "$ref" in schema:
            return build(components[schema["$ref"].rsplit("/", 1)[-1]])
        for key in ("allOf", "anyOf", "oneOf"):
            if key in schema:
                options = [o for o in schema[key] if o.get("type") != "null"]
                return build(options[0])
        if "const" in schema:
            return schema["const"]
        if "enum" in schema:
            return schema["enum"][0]
        if schema.get("default") is not None:
            return schema["default"]
        kind = schema.get("type")
        if kind == "object" or "properties" in schema:
            required = schema.get("required", [])
            return {k: build(v) for k, v in schema.get("properties", {}).items() if k in required}
        if kind == "array":
            return [build(schema.get("items", {})) for _ in range(schema.get("minItems", 0))]
        if kind == "string":
            return {
                "uuid": str(uuid.uuid4()),
                "date-time": "2026-01-01T00:00:00Z",
                "date": "2026-01-01",
                "uri": "https://example.com",
                "email": "x@example.com",
            }.get(schema.get("format", ""), "x" * max(1, schema.get("minLength", 1)))
        if kind in ("integer", "number"):
            return max(1, schema.get("minimum", 1))
        if kind == "boolean":
            return False
        return None

    operation = spec["paths"][_openapi_path(spec, path)].get(method.lower(), {})
    content = operation.get("requestBody", {}).get("content", {})
    schema = content.get("application/json", {}).get("schema")
    return None if schema is None else build(schema)


def _openapi_path(spec: dict[str, Any], path: str) -> str:
    """The schema's path template that ``path`` (a template or a concrete path) matches."""
    if path in spec["paths"]:
        return path
    return next(p for p in spec["paths"] if re.fullmatch(re.sub(r"{[^}]+}", "[^/]+", p), path))


def _fill(value: Any, ids: dict[str, Any]) -> Any:
    """Replace each ``"{Type}"`` in ``value`` with that type's identifier from ``ids``."""
    if isinstance(value, str):
        match = re.fullmatch(r"{(\w+)}", value)
        return str(ids[match.group(1)]) if match else value
    if isinstance(value, dict):
        return {k: _fill(v, ids) for k, v in value.items()}
    if isinstance(value, list):
        return [_fill(v, ids) for v in value]
    return value


class _Fixed(str):
    """A path value that names no resource (``"=value"`` in :data:`ROUTES`)."""


def _missing(value: Any) -> Any:
    """An identifier of the same shape as ``value`` that names nothing."""
    if isinstance(value, _Fixed):
        return value
    try:
        uuid.UUID(str(value))
    except ValueError:
        return f"{value}0" if str(value)[-1:].isdigit() else f"{value}-none"
    return uuid.uuid4()


def _uuids(ids: dict[str, Any]) -> set[str]:
    found = set()
    for value in ids.values():
        try:
            found.add(str(uuid.UUID(str(value))))
        except ValueError:
            continue
    return found


def seed(world: Tenants, workspace: uuid.UUID, names: set[str] | None = None) -> None:
    """Create ``workspace``'s instance of each type in :data:`SEEDS` (of ``names`` if given)."""
    import scf_db.models as models

    world.act_as(workspace)
    ids = world.ids[workspace]
    own = {"workspace": workspace, "admin": ADMIN_A if workspace == WORKSPACE_A else ADMIN_B}
    for name, how, values in SEEDS:
        if names is not None and name not in names:
            continue
        filled = _fill(values, ids)
        if how.startswith("="):
            ids[name] = own.get(how[1:], how[1:])
            continue
        if " " in how:
            route, _, key = how.partition("#")
            method, template = route.split(" ", 1)
            path = re.sub(r"{(\w+)}", lambda m: str(ids[m.group(1)]), template)
            body = {**(_schema_body(world.spec, method, path) or {}), **filled}
            resp = world.client.request(method, path, json=body)
            assert resp.status_code < 300, (
                f"seeding {name}: {how} -> {resp.status_code} {resp.text}"
            )
            ids[name] = resp.json().get(key or "id") or name
            continue
        columns = {
            k: uuid.UUID(filled[k]) if re.fullmatch(r"{\w+}", str(v)) else v
            for k, v in values.items()
        }
        row = getattr(models, how)(id=uuid.uuid4(), workspace_id=workspace, **columns)
        with world.factory() as session:
            session.add(row)
            session.commit()
        ids[name] = row.id


@contextmanager
def restored(world: Tenants) -> Iterator[None]:
    """Put the database and the spec files back as they were after the calls inside."""
    import shutil
    import sqlite3

    specs = os.path.join(os.path.dirname(world.database), "specs")
    saved = sqlite3.connect(":memory:")
    with sqlite3.connect(world.database) as live:
        live.backup(saved)
    with tempfile.TemporaryDirectory() as copy:
        if os.path.isdir(specs):
            shutil.copytree(specs, f"{copy}/specs")
        try:
            yield
        finally:
            with sqlite3.connect(world.database) as live:
                saved.backup(live)
            saved.close()
            shutil.rmtree(specs, ignore_errors=True)
            if os.path.isdir(f"{copy}/specs"):
                shutil.copytree(f"{copy}/specs", specs)


def _send(
    world: Tenants, key: str, values: list[Any], named: tuple[str, Any] | None = None
) -> tuple[int, str]:
    """Call ``key`` with ``values`` in its path (and ``named`` in its query or body).

    The body is the caller's own: :data:`BODIES` filled with the caller's identifiers. The
    answer's text has every identifier sent replaced, so two answers compare as equal when
    they differ only in the identifier named.
    """
    method, path = key.split(" ", 1)
    for param, value in zip(re.findall(r"{(\w+)}", path), values, strict=True):
        path = path.replace("{" + param + "}", str(value))
    entry = f"{key} {named[0]}" if named else key
    if entry in BODIES or key in BODIES:
        body = _fill(BODIES.get(entry, BODIES.get(key)), world.ids[world.workspace])
    else:
        body = _schema_body(world.spec, method, key.split(" ", 1)[1])
    query = dict(QUERIES.get(key, {}))
    sent = [str(v) for v in values]
    if named is not None:
        param, value = named
        sent.append(str(value))
        value = [str(value)] if param.endswith("_ids") else str(value)
        if method == "GET" or _in_query(world.spec, key, param):
            query[param] = value
        elif "." in param:
            body = _put(body or {}, param, value)
        elif isinstance(body, list):
            body = [{**item, param: value} for item in body]
        else:
            body = {**(body or {}), param: value}
    resp = world.client.request(method, path, params=query, json=body)
    text = resp.text
    for value in sent:
        text = text.replace(value, "<id>")
    return resp.status_code, text


def _put(body: Any, path: str, value: Any) -> Any:
    """``body`` with the dotted field ``path`` set to ``value`` (in every item of a list)."""
    head, _, rest = path.partition(".")
    if head.endswith("[]"):
        items = body.get(head[:-2]) or [{}]
        return {**body, head[:-2]: [_put(item, rest, value) for item in items]}
    if rest:
        return {**body, head: _put(body.get(head) or {}, rest, value)}
    return {**body, head: value}


#: Routes that take a body to answer a query and change nothing.
READ_POSTS = {"POST /context/assemble"}


def _reads(key: str) -> bool:
    return key.startswith("GET ") or key in READ_POSTS


def _in_query(spec: dict[str, Any], key: str, param: str) -> bool:
    method, path = key.split(" ", 1)
    operation = spec["paths"][path][method.lower()]
    return any(p["name"] == param and p["in"] == "query" for p in operation.get("parameters", []))


def sweep(world: Tenants) -> list[str]:
    """Every way workspace B can name A's resources, and what each answered."""
    wrong: list[str] = []
    theirs, mine = world.ids[WORKSPACE_A], world.ids[WORKSPACE_B]

    def of(ids: dict[str, Any], names: tuple[str, ...]) -> list[Any]:
        return [_Fixed(n[1:]) if n.startswith("=") else ids[n] for n in names]

    paths = {
        key: of(theirs, names)
        for key, names in ROUTES.items()
        if not all(n.startswith("=") for n in names)
    }
    reads = [key for key in paths if key.startswith("GET ")]
    named = [(*entry.rsplit(" ", 1), name) for entry, name in NAMED.items()]
    writes = [entry for entry in named if not _reads(entry[0])]
    last = [entry for entry in writes if " ".join(entry[:2]) in UPSERTS]

    # A reads and lists its own resources, and its own identifier changes what each write
    # answers, so a refusal to B is not an empty seed or a body refused before any lookup.
    world.act_as(WORKSPACE_A)
    for key in set(reads) - NOT_SEEDED.keys():
        answer = _send(world, key, paths[key])
        if answer[0] >= 300 or answer == _send(world, key, [_missing(v) for v in paths[key]]):
            wrong.append(
                f"{key}: A's read shows nothing of its own -> {answer[0]} {answer[1][:200]}"
            )

    def own_named_reads_change(when: str) -> None:
        world.act_as(WORKSPACE_A)
        for key, param, name in named:
            own = of(theirs, ROUTES.get(key, ()))
            if (
                f"{key} {param}" not in NOT_SEEDED
                and _reads(key)
                and _send(world, key, own, (param, theirs[name]))
                == _send(world, key, own, (param, _missing(theirs[name])))
            ):
                wrong.append(f"{key} {param}: A's own changes nothing{when}")

    own_named_reads_change("")
    for key, names in LISTS.items():
        text = world.client.get(key.split(" ", 1)[1]).text
        wrong += [f"{key}: A's list lacks its {n}" for n in names if str(theirs[n]) not in text]
    # Every write first answers A's own identifier unlike one that names nothing, so B's
    # refusal there proves something. Each probe starts from the seeds and puts them back
    # (database and spec files).
    probes = [(key, None, None) for key in paths.keys() - set(reads) - UPSERTS.keys()]
    probes += [entry for entry in writes if f"{entry[0]} {entry[1]}" not in UPSERTS]
    for key, param, name in sorted(probes, key=lambda p: (p[0].startswith("DELETE"), p[0])):
        values = of(theirs, ROUTES.get(key, ()))
        if name is None:  # a path write: its identifiers, against ones that name nothing
            own, none = (values, None), ([_missing(v) for v in values], None)
        else:
            own, none = (values, (param, theirs[name])), (values, (param, _missing(theirs[name])))
        with restored(world):
            answer = _send(world, key, *own)
        with restored(world):
            missing = _send(world, key, *none)
        if answer == missing:
            where = f"{key} {param}" if param else key
            wrong.append(f"{where}: A's own changes nothing -> {answer[0]} {answer[1][:200]}")
    # What A reads the same twice, B's calls must leave the same.
    first = {key: _send(world, key, paths[key]) for key in reads}
    stable = {k: answer for k, answer in first.items() if _send(world, k, paths[k]) == answer}

    world.act_as(WORKSPACE_B)
    leaked = _uuids(theirs)
    for key, names in LISTS.items():
        resp = world.client.get(key.split(" ", 1)[1])
        seen = sorted(i for i in leaked | {str(theirs[n]) for n in names} if i in resp.text)
        if resp.status_code != 200 or seen:
            wrong.append(f"{key}: B's list -> {resp.status_code}, shows A's {seen}")
    # Reads before writes, so a write B wrongly made cannot hide or fake a read's answer;
    # path writes before body writes, which make B's own resources.
    for key in reads:
        _expect_hidden(world, wrong, key, paths[key])
    # A's own still changes each named read's answer, now that A's write probes have run.
    own_named_reads_change(" (after A's writes)")
    world.act_as(WORKSPACE_B)
    for key, param, name in named:
        if _reads(key):
            own = of(mine, ROUTES.get(key, ()))
            _expect_named_hidden(world, wrong, key, param, theirs[name], own)
    wrong += mcp_sweep(world)
    wrong += a2a_sweep(world)
    world.act_as(WORKSPACE_B)
    for key in paths.keys() - set(reads) - UPSERTS.keys():
        _expect_hidden(world, wrong, key, paths[key])
    # B's own parents with A's child, the usual shape of naming another's resource.
    for key, names in ROUTES.items():
        child = names[-1]
        if len(names) < 2 or child.startswith("=") or mine.get(child, ...) == theirs[child]:
            continue  # the last names nothing of A's: a fixed value or the same in B
        parents = [n for n in names[:-1] if not n.startswith("=") and n not in mine]
        if parents:
            wrong.append(f"{key} (B's parents): B has no {parents}")
            continue
        values = [*of(mine, names[:-1]), theirs[child]]
        answer = _send(world, key, values)
        none = _send(world, key, [*values[:-1], _missing(theirs[child])])
        refused = _reads(key) or answer[0] >= 400
        if answer != none or not refused:
            wrong.append(
                f"{key} (B's parents): A's -> {answer[0]} {answer[1][:200]}; none -> {none[0]}"
            )
    for key, param, name in [entry for entry in writes if entry not in last] + last:
        own = of(mine, ROUTES.get(key, ()))
        _expect_named_hidden(world, wrong, key, param, theirs[name], own)
    for key in paths.keys() & UPSERTS.keys():
        _expect_hidden(world, wrong, key, paths[key])

    # B's refused calls left A's resources as they were.
    world.act_as(WORKSPACE_A)
    for key, answer in stable.items():
        if _send(world, key, paths[key]) != answer:
            wrong.append(f"{key} (A changed): A's resource changed after B's calls")
    return wrong


def _expect_hidden(world: Tenants, wrong: list[str], key: str, values: list[Any]) -> None:
    """B's answer for A's identifiers is the same as for identifiers of nothing.

    A write must be refused (403 or 404); a read may answer 200 only with what it answers
    for an identifier of nothing, so it shows none of A's resource.
    """
    answer = _send(world, key, values)
    none = _send(world, key, [_missing(v) for v in values])
    if key in KEYED_UPSERTS and none[0] == 422:
        return
    refused = answer[0] in (403, 404) or (_reads(key) and answer[0] == 200)
    if answer != none or not (refused or key in UPSERTS):
        wrong.append(f"{key}: A's -> {answer[0]} {answer[1][:200]}; none -> {none[0]}")


def _expect_named_hidden(
    world: Tenants, wrong: list[str], key: str, param: str, value: Any, own: list[Any]
) -> None:
    """B naming A's resource in ``param`` answers as naming nothing; a write is refused."""
    answer = _send(world, key, own, (param, value))
    none = _send(world, key, own, (param, _missing(value)))
    write = not _reads(key) and f"{key} {param}" not in UPSERTS
    said = REFUSED_PER_ITEM.get(f"{key} {param}")
    refused = answer[0] >= 400 or (said is not None and said in answer[1])
    if answer != none or (write and not refused):
        wrong.append(f"{key} {param}: A's -> {answer[0]} {answer[1][:200]}; none -> {none[0]}")


#: Every argument of SCF's own MCP server tools that names a resource, and its type.
MCP_TOOLS: dict[str, str] = {
    "world_entity entity_id": "WorldEntity",
    "world_facts subject_id": "WorldEntity",
    "world_facts object_id": "WorldEntity",
    "world_timeline entity_id": "WorldEntity",
    "world_changes entity_id": "WorldEntity",
    "world_decision_drift decision_id": "WorldDecision",
    "world_rule_matches entity_id": "WorldEntity",
    "world_paths from_id": "WorldEntity",
    "world_paths to_id": "WorldEntity2",
    "spec_list project_id": "Project",
    "spec_get spec_id": "Spec",
    "board_items project_id": "Project",
    "approvals_pending project_id": "Project",
    "run_status run_id": "AgentRun",
    "assemble_context agent_run_id": "AgentRunLive",
    "assemble_context spec_ids": "Spec",
    "knowledge_document source": "KnowledgeSource",
    "knowledge_search source": "KnowledgeSource",
    "world_propose subject_id": "WorldEntity",
    "world_propose object_id": "WorldEntity2",
}

#: Other arguments a tool needs, so a call reaches its lookup.
MCP_ARGS: dict[str, dict[str, Any]] = {
    "assemble_context": {"task": "x"},
    "knowledge_document": {"path": "a.md"},
    "knowledge_search": {"query": "x"},
    "world_paths": {"from_id": "{WorldEntity}", "to_id": "{WorldEntity2}"},
    "world_propose": {"phrase": "x", "subject_id": "{WorldEntity}"},
}


def _tool(world: Tenants, tool: str, param: str, value: Any) -> tuple[bool, str]:
    """Call one MCP tool; its error flag and its result, with ``value`` and the clock masked."""
    args = {**_fill(MCP_ARGS.get(tool, {}), world.ids[world.workspace])}
    args[param] = [str(value)] if param.endswith("_ids") else str(value)
    call = {"name": tool, "arguments": args}
    resp = world.client.post(
        "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call}
    )
    result = resp.json().get("result", resp.json())
    structured = {
        k: v for k, v in result.get("structuredContent", result).items() if k != "recorded_at"
    }
    return bool(result.get("isError")), json.dumps(structured).replace(str(value), "<id>")


def mcp_sweep(world: Tenants) -> list[str]:
    """B naming A's resources through the MCP server's tools gets the not-found result."""
    from scf_api.routers.mcp_server import get_mcp_tool_registry

    wrong: list[str] = []
    theirs = world.ids[WORKSPACE_A]
    for tool in get_mcp_tool_registry().visible(world.principal()):
        for field in tool.input_model.model_fields:
            if field.endswith(("_id", "_ids")) and f"{tool.name} {field}" not in MCP_TOOLS:
                wrong.append(f"MCP tool argument naming a resource, not swept: {tool.name} {field}")
    for entry, name in MCP_TOOLS.items():
        tool, param = entry.split(" ")
        world.act_as(WORKSPACE_A)
        if _tool(world, tool, param, theirs[name]) == _tool(
            world, tool, param, _missing(theirs[name])
        ):
            wrong.append(f"MCP {entry}: A's own changes nothing")
        world.act_as(WORKSPACE_B)
        answer = _tool(world, tool, param, theirs[name])
        if answer != _tool(world, tool, param, _missing(theirs[name])) or (
            tool == "world_propose" and not answer[0]
        ):
            wrong.append(f"MCP {entry}: A's -> {answer[1][:200]}")
    return wrong


def a2a_sweep(world: Tenants) -> list[str]:
    """B naming A's workflow run as an A2A task gets the not-found error (``POST /a2a``)."""
    theirs = world.ids[WORKSPACE_A]["WorkflowRun"]

    def ask(method: str, task_id: Any) -> str:
        message = {"messageId": "m", "role": "ROLE_USER", "parts": [{"text": "x"}]}
        params: dict[str, Any] = {"id": str(task_id)}
        if method == "SendMessage":
            params = {"message": {**message, "taskId": str(task_id)}}
        body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        return world.client.post("/a2a", json=body, headers={"A2A-Version": "1.0"}).text

    wrong: list[str] = []
    world.act_as(WORKSPACE_A)
    if '"result"' not in ask("GetTask", theirs):
        wrong.append("A2A GetTask: A's own is not found")
    world.act_as(WORKSPACE_B)
    for method in ("GetTask", "CancelTask", "SendMessage"):
        answer = ask(method, theirs)
        if answer != ask(method, _missing(theirs)) or "TASK_NOT_FOUND" not in answer:
            wrong.append(f"A2A {method}: A's -> {answer[:200]}")
    return wrong


def run() -> list[str]:
    with tenants() as world:
        seed(world, WORKSPACE_A)
        seed(world, WORKSPACE_B, B_SEEDS)
        return sweep(world)
