import hashlib
import json
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple

from .models import Classification, EmailMessage, InvoiceEvent, InvoiceState, TaskCandidate
from .privacy import redact, sanitize_audit_payload, sensitive_fingerprint


SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY,
    stable_identity TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    received_at TEXT NOT NULL,
    sender TEXT NOT NULL,
    subject TEXT NOT NULL,
    body_hash TEXT NOT NULL,
    topic TEXT NOT NULL,
    workflow_json TEXT NOT NULL,
    categories_json TEXT NOT NULL,
    confidence REAL NOT NULL,
    rule_id TEXT NOT NULL,
    task_key TEXT NOT NULL,
    web_link TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    source_folder TEXT NOT NULL DEFAULT 'inbox',
    is_read INTEGER NOT NULL DEFAULT 0,
    read_state_known INTEGER NOT NULL DEFAULT 0,
    body_preview TEXT NOT NULL DEFAULT '',
    language TEXT NOT NULL DEFAULT 'en',
    recipients_json TEXT NOT NULL DEFAULT '[]'
);

CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    message_id UNINDEXED,
    subject,
    body_preview,
    sender,
    recipients,
    tokenize='unicode61 remove_diacritics 2'
);

CREATE TABLE IF NOT EXISTS message_embeddings (
    message_id TEXT NOT NULL,
    model TEXT NOT NULL,
    dimensions INTEGER NOT NULL,
    vector_blob BLOB NOT NULL,
    content_hash TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(message_id,model)
);

