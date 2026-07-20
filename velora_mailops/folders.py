from datetime import datetime, timedelta, timezone
from typing import List

from .database import StateStore
from .models import Classification, EmailMessage, Topic, WorkflowState


class FolderPlanner:
    def __init__(self, state: StateStore) -> None:
        self.state = state

    def propose(self, message: EmailMessage, classification: Classification, now: datetime = None) -> List[str]:
        now = now or datetime.now(timezone.utc)
        if WorkflowState.DONE not in classification.workflow:
            return []
        if WorkflowState.ACTION_NEEDED in classification.workflow or WorkflowState.WAITING in classification.workflow:
            return []
        if message.received_at > now - timedelta(days=14):
            return []
        destination = ""
        if classification.topic == Topic.REPORTS:
            destination = "Reference/Reports"
        elif classification.topic == Topic.SOCIAL:
            destination = "Reference/Social"
        else:
            destination = "Archive/Closed"
        self.state.propose_folder(message.id, destination, "Verified Done and older than 14 days")
        return [destination]

