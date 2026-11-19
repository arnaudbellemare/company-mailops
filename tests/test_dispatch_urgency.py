import unittest
from tests import test_maintenance_dispatch
from tests import test_mailops


class DispatchUrgencyRegression(unittest.TestCase):
    def test_safety_classification_alone_is_not_an_emergency(self):
        fixture = test_maintenance_dispatch.MaintenanceDispatchTest(methodName='test_urgent_signal_needs_escalation_not_auto_dispatch')
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        with fixture.store.connect() as db:
            db.execute("UPDATE cases SET request_type='safety' WHERE case_key='case-1'")
            db.execute("UPDATE messages SET subject='Invoice follow-up', body_preview='Please confirm the invoice status.' WHERE id='m1'")
        self.assertNotEqual(fixture.dispatch.review('case-1')['recommendation']['action'], 'escalate')

    def test_board_does_not_flag_safety_category_without_incident(self):
        fixture = test_mailops.KanbanDashboardTests(methodName='test_board_joins_beads_email_case_and_recommendation_context')
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        service, _ = fixture._service()
        with fixture.state.connect() as db:
            db.execute("UPDATE cases SET request_type='safety'")
            db.execute("UPDATE messages SET subject='Invoice follow-up', body_preview='Please confirm the invoice status.'")
        self.assertFalse(service.board()['cards'][0]['dispatch_signal'])

    def test_clear_emergency_signals_prompt_review(self):
        fixture = test_maintenance_dispatch.MaintenanceDispatchTest(methodName='test_urgent_signal_needs_escalation_not_auto_dispatch')
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        for text in ('Active leak and flooding', 'Active water leak', 'No heat', 'Odeur de gaz', 'Fumée', 'Pas de chauffage'):
            with self.subTest(text=text):
                with fixture.store.connect() as db:
                    db.execute('UPDATE messages SET subject=?,body_preview=? WHERE id=?', ('Maintenance', text, 'm1'))
                self.assertEqual(fixture.dispatch.review('case-1')['recommendation']['action'], 'escalate')
