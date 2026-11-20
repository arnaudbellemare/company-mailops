import argparse
import contextlib
import io
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from velora_mailops.cli import command_mail_sync
from velora_mailops.sales_mcp import SalesMCPServer


class MailSyncContractTest(unittest.TestCase):
    def test_exit_status_matches_full_partial_and_failed_results(self):
        args = argparse.Namespace(maintenance_bindings='', create_tasks=False, company='fixture',
                                  mailbox='fixture@example.test', folders=['inbox'], limit=10,
                                  full=False, max_pages=1)
        engine = SimpleNamespace(state=object())
        for status, expected in [('succeeded', 0), ('partial', 1), ('failed', 1)]:
            with self.subTest(status=status), patch('velora_mailops.cli.make_engine', return_value=engine), \
                 patch('velora_mailops.cli.MailSyncService') as service:
                service.return_value.sync.return_value = {'status': status}
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    self.assertEqual(command_mail_sync(args), expected)
                self.assertEqual(json.loads(output.getvalue())['status'], status)

    def test_mcp_preserves_partial_result_and_marks_it_as_error(self):
        server = SalesMCPServer.__new__(SalesMCPServer)
        for status in ('succeeded', 'partial', 'failed'):
            with self.subTest(status=status):
                server.mail_sync = SimpleNamespace(engine=object(), sync=lambda **kwargs: {'status': status})
                response = server.call_tool('mail_sync_run', {})
                self.assertEqual(response['structuredContent']['status'], status)
                self.assertEqual(response['isError'], status != 'succeeded')


if __name__ == '__main__': unittest.main()
