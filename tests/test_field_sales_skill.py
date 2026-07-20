import json
import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skills" / "company-field-sales"


class FieldSalesSkillTests(unittest.TestCase):
    def test_skill_metadata_and_references_are_portable(self):
        text = (SKILL / "SKILL.md").read_text()
        self.assertTrue(text.startswith("---\nname: company-field-sales\n"))
        self.assertIn("Codex or Claude", text)
        self.assertIn("sales_write_propose", text)
        self.assertNotIn("TODO", text)
        self.assertNotIn("/Users/", text)
        links = re.findall(r"\]\((references/[^)]+)\)", text)
        self.assertGreaterEqual(len(links), 4)
        for link in links:
            self.assertTrue((SKILL / link).is_file(), link)

    def test_twenty_bilingual_commands_have_stable_unique_intents(self):
        value = json.loads((SKILL / "references" / "command-vocabulary.json").read_text())
        commands = value["commands"]
        self.assertEqual(value["version"], 1)
        self.assertEqual(len(commands), 20)
        self.assertEqual(len({item["id"] for item in commands}), 20)
        self.assertEqual(len({item["intent"] for item in commands}), 20)
        for item in commands:
            self.assertTrue(item["en"].strip())
            self.assertTrue(item["fr"].strip())
            self.assertIsInstance(item["protected"], bool)

    def test_consequential_intents_are_protected(self):
        commands = {
            item["id"]: item
            for item in json.loads(
                (SKILL / "references" / "command-vocabulary.json").read_text()
            )["commands"]
        }
        for name in (
            "capture_lead", "create_deal", "record_call", "record_visit",
            "schedule_callback", "schedule_appointment", "advance_deal",
            "send_followup", "prepare_quote", "share_proposal", "mark_won", "sync_crm",
        ):
            self.assertTrue(commands[name]["protected"], name)
        for name in (
            "review_today", "client_brief", "review_pipeline", "search_correspondence",
            "review_waiting", "review_approvals", "draft_followup",
        ):
            self.assertFalse(commands[name]["protected"], name)

    def test_openai_metadata_invokes_the_exact_skill(self):
        text = (SKILL / "agents" / "openai.yaml").read_text()
        self.assertIn('display_name: "Company Field Sales"', text)
        self.assertIn("$company-field-sales", text)


if __name__ == "__main__":
    unittest.main()
