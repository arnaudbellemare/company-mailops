import sqlite3
import tempfile
import unittest
from pathlib import Path
from velora_mailops.database import StateStore

class ExternalSchemaHistoryTests(unittest.TestCase):
    def test_known_external_history_survives_reopen(self):
        with tempfile.TemporaryDirectory() as directory:
            db = str(Path(directory) / 'test.db'); state = StateStore(db)
            with state.connect(immediate=True) as connection:
                connection.execute('INSERT INTO schema_migrations(version,name,checksum,applied_at) VALUES(?,?,?,?)', (16,'company-os-approval-mirror','bc2972499203c8ac059545d158b51d5eaf1a1cad0d9f81a5c1f4f37f810b2841','test'))
                connection.execute('INSERT INTO schema_migrations(version,name,checksum,applied_at) VALUES(?,?,?,?)', (17,'company-os-record-outbox','e8b56752095e14c5281b16cb8ea9c4b769c3ad94e021acd7e6a5eecb71f277f4','test'))
            reopened = StateStore(db)
            self.assertEqual([row['version'] for row in reopened.rows('select version from schema_migrations where version>=16 order by version')], [16,17,18,19,20])

    def test_unknown_external_history_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            db = str(Path(directory) / 'test.db'); state = StateStore(db)
            with state.connect(immediate=True) as connection:
                connection.execute('INSERT INTO schema_migrations(version,name,checksum,applied_at) VALUES(16,?,?,?)', ('other', 'bad', 'test'))
            with self.assertRaisesRegex(RuntimeError, 'External schema migration 16'):
                StateStore(db)

if __name__ == '__main__': unittest.main()