CREATE TABLE IF NOT EXISTS retrieval_queries (
    query_id TEXT PRIMARY KEY,
    company_id TEXT NOT NULL,
    query_message_id TEXT NOT NULL,
    case_key TEXT NOT NULL,
    query_text TEXT NOT NULL,
    embedding_model TEXT NOT NULL,
    results_json TEXT NOT NULL,
    future_leakage INTEGER NOT NULL DEFAULT 0,
    cross_company_leakage INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS retrieval_feedback (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company_id TEXT NOT NULL,
    query_id TEXT NOT NULL,
    query_message_id TEXT NOT NULL,
    candidate_message_id TEXT NOT NULL,
    lane TEXT NOT NULL,
    decision TEXT NOT NULL,
    displayed_rank INTEGER,
    draft_edit_ratio REAL,
    actor TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS retrieval_feedback_candidate
ON retrieval_feedback(company_id,candidate_message_id,lane,decision);

CREATE TABLE IF NOT EXISTS relationships (
    email TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    relationship_type TEXT NOT NULL,
    organization TEXT NOT NULL,
    preferred_language TEXT NOT NULL,
    communication_notes TEXT NOT NULL,
    responsibilities TEXT NOT NULL,
    agreements TEXT NOT NULL,
    special_conditions TEXT NOT NULL,
    inbound_count INTEGER NOT NULL DEFAULT 0,
    outbound_count INTEGER NOT NULL DEFAULT 0,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS relationship_messages (
    email TEXT NOT NULL,
    message_id TEXT NOT NULL,
    direction TEXT NOT NULL,
    PRIMARY KEY(email,message_id)
);

CREATE TABLE IF NOT EXISTS business_entities (
    entity_key TEXT PRIMARY KEY,
    entity_type TEXT NOT NULL,
    display_name TEXT NOT NULL,
    aliases_json TEXT NOT NULL,
    metadata_json TEXT NOT NULL,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cases (
    case_key TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL,
    title TEXT NOT NULL,
    topic TEXT NOT NULL,
    request_type TEXT NOT NULL,
    status TEXT NOT NULL,
    owner TEXT NOT NULL,
    deadline TEXT,
    original_message_id TEXT NOT NULL,
    last_message_id TEXT NOT NULL,
    answered_summary TEXT NOT NULL,
    waiting_for TEXT NOT NULL,
    resolution_evidence TEXT NOT NULL,
    confidence REAL NOT NULL,
    reply_state TEXT NOT NULL DEFAULT 'no_reply_needed',
    reply_state_reason TEXT NOT NULL DEFAULT '',
    reply_state_at TEXT NOT NULL DEFAULT '',
    reply_state_message_id TEXT NOT NULL DEFAULT '',
    response_expected INTEGER NOT NULL DEFAULT 0,
    expected_response TEXT NOT NULL DEFAULT '',
    reply_due_at TEXT NOT NULL DEFAULT '',
    follow_up_at TEXT NOT NULL DEFAULT '',
    last_inbound_at TEXT NOT NULL DEFAULT '',
    last_outbound_at TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS case_messages (
    case_key TEXT NOT NULL,
    message_id TEXT NOT NULL,
    direction TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    PRIMARY KEY(case_key,message_id)
);

CREATE TABLE IF NOT EXISTS case_participants (
    case_key TEXT NOT NULL,
    email TEXT NOT NULL,
    role TEXT NOT NULL,
    PRIMARY KEY(case_key,email)
);

CREATE TABLE IF NOT EXISTS message_entities (
    message_id TEXT NOT NULL,
    entity_key TEXT NOT NULL,
    PRIMARY KEY(message_id,entity_key)
);

CREATE TABLE IF NOT EXISTS playbooks (
    playbook_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    request_type TEXT NOT NULL,
    required_facts_json TEXT NOT NULL,
    next_action TEXT NOT NULL,
    template_id TEXT NOT NULL,
    sla_hours INTEGER NOT NULL,
    escalation TEXT NOT NULL,
    approved INTEGER NOT NULL DEFAULT 0,
    version INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS feedback (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id TEXT NOT NULL,
    case_key TEXT NOT NULL,
    feedback_type TEXT NOT NULL,
    proposed_json TEXT NOT NULL,
    corrected_json TEXT NOT NULL,
    approved INTEGER NOT NULL,
    notes TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS recommendations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id TEXT NOT NULL,
    case_key TEXT NOT NULL,
    playbook_id TEXT NOT NULL,
    proposed_reply TEXT NOT NULL,
    evidence_json TEXT NOT NULL,
    missing_facts_json TEXT NOT NULL,
    approval_reasons_json TEXT NOT NULL,
    confidence REAL NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS quality_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id TEXT NOT NULL,
    metric TEXT NOT NULL,
    expected TEXT NOT NULL,
    actual TEXT NOT NULL,
    correct INTEGER NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS task_board_state (
    bead_id TEXT PRIMARY KEY,
    board_column TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS squads (
    squad_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT NOT NULL,
    color TEXT NOT NULL,
    review_required INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS case_assignments (
    case_key TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    squad_id TEXT NOT NULL,
    routing_status TEXT NOT NULL,
    routing_confidence REAL NOT NULL,
    routing_reason TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS case_watchers (
    case_key TEXT NOT NULL,
    watcher TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY(case_key,watcher)
);

CREATE TABLE IF NOT EXISTS case_activity (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_key TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    event_type TEXT NOT NULL,
    title TEXT NOT NULL,
    detail TEXT NOT NULL,
    actor TEXT NOT NULL,
    source_type TEXT NOT NULL,
    source_id TEXT NOT NULL,
    metadata_json TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS case_activity_source
ON case_activity(case_key,event_type,source_type,source_id);

CREATE TABLE IF NOT EXISTS autopilots (
    autopilot_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT NOT NULL,
    cadence TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    last_run_at TEXT,
    next_run_at TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS autopilot_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    autopilot_id TEXT NOT NULL,
    started_at TEXT NOT NULL,
    completed_at TEXT NOT NULL,
    status TEXT NOT NULL,
    matches INTEGER NOT NULL,
    created_alerts INTEGER NOT NULL,
    detail TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS autopilot_alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    autopilot_id TEXT NOT NULL,
    case_key TEXT NOT NULL,
    dedupe_key TEXT NOT NULL,
    severity TEXT NOT NULL,
    title TEXT NOT NULL,
    detail TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(autopilot_id,dedupe_key)
);

CREATE TABLE IF NOT EXISTS task_links (
    dedupe_key TEXT PRIMARY KEY,
    bead_id TEXT NOT NULL,
    source_message_id TEXT NOT NULL,
    status TEXT NOT NULL,
    due_at TEXT NOT NULL,
    last_reminded_at TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS invoices (
    invoice_key TEXT PRIMARY KEY,
    invoice_number TEXT NOT NULL,
    customer TEXT NOT NULL,
    amount TEXT,
    state TEXT NOT NULL,
    source_message_id TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company_id TEXT NOT NULL DEFAULT 'gestion-velora',
    created_at TEXT NOT NULL,
    action TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    actor TEXT NOT NULL,
    before_json TEXT NOT NULL,
    after_json TEXT NOT NULL,
    evidence_hash TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS folder_proposals (
    message_id TEXT PRIMARY KEY,
    destination TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL,
    approved INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS template_edits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    template_id TEXT NOT NULL,
    edit_signature TEXT NOT NULL,
    summary TEXT NOT NULL,
    prohibited INTEGER NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sync_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS companies (
    company_id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    primary_mailbox TEXT NOT NULL,
    default_language TEXT NOT NULL DEFAULT 'en',
    timezone TEXT NOT NULL DEFAULT 'UTC',
    memory_provider TEXT NOT NULL DEFAULT 'loci',
    data_region TEXT NOT NULL DEFAULT 'local',
    status TEXT NOT NULL DEFAULT 'active',
    settings_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    checksum TEXT NOT NULL,
    applied_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS agent_roles (
    company_id TEXT NOT NULL,
    role_id TEXT NOT NULL,
    display_name TEXT NOT NULL,
    skill_name TEXT NOT NULL,
    description TEXT NOT NULL,
    allowed_actions_json TEXT NOT NULL,
    approval_actions_json TEXT NOT NULL,
    confidence_threshold REAL NOT NULL DEFAULT 0.85,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(company_id,role_id),
    FOREIGN KEY(company_id) REFERENCES companies(company_id)
);

CREATE TABLE IF NOT EXISTS agent_budgets (
    company_id TEXT NOT NULL,
    role_id TEXT NOT NULL,
    period TEXT NOT NULL,
    max_runs INTEGER NOT NULL DEFAULT 0,
    max_external_calls INTEGER NOT NULL DEFAULT 0,
    max_cost_cents INTEGER NOT NULL DEFAULT 0,
    used_runs INTEGER NOT NULL DEFAULT 0,
    used_external_calls INTEGER NOT NULL DEFAULT 0,
    used_cost_cents INTEGER NOT NULL DEFAULT 0,
    resets_at TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(company_id,role_id,period),
    FOREIGN KEY(company_id,role_id) REFERENCES agent_roles(company_id,role_id)
);

CREATE TABLE IF NOT EXISTS routine_assignments (
    company_id TEXT NOT NULL,
    routine_id TEXT NOT NULL,
    role_id TEXT NOT NULL,
    cadence TEXT NOT NULL,
    review_mode TEXT NOT NULL DEFAULT 'review_only',
    enabled INTEGER NOT NULL DEFAULT 1,
    config_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL,
    PRIMARY KEY(company_id,routine_id),
    FOREIGN KEY(company_id,role_id) REFERENCES agent_roles(company_id,role_id)
);

CREATE TABLE IF NOT EXISTS agent_runs (
    run_id TEXT PRIMARY KEY,
    company_id TEXT NOT NULL,
    role_id TEXT NOT NULL,
    routine_id TEXT,
    status TEXT NOT NULL,
    confidence REAL NOT NULL,
    input_evidence_json TEXT NOT NULL,
    output_json TEXT NOT NULL,
    budget_json TEXT NOT NULL,
    started_at TEXT NOT NULL,
    completed_at TEXT,
    FOREIGN KEY(company_id,role_id) REFERENCES agent_roles(company_id,role_id)
);

CREATE TABLE IF NOT EXISTS approval_requests (
    approval_id TEXT PRIMARY KEY,
    company_id TEXT NOT NULL,
    role_id TEXT NOT NULL,
    run_id TEXT,
    action TEXT NOT NULL,
    risk_level TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1,
    arguments_json TEXT NOT NULL,
    arguments_hash TEXT NOT NULL,
    evidence_json TEXT NOT NULL,
    reason TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    requested_at TEXT NOT NULL,
    decided_at TEXT,
    decided_by TEXT,
    FOREIGN KEY(company_id,role_id) REFERENCES agent_roles(company_id,role_id)
);

CREATE TABLE IF NOT EXISTS crm_tool_executions (
    approval_id TEXT PRIMARY KEY,
    company_id TEXT NOT NULL,
    integration_id TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    arguments_hash TEXT NOT NULL,
    result_json TEXT NOT NULL,
    executed_at TEXT NOT NULL,
    FOREIGN KEY(approval_id) REFERENCES approval_requests(approval_id),
    FOREIGN KEY(company_id) REFERENCES companies(company_id)
);
CREATE INDEX IF NOT EXISTS crm_tool_executions_provider
ON crm_tool_executions(company_id,integration_id,tool_name,executed_at);

CREATE TABLE IF NOT EXISTS learning_examples (
    example_id TEXT PRIMARY KEY,
    company_id TEXT NOT NULL,
    role_id TEXT NOT NULL,
    case_key TEXT NOT NULL,
    signal_type TEXT NOT NULL,
    proposed_json TEXT NOT NULL,
    corrected_json TEXT NOT NULL,
    approved INTEGER NOT NULL DEFAULT 0,
    source_message_ids_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY(company_id,role_id) REFERENCES agent_roles(company_id,role_id)
);

CREATE TABLE IF NOT EXISTS agent_playbooks (
    company_id TEXT NOT NULL,
    playbook_id TEXT NOT NULL,
    role_id TEXT NOT NULL,
    name TEXT NOT NULL,
    description TEXT NOT NULL,
    skill_name TEXT NOT NULL,
    trigger_json TEXT NOT NULL,
    required_facts_json TEXT NOT NULL,
    allowed_actions_json TEXT NOT NULL,
    protected_actions_json TEXT NOT NULL,
    sla_hours INTEGER NOT NULL DEFAULT 24,
    status TEXT NOT NULL DEFAULT 'shadow',
    version INTEGER NOT NULL DEFAULT 1,
    minimum_confidence REAL NOT NULL DEFAULT 0.85,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(company_id,playbook_id),
    FOREIGN KEY(company_id,role_id) REFERENCES agent_roles(company_id,role_id)
);

CREATE TABLE IF NOT EXISTS playbook_evaluations (
    evaluation_id TEXT PRIMARY KEY,
    company_id TEXT NOT NULL,
    playbook_id TEXT NOT NULL,
    dataset_name TEXT NOT NULL,
    examples INTEGER NOT NULL,
    correct INTEGER NOT NULL,
    false_positives INTEGER NOT NULL,
    missed_actions INTEGER NOT NULL,
    average_edit_ratio REAL NOT NULL,
    score REAL NOT NULL,
    passed INTEGER NOT NULL,
    metrics_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY(company_id,playbook_id) REFERENCES agent_playbooks(company_id,playbook_id)
);

CREATE TABLE IF NOT EXISTS playbook_promotions (
    promotion_id TEXT PRIMARY KEY,
    company_id TEXT NOT NULL,
    playbook_id TEXT NOT NULL,
    from_status TEXT NOT NULL,
    to_status TEXT NOT NULL,
    evaluation_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    reason TEXT NOT NULL,
    requested_at TEXT NOT NULL,
    decided_at TEXT,
    decided_by TEXT,
    FOREIGN KEY(company_id,playbook_id) REFERENCES agent_playbooks(company_id,playbook_id)
);

CREATE TABLE IF NOT EXISTS evidence_queries (
    query_id TEXT PRIMARY KEY,
    company_id TEXT NOT NULL,
    case_key TEXT NOT NULL,
    query_text TEXT NOT NULL,
    provider TEXT NOT NULL,
    evidence_json TEXT NOT NULL,
    warnings_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY(company_id) REFERENCES companies(company_id)
);

CREATE TABLE IF NOT EXISTS client_journeys (
    journey_id TEXT PRIMARY KEY,
    company_id TEXT NOT NULL,
    integration_id TEXT NOT NULL,
    external_client_ref TEXT NOT NULL,
    display_name TEXT NOT NULL,
    pipeline_id TEXT NOT NULL,
    stage_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    owner TEXT NOT NULL,
    source_case_key TEXT NOT NULL,
    next_action TEXT NOT NULL,
    next_action_due_at TEXT,
    last_contact_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(company_id,integration_id,external_client_ref,pipeline_id),
    FOREIGN KEY(company_id) REFERENCES companies(company_id)
);

CREATE TABLE IF NOT EXISTS client_followups (
    followup_id TEXT PRIMARY KEY,
    company_id TEXT NOT NULL,
    journey_id TEXT NOT NULL,
    action_type TEXT NOT NULL,
    title TEXT NOT NULL,
    notes TEXT NOT NULL,
    due_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    bead_id TEXT NOT NULL,
    external_activity_ref TEXT NOT NULL,
    reminder_count INTEGER NOT NULL DEFAULT 0,
    last_reminded_at TEXT,
    outcome TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(company_id,journey_id,action_type,title,due_at),
    FOREIGN KEY(company_id) REFERENCES companies(company_id),
    FOREIGN KEY(journey_id) REFERENCES client_journeys(journey_id)
);

CREATE TABLE IF NOT EXISTS client_journey_activity (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    journey_id TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    event_type TEXT NOT NULL,
    title TEXT NOT NULL,
    detail TEXT NOT NULL,
    actor TEXT NOT NULL,
    metadata_json TEXT NOT NULL,
    FOREIGN KEY(journey_id) REFERENCES client_journeys(journey_id)
);
CREATE INDEX IF NOT EXISTS client_followups_due
ON client_followups(company_id,status,due_at,last_reminded_at);
CREATE INDEX IF NOT EXISTS client_journey_activity_time
ON client_journey_activity(journey_id,occurred_at);

CREATE TABLE IF NOT EXISTS voice_proposals (
    proposal_id TEXT PRIMARY KEY,
    company_id TEXT NOT NULL,
    intent TEXT NOT NULL,
    utterance TEXT NOT NULL,
    arguments_json TEXT NOT NULL,
    voicecommander_action_id TEXT NOT NULL,
    voicecommander_proposal_id TEXT,
    risk_level TEXT NOT NULL,
    approval_mode TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'proposed',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(company_id) REFERENCES companies(company_id)
);
"""


SALES_SCHEMA_MIGRATION_1 = """
CREATE TABLE IF NOT EXISTS sales_people (
    company_id TEXT NOT NULL,
    person_id TEXT NOT NULL,
    display_name TEXT NOT NULL,
    first_name TEXT NOT NULL DEFAULT '',
    last_name TEXT NOT NULL DEFAULT '',
    preferred_language TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','inactive','archived')),
    owner_id TEXT NOT NULL DEFAULT '',
    custom_fields_json TEXT NOT NULL DEFAULT '{}',
    provenance_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT,
    PRIMARY KEY(company_id,person_id),
    FOREIGN KEY(company_id) REFERENCES companies(company_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS sales_person_channels (
    company_id TEXT NOT NULL,
    channel_id TEXT NOT NULL,
    person_id TEXT NOT NULL,
    channel_type TEXT NOT NULL CHECK(channel_type IN ('email','phone','whatsapp','other')),
    value TEXT NOT NULL,
    normalized_value TEXT NOT NULL,
    label TEXT NOT NULL DEFAULT '',
    is_primary INTEGER NOT NULL DEFAULT 0 CHECK(is_primary IN (0,1)),
    consent_status TEXT NOT NULL DEFAULT 'unknown'
        CHECK(consent_status IN ('unknown','granted','denied','revoked','not_required')),
    provenance_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(company_id,channel_id),
    UNIQUE(company_id,person_id,channel_type,normalized_value),
    FOREIGN KEY(company_id,person_id) REFERENCES sales_people(company_id,person_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS sales_organizations (
    company_id TEXT NOT NULL,
    organization_id TEXT NOT NULL,
    name TEXT NOT NULL,
    legal_name TEXT NOT NULL DEFAULT '',
    website TEXT NOT NULL DEFAULT '',
    primary_domain TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','inactive','archived')),
    owner_id TEXT NOT NULL DEFAULT '',
    address_json TEXT NOT NULL DEFAULT '{}',
    custom_fields_json TEXT NOT NULL DEFAULT '{}',
    provenance_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT,
    PRIMARY KEY(company_id,organization_id),
    FOREIGN KEY(company_id) REFERENCES companies(company_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS sales_organization_people (
    company_id TEXT NOT NULL,
    organization_id TEXT NOT NULL,
    person_id TEXT NOT NULL,
    relationship_role TEXT NOT NULL DEFAULT '',
    is_primary INTEGER NOT NULL DEFAULT 0 CHECK(is_primary IN (0,1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(company_id,organization_id,person_id),
    FOREIGN KEY(company_id,organization_id)
        REFERENCES sales_organizations(company_id,organization_id) ON DELETE CASCADE,
    FOREIGN KEY(company_id,person_id)
        REFERENCES sales_people(company_id,person_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS sales_pipelines (
    company_id TEXT NOT NULL,
    pipeline_id TEXT NOT NULL,
    name TEXT NOT NULL,
    entity_kind TEXT NOT NULL DEFAULT 'deal' CHECK(entity_kind IN ('lead','deal','project')),
    status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','inactive','archived')),
    default_currency TEXT NOT NULL DEFAULT 'CAD',
    is_default INTEGER NOT NULL DEFAULT 0 CHECK(is_default IN (0,1)),
    custom_fields_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(company_id,pipeline_id),
    UNIQUE(company_id,entity_kind,name),
    FOREIGN KEY(company_id) REFERENCES companies(company_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS sales_stages (
    company_id TEXT NOT NULL,
    pipeline_id TEXT NOT NULL,
    stage_id TEXT NOT NULL,
    name TEXT NOT NULL,
    position INTEGER NOT NULL CHECK(position >= 0),
    probability REAL NOT NULL DEFAULT 0.0 CHECK(probability >= 0.0 AND probability <= 1.0),
    terminal_outcome TEXT NOT NULL DEFAULT 'none'
        CHECK(terminal_outcome IN ('none','won','lost','completed','cancelled')),
    required_fields_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(company_id,pipeline_id,stage_id),
    UNIQUE(company_id,pipeline_id,position),
    UNIQUE(company_id,pipeline_id,name),
    FOREIGN KEY(company_id,pipeline_id)
        REFERENCES sales_pipelines(company_id,pipeline_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS sales_leads (
    company_id TEXT NOT NULL,
    lead_id TEXT NOT NULL,
    title TEXT NOT NULL,
    person_id TEXT,
    organization_id TEXT,
    status TEXT NOT NULL DEFAULT 'open'
        CHECK(status IN ('open','qualified','converted','disqualified','archived')),
    owner_id TEXT NOT NULL DEFAULT '',
    source_name TEXT NOT NULL DEFAULT '',
    score REAL CHECK(score IS NULL OR (score >= 0.0 AND score <= 100.0)),
    expected_value_minor INTEGER,
    currency TEXT NOT NULL DEFAULT 'CAD',
    converted_deal_id TEXT,
    next_action TEXT NOT NULL DEFAULT '',
    next_action_due_at TEXT,
    custom_fields_json TEXT NOT NULL DEFAULT '{}',
    provenance_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT,
    PRIMARY KEY(company_id,lead_id),
    FOREIGN KEY(company_id,person_id) REFERENCES sales_people(company_id,person_id),
    FOREIGN KEY(company_id,organization_id)
        REFERENCES sales_organizations(company_id,organization_id),
    FOREIGN KEY(company_id,converted_deal_id) REFERENCES sales_deals(company_id,deal_id)
);

CREATE TABLE IF NOT EXISTS sales_deals (
    company_id TEXT NOT NULL,
    deal_id TEXT NOT NULL,
    title TEXT NOT NULL,
    person_id TEXT,
    organization_id TEXT,
    pipeline_id TEXT NOT NULL,
    stage_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open','won','lost','archived')),
    owner_id TEXT NOT NULL DEFAULT '',
    value_minor INTEGER,
    currency TEXT NOT NULL DEFAULT 'CAD',
    probability REAL CHECK(probability IS NULL OR (probability >= 0.0 AND probability <= 1.0)),
    expected_close_at TEXT,
    closed_at TEXT,
    loss_reason TEXT NOT NULL DEFAULT '',
    source_case_key TEXT NOT NULL DEFAULT '',
    next_action TEXT NOT NULL DEFAULT '',
    next_action_due_at TEXT,
    custom_fields_json TEXT NOT NULL DEFAULT '{}',
    provenance_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT,
    PRIMARY KEY(company_id,deal_id),
    FOREIGN KEY(company_id,person_id) REFERENCES sales_people(company_id,person_id),
    FOREIGN KEY(company_id,organization_id)
        REFERENCES sales_organizations(company_id,organization_id),
    FOREIGN KEY(company_id,pipeline_id,stage_id)
        REFERENCES sales_stages(company_id,pipeline_id,stage_id)
);

CREATE TABLE IF NOT EXISTS sales_products (
    company_id TEXT NOT NULL,
    product_id TEXT NOT NULL,
    code TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','inactive','archived')),
    unit_name TEXT NOT NULL DEFAULT 'unit',
    currency TEXT NOT NULL DEFAULT 'CAD',
    unit_price_minor INTEGER,
    unit_cost_minor INTEGER,
    tax_json TEXT NOT NULL DEFAULT '{}',
    custom_fields_json TEXT NOT NULL DEFAULT '{}',
    provenance_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT,
    PRIMARY KEY(company_id,product_id),
    UNIQUE(company_id,code),
    FOREIGN KEY(company_id) REFERENCES companies(company_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS sales_deal_products (
    company_id TEXT NOT NULL,
    line_item_id TEXT NOT NULL,
    deal_id TEXT NOT NULL,
    product_id TEXT,
    description TEXT NOT NULL,
    quantity REAL NOT NULL DEFAULT 1.0 CHECK(quantity > 0.0),
    unit_price_minor INTEGER NOT NULL,
    discount_basis_points INTEGER NOT NULL DEFAULT 0
        CHECK(discount_basis_points >= 0 AND discount_basis_points <= 10000),
    tax_json TEXT NOT NULL DEFAULT '{}',
    line_total_minor INTEGER NOT NULL,
    position INTEGER NOT NULL DEFAULT 0,
    provenance_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(company_id,line_item_id),
    FOREIGN KEY(company_id,deal_id) REFERENCES sales_deals(company_id,deal_id) ON DELETE CASCADE,
    FOREIGN KEY(company_id,product_id) REFERENCES sales_products(company_id,product_id)
);

CREATE TABLE IF NOT EXISTS sales_activities (
    company_id TEXT NOT NULL,
    activity_id TEXT NOT NULL,
    activity_type TEXT NOT NULL,
    subject TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open','done','cancelled')),
    owner_id TEXT NOT NULL DEFAULT '',
    person_id TEXT,
    organization_id TEXT,
    lead_id TEXT,
    deal_id TEXT,
    due_at TEXT,
    starts_at TEXT,
    ends_at TEXT,
    completed_at TEXT,
    bead_id TEXT NOT NULL DEFAULT '',
    external_activity_ref TEXT NOT NULL DEFAULT '',
    outcome TEXT NOT NULL DEFAULT '',
    location_json TEXT NOT NULL DEFAULT '{}',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    provenance_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT,
    PRIMARY KEY(company_id,activity_id),
    FOREIGN KEY(company_id,person_id) REFERENCES sales_people(company_id,person_id),
    FOREIGN KEY(company_id,organization_id)
        REFERENCES sales_organizations(company_id,organization_id),
    FOREIGN KEY(company_id,lead_id) REFERENCES sales_leads(company_id,lead_id),
    FOREIGN KEY(company_id,deal_id) REFERENCES sales_deals(company_id,deal_id)
);

CREATE TABLE IF NOT EXISTS sales_communications (
    company_id TEXT NOT NULL,
    communication_id TEXT NOT NULL,
    channel TEXT NOT NULL CHECK(channel IN ('email','phone','sms','whatsapp','meeting','other')),
    direction TEXT NOT NULL CHECK(direction IN ('inbound','outbound','internal')),
    subject TEXT NOT NULL DEFAULT '',
    body_summary TEXT NOT NULL DEFAULT '',
    occurred_at TEXT NOT NULL,
    person_id TEXT,
    organization_id TEXT,
    lead_id TEXT,
    deal_id TEXT,
    external_message_id TEXT NOT NULL DEFAULT '',
    thread_id TEXT NOT NULL DEFAULT '',
    sender_json TEXT NOT NULL DEFAULT '{}',
    recipients_json TEXT NOT NULL DEFAULT '[]',
    consent_state TEXT NOT NULL DEFAULT 'unknown',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    provenance_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(company_id,communication_id),
    FOREIGN KEY(company_id,person_id) REFERENCES sales_people(company_id,person_id),
    FOREIGN KEY(company_id,organization_id)
        REFERENCES sales_organizations(company_id,organization_id),
    FOREIGN KEY(company_id,lead_id) REFERENCES sales_leads(company_id,lead_id),
    FOREIGN KEY(company_id,deal_id) REFERENCES sales_deals(company_id,deal_id)
);

CREATE TABLE IF NOT EXISTS sales_documents (
    company_id TEXT NOT NULL,
    document_id TEXT NOT NULL,
    document_type TEXT NOT NULL,
    title TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'draft'
        CHECK(status IN ('draft','review','shared','opened','signed','declined','expired','archived')),
    person_id TEXT,
    organization_id TEXT,
    deal_id TEXT,
    project_id TEXT,
    storage_provider TEXT NOT NULL DEFAULT '',
    storage_ref TEXT NOT NULL DEFAULT '',
    version INTEGER NOT NULL DEFAULT 1 CHECK(version > 0),
    content_hash TEXT NOT NULL DEFAULT '',
    opened_at TEXT,
    signed_at TEXT,
    expires_at TEXT,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    provenance_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(company_id,document_id),
    FOREIGN KEY(company_id,person_id) REFERENCES sales_people(company_id,person_id),
    FOREIGN KEY(company_id,organization_id)
        REFERENCES sales_organizations(company_id,organization_id),
    FOREIGN KEY(company_id,deal_id) REFERENCES sales_deals(company_id,deal_id),
    FOREIGN KEY(company_id,project_id) REFERENCES sales_projects(company_id,project_id)
);

CREATE TABLE IF NOT EXISTS sales_projects (
    company_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    title TEXT NOT NULL,
    deal_id TEXT,
    status TEXT NOT NULL DEFAULT 'planned'
        CHECK(status IN ('planned','active','waiting','completed','cancelled','archived')),
    owner_id TEXT NOT NULL DEFAULT '',
    starts_at TEXT,
    due_at TEXT,
    completed_at TEXT,
    bead_parent_id TEXT NOT NULL DEFAULT '',
    progress REAL NOT NULL DEFAULT 0.0 CHECK(progress >= 0.0 AND progress <= 1.0),
    custom_fields_json TEXT NOT NULL DEFAULT '{}',
    provenance_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT,
    PRIMARY KEY(company_id,project_id),
    FOREIGN KEY(company_id,deal_id) REFERENCES sales_deals(company_id,deal_id)
);

CREATE TABLE IF NOT EXISTS sales_external_refs (
    company_id TEXT NOT NULL,
    provider_id TEXT NOT NULL,
    entity_type TEXT NOT NULL CHECK(entity_type IN (
        'person','organization','pipeline','stage','lead','deal','product','line_item',
        'activity','communication','document','project'
    )),
    external_id TEXT NOT NULL,
    local_id TEXT NOT NULL,
    remote_version TEXT NOT NULL DEFAULT '',
    remote_updated_at TEXT,
    payload_hash TEXT NOT NULL DEFAULT '',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(company_id,provider_id,entity_type,external_id),
    UNIQUE(company_id,provider_id,entity_type,local_id),
    FOREIGN KEY(company_id) REFERENCES companies(company_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS sales_provenance (
    provenance_id TEXT PRIMARY KEY,
    company_id TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    source_type TEXT NOT NULL,
    source_id TEXT NOT NULL,
    evidence_json TEXT NOT NULL DEFAULT '{}',
    observed_at TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    FOREIGN KEY(company_id) REFERENCES companies(company_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS sales_people_owner_status
ON sales_people(company_id,owner_id,status,updated_at);
CREATE INDEX IF NOT EXISTS sales_person_channels_lookup
ON sales_person_channels(company_id,channel_type,normalized_value);
CREATE INDEX IF NOT EXISTS sales_organizations_owner_status
ON sales_organizations(company_id,owner_id,status,updated_at);
CREATE INDEX IF NOT EXISTS sales_deals_pipeline_stage
ON sales_deals(company_id,pipeline_id,stage_id,status,expected_close_at);
CREATE INDEX IF NOT EXISTS sales_deals_owner_next_action
ON sales_deals(company_id,owner_id,status,next_action_due_at);
CREATE INDEX IF NOT EXISTS sales_leads_owner_status
ON sales_leads(company_id,owner_id,status,next_action_due_at);
CREATE INDEX IF NOT EXISTS sales_activities_due
ON sales_activities(company_id,status,due_at,owner_id);
CREATE INDEX IF NOT EXISTS sales_activities_relationship
ON sales_activities(company_id,person_id,organization_id,deal_id,lead_id);
CREATE INDEX IF NOT EXISTS sales_communications_relationship
ON sales_communications(company_id,person_id,organization_id,deal_id,lead_id,occurred_at);
CREATE UNIQUE INDEX IF NOT EXISTS sales_communications_external
ON sales_communications(company_id,channel,external_message_id)
WHERE external_message_id != '';
CREATE INDEX IF NOT EXISTS sales_documents_relationship
ON sales_documents(company_id,deal_id,project_id,status,updated_at);
CREATE INDEX IF NOT EXISTS sales_projects_status_due
ON sales_projects(company_id,status,due_at,owner_id);
CREATE INDEX IF NOT EXISTS sales_external_refs_local
ON sales_external_refs(company_id,entity_type,local_id,provider_id);
CREATE INDEX IF NOT EXISTS sales_provenance_entity
ON sales_provenance(company_id,entity_type,entity_id,observed_at);
"""


MCP_SCHEMA_MIGRATION_2 = """
CREATE TABLE IF NOT EXISTS mcp_operation_executions (
    company_id TEXT NOT NULL,
    operation_id TEXT NOT NULL,
    approval_id TEXT NOT NULL,
    action TEXT NOT NULL,
    arguments_hash TEXT NOT NULL,
    result_json TEXT NOT NULL,
    executed_at TEXT NOT NULL,
    PRIMARY KEY(company_id,operation_id),
    UNIQUE(company_id,approval_id),
    FOREIGN KEY(company_id) REFERENCES companies(company_id) ON DELETE CASCADE,
    FOREIGN KEY(approval_id) REFERENCES approval_requests(approval_id)
);
CREATE INDEX IF NOT EXISTS mcp_operation_executions_time
ON mcp_operation_executions(company_id,executed_at);
"""


SALES_SYNC_SCHEMA_MIGRATION_3 = """
CREATE TABLE IF NOT EXISTS sales_sync_cursors (
    company_id TEXT NOT NULL,
    provider_id TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    cursor TEXT NOT NULL DEFAULT '',
    watermark_at TEXT,
    status TEXT NOT NULL DEFAULT 'idle' CHECK(status IN ('idle','running','failed')),
    last_started_at TEXT,
    last_completed_at TEXT,
    last_error TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY(company_id,provider_id,entity_type),
    FOREIGN KEY(company_id) REFERENCES companies(company_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS sales_sync_operations (
    company_id TEXT NOT NULL,
    operation_id TEXT NOT NULL,
    provider_id TEXT NOT NULL,
    direction TEXT NOT NULL CHECK(direction IN ('inbound','outbound')),
    entity_type TEXT NOT NULL,
    action TEXT NOT NULL CHECK(action IN ('upsert','delete','restore')),
    local_id TEXT NOT NULL DEFAULT '',
    external_id TEXT NOT NULL DEFAULT '',
    payload_hash TEXT NOT NULL,
    input_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK(status IN ('pending','running','succeeded','failed','conflict')),
    attempts INTEGER NOT NULL DEFAULT 0,
    approval_id TEXT NOT NULL DEFAULT '',
    result_json TEXT NOT NULL DEFAULT '{}',
    last_error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    completed_at TEXT,
    PRIMARY KEY(company_id,operation_id),
    FOREIGN KEY(company_id) REFERENCES companies(company_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS sales_sync_conflicts (
    conflict_id TEXT PRIMARY KEY,
    company_id TEXT NOT NULL,
    provider_id TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    local_id TEXT NOT NULL,
    external_id TEXT NOT NULL,
    base_hash TEXT NOT NULL DEFAULT '',
    local_hash TEXT NOT NULL,
    remote_hash TEXT NOT NULL,
    local_json TEXT NOT NULL,
    remote_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open','resolved','dismissed')),
    resolution TEXT NOT NULL DEFAULT '',
    resolution_json TEXT NOT NULL DEFAULT '{}',
    detected_at TEXT NOT NULL,
    resolved_at TEXT,
    resolved_by TEXT NOT NULL DEFAULT '',
    FOREIGN KEY(company_id) REFERENCES companies(company_id) ON DELETE CASCADE
);
CREATE UNIQUE INDEX IF NOT EXISTS sales_sync_conflicts_open
ON sales_sync_conflicts(company_id,provider_id,entity_type,external_id)
WHERE status='open';

CREATE TABLE IF NOT EXISTS sales_sync_tombstones (
    company_id TEXT NOT NULL,
    provider_id TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    external_id TEXT NOT NULL,
    local_id TEXT NOT NULL DEFAULT '',
    remote_deleted_at TEXT NOT NULL,
    payload_hash TEXT NOT NULL DEFAULT '',
    processed_at TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY(company_id,provider_id,entity_type,external_id),
    FOREIGN KEY(company_id) REFERENCES companies(company_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS sales_sync_operations_status
ON sales_sync_operations(company_id,provider_id,status,updated_at);
"""


DOCUMENT_WORKSPACE_SCHEMA_MIGRATION_4 = """
ALTER TABLE messages ADD COLUMN has_attachments INTEGER NOT NULL DEFAULT 0;
CREATE INDEX IF NOT EXISTS messages_attachment_source
ON messages(has_attachments,source_folder,received_at);
"""


DOCUMENT_EVIDENCE_SCHEMA_MIGRATION_5 = """
CREATE TABLE IF NOT EXISTS outlook_attachments (
    company_id TEXT NOT NULL,
    document_id TEXT NOT NULL,
    message_id TEXT NOT NULL,
    provider_attachment_id TEXT NOT NULL,
    attachment_kind TEXT NOT NULL DEFAULT 'file',
    file_name TEXT NOT NULL DEFAULT '',
    reported_content_type TEXT NOT NULL DEFAULT '',
    verified_content_type TEXT NOT NULL DEFAULT '',
    size_bytes INTEGER NOT NULL DEFAULT 0 CHECK(size_bytes >= 0),
    is_inline INTEGER NOT NULL DEFAULT 0,
    content_id TEXT NOT NULL DEFAULT '',
    provider_revision TEXT NOT NULL DEFAULT '',
    content_sha256 TEXT NOT NULL DEFAULT '',
    document_revision TEXT NOT NULL,
    reconciliation_status TEXT NOT NULL DEFAULT 'observed'
        CHECK(reconciliation_status IN ('observed','verified','unsupported','missing','failed')),
    last_error TEXT NOT NULL DEFAULT '',
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    inspected_at TEXT,
    PRIMARY KEY(company_id,document_id),
    UNIQUE(company_id,message_id,provider_attachment_id),
    FOREIGN KEY(message_id) REFERENCES messages(id) ON DELETE CASCADE,
    FOREIGN KEY(company_id) REFERENCES companies(company_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS outlook_attachments_message
ON outlook_attachments(company_id,message_id,last_seen_at);
CREATE INDEX IF NOT EXISTS outlook_attachments_status
ON outlook_attachments(company_id,reconciliation_status,last_seen_at);

CREATE TABLE IF NOT EXISTS document_extractions (
    extraction_id TEXT PRIMARY KEY,
    company_id TEXT NOT NULL,
    document_id TEXT NOT NULL,
    document_revision TEXT NOT NULL,
    extraction_revision INTEGER NOT NULL CHECK(extraction_revision > 0),
    extractor TEXT NOT NULL,
    model_version TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'proposed'
        CHECK(status IN ('proposed','reviewed','superseded','failed')),
    page_count INTEGER NOT NULL DEFAULT 0 CHECK(page_count >= 0),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(company_id,document_id,extraction_revision),
    FOREIGN KEY(company_id,document_id)
        REFERENCES outlook_attachments(company_id,document_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS document_extractions_current
ON document_extractions(company_id,document_id,status,extraction_revision);

CREATE TABLE IF NOT EXISTS document_facts (
    fact_id TEXT PRIMARY KEY,
    extraction_id TEXT NOT NULL,
    field_key TEXT NOT NULL,
    proposed_value TEXT NOT NULL,
    normalized_value TEXT NOT NULL DEFAULT '',
    confidence REAL NOT NULL CHECK(confidence >= 0.0 AND confidence <= 1.0),
    page_number INTEGER,
    bbox_json TEXT NOT NULL DEFAULT '{}',
    source_text TEXT NOT NULL DEFAULT '',
    sensitivity TEXT NOT NULL DEFAULT 'normal'
        CHECK(sensitivity IN ('normal','financial','legal','identity','commitment')),
    review_status TEXT NOT NULL DEFAULT 'proposed'
        CHECK(review_status IN ('proposed','approved','rejected','superseded')),
    reviewed_by TEXT NOT NULL DEFAULT '',
    reviewed_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(extraction_id) REFERENCES document_extractions(extraction_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS document_facts_review
ON document_facts(extraction_id,review_status,field_key);

CREATE TABLE IF NOT EXISTS document_review_events (
    review_id TEXT PRIMARY KEY,
    company_id TEXT NOT NULL,
    document_id TEXT NOT NULL,
    document_revision TEXT NOT NULL,
    extraction_id TEXT NOT NULL,
    extraction_revision INTEGER NOT NULL,
    fact_id TEXT NOT NULL,
    decision TEXT NOT NULL CHECK(decision IN ('approved','rejected')),
    selected_value TEXT NOT NULL,
    reviewer TEXT NOT NULL,
    reviewed_at TEXT NOT NULL,
    FOREIGN KEY(company_id,document_id)
        REFERENCES outlook_attachments(company_id,document_id) ON DELETE CASCADE,
    FOREIGN KEY(extraction_id) REFERENCES document_extractions(extraction_id) ON DELETE CASCADE,
    FOREIGN KEY(fact_id) REFERENCES document_facts(fact_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS document_review_events_document
ON document_review_events(company_id,document_id,reviewed_at);
"""


CALL_OPS_SCHEMA_MIGRATION_6 = """
CREATE TABLE IF NOT EXISTS call_voice_profiles (
    company_id TEXT NOT NULL,
    voice_profile_id TEXT NOT NULL,
    display_name TEXT NOT NULL,
    locale TEXT NOT NULL,
    accent TEXT NOT NULL DEFAULT '',
    persona TEXT NOT NULL DEFAULT '',
    tts_engine TEXT NOT NULL DEFAULT 'local',
    tts_voice TEXT NOT NULL DEFAULT '',
    speaking_rate REAL NOT NULL DEFAULT 1.0 CHECK(speaking_rate BETWEEN 0.5 AND 2.0),
    settings_json TEXT NOT NULL DEFAULT '{}',
    enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0,1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(company_id,voice_profile_id),
    FOREIGN KEY(company_id) REFERENCES companies(company_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS call_playbooks (
    company_id TEXT NOT NULL,
    playbook_id TEXT NOT NULL,
    name TEXT NOT NULL,
    direction TEXT NOT NULL CHECK(direction IN ('inbound','outbound','both')),
    purpose TEXT NOT NULL,
    agent_role TEXT NOT NULL,
    voice_profile_id TEXT NOT NULL,
    opening_disclosure TEXT NOT NULL,
    questions_json TEXT NOT NULL DEFAULT '[]',
    qualification_json TEXT NOT NULL DEFAULT '[]',
    escalation_json TEXT NOT NULL DEFAULT '{}',
    protected_topics_json TEXT NOT NULL DEFAULT '[]',
    enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0,1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(company_id,playbook_id),
    FOREIGN KEY(company_id,voice_profile_id)
        REFERENCES call_voice_profiles(company_id,voice_profile_id)
);

CREATE TABLE IF NOT EXISTS call_policies (
    company_id TEXT PRIMARY KEY,
    jurisdiction TEXT NOT NULL,
    recording_mode TEXT NOT NULL CHECK(recording_mode IN ('disabled','disclosure','explicit_consent')),
    retention_days INTEGER NOT NULL CHECK(retention_days BETWEEN 0 AND 3650),
    outbound_mode TEXT NOT NULL CHECK(outbound_mode IN ('disabled','approved_only')),
    do_not_call_required INTEGER NOT NULL DEFAULT 1 CHECK(do_not_call_required IN (0,1)),
    allowed_hours_json TEXT NOT NULL DEFAULT '{}',
    human_transfer_required INTEGER NOT NULL DEFAULT 1 CHECK(human_transfer_required IN (0,1)),
    updated_by TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(company_id) REFERENCES companies(company_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS call_sessions (
    company_id TEXT NOT NULL,
    call_id TEXT NOT NULL,
    operation_id TEXT NOT NULL,
    direction TEXT NOT NULL CHECK(direction IN ('inbound','outbound')),
    status TEXT NOT NULL CHECK(status IN ('proposed','approved','media_ready','ringing','active','completed','failed','cancelled')),
    revision INTEGER NOT NULL DEFAULT 1 CHECK(revision > 0),
    playbook_id TEXT NOT NULL,
    voice_profile_id TEXT NOT NULL,
    from_address TEXT NOT NULL DEFAULT '',
    to_address TEXT NOT NULL DEFAULT '',
    person_id TEXT NOT NULL DEFAULT '',
    deal_id TEXT NOT NULL DEFAULT '',
    case_key TEXT NOT NULL DEFAULT '',
    consent_status TEXT NOT NULL DEFAULT 'unknown' CHECK(consent_status IN ('unknown','disclosed','granted','denied','revoked')),
    recording_state TEXT NOT NULL DEFAULT 'off' CHECK(recording_state IN ('off','requested','consented','recording','stored','deleted')),
    language TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    started_at TEXT,
    ended_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(company_id,call_id),
    UNIQUE(company_id,operation_id),
    FOREIGN KEY(company_id,playbook_id) REFERENCES call_playbooks(company_id,playbook_id),
    FOREIGN KEY(company_id,voice_profile_id) REFERENCES call_voice_profiles(company_id,voice_profile_id)
);
CREATE INDEX IF NOT EXISTS call_sessions_status
ON call_sessions(company_id,status,updated_at);

CREATE TABLE IF NOT EXISTS call_participants (
    company_id TEXT NOT NULL,
    call_id TEXT NOT NULL,
    participant_id TEXT NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('agent','customer','prospect','unknown')),
    display_name TEXT NOT NULL DEFAULT '',
    channel_type TEXT NOT NULL DEFAULT 'phone',
    channel_value TEXT NOT NULL DEFAULT '',
    person_id TEXT NOT NULL DEFAULT '',
    resolution_confidence REAL NOT NULL DEFAULT 0.0 CHECK(resolution_confidence BETWEEN 0 AND 1),
    resolution_evidence_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(company_id,call_id,participant_id),
    FOREIGN KEY(company_id,call_id) REFERENCES call_sessions(company_id,call_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS call_consent_events (
    event_id TEXT PRIMARY KEY,
    company_id TEXT NOT NULL,
    call_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('disclosed','granted','denied','revoked')),
    method TEXT NOT NULL,
    evidence_segment_id TEXT NOT NULL DEFAULT '',
    actor TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    FOREIGN KEY(company_id,call_id) REFERENCES call_sessions(company_id,call_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS call_transcript_segments (
    company_id TEXT NOT NULL,
    call_id TEXT NOT NULL,
    segment_id TEXT NOT NULL,
    ingestion_id TEXT NOT NULL,
    sequence_number INTEGER NOT NULL CHECK(sequence_number >= 0),
    transcript_revision INTEGER NOT NULL CHECK(transcript_revision > 0),
    speaker_label TEXT NOT NULL,
    speaker_role TEXT NOT NULL CHECK(speaker_role IN ('agent','customer','prospect','unknown')),
    start_ms INTEGER NOT NULL CHECK(start_ms >= 0),
    end_ms INTEGER NOT NULL CHECK(end_ms >= start_ms),
    raw_text TEXT NOT NULL,
    cleaned_text TEXT NOT NULL,
    language TEXT NOT NULL DEFAULT '',
    confidence REAL NOT NULL CHECK(confidence BETWEEN 0 AND 1),
    is_final INTEGER NOT NULL DEFAULT 1 CHECK(is_final IN (0,1)),
    created_at TEXT NOT NULL,
    PRIMARY KEY(company_id,call_id,segment_id),
    UNIQUE(company_id,call_id,sequence_number,transcript_revision),
    UNIQUE(company_id,call_id,ingestion_id,sequence_number),
    FOREIGN KEY(company_id,call_id) REFERENCES call_sessions(company_id,call_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS call_transcript_order
ON call_transcript_segments(company_id,call_id,sequence_number,transcript_revision);

CREATE TABLE IF NOT EXISTS call_recordings (
    company_id TEXT NOT NULL,
    recording_id TEXT NOT NULL,
    call_id TEXT NOT NULL,
    storage_key TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    content_type TEXT NOT NULL,
    size_bytes INTEGER NOT NULL CHECK(size_bytes >= 0),
    duration_ms INTEGER NOT NULL DEFAULT 0 CHECK(duration_ms >= 0),
    status TEXT NOT NULL CHECK(status IN ('stored','quarantined','deleted')),
    retention_until TEXT NOT NULL,
    created_at TEXT NOT NULL,
    deleted_at TEXT,
    PRIMARY KEY(company_id,recording_id),
    UNIQUE(company_id,call_id,content_sha256),
    FOREIGN KEY(company_id,call_id) REFERENCES call_sessions(company_id,call_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS call_outcome_proposals (
    company_id TEXT NOT NULL,
    proposal_id TEXT NOT NULL,
    operation_id TEXT NOT NULL,
    call_id TEXT NOT NULL,
    call_revision INTEGER NOT NULL,
    transcript_revision INTEGER NOT NULL,
    summary TEXT NOT NULL,
    person_id TEXT NOT NULL DEFAULT '',
    deal_id TEXT NOT NULL DEFAULT '',
    extracted_json TEXT NOT NULL DEFAULT '{}',
    tasks_json TEXT NOT NULL DEFAULT '[]',
    crm_operations_json TEXT NOT NULL DEFAULT '[]',
    evidence_segment_ids_json TEXT NOT NULL DEFAULT '[]',
    approval_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('pending','approved','rejected','executed','superseded')),
    result_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(company_id,proposal_id),
    UNIQUE(company_id,operation_id),
    FOREIGN KEY(company_id,call_id) REFERENCES call_sessions(company_id,call_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS call_outcomes_call
ON call_outcome_proposals(company_id,call_id,status,updated_at);
"""


SEMANTIC_TAG_SCHEMA_MIGRATION_7 = """
CREATE TABLE IF NOT EXISTS message_topic_overrides (
    message_id TEXT PRIMARY KEY,
    topic TEXT NOT NULL,
    rule_id TEXT NOT NULL,
    body_hash TEXT NOT NULL,
    vote_share REAL NOT NULL DEFAULT 0.0,
    evidence_json TEXT NOT NULL DEFAULT '{}',
    applied_by TEXT NOT NULL,
    applied_at TEXT NOT NULL
);
"""


SENDER_NAME_SCHEMA_MIGRATION_8 = """
ALTER TABLE messages ADD COLUMN sender_name TEXT NOT NULL DEFAULT '';
"""


FUNDING_SCHEMA_MIGRATION_9 = """
CREATE TABLE IF NOT EXISTS funding_sources (
    company_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    name TEXT NOT NULL,
    jurisdiction TEXT NOT NULL,
    kind TEXT NOT NULL,
    category TEXT NOT NULL,
    url TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    last_fetched_at TEXT,
    last_status TEXT NOT NULL DEFAULT '',
    last_error TEXT NOT NULL DEFAULT '',
    last_item_count INTEGER NOT NULL DEFAULT 0,
    last_content_hash TEXT NOT NULL DEFAULT '',
    last_changed_at TEXT,
    failure_count INTEGER NOT NULL DEFAULT 0,
    config_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL,
    PRIMARY KEY(company_id, source_id)
);
CREATE TABLE IF NOT EXISTS funding_opportunities (
    company_id TEXT NOT NULL,
    opportunity_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    external_id TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL,
    jurisdiction TEXT NOT NULL,
    title TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    provider TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL,
    published_at TEXT NOT NULL DEFAULT '',
    deadline_at TEXT NOT NULL DEFAULT '',
    starts_at TEXT NOT NULL DEFAULT '',
    amount_text TEXT NOT NULL DEFAULT '',
    region TEXT NOT NULL DEFAULT '',
    language TEXT NOT NULL DEFAULT 'fr',
    tags_json TEXT NOT NULL DEFAULT '[]',
    raw_json TEXT NOT NULL DEFAULT '{}',
    match_score REAL NOT NULL DEFAULT 0,
    match_reasons_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'open',
    review_status TEXT NOT NULL DEFAULT 'new',
    review_note TEXT NOT NULL DEFAULT '',
    reviewed_by TEXT NOT NULL DEFAULT '',
    reviewed_at TEXT NOT NULL DEFAULT '',
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(company_id, opportunity_id)
);
CREATE INDEX IF NOT EXISTS funding_opportunities_rank
    ON funding_opportunities(company_id, status, category, match_score);
CREATE INDEX IF NOT EXISTS funding_opportunities_seen
    ON funding_opportunities(company_id, first_seen_at);
CREATE TABLE IF NOT EXISTS funding_scan_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    started_at TEXT NOT NULL,
    completed_at TEXT NOT NULL,
    status TEXT NOT NULL,
    http_status INTEGER NOT NULL DEFAULT 0,
    item_count INTEGER NOT NULL DEFAULT 0,
    new_count INTEGER NOT NULL DEFAULT 0,
    updated_count INTEGER NOT NULL DEFAULT 0,
    detail TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS funding_scan_runs_source
    ON funding_scan_runs(company_id, source_id, completed_at);
CREATE TABLE IF NOT EXISTS funding_profiles (
    company_id TEXT PRIMARY KEY,
    profile_json TEXT NOT NULL,
    updated_by TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);
"""


OBLIGATIONS_SCHEMA_MIGRATION_10 = """
CREATE TABLE IF NOT EXISTS obligations (
    company_id TEXT NOT NULL,
    obligation_id TEXT NOT NULL,
    external_ref TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    counterparty TEXT NOT NULL DEFAULT '',
    property_key TEXT NOT NULL DEFAULT '',
    amount REAL,
    currency TEXT NOT NULL DEFAULT 'CAD',
    due_at TEXT NOT NULL DEFAULT '',
    promised_at TEXT NOT NULL DEFAULT '',
    owner TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open',
    waiting_on TEXT NOT NULL DEFAULT '',
    source_type TEXT NOT NULL DEFAULT 'manual',
    source_id TEXT NOT NULL DEFAULT '',
    evidence_json TEXT NOT NULL DEFAULT '[]',
    consequence TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',
    recurrence_json TEXT NOT NULL DEFAULT '{}',
    satisfied_at TEXT NOT NULL DEFAULT '',
    satisfied_by TEXT NOT NULL DEFAULT '',
    parent_id TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(company_id, obligation_id)
);
CREATE INDEX IF NOT EXISTS obligations_due ON obligations(company_id, status, due_at);
CREATE INDEX IF NOT EXISTS obligations_ref ON obligations(company_id, external_ref);
CREATE TABLE IF NOT EXISTS obligation_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company_id TEXT NOT NULL,
    obligation_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    actor TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS obligation_events_obligation ON obligation_events(company_id, obligation_id, id);
"""


VERIFICATION_PACK_SCHEMA_MIGRATION_11 = """
CREATE TABLE IF NOT EXISTS verification_inputs (
    company_id TEXT NOT NULL,
    input_id TEXT NOT NULL,
    external_ref TEXT NOT NULL,
    property_key TEXT NOT NULL,
    period TEXT NOT NULL,
    category TEXT NOT NULL CHECK(category IN (
        'deposits','condo_fees','upperbee','insurance_claims','maintenance','budget_variance'
    )),
    label TEXT NOT NULL,
    expected_amount REAL,
    actual_amount REAL,
    currency TEXT NOT NULL DEFAULT 'CAD',
    status TEXT NOT NULL CHECK(status IN (
        'reconciled','pending','exception','not_applicable','source_missing'
    )),
    evidence_json TEXT NOT NULL DEFAULT '[]',
    notes TEXT NOT NULL DEFAULT '',
    reviewed_by TEXT NOT NULL,
    reviewed_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(company_id,input_id),
    UNIQUE(company_id,external_ref)
);
CREATE INDEX IF NOT EXISTS verification_inputs_period
    ON verification_inputs(company_id,property_key,period,category,status);
CREATE TABLE IF NOT EXISTS verification_packs (
    company_id TEXT NOT NULL,
    pack_id TEXT NOT NULL,
    pack_type TEXT NOT NULL CHECK(pack_type IN ('monthly','annual')),
    property_key TEXT NOT NULL,
    period TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('verified','incomplete','exception')),
    manifest_json TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    file_path TEXT NOT NULL,
    generated_by TEXT NOT NULL,
    generated_at TEXT NOT NULL,
    PRIMARY KEY(company_id,pack_id),
    UNIQUE(company_id,pack_type,property_key,period,content_sha256)
);
CREATE INDEX IF NOT EXISTS verification_packs_period
    ON verification_packs(company_id,property_key,pack_type,period,generated_at);
"""


MAIL_SYNC_SCHEMA_MIGRATION_12 = """
CREATE TABLE IF NOT EXISTS mail_sync_runs (
    run_id TEXT PRIMARY KEY,
    company_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    mailbox TEXT NOT NULL,
    folder TEXT NOT NULL,
    cursor_before TEXT NOT NULL DEFAULT '',
    cursor_after TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL CHECK(status IN ('running','succeeded','partial','failed')),
    started_at TEXT NOT NULL,
    completed_at TEXT,
    fetched_count INTEGER NOT NULL DEFAULT 0,
    processed_count INTEGER NOT NULL DEFAULT 0,
    removed_count INTEGER NOT NULL DEFAULT 0,
    pages INTEGER NOT NULL DEFAULT 0,
    reset_count INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS mail_sync_runs_lookup
    ON mail_sync_runs(company_id,provider,mailbox,folder,started_at);

CREATE TABLE IF NOT EXISTS mail_message_tombstones (
    company_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    mailbox TEXT NOT NULL,
    folder TEXT NOT NULL,
    provider_message_id TEXT NOT NULL,
    sync_run_id TEXT NOT NULL,
    removed_at TEXT NOT NULL,
    PRIMARY KEY(company_id,provider,mailbox,folder,provider_message_id)
);
CREATE INDEX IF NOT EXISTS mail_message_tombstones_run
    ON mail_message_tombstones(company_id,sync_run_id);
"""


REPLY_RESPONSIBILITY_SCHEMA_MIGRATION_13 = """
-- Add message read-state provenance and conversation-level reply responsibility.
-- The migration runner adds columns conditionally because migration 12 already
-- introduced messages.is_read in databases using cursor-based mail sync.
UPDATE cases SET
    reply_state=CASE status
        WHEN 'action_needed' THEN 'needs_reply'
        WHEN 'waiting' THEN 'waiting_external'
        WHEN 'done' THEN 'resolved'
        ELSE 'no_reply_needed'
    END,
    reply_state_reason='Migrated from legacy case status',
    reply_state_at=COALESCE((
        SELECT MAX(cm.occurred_at) FROM case_messages cm WHERE cm.case_key=cases.case_key
    ),updated_at),
    reply_state_message_id=last_message_id,
    response_expected=CASE WHEN status='waiting' THEN 1 ELSE 0 END,
    last_inbound_at=COALESCE((
        SELECT MAX(cm.occurred_at) FROM case_messages cm
        WHERE cm.case_key=cases.case_key AND cm.direction='inbound'
    ),''),
    last_outbound_at=COALESCE((
        SELECT MAX(cm.occurred_at) FROM case_messages cm
        WHERE cm.case_key=cases.case_key AND cm.direction='outbound'
    ),'');
CREATE INDEX IF NOT EXISTS cases_reply_responsibility
ON cases(reply_state,follow_up_at,reply_due_at);
CREATE INDEX IF NOT EXISTS messages_unread
ON messages(source_folder,read_state_known,is_read,received_at);
"""


LEGACY_WAITING_REVIEW_SCHEMA_MIGRATION_14 = """
-- A legacy `waiting` column did not record what reply was expected or when to
-- follow up. Do not present those ambiguous rows as verified external waits.
-- Preserve their participant and timeline evidence, but route them to review.
UPDATE cases SET
    reply_state='needs_review',
    reply_state_reason='Legacy waiting state lacks an explicit response expectation or follow-up date',
    response_expected=0
WHERE reply_state='waiting_external'
  AND reply_state_reason='Migrated from legacy case status'
  AND (TRIM(COALESCE(expected_response,''))=''
       OR TRIM(COALESCE(follow_up_at,''))='');
"""


# Version 15 and this exact SQL text are shared with the Codex MailOps checkout
# (bdb707a), which already applied it to the live database; a byte change here
# trips the schema_migrations checksum guard.
# Approvals get a deadline. Requests still pending or approved when this runs get
# one day from now, so nothing already in flight is cut off instantly.
# A CRM execution claim is never deleted once a call may have reached the provider.
# It settles as succeeded, failed (the provider answered with an error), or
# reconcile_required (the outcome is unknown). An empty claim left by an old
# interrupted run is unknown too.
APPROVAL_EXPIRY_AND_CRM_SETTLEMENT_MIGRATION_15 = """
ALTER TABLE approval_requests ADD COLUMN expires_at TEXT;
UPDATE approval_requests
    SET expires_at=strftime('%Y-%m-%dT%H:%M:%S+00:00','now','+1 day')
    WHERE expires_at IS NULL AND status IN ('pending','approved');
ALTER TABLE crm_tool_executions ADD COLUMN status TEXT NOT NULL DEFAULT 'succeeded';
ALTER TABLE crm_tool_executions ADD COLUMN error TEXT NOT NULL DEFAULT '';
UPDATE crm_tool_executions
    SET status='reconcile_required',
        error='claim left open by an interrupted execution; check the CRM for this write'
    WHERE result_json='';
"""


RELIABILITY_SCHEMA_MIGRATION_16 = """
CREATE TABLE IF NOT EXISTS invoice_source_events (
    invoice_key TEXT NOT NULL, message_id TEXT NOT NULL, invoice_number TEXT NOT NULL,
    customer TEXT NOT NULL, amount TEXT, observed_state TEXT NOT NULL,
    occurred_at TEXT NOT NULL, recorded_at TEXT NOT NULL,
    PRIMARY KEY(invoice_key,message_id)
);
CREATE TABLE IF NOT EXISTS agent_handoffs (
    handoff_id TEXT PRIMARY KEY, version INTEGER NOT NULL DEFAULT 1,
    case_key TEXT NOT NULL, sender TEXT NOT NULL, recipient TEXT NOT NULL,
    action TEXT NOT NULL, evidence_json TEXT NOT NULL, artifacts_json TEXT NOT NULL,
    due_at TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL, acknowledged_at TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS handoff_recipient_status ON agent_handoffs(recipient,status,created_at);
CREATE TABLE IF NOT EXISTS urgent_alerts (
    message_id TEXT PRIMARY KEY, case_key TEXT NOT NULL, reason TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open', created_at TEXT NOT NULL
);
"""


DISPATCH_SCHEMA_MIGRATION_17 = """
CREATE TABLE IF NOT EXISTS dispatch_receipts (
    event_key TEXT PRIMARY KEY, channel TEXT NOT NULL, dispatched_at TEXT NOT NULL
);
"""


MAINTENANCE_DISPATCH_SCHEMA_MIGRATION_20 = """
CREATE TABLE maintenance_dispatch_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    company_id TEXT NOT NULL REFERENCES companies(company_id),
    case_key TEXT NOT NULL REFERENCES cases(case_key),
    event_type TEXT NOT NULL CHECK(event_type IN ('decision', 'outcome')),
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX maintenance_dispatch_case_history
ON maintenance_dispatch_events(company_id, case_key, event_id);
"""


SCHEMA_MIGRATIONS = (
    (1, "canonical-sales-model", SALES_SCHEMA_MIGRATION_1),
    (2, "conversational-mcp-executions", MCP_SCHEMA_MIGRATION_2),
    (3, "sales-sync-reconciliation", SALES_SYNC_SCHEMA_MIGRATION_3),
    (4, "document-workspace-attachments", DOCUMENT_WORKSPACE_SCHEMA_MIGRATION_4),
    (5, "secure-document-evidence-review", DOCUMENT_EVIDENCE_SCHEMA_MIGRATION_5),
    (6, "approval-first-call-operations", CALL_OPS_SCHEMA_MIGRATION_6),
    (7, "operator-semantic-tag-overrides", SEMANTIC_TAG_SCHEMA_MIGRATION_7),
    (8, "sender-display-names", SENDER_NAME_SCHEMA_MIGRATION_8),
    (9, "funding-opportunity-radar", FUNDING_SCHEMA_MIGRATION_9),
    (10, "obligations-ledger", OBLIGATIONS_SCHEMA_MIGRATION_10),
    (11, "monthly-verification-packs", VERIFICATION_PACK_SCHEMA_MIGRATION_11),
    (12, "cursor-based-mail-sync", MAIL_SYNC_SCHEMA_MIGRATION_12),
    (13, "reply-responsibility-state", REPLY_RESPONSIBILITY_SCHEMA_MIGRATION_13),
    (14, "legacy-waiting-needs-review", LEGACY_WAITING_REVIEW_SCHEMA_MIGRATION_14),
    (15, "approval-expiry-and-crm-settlement", APPROVAL_EXPIRY_AND_CRM_SETTLEMENT_MIGRATION_15),
    (18, "invoice-evidence-and-handoffs", RELIABILITY_SCHEMA_MIGRATION_16),
    (19, "dispatch-receipts", DISPATCH_SCHEMA_MIGRATION_17),
    (20, "maintenance-dispatch-episodes", MAINTENANCE_DISPATCH_SCHEMA_MIGRATION_20),
)


#: The rule verdicts an operator-applied semantic tag is allowed to replace. An
#: anchored rule is never overridden — if the classifier stops returning one of
#: these, the rules have learned something the assist was only guessing at, and
#: the rule wins.
ASSIST_OVERRIDABLE_RULE_IDS = frozenset({"fallback-review"})
#: Marks a topic an operator applied through ``tagging-apply``.
SEMANTIC_ASSIST_RULE_ID = "semantic-assist"


#: Times to retry acquiring the write lock for an immediate transaction before
#: giving up. Each attempt already waits out the full ``busy_timeout`` below, so
#: the retries exist only for the case where that wait is itself exhausted — four
#: of them bound the total at roughly 40 s. Forty attempts bounded it at ~8
#: minutes instead, which is not a failure an operator can distinguish from a
#: hung dashboard: ``AgentSupervisor.seed()`` runs on kanban startup.
_IMMEDIATE_LOCK_ATTEMPTS = 4
#: Milliseconds SQLite itself waits for a contended write lock per attempt.
_BUSY_TIMEOUT_MS = 10000


def amounts_differ(stored: Any, current: Any) -> bool:
    """Compare invoice amounts by value, not by their string form.

    Amounts are persisted as ``str(Decimal)``, so "100" and "100.00" are the same
    amount despite differing textually. Comparing the text raised false
    needs-review exceptions on an unchanged invoice.
    """
    try:
        return Decimal(str(stored)) != Decimal(str(current))
    except (InvalidOperation, ValueError):
        return str(stored) != str(current)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class StateStore:
    def __init__(self, path: str) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.initialize()

    @contextmanager
    def connect(self, immediate: bool = False) -> Iterator[sqlite3.Connection]:
        # The dashboard, scheduled jobs, and per-session MCP servers share this
        # database. Give SQLite a bounded opportunity to finish the active writer
        # instead of surfacing an immediate, operator-visible "database is locked".
        connection = sqlite3.connect(str(self.path), timeout=10.0)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("PRAGMA busy_timeout={}".format(_BUSY_TIMEOUT_MS))
        except Exception:
            connection.close()
            raise
        if immediate:
            # A transaction that SELECTs and then writes takes a read snapshot first
            # and only upgrades to a write on the INSERT. In WAL mode that upgrade
            # fails with an *immediate* SQLITE_BUSY (busy_timeout does not wait on the
            # snapshot conflict) if another writer committed in between — which is how
            # a startup seed crashes the whole process under contention. BEGIN
            # IMMEDIATE takes the write lock up front, where busy_timeout *does* wait.
            # Once it succeeds the whole transaction is protected, so retrying only the
            # acquisition (never the caller's block) makes writes robust even when the
            # busy_timeout itself is exhausted under sustained contention.
            for attempt in range(_IMMEDIATE_LOCK_ATTEMPTS):
                try:
                    connection.execute("BEGIN IMMEDIATE")
                    break
                except sqlite3.OperationalError as exc:
                    if "locked" not in str(exc).lower() or attempt == _IMMEDIATE_LOCK_ATTEMPTS - 1:
                        connection.close()
                        raise
                    time.sleep(0.1 * (attempt + 1))
        try:
            yield connection
            connection.commit()
        finally:
            connection.close()

    def initialize(self) -> None:
        # initialize() runs on every StateStore construction — the dashboard, each
        # scheduled job, and every per-session MCP server. Re-running the schema DDL
        # and migrations each time is a startup write that collides with other
        # processes and, in WAL mode, can fail outright. When the database is already
        # at the current version, verify that with a read (readers never lock) and
        # skip the writes entirely.
        expected = max((version for version, _, _ in SCHEMA_MIGRATIONS), default=0)
        try:
            with self.connect() as connection:
                version = int(connection.execute("PRAGMA user_version").fetchone()[0])
                ready = connection.execute("SELECT 1 FROM companies LIMIT 1").fetchone()
                if version == expected and ready:
                    # Still verify applied migration checksums — this is read-only when
                    # the database is current (every migration hits the checksum-compare
                    # branch), so tamper/corruption detection is preserved without the
                    # write-heavy schema rebuild that causes startup lock contention.
                    self._apply_schema_migrations(connection)
                    return
        except sqlite3.OperationalError as exc:
            # Only a fresh database needs schema initialization. Contention and
            # I/O failures must not trigger write-heavy schema creation.
            if "no such table" not in str(exc).lower():
                raise
        with self.connect() as connection:
            connection.executescript(SCHEMA)
            timestamp = now_iso()
            connection.execute(
                """INSERT OR IGNORE INTO companies(
                company_id,display_name,primary_mailbox,default_language,timezone,
                memory_provider,data_region,status,settings_json,created_at,updated_at)
                VALUES('gestion-velora','Gestion Velora','info@gestionvelora.com','fr',
                'America/Toronto','loci','local','active','{}',?,?)""",
                (timestamp, timestamp),
            )
            self._apply_schema_migrations(connection)
            columns = {row[1] for row in connection.execute("PRAGMA table_info(messages)").fetchall()}
            if "categories_json" not in columns:
                connection.execute("ALTER TABLE messages ADD COLUMN categories_json TEXT NOT NULL DEFAULT '[]'")
            if "source_folder" not in columns:
                connection.execute("ALTER TABLE messages ADD COLUMN source_folder TEXT NOT NULL DEFAULT 'inbox'")
            if "is_read" not in columns:
                connection.execute("ALTER TABLE messages ADD COLUMN is_read INTEGER NOT NULL DEFAULT 0")
            if "body_preview" not in columns:
                connection.execute("ALTER TABLE messages ADD COLUMN body_preview TEXT NOT NULL DEFAULT ''")
            if "language" not in columns:
                connection.execute("ALTER TABLE messages ADD COLUMN language TEXT NOT NULL DEFAULT 'en'")
            if "recipients_json" not in columns:
                connection.execute("ALTER TABLE messages ADD COLUMN recipients_json TEXT NOT NULL DEFAULT '[]'")
            if "has_attachments" not in columns:
                connection.execute("ALTER TABLE messages ADD COLUMN has_attachments INTEGER NOT NULL DEFAULT 0")
            # Earlier releases made Internet Message ID globally unique. Outlook
            # can legitimately expose different physical records with the same
            # Internet Message ID in different folders, so retain both by Graph ID.
            unique_stable_identity = False
            for index in connection.execute("PRAGMA index_list(messages)").fetchall():
                if not index[2]:
                    continue
                indexed_columns = [
                    row[2] for row in connection.execute("PRAGMA index_info('{}')".format(index[1])).fetchall()
                ]
                if indexed_columns == ["stable_identity"]:
                    unique_stable_identity = True
                    break
            if unique_stable_identity:
                connection.commit()
                connection.execute("PRAGMA foreign_keys=OFF")
                connection.executescript(
                    """
                    CREATE TABLE messages_v2 (
                        id TEXT PRIMARY KEY,
                        stable_identity TEXT NOT NULL,
                        conversation_id TEXT NOT NULL,
                        received_at TEXT NOT NULL,
                        sender TEXT NOT NULL,
                        subject TEXT NOT NULL,
                        body_hash TEXT NOT NULL,
                        topic TEXT NOT NULL,
                        workflow_json TEXT NOT NULL,
                        categories_json TEXT NOT NULL,
                        confidence REAL NOT NULL,
                        rule_id TEXT NOT NULL,
                        task_key TEXT NOT NULL,
                        web_link TEXT NOT NULL,
                        last_seen_at TEXT NOT NULL,
                        source_folder TEXT NOT NULL DEFAULT 'inbox',
                        is_read INTEGER NOT NULL DEFAULT 0,
                        body_preview TEXT NOT NULL DEFAULT '',
                        language TEXT NOT NULL DEFAULT 'en',
                        recipients_json TEXT NOT NULL DEFAULT '[]',
                        has_attachments INTEGER NOT NULL DEFAULT 0,
                        sender_name TEXT NOT NULL DEFAULT ''
                    );
                    INSERT INTO messages_v2 SELECT
                        id,stable_identity,conversation_id,received_at,sender,subject,
                        body_hash,topic,workflow_json,categories_json,confidence,rule_id,
                        task_key,web_link,last_seen_at,source_folder,is_read,body_preview,language,
                        recipients_json,has_attachments,sender_name
                    FROM messages;
                    DROP TABLE messages;
                    ALTER TABLE messages_v2 RENAME TO messages;
                    CREATE INDEX IF NOT EXISTS messages_attachment_source
                    ON messages(has_attachments,source_folder,received_at);
                    """
                )
                connection.commit()
                connection.execute("PRAGMA foreign_keys=ON")
            connection.executescript(
                """
                CREATE TRIGGER IF NOT EXISTS messages_fts_insert AFTER INSERT ON messages BEGIN
                  INSERT INTO messages_fts(message_id,subject,body_preview,sender,recipients)
                  VALUES(new.id,new.subject,new.body_preview,new.sender,new.recipients_json);
                END;
                CREATE TRIGGER IF NOT EXISTS messages_fts_delete AFTER DELETE ON messages BEGIN
                  DELETE FROM messages_fts WHERE message_id=old.id;
                END;
                CREATE TRIGGER IF NOT EXISTS messages_fts_update AFTER UPDATE ON messages BEGIN
                  DELETE FROM messages_fts WHERE message_id=old.id;
                  INSERT INTO messages_fts(message_id,subject,body_preview,sender,recipients)
                  VALUES(new.id,new.subject,new.body_preview,new.sender,new.recipients_json);
                END;
                UPDATE messages SET recipients_json=COALESCE((
                  SELECT json_group_array(cp.email)
                  FROM case_messages cm JOIN case_participants cp ON cp.case_key=cm.case_key
                  WHERE cm.message_id=messages.id AND cp.email!='info@gestionvelora.com'
                ),'[]')
                WHERE source_folder='sentitems' AND recipients_json='[]'
                AND EXISTS(
                  SELECT 1 FROM case_messages cm JOIN case_participants cp ON cp.case_key=cm.case_key
                  WHERE cm.message_id=messages.id AND cp.email!='info@gestionvelora.com'
                );
                INSERT INTO messages_fts(message_id,subject,body_preview,sender,recipients)
                SELECT m.id,m.subject,m.body_preview,m.sender,m.recipients_json FROM messages m
                WHERE NOT EXISTS(SELECT 1 FROM messages_fts f WHERE f.message_id=m.id);
                """
            )
            recommendation_indexes = {
                row[1] for row in connection.execute("PRAGMA index_list(recommendations)").fetchall()
            }
            if "recommendations_message" not in recommendation_indexes:
                connection.execute("DROP INDEX IF EXISTS recommendations_message_playbook")
                connection.execute(
                    """DELETE FROM recommendations WHERE id NOT IN (
                    SELECT MAX(id) FROM recommendations GROUP BY message_id
                    )"""
                )
                connection.execute(
                    "CREATE UNIQUE INDEX recommendations_message ON recommendations(message_id)"
                )
            task_columns = {row[1] for row in connection.execute("PRAGMA table_info(task_links)").fetchall()}
            if "last_reminded_at" not in task_columns:
                connection.execute("ALTER TABLE task_links ADD COLUMN last_reminded_at TEXT")
            audit_columns = {row[1] for row in connection.execute("PRAGMA table_info(audit_events)").fetchall()}
            if "company_id" not in audit_columns:
                connection.execute("ALTER TABLE audit_events ADD COLUMN company_id TEXT NOT NULL DEFAULT 'gestion-velora'")

    def _apply_schema_migrations(self, connection: sqlite3.Connection) -> None:
        applied = {
            int(row["version"]): dict(row)
            for row in connection.execute(
                "SELECT version,name,checksum,applied_at FROM schema_migrations ORDER BY version"
            ).fetchall()
        }
        # These versions were applied by a separate integration, whose source SQL
        # is not in this runtime. Preserve its exact historical records without
        # claiming to create its schema on a new standalone database.
        external = {
            16: ("company-os-approval-mirror", "bc2972499203c8ac059545d158b51d5eaf1a1cad0d9f81a5c1f4f37f810b2841"),
            17: ("company-os-record-outbox", "e8b56752095e14c5281b16cb8ea9c4b769c3ad94e021acd7e6a5eecb71f277f4"),
        }
        for version, (name, checksum) in external.items():
            row = applied.get(version)
            if row and (row["name"], row["checksum"]) != (name, checksum):
                raise RuntimeError("External schema migration {} does not match the known history".format(version))
        for version, name, sql in SCHEMA_MIGRATIONS:
            checksum = hashlib.sha256(sql.encode("utf-8")).hexdigest()
            previous = applied.get(version)
            if previous:
                if previous["name"] != name or previous["checksum"] != checksum:
                    raise RuntimeError(
                        "Schema migration {} does not match the applied checksum".format(version)
                    )
                continue
            if version == 4:
                message_columns = {
                    row[1] for row in connection.execute("PRAGMA table_info(messages)").fetchall()
                }
                if "source_folder" not in message_columns:
                    connection.execute(
                        "ALTER TABLE messages ADD COLUMN source_folder TEXT NOT NULL DEFAULT 'inbox'"
                    )
                if "has_attachments" not in message_columns:
                    connection.execute(
                        "ALTER TABLE messages ADD COLUMN has_attachments INTEGER NOT NULL DEFAULT 0"
                    )
                connection.execute(
                    """CREATE INDEX IF NOT EXISTS messages_attachment_source
                    ON messages(has_attachments,source_folder,received_at)"""
                )
            elif version == 8:
                message_columns = {
                    row[1] for row in connection.execute("PRAGMA table_info(messages)").fetchall()
                }
                if "sender_name" not in message_columns:
                    connection.execute(
                        "ALTER TABLE messages ADD COLUMN sender_name TEXT NOT NULL DEFAULT ''"
                    )
            elif version == 12:
                message_columns = {
                    row[1] for row in connection.execute("PRAGMA table_info(messages)").fetchall()
                }
                if "is_read" not in message_columns:
                    connection.execute(
                        "ALTER TABLE messages ADD COLUMN is_read INTEGER NOT NULL DEFAULT 0"
                    )
                connection.executescript(sql)
            elif version == 13:
                message_columns = {
                    row[1] for row in connection.execute("PRAGMA table_info(messages)").fetchall()
                }
                if "is_read" not in message_columns:
                    connection.execute(
                        "ALTER TABLE messages ADD COLUMN is_read INTEGER NOT NULL DEFAULT 0"
                    )
                if "read_state_known" not in message_columns:
                    connection.execute(
                        "ALTER TABLE messages ADD COLUMN read_state_known INTEGER NOT NULL DEFAULT 0"
                    )
                case_columns = {
                    row[1] for row in connection.execute("PRAGMA table_info(cases)").fetchall()
                }
                case_column_definitions = {
                    "reply_state": "TEXT NOT NULL DEFAULT 'no_reply_needed'",
                    "reply_state_reason": "TEXT NOT NULL DEFAULT ''",
                    "reply_state_at": "TEXT NOT NULL DEFAULT ''",
                    "reply_state_message_id": "TEXT NOT NULL DEFAULT ''",
                    "response_expected": "INTEGER NOT NULL DEFAULT 0",
                    "expected_response": "TEXT NOT NULL DEFAULT ''",
                    "reply_due_at": "TEXT NOT NULL DEFAULT ''",
                    "follow_up_at": "TEXT NOT NULL DEFAULT ''",
                    "last_inbound_at": "TEXT NOT NULL DEFAULT ''",
                    "last_outbound_at": "TEXT NOT NULL DEFAULT ''",
                }
                for column, definition in case_column_definitions.items():
                    if column not in case_columns:
                        connection.execute(
                            "ALTER TABLE cases ADD COLUMN {} {}".format(column, definition)
                        )
                connection.executescript(sql)
            else:
                connection.executescript(sql)
            connection.execute(
                "INSERT INTO schema_migrations(version,name,checksum,applied_at) VALUES(?,?,?,?)",
                (version, name, checksum, now_iso()),
            )
            connection.execute("PRAGMA user_version={}".format(version))

    def schema_versions(self) -> List[Dict[str, Any]]:
        return self.rows(
            "SELECT version,name,checksum,applied_at FROM schema_migrations ORDER BY version"
        )

    def get_sync_cursor(self, key: str) -> str:
        """Read an opaque provider cursor without interpreting it."""
        with self.connect() as connection:
            row = connection.execute(
                "SELECT value FROM sync_state WHERE key=?", (key,)
            ).fetchone()
            return str(row["value"]) if row else ""

    def set_sync_cursor(self, key: str, value: str) -> None:
        """Checkpoint a provider cursor after its page has been processed."""
        with self.connect(immediate=True) as connection:
            connection.execute(
                """INSERT INTO sync_state(key,value,updated_at) VALUES(?,?,?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at""",
                (key, value or "", now_iso()),
            )

    def clear_sync_cursor(self, key: str) -> None:
        with self.connect(immediate=True) as connection:
            connection.execute("DELETE FROM sync_state WHERE key=?", (key,))

    def start_mail_sync_run(
        self, run_id: str, company_id: str, provider: str, mailbox: str,
        folder: str, cursor_before: str,
    ) -> None:
        with self.connect(immediate=True) as connection:
            connection.execute(
                """INSERT INTO mail_sync_runs(
                run_id,company_id,provider,mailbox,folder,cursor_before,status,started_at)
                VALUES(?,?,?,?,?,?,'running',?)""",
                (run_id, company_id, provider, mailbox, folder, cursor_before, now_iso()),
            )

    def checkpoint_mail_sync_run(
        self, run_id: str, cursor_after: str, fetched_count: int,
        processed_count: int, removed_count: int, pages: int, reset_count: int = 0,
    ) -> None:
        with self.connect(immediate=True) as connection:
            connection.execute(
                """UPDATE mail_sync_runs SET cursor_after=?,fetched_count=?,
                processed_count=?,removed_count=?,pages=?,reset_count=? WHERE run_id=?""",
                (cursor_after, fetched_count, processed_count, removed_count, pages, reset_count, run_id),
            )

    def finish_mail_sync_run(
        self, run_id: str, status: str, cursor_after: str, fetched_count: int,
        processed_count: int, removed_count: int, pages: int, reset_count: int = 0,
        error: str = "",
    ) -> None:
        if status not in {"succeeded", "partial", "failed"}:
            raise ValueError("Unsupported mail sync run status")
        with self.connect(immediate=True) as connection:
            connection.execute(
                """UPDATE mail_sync_runs SET status=?,cursor_after=?,fetched_count=?,
                processed_count=?,removed_count=?,pages=?,reset_count=?,error=?,completed_at=?
                WHERE run_id=?""",
                (status, cursor_after, fetched_count, processed_count, removed_count,
                 pages, reset_count, error[:2000], now_iso(), run_id),
            )

    def record_mail_tombstones(
        self, company_id: str, provider: str, mailbox: str, folder: str,
        message_ids: Iterable[str], run_id: str,
    ) -> None:
        values = [
            (company_id, provider, mailbox, folder, str(message_id), run_id, now_iso())
            for message_id in message_ids if str(message_id)
        ]
        if not values:
            return
        with self.connect(immediate=True) as connection:
            connection.executemany(
                """INSERT INTO mail_message_tombstones(
                company_id,provider,mailbox,folder,provider_message_id,sync_run_id,removed_at)
                VALUES(?,?,?,?,?,?,?)
                ON CONFLICT(company_id,provider,mailbox,folder,provider_message_id)
                DO UPDATE SET sync_run_id=excluded.sync_run_id,removed_at=excluded.removed_at""",
                values,
            )

    def mail_sync_status(self, company_id: str) -> List[Dict[str, Any]]:
        prefix = "mail-sync:{}%".format(company_id)
        return self.rows(
            "SELECT key,value,updated_at FROM sync_state WHERE key LIKE ? ORDER BY key",
            (prefix,),
        )

    def record_audit(
        self,
        action: str,
        entity_type: str,
        entity_id: str,
        before: Dict[str, Any],
        after: Dict[str, Any],
        actor: str = "mailops",
        company_id: str = "gestion-velora",
    ) -> None:
        safe_before = sanitize_audit_payload(before)
        safe_after = sanitize_audit_payload(after)
        evidence = sensitive_fingerprint(json.dumps([safe_before, safe_after], sort_keys=True, default=str))
        with self.connect() as connection:
            connection.execute(
                "INSERT INTO audit_events(company_id,created_at,action,entity_type,entity_id,actor,before_json,after_json,evidence_hash) VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    company_id, now_iso(), action, entity_type, entity_id, actor,
                    json.dumps(safe_before, sort_keys=True, default=str),
                    json.dumps(safe_after, sort_keys=True, default=str), evidence,
                ),
            )

    def _effective_topic(
        self, connection: sqlite3.Connection, message: EmailMessage, classification: Classification
    ) -> Tuple[str, str]:
        """Topic and rule to persist, honouring an operator's semantic retag.

        Re-classification runs on every sync, so without this an operator's
        ``tagging-apply`` verdict was overwritten by the fallback rule within the
        next quarter hour while the case it also retagged kept the new topic —
        message and case silently disagreed. The override survives only while it
        is still the best answer: a changed body or a rule that now claims the
        message confidently retires it.
        """
        override = connection.execute(
            "SELECT topic,rule_id,body_hash FROM message_topic_overrides WHERE message_id=?",
            (message.id,),
        ).fetchone()
        if not override:
            return classification.topic.value, classification.rule_id
        stale = (
            override["body_hash"] != message.body_hash
            or classification.rule_id not in ASSIST_OVERRIDABLE_RULE_IDS
        )
        if stale:
            connection.execute(
                "DELETE FROM message_topic_overrides WHERE message_id=?", (message.id,)
            )
            return classification.topic.value, classification.rule_id
        return str(override["topic"]), str(override["rule_id"])

    def upsert_message(self, message: EmailMessage, classification: Classification) -> bool:
        workflow = sorted(x.value for x in classification.workflow)
        with self.connect(immediate=True) as connection:
            previous = connection.execute("SELECT * FROM messages WHERE id=?", (message.id,)).fetchone()
            topic, rule_id = self._effective_topic(connection, message, classification)
            audit_after = {
                "body_hash": message.body_hash,
                "topic": topic,
                "workflow": workflow,
                "categories": list(message.categories),
                "confidence": classification.confidence,
                "rule": rule_id,
                "task_key": classification.task_key,
                "web_link": message.web_link,
                "source_folder": message.source_folder,
                "is_read": bool(message.is_read),
                "language": classification.language.value,
                "recipients": sorted({
                    recipient.address for recipient in message.recipients if recipient.address
                }),
                "has_attachments": bool(message.has_attachments),
                "sender_name": str(message.sender.name or "")[:120],
            }
            audit_before = {}
            if previous:
                audit_before = {
                    "body_hash": str(previous["body_hash"]),
                    "topic": str(previous["topic"]),
                    "workflow": json.loads(previous["workflow_json"] or "[]"),
                    "categories": json.loads(previous["categories_json"] or "[]"),
                    "confidence": float(previous["confidence"]),
                    "rule": str(previous["rule_id"]),
                    "task_key": str(previous["task_key"]),
                    "web_link": str(previous["web_link"]),
                    "source_folder": str(previous["source_folder"]),
                    "is_read": bool(previous["is_read"]),
                    "language": str(previous["language"]),
                    "recipients": json.loads(previous["recipients_json"] or "[]"),
                    "has_attachments": bool(previous["has_attachments"]),
                    "sender_name": str(previous["sender_name"] or ""),
                }
            payload = (
                message.id, message.stable_identity, message.conversation_id, message.received_at.isoformat(),
                message.sender.address, message.subject, message.body_hash, topic,
                json.dumps(workflow), json.dumps(message.categories), classification.confidence,
                rule_id, classification.task_key, message.web_link, now_iso(), message.source_folder,
                int(message.is_read), 1,
                redact(message.body_preview[:2000]), classification.language.value,
                json.dumps(sorted({recipient.address for recipient in message.recipients if recipient.address})),
                int(message.has_attachments),
                redact(str(message.sender.name or "")[:120]),
            )
            connection.execute(
                """INSERT INTO messages(id,stable_identity,conversation_id,received_at,sender,subject,body_hash,topic,workflow_json,categories_json,confidence,rule_id,task_key,web_link,last_seen_at,source_folder,is_read,read_state_known,body_preview,language,recipients_json,has_attachments,sender_name)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET body_hash=excluded.body_hash,topic=excluded.topic,workflow_json=excluded.workflow_json,categories_json=excluded.categories_json,confidence=excluded.confidence,rule_id=excluded.rule_id,task_key=excluded.task_key,web_link=excluded.web_link,last_seen_at=excluded.last_seen_at,source_folder=excluded.source_folder,is_read=excluded.is_read,read_state_known=1,body_preview=excluded.body_preview,language=excluded.language,recipients_json=excluded.recipients_json,has_attachments=excluded.has_attachments,sender_name=CASE WHEN excluded.sender_name<>'' THEN excluded.sender_name ELSE messages.sender_name END""",
                payload,
            )
        if audit_before != audit_after:
            self.record_audit(
                "message.upsert", "message", message.id, audit_before, audit_after,
            )
        return previous is None or previous["body_hash"] != message.body_hash

    def task_link(self, dedupe_key: str) -> Optional[Dict[str, Any]]:
        with self.connect() as connection:
            row = connection.execute("SELECT * FROM task_links WHERE dedupe_key=?", (dedupe_key,)).fetchone()
            return dict(row) if row else None

    def related_messages(self, task_key: str) -> List[Dict[str, Any]]:
        return self.rows(
            "SELECT id,topic,workflow_json,categories_json FROM messages WHERE task_key=? ORDER BY received_at",
            (task_key,),
        )

    def upsert_task_link(self, candidate: TaskCandidate, bead_id: str) -> None:
        previous = self.task_link(candidate.dedupe_key) or {}
        with self.connect() as connection:
            connection.execute(
                """INSERT INTO task_links(dedupe_key,bead_id,source_message_id,status,due_at,updated_at) VALUES(?,?,?,?,?,?)
                ON CONFLICT(dedupe_key) DO UPDATE SET bead_id=excluded.bead_id,source_message_id=excluded.source_message_id,status=excluded.status,due_at=excluded.due_at,updated_at=excluded.updated_at""",
                (candidate.dedupe_key, bead_id, candidate.message_id, candidate.status, candidate.due_at.isoformat(), now_iso()),
            )
        self.record_audit("task.link", "task", candidate.dedupe_key, previous, {"bead_id": bead_id, "status": candidate.status})

    def update_task_status(self, bead_id: str, status: str) -> None:
        with self.connect() as connection:
            row = connection.execute("SELECT * FROM task_links WHERE bead_id=?", (bead_id,)).fetchone()
            if not row:
                return
            connection.execute(
                "UPDATE task_links SET status=?,updated_at=? WHERE bead_id=?",
                (status, now_iso(), bead_id),
            )
        self.record_audit("task.status", "task", bead_id, dict(row), {"status": status})

    def set_task_board_column(self, bead_id: str, board_column: str) -> None:
        allowed = {"triage", "today", "in_progress", "waiting", "done"}
        if board_column not in allowed:
            raise ValueError("Unsupported board column: {}".format(board_column))
        previous = self.rows("SELECT * FROM task_board_state WHERE bead_id=?", (bead_id,))
        with self.connect() as connection:
            connection.execute(
                """INSERT INTO task_board_state(bead_id,board_column,updated_at) VALUES(?,?,?)
                ON CONFLICT(bead_id) DO UPDATE SET board_column=excluded.board_column,updated_at=excluded.updated_at""",
                (bead_id, board_column, now_iso()),
            )
        self.record_audit(
            "task.board.move", "task", bead_id,
            {"board_column": previous[0]["board_column"] if previous else ""},
            {"board_column": board_column},
        )

    def seed_squad(self, squad: Dict[str, Any]) -> None:
        timestamp = now_iso()
        with self.connect() as connection:
            connection.execute(
                """INSERT INTO squads(squad_id,name,description,color,review_required,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?)
                ON CONFLICT(squad_id) DO UPDATE SET name=excluded.name,description=excluded.description,
                color=excluded.color,review_required=excluded.review_required,updated_at=excluded.updated_at""",
                (
                    squad["id"], squad["name"], squad["description"], squad["color"],
                    int(bool(squad.get("review_required", True))), timestamp, timestamp,
                ),
            )

    def recommend_case_assignment(
        self,
        case_key: str,
        owner: str,
        squad_id: str,
        confidence: float,
        reason: str,
    ) -> None:
        timestamp = now_iso()
        with self.connect() as connection:
            connection.execute(
                """INSERT INTO case_assignments(case_key,owner,squad_id,routing_status,routing_confidence,routing_reason,updated_at)
                VALUES(?,?,?,'recommended',?,?,?)
                ON CONFLICT(case_key) DO UPDATE SET
                owner=CASE WHEN case_assignments.routing_status='recommended' THEN excluded.owner ELSE case_assignments.owner END,
                squad_id=CASE WHEN case_assignments.routing_status='recommended' THEN excluded.squad_id ELSE case_assignments.squad_id END,
                routing_confidence=CASE WHEN case_assignments.routing_status='recommended' THEN excluded.routing_confidence ELSE case_assignments.routing_confidence END,
                routing_reason=CASE WHEN case_assignments.routing_status='recommended' THEN excluded.routing_reason ELSE case_assignments.routing_reason END,
                updated_at=CASE WHEN case_assignments.routing_status='recommended' THEN excluded.updated_at ELSE case_assignments.updated_at END""",
                (case_key, owner, squad_id, confidence, redact(reason), timestamp),
            )

    def update_case_assignment(
        self,
        case_key: str,
        owner: str,
        squad_id: str,
        approved: bool,
        watchers: Iterable[str],
        actor: str = "operator",
    ) -> None:
        previous = self.rows("SELECT * FROM case_assignments WHERE case_key=?", (case_key,))
        timestamp = now_iso()
        status = "approved" if approved else "recommended"
        clean_watchers = sorted({redact(value.strip()) for value in watchers if value.strip()})
        with self.connect() as connection:
            connection.execute(
                """INSERT INTO case_assignments(case_key,owner,squad_id,routing_status,routing_confidence,routing_reason,updated_at)
                VALUES(?,?,?,?,1.0,'Operator assignment',?)
                ON CONFLICT(case_key) DO UPDATE SET owner=excluded.owner,squad_id=excluded.squad_id,
                routing_status=excluded.routing_status,routing_confidence=excluded.routing_confidence,
                routing_reason=excluded.routing_reason,updated_at=excluded.updated_at""",
                (case_key, redact(owner.strip()) or "Arnaud Bellemare", squad_id, status, timestamp),
            )
            connection.execute("DELETE FROM case_watchers WHERE case_key=?", (case_key,))
            connection.executemany(
                "INSERT INTO case_watchers(case_key,watcher,created_at) VALUES(?,?,?)",
                [(case_key, watcher, timestamp) for watcher in clean_watchers],
            )
        before = previous[0] if previous else {}
        after = {"owner": owner, "squad_id": squad_id, "routing_status": status, "watchers": clean_watchers}
        self.record_audit("case.assignment.update", "case", case_key, before, after, actor=actor)
        self.record_case_activity(
            case_key, "assignment.updated", "Responsibility updated",
            "{} · {} · {}".format(owner or "Arnaud Bellemare", squad_id, status), actor,
            "assignment", "{}:{}".format(case_key, timestamp), metadata=after,
        )

    def record_case_activity(
        self,
        case_key: str,
        event_type: str,
        title: str,
        detail: str,
        actor: str,
        source_type: str,
        source_id: str,
        occurred_at: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> bool:
        with self.connect() as connection:
            cursor = connection.execute(
                """INSERT OR IGNORE INTO case_activity(
                case_key,occurred_at,event_type,title,detail,actor,source_type,source_id,metadata_json)
                VALUES(?,?,?,?,?,?,?,?,?)""",
                (
                    case_key, occurred_at or now_iso(), event_type, redact(title), redact(detail),
                    redact(actor), source_type, source_id,
                    # Callers pass raw request bodies here (the board edit drawer posts the
                    # whole change set), so the metadata needs the same redaction as the
                    # surrounding title/detail rather than being stored verbatim.
                    json.dumps(
                        sanitize_audit_payload(metadata or {}), sort_keys=True, default=str,
                    ),
                ),
            )
            return bool(cursor.rowcount)

    def seed_autopilot(self, definition: Dict[str, Any]) -> None:
        with self.connect() as connection:
            connection.execute(
                """INSERT INTO autopilots(autopilot_id,name,description,cadence,enabled,last_run_at,next_run_at,updated_at)
                VALUES(?,?,?,?,1,NULL,NULL,?)
                ON CONFLICT(autopilot_id) DO UPDATE SET name=excluded.name,description=excluded.description,
                cadence=excluded.cadence,updated_at=excluded.updated_at""",
                (definition["id"], definition["name"], definition["description"], definition["cadence"], now_iso()),
            )

    def upsert_autopilot_alert(
        self,
        autopilot_id: str,
        case_key: str,
        dedupe_key: str,
        severity: str,
        title: str,
        detail: str,
    ) -> Tuple[int, bool]:
        timestamp = now_iso()
        with self.connect() as connection:
            connection.execute(
                """INSERT INTO autopilot_alerts(autopilot_id,case_key,dedupe_key,severity,title,detail,status,created_at,updated_at)
                VALUES(?,?,?,?,?,?,'open',?,?)
                ON CONFLICT(autopilot_id,dedupe_key) DO UPDATE SET case_key=excluded.case_key,severity=excluded.severity,title=excluded.title,detail=excluded.detail,updated_at=excluded.updated_at""",
                (autopilot_id, case_key, dedupe_key, severity, redact(title), redact(detail), timestamp, timestamp),
            )
            row = connection.execute(
                "SELECT id,created_at FROM autopilot_alerts WHERE autopilot_id=? AND dedupe_key=?",
                (autopilot_id, dedupe_key),
            ).fetchone()
            alert_id = int(row["id"])
            created = row["created_at"] == timestamp
        if created and case_key:
            self.record_case_activity(
                case_key, "autopilot.alert", title, detail, "MailOps Autopilot",
                "autopilot_alert", str(alert_id), occurred_at=timestamp,
                metadata={"autopilot_id": autopilot_id, "severity": severity},
            )
        return alert_id, created

    def record_autopilot_run(
        self,
        autopilot_id: str,
        started_at: str,
        status: str,
        matches: int,
        created_alerts: int,
        detail: str,
        next_run_at: str,
    ) -> None:
        completed = now_iso()
        with self.connect() as connection:
            connection.execute(
                """INSERT INTO autopilot_runs(autopilot_id,started_at,completed_at,status,matches,created_alerts,detail)
                VALUES(?,?,?,?,?,?,?)""",
                (autopilot_id, started_at, completed, status, matches, created_alerts, redact(detail)),
            )
            connection.execute(
                "UPDATE autopilots SET last_run_at=?,next_run_at=?,updated_at=? WHERE autopilot_id=?",
                (completed, next_run_at, completed, autopilot_id),
            )

    def resolve_autopilot_alert(self, alert_id: int, status: str = "resolved") -> None:
        if status not in ("resolved", "dismissed", "open"):
            raise ValueError("Unsupported alert status")
        previous = self.rows("SELECT * FROM autopilot_alerts WHERE id=?", (alert_id,))
        if not previous:
            raise ValueError("Unknown autopilot alert: {}".format(alert_id))
        with self.connect() as connection:
            connection.execute(
                "UPDATE autopilot_alerts SET status=?,updated_at=? WHERE id=?",
                (status, now_iso(), alert_id),
            )
        self.record_audit(
            "autopilot.alert.status", "autopilot_alert", str(alert_id),
            {"status": previous[0]["status"]}, {"status": status}, actor="operator",
        )

    def claim_due_followups(self, now: datetime, cooldown_hours: int = 24) -> List[Dict[str, Any]]:
        cutoff = (now - timedelta(hours=cooldown_hours)).isoformat()
        with self.connect(immediate=True) as connection:
            # This is a claim, so the read and the mark must be one atomic unit.
            # Without it two overlapping runs (the docs note the dashboard and the
            # scheduled sync can overlap) both see the same rows and remind twice.
            rows = connection.execute(
                """SELECT dedupe_key,bead_id,source_message_id,due_at,status,last_reminded_at
                FROM task_links
                WHERE status!='closed' AND due_at<=? AND (last_reminded_at IS NULL OR last_reminded_at<=?)
                ORDER BY due_at""",
                (now.isoformat(), cutoff),
            ).fetchall()
            ids = [row["dedupe_key"] for row in rows]
            if ids:
                placeholders = ",".join("?" for _ in ids)
                connection.execute(
                    "UPDATE task_links SET last_reminded_at=?,updated_at=? WHERE dedupe_key IN ({})".format(placeholders),
                    (now.isoformat(), now_iso(), *ids),
                )
        result = [dict(row) for row in rows]
        for item in result:
            self.record_audit("followup.claim", "task", item["bead_id"], item, {"last_reminded_at": now.isoformat()})
        return result

    def upsert_invoice(self, event: InvoiceEvent) -> InvoiceState:
        ignored = False
        previous: Dict[str, Any] = {}
        with self.connect(immediate=True) as connection:
            connection.execute(
                """INSERT INTO invoice_source_events(invoice_key,message_id,invoice_number,customer,amount,observed_state,occurred_at,recorded_at)
                VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(invoice_key,message_id) DO NOTHING""",
                (event.key, event.message_id, event.invoice_number, event.customer,
                 str(event.amount) if event.amount is not None else None, event.state.value,
                 event.occurred_at.isoformat(), now_iso()),
            )
            row = connection.execute("SELECT * FROM invoices WHERE invoice_key=?", (event.key,)).fetchone()
            previous = dict(row) if row else {}
            state = event.state
            if row and event.occurred_at.isoformat() < row["occurred_at"]:
                state = InvoiceState(row["state"])
                ignored = True
            elif row and row["amount"] and event.amount is not None and amounts_differ(row["amount"], event.amount):
                state = InvoiceState.NEEDS_REVIEW
            elif row and row["customer"] and event.customer and row["customer"].lower() != event.customer.lower():
                state = InvoiceState.NEEDS_REVIEW
            if not ignored:
                connection.execute(
                    """INSERT INTO invoices(invoice_key,invoice_number,customer,amount,state,source_message_id,occurred_at,updated_at) VALUES(?,?,?,?,?,?,?,?)
                    ON CONFLICT(invoice_key) DO UPDATE SET customer=excluded.customer,amount=COALESCE(excluded.amount,invoices.amount),state=excluded.state,source_message_id=excluded.source_message_id,occurred_at=excluded.occurred_at,updated_at=excluded.updated_at""",
                    (event.key, event.invoice_number, event.customer, str(event.amount) if event.amount is not None else None, state.value, event.message_id, event.occurred_at.isoformat(), now_iso()),
                )
        if ignored:
            self.record_audit(
                "invoice.older_event_ignored", "invoice", event.key, previous,
                {"incoming_state": event.state.value, "occurred_at": event.occurred_at.isoformat()},
            )
        else:
            self.record_audit("invoice.transition", "invoice", event.key, previous, {"state": state.value, "message_id": event.message_id})
        return state

    def propose_folder(self, message_id: str, destination: str, reason: str) -> None:
        with self.connect() as connection:
            connection.execute(
                "INSERT OR REPLACE INTO folder_proposals(message_id,destination,reason,created_at,approved) VALUES(?,?,?,?,0)",
                (message_id, destination, reason, now_iso()),
            )
        self.record_audit("folder.propose", "message", message_id, {}, {"destination": destination, "reason": reason})

    def add_template_edit(self, template_id: str, signature: str, summary: str, prohibited: bool) -> None:
        with self.connect() as connection:
            connection.execute(
                "INSERT INTO template_edits(template_id,edit_signature,summary,prohibited,created_at) VALUES(?,?,?,?,?)",
                (template_id, signature, summary, int(prohibited), now_iso()),
            )

    def upsert_relationship(
        self,
        email: str,
        display_name: str,
        relationship_type: str,
        preferred_language: str,
        direction: str,
        message_id: str,
    ) -> None:
        timestamp = now_iso()
        inbound = 1 if direction == "inbound" else 0
        outbound = 1 if direction == "outbound" else 0
        organization = email.rsplit("@", 1)[-1] if "@" in email else ""
        with self.connect() as connection:
            inserted = connection.execute(
                "INSERT OR IGNORE INTO relationship_messages(email,message_id,direction) VALUES(?,?,?)",
                (email.lower(), message_id, direction),
            ).rowcount
            inbound_delta = inbound if inserted else 0
            outbound_delta = outbound if inserted else 0
            connection.execute(
                """INSERT INTO relationships(
                email,display_name,relationship_type,organization,preferred_language,
                communication_notes,responsibilities,agreements,special_conditions,
                inbound_count,outbound_count,first_seen_at,last_seen_at,updated_at)
                VALUES(?,?,?,?,?,'','','','',?,?,?,?,?)
                ON CONFLICT(email) DO UPDATE SET
                display_name=CASE WHEN excluded.display_name!='' THEN excluded.display_name ELSE relationships.display_name END,
                relationship_type=CASE WHEN relationships.relationship_type='unknown' THEN excluded.relationship_type ELSE relationships.relationship_type END,
                preferred_language=CASE WHEN excluded.preferred_language!='' THEN excluded.preferred_language ELSE relationships.preferred_language END,
                inbound_count=relationships.inbound_count+excluded.inbound_count,
                outbound_count=relationships.outbound_count+excluded.outbound_count,
                last_seen_at=excluded.last_seen_at,updated_at=excluded.updated_at""",
                (
                    email.lower(), display_name, relationship_type, organization, preferred_language,
                    inbound_delta, outbound_delta, timestamp, timestamp, timestamp,
                ),
            )

    def upsert_entity(self, key: str, entity_type: str, display_name: str, message_id: str) -> None:
        timestamp = now_iso()
        with self.connect() as connection:
            connection.execute(
                """INSERT INTO business_entities(entity_key,entity_type,display_name,aliases_json,metadata_json,first_seen_at,last_seen_at,updated_at)
                VALUES(?,?,?,'[]','{}',?,?,?)
                ON CONFLICT(entity_key) DO UPDATE SET last_seen_at=excluded.last_seen_at,updated_at=excluded.updated_at""",
                (key, entity_type, display_name, timestamp, timestamp, timestamp),
            )
            connection.execute(
                "INSERT OR IGNORE INTO message_entities(message_id,entity_key) VALUES(?,?)",
                (message_id, key),
            )

    def case_for_conversation(self, conversation_id: str) -> Optional[Dict[str, Any]]:
        if not conversation_id:
            return None
        with self.connect() as connection:
            row = connection.execute(
                "SELECT * FROM cases WHERE conversation_id=? ORDER BY updated_at DESC LIMIT 1",
                (conversation_id,),
            ).fetchone()
            return dict(row) if row else None

    def upsert_case(
        self,
        case_key: str,
        conversation_id: str,
        title: str,
        topic: str,
        request_type: str,
        status: str,
        deadline: Optional[str],
        message_id: str,
        confidence: float,
        direction: str,
        participant: str,
        occurred_at: Optional[str] = None,
        reply_state: str = "no_reply_needed",
        reply_state_reason: str = "",
        response_expected: bool = False,
        expected_response: str = "",
        reply_due_at: str = "",
        follow_up_at: str = "",
    ) -> None:
        timestamp = now_iso()
        event_at = occurred_at or timestamp
        waiting_for = participant if reply_state == "waiting_external" else ""
        answered = "Outbound response recorded" if direction == "outbound" else ""
        last_inbound_at = event_at if direction == "inbound" else ""
        last_outbound_at = event_at if direction == "outbound" else ""
        with self.connect() as connection:
            connection.execute(
                """INSERT INTO cases(
                case_key,conversation_id,title,topic,request_type,status,owner,deadline,
                original_message_id,last_message_id,answered_summary,waiting_for,resolution_evidence,
                confidence,created_at,updated_at,reply_state,reply_state_reason,reply_state_at,
                reply_state_message_id,response_expected,expected_response,reply_due_at,follow_up_at,
                last_inbound_at,last_outbound_at)
                VALUES(?,?,?,?,?,?,'Gestion Velora',?,?,?,?,?,'',?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(case_key) DO UPDATE SET
                title=excluded.title,topic=excluded.topic,request_type=excluded.request_type,
                status=CASE
                    WHEN cases.status='done' THEN cases.status
                    WHEN excluded.reply_state_at<cases.reply_state_at THEN cases.status
                    WHEN excluded.status='reference' AND cases.status!='reference' THEN cases.status
                    ELSE excluded.status
                END,
                deadline=CASE WHEN excluded.reply_state_at>=cases.reply_state_at
                    THEN COALESCE(excluded.deadline,cases.deadline) ELSE cases.deadline END,
                last_message_id=CASE WHEN excluded.reply_state_at>=cases.reply_state_at
                    THEN excluded.last_message_id ELSE cases.last_message_id END,
                answered_summary=CASE WHEN excluded.answered_summary!='' THEN excluded.answered_summary ELSE cases.answered_summary END,
                waiting_for=CASE WHEN excluded.reply_state_at>=cases.reply_state_at
                    THEN excluded.waiting_for ELSE cases.waiting_for END,
                confidence=CASE WHEN excluded.reply_state_at>=cases.reply_state_at
                    THEN excluded.confidence ELSE cases.confidence END,
                reply_state=CASE WHEN excluded.reply_state_at>=cases.reply_state_at
                    THEN excluded.reply_state ELSE cases.reply_state END,
                reply_state_reason=CASE WHEN excluded.reply_state_at>=cases.reply_state_at
                    THEN excluded.reply_state_reason ELSE cases.reply_state_reason END,
                reply_state_at=MAX(cases.reply_state_at,excluded.reply_state_at),
                reply_state_message_id=CASE WHEN excluded.reply_state_at>=cases.reply_state_at
                    THEN excluded.reply_state_message_id ELSE cases.reply_state_message_id END,
                response_expected=CASE WHEN excluded.reply_state_at>=cases.reply_state_at
                    THEN excluded.response_expected ELSE cases.response_expected END,
                expected_response=CASE WHEN excluded.reply_state_at>=cases.reply_state_at
                    THEN excluded.expected_response ELSE cases.expected_response END,
                reply_due_at=CASE WHEN excluded.reply_state_at>=cases.reply_state_at
                    THEN excluded.reply_due_at ELSE cases.reply_due_at END,
                follow_up_at=CASE WHEN excluded.reply_state_at>=cases.reply_state_at
                    THEN excluded.follow_up_at ELSE cases.follow_up_at END,
                last_inbound_at=MAX(cases.last_inbound_at,excluded.last_inbound_at),
                last_outbound_at=MAX(cases.last_outbound_at,excluded.last_outbound_at),
                updated_at=excluded.updated_at""",
                (
                    case_key, conversation_id, redact(title), topic, request_type, status,
                    deadline, message_id, message_id, answered, waiting_for, confidence, timestamp, timestamp,
                    reply_state, redact(reply_state_reason), event_at, message_id,
                    int(response_expected), redact(expected_response), reply_due_at, follow_up_at,
                    last_inbound_at, last_outbound_at,
                ),
            )
            connection.execute(
                "INSERT OR IGNORE INTO case_messages(case_key,message_id,direction,occurred_at) VALUES(?,?,?,?)",
                (case_key, message_id, direction, event_at),
            )
            if participant:
                connection.execute(
                    "INSERT OR IGNORE INTO case_participants(case_key,email,role) VALUES(?,?,?)",
                    (case_key, participant.lower(), "external"),
                )

    def seed_playbook(self, playbook: Dict[str, Any]) -> None:
        with self.connect() as connection:
            connection.execute(
                """INSERT INTO playbooks(playbook_id,name,request_type,required_facts_json,next_action,template_id,sla_hours,escalation,approved,version,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(playbook_id) DO UPDATE SET
                name=excluded.name,request_type=excluded.request_type,required_facts_json=excluded.required_facts_json,
                next_action=excluded.next_action,template_id=excluded.template_id,sla_hours=excluded.sla_hours,
                escalation=excluded.escalation""",
                (
                    playbook["id"], playbook["name"], playbook["request_type"],
                    json.dumps(playbook.get("required_facts", [])), playbook["next_action"],
                    playbook["template_id"], int(playbook["sla_hours"]), playbook["escalation"],
                    int(bool(playbook.get("approved", False))), int(playbook.get("version", 1)), now_iso(),
                ),
            )

    def approve_playbook(self, playbook_id: str, approved: bool) -> None:
        previous = self.rows("SELECT * FROM playbooks WHERE playbook_id=?", (playbook_id,))
        if not previous:
            raise ValueError("Unknown playbook: {}".format(playbook_id))
        with self.connect() as connection:
            connection.execute(
                "UPDATE playbooks SET approved=?,version=version+1,updated_at=? WHERE playbook_id=?",
                (int(approved), now_iso(), playbook_id),
            )
        self.record_audit(
            "playbook.approval", "playbook", playbook_id,
            {"approved": bool(previous[0]["approved"])}, {"approved": approved},
        )

    def update_relationship(self, email: str, changes: Dict[str, str]) -> None:
        allowed = {
            "relationship_type", "preferred_language", "communication_notes", "responsibilities",
            "agreements", "special_conditions", "display_name", "organization",
        }
        values = {key: redact(value) for key, value in changes.items() if key in allowed and value is not None}
        if not values:
            raise ValueError("No supported relationship fields supplied")
        previous = self.rows("SELECT * FROM relationships WHERE email=?", (email.lower(),))
        if not previous:
            raise ValueError("Unknown relationship: {}".format(email))
        assignments = ",".join("{}=?".format(key) for key in values)
        with self.connect() as connection:
            connection.execute(
                "UPDATE relationships SET {},updated_at=? WHERE email=?".format(assignments),
                (*values.values(), now_iso(), email.lower()),
            )
        self.record_audit("relationship.update", "relationship", email.lower(), previous[0], values)

    def record_feedback(
        self,
        message_id: str,
        case_key: str,
        feedback_type: str,
        proposed: Dict[str, Any],
        corrected: Dict[str, Any],
        approved: bool,
        notes: str = "",
    ) -> int:
        with self.connect() as connection:
            cursor = connection.execute(
                """INSERT INTO feedback(message_id,case_key,feedback_type,proposed_json,corrected_json,approved,notes,created_at)
                VALUES(?,?,?,?,?,?,?,?)""",
                (
                    message_id, case_key, feedback_type, json.dumps(proposed, sort_keys=True),
                    json.dumps(corrected, sort_keys=True), int(approved), redact(notes), now_iso(),
                ),
            )
            feedback_id = int(cursor.lastrowid)
        self.record_audit(
            "learning.feedback", "feedback", str(feedback_id), proposed,
            {"corrected": corrected, "approved": approved, "type": feedback_type},
        )
        return feedback_id

    def record_recommendation(
        self,
        message_id: str,
        case_key: str,
        playbook_id: str,
        reply: str,
        evidence: List[Dict[str, Any]],
        missing_facts: List[str],
        approval_reasons: List[str],
        confidence: float,
    ) -> int:
        with self.connect() as connection:
            cursor = connection.execute(
                """INSERT INTO recommendations(message_id,case_key,playbook_id,proposed_reply,evidence_json,missing_facts_json,approval_reasons_json,confidence,created_at)
                VALUES(?,?,?,?,?,?,?,?,?)
                ON CONFLICT(message_id) DO UPDATE SET
                case_key=excluded.case_key,proposed_reply=excluded.proposed_reply,evidence_json=excluded.evidence_json,
                missing_facts_json=excluded.missing_facts_json,approval_reasons_json=excluded.approval_reasons_json,
                confidence=excluded.confidence,created_at=excluded.created_at""",
                (
                    message_id, case_key, playbook_id, redact(reply), json.dumps(evidence),
                    json.dumps(missing_facts), json.dumps(approval_reasons), confidence, now_iso(),
                ),
            )
            if cursor.lastrowid:
                return int(cursor.lastrowid)
            row = connection.execute(
                "SELECT id FROM recommendations WHERE message_id=?",
                (message_id,),
            ).fetchone()
            return int(row["id"])

    def search_correspondence(
        self,
        query: str = "",
        sender: str = "",
        topic: str = "",
        exclude_message_id: str = "",
        limit: int = 5,
    ) -> List[Dict[str, Any]]:
        clauses = ["id!=?"]
        parameters: List[Any] = [exclude_message_id]
        if sender:
            clauses.append("sender=?")
            parameters.append(sender.lower())
        if topic:
            clauses.append("topic=?")
            parameters.append(topic)
        if query:
            terms = [term for term in query.lower().split() if len(term) >= 4][:5]
            if terms:
                term_clauses = []
                for term in terms:
                    term_clauses.append("(LOWER(subject) LIKE ? OR LOWER(body_preview) LIKE ?)")
                    parameters.extend(["%{}%".format(term), "%{}%".format(term)])
                clauses.append("(" + " OR ".join(term_clauses) + ")")
        parameters.append(limit)
        return self.rows(
            """SELECT id,subject,sender,topic,received_at,source_folder,web_link,body_preview,language
            FROM messages WHERE {} ORDER BY
            CASE WHEN source_folder='sentitems' THEN 0 ELSE 1 END,received_at DESC LIMIT ?""".format(" AND ".join(clauses)),
            parameters,
        )

    def template_recommendations(self, minimum: int = 3) -> List[Dict[str, Any]]:
        with self.connect() as connection:
            rows = connection.execute(
                """SELECT template_id,edit_signature,MIN(summary) AS summary,COUNT(*) AS examples
                FROM template_edits WHERE prohibited=0 GROUP BY template_id,edit_signature HAVING COUNT(*)>=?""",
                (minimum,),
            ).fetchall()
            return [dict(row) for row in rows]

    def rows(self, query: str, parameters: Iterable[Any] = ()) -> List[Dict[str, Any]]:
        with self.connect() as connection:
            return [dict(row) for row in connection.execute(query, tuple(parameters)).fetchall()]
