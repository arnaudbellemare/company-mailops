"""Gestion Velora's approval-first mail operations runtime."""

from .models import Classification, EmailMessage, InvoiceState, Topic, WorkflowState
from .sales import SalesRecordService

__all__ = [
    "Classification",
    "EmailMessage",
    "InvoiceState",
    "SalesRecordService",
    "Topic",
    "WorkflowState",
]

__version__ = "0.1.0"
