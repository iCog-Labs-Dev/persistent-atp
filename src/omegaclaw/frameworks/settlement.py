"""Public receipt identifiers shared by the receiver and isolated agent bundle.

Keep this module dependency free: importing a task coordinator must not load
the receiver's private receipt validation, journal or commit gate.
"""

REJECTION_CODE = 'RESEARCH_RESPONSE_REJECTED'
PUBLIC_FORMAT = 'persistent-atp-local-settlement-v1'

SETTLEMENT_CODES = {REJECTION_CODE, 'RESEARCH_STALE_AUTHORITY'}
