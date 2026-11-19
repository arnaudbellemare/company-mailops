from tests.test_mailops import KanbanDashboardTests

class DispatchBoardTest(KanbanDashboardTests):
    def test_board_flags_latest_inbound_and_clears_on_close(self):
        service, _ = self._service()
        with self.state.connect() as db:
            db.execute("UPDATE messages SET body_preview='Active leak and flooding' WHERE id='fx-tenant-onboarding'")
        card = service.board()['cards'][0]
        self.assertTrue(card['dispatch_signal'])
        self.assertNotEqual(card['priority'], 0)
        service.beads.values[0]['status'] = 'closed'
        self.assertFalse(service.board()['cards'][0]['dispatch_signal'])
