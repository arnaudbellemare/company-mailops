import tempfile
import unittest
from pathlib import Path

from tests.company_os_fake import FakeCompanyOS
from velora_mailops.beads import MemoryTaskStore
from velora_mailops.callops import CallOpsService
from velora_mailops.company_os_approvals import CompanyOSApprovalPending
from velora_mailops.database import StateStore
from velora_mailops.sales import SalesDealInput, SalesPersonInput, SalesRecordService, SalesStageInput
from velora_mailops.sales_mcp import SalesMCPServer


class CallOpsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.state = StateStore(str(self.root / "mailops.db"))
        self.tasks = MemoryTaskStore()
        self.calls = CallOpsService(
            self.state, task_store=self.tasks, recording_root=str(self.root / "recordings"),
        )
        self.company_os = FakeCompanyOS().install(self)
        self.sales = SalesRecordService(self.state)
        self.sales.create_pipeline(
            "Sales", [SalesStageInput("New", "new", 0, 0.1)], pipeline_id="sales",
        )
        self.sales.create_person(SalesPersonInput("Jean Tremblay", person_id="jean"))
        self.sales.add_person_channel(
            "jean", "phone", "+15145550123", primary=True, consent_status="granted",
        )
        self.sales.create_deal(SalesDealInput(
            "Roof project", "sales", "new", deal_id="roof", person_id="jean",
        ))

    def tearDown(self):
        self.temp.cleanup()

    def proposed_session(self, recording=True):
        return self.calls.propose_session({
            "operation_id": "call-jean-1", "direction": "outbound",
            "from": "+15145550000", "to": "+15145550123",
            "playbook_id": "sales-qualification-outbound",
            "voice_profile_id": "voice-fr-ca-professional",
            "recording": recording, "person_id": "jean", "deal_id": "roof",
            "reason": "Operator requested the exact reviewed prospecting call.",
            "evidence": [{"type": "crm_person", "id": "jean"}],
        })

    def approve_session(self, recording=True):
        proposal = self.proposed_session(recording)
        self.company_os.approve_local(self.state, proposal["approval_id"])
        result = self.calls.execute_session(proposal["approval_id"])
        self.assertFalse(result["network_connected"])
        return proposal

    def transcript(self, call_id):
        return self.calls.append_transcript(call_id, "batch-consent-1", [
            {
                "speaker_label": "Agent", "speaker_role": "agent", "start_ms": 0,
                "end_ms": 1200, "raw_text": "Cet appel peut être enregistré.",
                "cleaned_text": "Cet appel peut être enregistré.", "language": "fr-CA",
            },
            {
                "speaker_label": "Jean", "speaker_role": "customer", "start_ms": 1200,
                "end_ms": 1700, "raw_text": "Oui, je consens.",
                "cleaned_text": "Oui, je consens.", "language": "fr-CA",
            },
        ])

    def test_call_requires_exact_approval_and_never_claims_pstn_connection(self):
        proposal = self.proposed_session(recording=False)
        self.assertEqual(proposal["status"], "pending")
        with self.assertRaises(CompanyOSApprovalPending):
            self.calls.execute_session(proposal["approval_id"])
        self.assertEqual(self.calls._session(proposal["call_id"])["status"], "proposed")
        # A person approving a different number does not authorise this call.
        changed = dict(proposal["arguments"])
        changed["to"] = "+15145559999"
        self.company_os.approve_action("call.session.start", changed)
        with self.assertRaises(CompanyOSApprovalPending):
            self.calls.execute_session(proposal["approval_id"])
        self.assertEqual(self.calls._session(proposal["call_id"])["status"], "proposed")
        with self.assertRaisesRegex(ValueError, "do-not-call check"):
            self.calls.propose_session({
                "operation_id": "unknown-prospect-call", "direction": "outbound",
                "from": "+15145550000", "to": "+15145550999",
                "playbook_id": "sales-qualification-outbound",
                "voice_profile_id": "voice-fr-ca-professional", "recording": False,
                "reason": "Unverified prospect", "evidence": [],
            })

    def test_live_speaker_segments_consent_recording_and_retention_are_local(self):
        proposal = self.approve_session(recording=True)
        transcript = self.transcript(proposal["call_id"])
        replay = self.calls.append_transcript(proposal["call_id"], "batch-consent-1", [
            {
                "speaker_label": "Agent", "speaker_role": "agent", "start_ms": 0,
                "end_ms": 1200, "raw_text": "Cet appel peut être enregistré.",
                "cleaned_text": "Cet appel peut être enregistré.", "language": "fr-CA",
            },
            {
                "speaker_label": "Jean", "speaker_role": "customer", "start_ms": 1200,
                "end_ms": 1700, "raw_text": "Oui, je consens.",
                "cleaned_text": "Oui, je consens.", "language": "fr-CA",
            },
        ])
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["segment_ids"], transcript["segment_ids"])
        with self.assertRaisesRegex(ValueError, "explicit recorded consent"):
            self.calls.ingest_recording(proposal["call_id"], b"RIFF0000WAVE", "audio/wav")
        consent = self.calls.record_consent(
            proposal["call_id"], "granted", "spoken", transcript["segment_ids"][1], "Jean",
        )
        self.assertEqual(consent["recording_state"], "consented")
        wav = b"RIFF" + (36).to_bytes(4, "little") + b"WAVEfmt " + b"0" * 28
        recording = self.calls.ingest_recording(proposal["call_id"], wav, "audio/wav", 1700)
        self.assertTrue(recording["local_only"])
        path = next((self.root / "recordings").iterdir())
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        context = self.calls.context(proposal["call_id"])
        self.assertNotIn("storage_key", context["recordings"][0])
        self.assertEqual([segment["speaker_role"] for segment in context["transcript"]["segments"]], ["agent", "customer"])

    def test_reviewed_call_outcome_creates_deduplicated_bead_and_crm_activity(self):
        proposal = self.approve_session(recording=False)
        transcript = self.transcript(proposal["call_id"])
        current = self.calls.context(proposal["call_id"])
        completed = self.calls.complete_session(proposal["call_id"], current["call"]["revision"])
        outcome = self.calls.propose_outcome({
            "operation_id": "call-jean-outcome-1", "call_id": proposal["call_id"],
            "call_revision": completed["call"]["revision"],
            "transcript_revision": transcript["transcript_revision"],
            "summary": "Jean wants a site visit for the roof project.",
            "person_id": "jean", "deal_id": "roof",
            "extracted": {"next_action": "site_visit"},
            "tasks": [{
                "key": "site-visit", "title": "Schedule Jean’s roof site visit",
                "due_at": "2026-07-20T14:00:00Z", "priority": 1,
            }],
            "crm_operations": [{
                "operation": "activity.create", "input": {
                    "activity_type": "call_followup", "subject": "Schedule roof site visit",
                    "person_id": "jean", "deal_id": "roof", "due_at": "2026-07-20T14:00:00Z",
                },
            }],
            "evidence_segment_ids": transcript["segment_ids"],
            "reason": "Commit only the reviewed post-call work.",
        })
        self.assertEqual(len(self.tasks.tasks), 0)
        with self.assertRaises(CompanyOSApprovalPending):
            self.calls.execute_outcome(outcome["approval_id"])
        self.assertEqual(len(self.tasks.tasks), 0, "no bead before a human grant")
        self.company_os.approve_local(self.state, outcome["approval_id"])
        first = self.calls.execute_outcome(outcome["approval_id"])
        second = self.calls.execute_outcome(outcome["approval_id"])
        self.assertFalse(first["replayed"])
        self.assertTrue(second["replayed"])
        self.assertEqual(len(self.tasks.tasks), 1)
        self.assertEqual(first["crm_activities"][0]["bead_id"], first["beads"][0]["bead_id"])
        self.assertFalse(first["outlook_writes"])
        identity = self.calls.resolve_identities(proposal["call_id"])
        customer = next(item for item in identity["participants"] if item["participant_id"] == "participant-caller")
        self.assertTrue(customer["auto_resolved"])
        self.assertEqual(customer["candidates"][0]["person_id"], "jean")

    def test_shared_mcp_exposes_call_resources_and_protected_tools(self):
        server = SalesMCPServer(
            self.state, crm_manifest=str(self.root / "crm.json"), task_store=self.tasks,
            recording_root=str(self.root / "recordings"),
        )
        names = {tool["name"] for tool in server.tools()}
        self.assertIn("call_session_propose", names)
        self.assertIn("call_recording_ingest", names)
        self.assertIn("call_outcome_approved_execute", names)
        resources = {item["uri"] for item in server.resources()}
        self.assertIn("mailops://calls/configuration", resources)
        capabilities = server.call_tool("call_capabilities_get", {})["structuredContent"]
        self.assertEqual(capabilities["transcript_cleanup"], "commander-1")
        self.assertFalse(capabilities["automatic_outbound_calls"])


if __name__ == "__main__":
    unittest.main()
