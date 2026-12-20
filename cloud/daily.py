"""Stable daily request and startup-retry identities shared with Apps Script."""

from hashlib import sha256
from uuid import UUID


def daily_ids(day):
    def job_id(seed):
        return UUID(hex=sha256(seed.encode()).hexdigest()[:32])

    # The Apps Script uses the same seeds and formats the first 128 hash bits as a UUID.
    primary = job_id(f'daily-collection:{day.isoformat()}')
    retry = job_id(f'startup-retry:{primary}')
    return str(primary), str(retry)
