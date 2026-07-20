import tempfile
import unittest
from pathlib import Path

from velora_mailops.database import StateStore
from velora_mailops.schema_migrate import migrate


class SchemaMigrationCommandTests(unittest.TestCase):
    def test_online_backup_and_migration_are_verified(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "mailops.db"
            backup = Path(directory) / "mailops.backup.db"
            StateStore(str(database))
            result = migrate(str(database), str(backup))
            self.assertEqual(result["integrity"], "ok")
            self.assertEqual(result["schema_versions"][-1]["version"], 6)
            self.assertTrue(backup.is_file())
            self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
            self.assertEqual(StateStore(str(backup)).schema_versions()[-1]["version"], 6)

    def test_existing_backup_is_never_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "mailops.db"
            backup = Path(directory) / "existing.db"
            StateStore(str(database))
            backup.write_text("preserve")
            with self.assertRaises(ValueError):
                migrate(str(database), str(backup))
            self.assertEqual(backup.read_text(), "preserve")


if __name__ == "__main__":
    unittest.main()
