"""Database seeding management.

Trust boundary: seed files are trusted operator/developer input. SQL and Python
seeds execute with database privileges and must not come from untrusted users.
"""

from __future__ import annotations

from quadkit.sql.seeds.factory import Factory

__all__ = [
    "Factory",
]
