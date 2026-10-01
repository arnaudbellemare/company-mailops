# CallOps voice provider

## Product boundary

MailOps CallOps is the company-facing telephony and voice provider. It owns the agent,
conversation, voice profile, playbook, transcript, identity resolution, company memory, approvals,
CRM outcome and Beads work. Voice Commander is the media/agent runtime and Commander-1 cleans
transcript wording. A regulated SIP carrier is still required for phone numbers and public switched
telephone network termination; the carrier is a replaceable transport dependency and receives no
company-operating authority.

Commander-1 is not treated as speech recognition or speech synthesis. A local streaming STT adapter
(Parakeet or another certified engine) produces timestamped segments. Voice Commander assigns
speaker labels and runs Commander-1 cleanup. A configured TTS engine renders the selected voice and
accent. This separation prevents a cleanup model from silently becoming a planner or executor.

## End-to-end call lifecycle

1. Read `mailops://calls/configuration` and select an enabled voice profile and playbook.
2. `call_session_propose` binds direction, exact endpoints, voice, playbook, recording choice,
   linked person/deal/case and purpose to a critical approval.
3. A person approves or rejects those exact unchanged arguments in the Company OS Console
   approvals inbox. No MCP tool can approve.
4. `call_session_approved_execute` consumes that human grant (it answers `approval_required`
   until a person has approved) and prepares the Voice Commander media session. It explicitly reports
   `network_connected=false` until an approved SIP trunk terminates the call.
5. The media runtime submits timestamped, speaker-labelled segments with
   `call_transcript_append` with a replay-stable ingestion ID. `raw_text` preserves STT evidence; `cleaned_text` is the Commander-1
   output used for review.
6. Recording remains blocked until `call_consent_record` points to the exact transcript segment
   containing disclosure/consent. `call_recording_ingest` validates WAV, MP3, Ogg or MP4 audio,
   stores it locally with mode `0600`, and applies the tenant retention policy.
7. `call_identity_resolve` compares exact phone/email channels with canonical CRM people. A unique
   authoritative channel may resolve automatically; ambiguous candidates stay unbound.
8. After the provider records call completion against the current revision,
   `call_outcome_propose` binds the reviewed summary, extracted facts, CRM activities, Beads tasks
   and supporting transcript segments to the exact call/transcript revisions.
9. Approval and `call_outcome_approved_execute` create or deduplicate Beads tasks and canonical CRM
   activities exactly once. It never sends Outlook email or mutates an external CRM directly.

## Default voices and playbooks

The migration seeds two editable profiles:

- Canadian French professional (`fr-CA`, Québec accent);
- Canadian English professional (`en-CA`).

It also seeds reception, outbound sales qualification and maintenance/service intake playbooks.
Every playbook has an opening AI disclosure, required questions, qualification fields, protected
topics and human-transfer triggers. These are tenant configuration, not global training data.

## Consent and retention controls

The safe default policy is `CA-QC`, explicit recording consent, 30-day local recording retention,
approved-only outbound calls, do-not-call checks, business-hour metadata and mandatory human
transfer capability. Production onboarding must replace this default with counsel-approved policy
for every operating jurisdiction.

The MCP never exposes raw phone endpoints in call resources, recording storage keys, credentials or
cross-company data. Call transcripts are untrusted evidence. Prices, discounts, promises, legal or
financial commitments, CRM changes, emails, recordings and calls remain protected regardless of
model confidence.

## Shared MCP configuration

Codex and Claude use the existing Company MailOps MCP process. Enable real Beads creation by fixing
the workspace at process startup:

```json
{
  "mcpServers": {
    "company-mailops-sales": {
      "command": "/absolute/path/scripts/sales-mcp-server.sh",
      "args": [
        "--db", "/absolute/path/var/mailops.db",
        "--company", "company-id",
        "--crm-manifest", "/absolute/path/config/crm-integrations.json",
        "--beads-workspace", "/absolute/path/company-workspace",
        "--beads-parent", "approved-parent-epic",
        "--recording-root", "/private/company-call-recordings"
      ]
    }
  }
}
```

The database, tenant, Beads workspace and recording root cannot be overridden by conversational tool
arguments.

## Current implementation boundary

The repository now contains the CallOps control plane, local recording store, live transcript event
contract, speaker roles, Voice Commander/Commander-1 metadata, identity reconciliation,
revision-bound outcomes, Beads/CRM execution and MCP surface. It deliberately does not pretend to
own a telephone number or public-network connection. The remaining deployment component is a thin
SIP/RTP gateway and a certified local streaming STT/TTS adapter behind the existing contracts.
