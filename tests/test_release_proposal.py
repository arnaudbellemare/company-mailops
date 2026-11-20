import importlib.util
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('release_proposal', ROOT / 'scripts/prepare-release.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)

class ProposalTest(unittest.TestCase):
    def test_tampering_is_detected_and_secrets_are_not_included(self):
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / 'release'
            proposal = module.prepare(destination)
            self.assertEqual(module.verify(destination)['digest_sha256'], proposal['digest_sha256'])
            self.assertNotIn('config/crm-integrations.json', proposal['files'])
            (destination / 'payload/config/inbox-rules.json').write_text('{}')
            with self.assertRaisesRegex(ValueError, 'changed'):
                module.verify(destination)

    def test_rehearsal_runs_the_verified_payload(self):
        spec = importlib.util.spec_from_file_location('release_rehearsal', ROOT / 'scripts/rehearse-release.py')
        rehearsal = importlib.util.module_from_spec(spec); spec.loader.exec_module(rehearsal)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); proposal = root / 'release'; target = root / 'target'
            expected = module.prepare(proposal)['digest_sha256']
            target.mkdir(); (target / '.mailops-rehearsal').touch()
            result = rehearsal.rehearse(target, release=proposal)
            self.assertEqual(result['release_digest'], expected)
            self.assertEqual((target / 'config/inbox-rules.json').read_bytes(), (proposal / 'payload/config/inbox-rules.json').read_bytes())
            (proposal / 'payload/config/inbox-rules.json').write_text('{}')
            with self.assertRaisesRegex(ValueError, 'changed'):
                rehearsal.rehearse(target, release=proposal)

    def test_refuses_to_replace_existing_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(ValueError, 'already exists'):
                module.prepare(Path(directory))

if __name__ == '__main__': unittest.main()
