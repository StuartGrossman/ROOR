"""Read-only explanations of the existing paper entry gates."""


def reference_missing_sessions(reference, calendar, day):
    history = reference.get('history', [])
    if not history:
        return []
    latest = history[-1]['day']
    return sorted(d for d in calendar if latest < d < day)


def entry_blockers(config, reference, actual, calendar, day, *,
                   market_open, prepared_day, connected, foreign, uncertain):
    reasons = []
    if not config.get('enabled'):
        reasons.append('entries_disabled')
    if not reference.get('history'):
        reasons.append('reference_seed_missing')
    if reference.get('incomplete_day'):
        reasons.append('reference_incomplete')
    if reference_missing_sessions(reference, calendar, day):
        reasons.append('reference_missing_sessions')
    if any(p.get('lifecycle_review') for p in actual.get('plans', {}).values()):
        reasons.append('broker_disposition')
    if foreign:
        reasons.append('account_reconciliation')
    if uncertain:
        reasons.append('broker_order_uncertain')
    if market_open:
        if not connected:
            reasons.append('opra_disconnected')
        if prepared_day != day:
            reasons.append('session_not_prepared')
    return reasons
