"""Migration introspector for checking status and history."""

from __future__ import annotations

import asyncio
from typing import Any

from quadkit.logging import get_logger
from quadkit.sql.migrations.types import MigrationInfo, MigrationStatus

try:
    from alembic.script import ScriptDirectory

    ALEMBIC_AVAILABLE = True
except ImportError:
    ALEMBIC_AVAILABLE = False

logger = get_logger(__name__)


class SchemaIntrospector:
    """Introspector for Alembic migration status and history."""

    def __init__(self, config: Any, connection_string: str) -> None:
        self.config = config
        self.connection_string = connection_string

    async def get_status(self) -> MigrationStatus:
        """Get current migration status."""
        script = ScriptDirectory.from_config(self.config)
        head_rev = script.get_current_head()

        def _inspect_db() -> dict[str, Any]:
            try:
                from sqlalchemy import (
                    create_engine,
                    text,
                )
                from sqlalchemy.exc import SQLAlchemyError

                engine = create_engine(self.connection_string)
                with engine.connect() as conn:
                    result = conn.execute(
                        text("SELECT version_num FROM alembic_version LIMIT 1"),
                    )
                    row = result.fetchone()
                    current = row[0] if row else None
            except (OSError, RuntimeError, SQLAlchemyError) as exc:
                # If table doesn't exist, or any DB error, treat as not yet migrated.
                return {"current_revision": None, "error": str(exc)}
            else:
                return {"current_revision": current}

        loop = asyncio.get_event_loop()
        result = await loop.run_in_executor(None, _inspect_db)

        current_revision = result.get("current_revision")
        is_up_to_date = bool(
            current_revision and head_rev and current_revision == head_rev,
        )

        pending_migrations: list[str] = []
        if head_rev and not current_revision:
            # No ``alembic_version`` row: the database has never been stamped,
            # so *every* revision on disk is pending. Reporting an empty set
            # here (the previous behaviour) made a completely unmigrated
            # database look fully migrated — the migration-status widget and
            # any deploy gate reading this status both said "0 pending".
            def _all_pending() -> list[str]:
                try:
                    # ``walk_revisions`` yields head → base; report base → head.
                    return [
                        rev.revision for rev in reversed(list(script.walk_revisions()))
                    ]
                except (AttributeError, TypeError, ValueError, KeyError):
                    return []

            pending_migrations = await loop.run_in_executor(None, _all_pending)
        elif current_revision and head_rev and current_revision != head_rev:

            def _pending() -> list[str]:
                try:
                    # ``iterate_revisions(upper, lower)``: alembic's arguments
                    # are head-first. Passing the current revision as *upper*
                    # raised ``RangeNotAncestorError`` — an error this handler
                    # did not catch — so asking for the status of a partially
                    # migrated database blew up instead of listing what was
                    # left to apply.
                    revisions = list(
                        script.iterate_revisions(head_rev, current_revision),
                    )
                    return [
                        rev.revision
                        for rev in revisions
                        if rev.revision != current_revision
                    ]
                except Exception:  # noqa: BLE001 — status reporting never raises
                    return []

            pending_migrations = await loop.run_in_executor(None, _pending)

        pending_infos = [
            MigrationInfo(
                revision=rev,
                version=rev,
                description="",
                depends_on=None,
                branch_labels=None,
            )
            for rev in pending_migrations
        ]

        return MigrationStatus(
            current_revision=current_revision,
            head_revision=head_rev,
            is_up_to_date=is_up_to_date,
            pending_migrations=pending_infos,
        )

    async def get_history(self, limit: int | None = None) -> list[MigrationInfo]:
        """Get migration history."""
        script = ScriptDirectory.from_config(self.config)

        def _get_history() -> list[MigrationInfo]:
            revisions = list(script.walk_revisions())
            if limit:
                revisions = revisions[:limit]

            return [
                MigrationInfo(
                    revision=rev.revision,
                    version=rev.revision,
                    description=rev.doc,
                    depends_on=(
                        rev.down_revision
                        if isinstance(rev.down_revision, str)
                        else (rev.down_revision[0] if rev.down_revision else None)
                    ),
                    branch_labels=list(rev.branch_labels)
                    if rev.branch_labels
                    else None,
                )
                for rev in revisions
            ]

        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(None, _get_history)

    async def get_branches(self) -> list[dict[str, Any]]:
        """Get migration branches."""
        script = ScriptDirectory.from_config(self.config)

        def _get_branches() -> list[dict[str, Any]]:
            return [
                {
                    "revision": rev.revision,
                    "branch_labels": list(rev.branch_labels),
                    "description": rev.doc,
                    "depends_on": rev.down_revision,
                }
                for rev in script.walk_revisions()
                if rev.branch_labels
            ]

        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(None, _get_branches)

    async def validate_migrations(self) -> dict[str, Any]:
        """Validate migration integrity."""
        script = ScriptDirectory.from_config(self.config)

        def _validate() -> dict[str, Any]:
            issues: list[str] = []
            try:
                for rev in script.walk_revisions():
                    down_rev = (
                        rev.down_revision
                        if isinstance(rev.down_revision, str)
                        else (rev.down_revision[0] if rev.down_revision else None)
                    )
                    if down_rev and not script.get_revision(down_rev):
                        issues.append(
                            f"Missing dependency: {rev.down_revision} for {rev.revision}"
                        )

                visited: set[str] = set()
                for rev in script.walk_revisions():
                    if rev.revision in visited:
                        continue
                    current = rev
                    path: list[str] = []
                    while current:
                        if current.revision in path:
                            issues.append(
                                f"Circular dependency detected: {' -> '.join([*path, current.revision])}",
                            )
                            break
                        path.append(current.revision)
                        down_rev = (
                            current.down_revision
                            if isinstance(current.down_revision, str)
                            else (
                                current.down_revision[0]
                                if current.down_revision
                                else None
                            )
                        )
                        if down_rev:
                            current = script.get_revision(down_rev)
                        else:
                            break
                return {"valid": len(issues) == 0, "issues": issues}
            except (AttributeError, TypeError, ValueError, KeyError) as e:
                return {"valid": False, "issues": [f"Validation error: {e!s}"]}

        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(None, _validate)

    async def get_pending_operations(
        self,
        target_revision: str = "head",
    ) -> list[dict[str, Any]]:
        """Get list of pending operations."""
        status = await self.get_status()
        if status.current_revision == target_revision:
            return []

        script = ScriptDirectory.from_config(self.config)

        def _get_operations() -> list[dict[str, Any]]:
            operations: list[dict[str, Any]] = []
            if status.current_revision and target_revision != status.current_revision:
                revisions = list(
                    script.iterate_revisions(status.current_revision, target_revision),
                )
                operations.extend(
                    {
                        "revision": rev.revision,
                        "description": rev.doc,
                        "operation": "upgrade"
                        if rev.revision != status.current_revision
                        else "current",
                    }
                    for rev in revisions
                )
            return operations

        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(None, _get_operations)
