"""The audit trail and the dashboard's read model, over the SQLite state file (read-only)."""

from shipyard.audit.reader import AuditReader, connect_readonly

__all__ = ["AuditReader", "connect_readonly"]
