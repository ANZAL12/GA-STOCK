from datetime import date, datetime, timezone
from typing import Optional


def resolve_offline_timestamps(
    created_at: Optional[datetime],
    transaction_date: date,
    fields_set: set[str],
    date_field: str = "transaction_date",
) -> tuple[Optional[datetime], date]:
    """
    Normalize an optional client-supplied offline `created_at` timestamp (UTC-aware)
    and derive `transaction_date` in local server time when `date_field` was omitted.
    """
    if created_at is None:
        return None, transaction_date

    resolved_ts = (
        created_at.astimezone(timezone.utc)
        if created_at.tzinfo is not None
        else created_at.replace(tzinfo=timezone.utc)
    )
    resolved_date = (
        transaction_date
        if date_field in fields_set
        else resolved_ts.astimezone().date()
    )
    return resolved_ts, resolved_date
