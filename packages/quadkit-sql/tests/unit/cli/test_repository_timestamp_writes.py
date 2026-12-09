"""Generated SQL repositories must bind timestamps and honor failed writes."""

from contextlib import asynccontextmanager
from datetime import date, datetime, time
import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from quadkit.sql.cli.generators.database_repository import DatabaseRepositoryGenerator


def _repository(tmp_path: Path, *, fields: str = "title:str"):
    DatabaseRepositoryGenerator(tmp_path).generate("post", fields_str=fields)
    path = tmp_path / "post_repository.py"
    spec = importlib.util.spec_from_file_location(
        "test_generated_post_repository", path
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.PostRepository


class _Provider:
    def __init__(self):
        self.execute_insert = AsyncMock(return_value=SimpleNamespace(success=True))
        self.execute_update = AsyncMock(return_value=SimpleNamespace(success=True))
        self.rolled_back = False

    @asynccontextmanager
    async def transaction(self):
        try:
            yield
        except BaseException:
            self.rolled_back = True
            raise


@pytest.mark.asyncio
async def test_generated_repository_binds_native_timestamps(tmp_path):
    provider = _Provider()
    provider.database_type = "postgres"
    repo = _repository(tmp_path)(provider)
    repo._inner.find_by_id = AsyncMock(return_value=SimpleNamespace(id="id", title="x"))
    result = await repo.create({"id": "id", "title": "x"})
    assert result.is_ok()
    row = provider.execute_insert.await_args.args[1]
    assert isinstance(row["created_at"], datetime)
    assert row["created_at"].tzinfo is not None
    assert row["created_at"] == row["updated_at"]
    result = await repo.update("id", {"title": "new"})
    assert result.is_ok()
    assert isinstance(
        provider.execute_update.await_args.args[1]["updated_at"], datetime
    )


@pytest.mark.asyncio
async def test_failed_insert_never_claims_success_or_fetches(tmp_path):
    provider = _Provider()
    provider.execute_insert.return_value = SimpleNamespace(
        success=False, error_message="secret"
    )
    repo = _repository(tmp_path)(provider)
    repo._inner.find_by_id = AsyncMock()
    with pytest.raises(RuntimeError, match="Database insert failed for posts") as error:
        await repo.create({"title": "x"})
    assert "secret" not in str(error.value)
    repo._inner.find_by_id.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_update_raises_inside_transaction(tmp_path):
    provider = _Provider()
    provider.execute_update.return_value = SimpleNamespace(
        success=False, error_message="secret"
    )
    repo = _repository(tmp_path)(provider)
    repo._inner.find_by_id = AsyncMock(
        return_value=SimpleNamespace(id="id", title="old")
    )
    with pytest.raises(RuntimeError, match="Database update failed for posts") as error:
        await repo.update("id", {"title": "new"})
    assert provider.rolled_back
    assert "secret" not in str(error.value)
    assert repo._inner.find_by_id.await_count == 1


@pytest.mark.asyncio
async def test_generated_sqlite_repository_preserves_legacy_timestamp_format(tmp_path):
    provider = _Provider()
    provider.database_type = "sqlite"
    repo = _repository(tmp_path)(provider)
    repo._inner.find_by_id = AsyncMock(return_value=SimpleNamespace(id="id", title="x"))
    await repo.create({"id": "id", "title": "x"})
    row = provider.execute_insert.await_args.args[1]
    assert isinstance(row["created_at"], str)
    assert datetime.fromisoformat(row["created_at"]).tzinfo is not None
    await repo.update("id", {"title": "new"})
    assert isinstance(provider.execute_update.await_args.args[1]["updated_at"], str)


@pytest.mark.asyncio
@pytest.mark.parametrize("dialect", ["postgres", "sqlite"])
async def test_temporal_json_values_are_decoded_only_for_postgres(tmp_path, dialect):
    provider = _Provider()
    provider.database_type = dialect
    repo = _repository(tmp_path, fields="day:date,scheduled:datetime,moment:time")(
        provider
    )
    repo._inner.find_by_id = AsyncMock(return_value=SimpleNamespace(id="id"))
    values = {
        "day": "2025-03-04",
        "scheduled": "2025-03-04T05:06:00Z",
        "moment": "05:06:07",
    }
    await repo.create({"id": "id", **values})
    row = provider.execute_insert.await_args.args[1]
    await repo.update("id", values)
    updated = provider.execute_update.await_args.args[1]
    for output in (row, updated):
        if dialect == "postgres":
            assert output["day"] == date(2025, 3, 4)
            assert output["scheduled"] == datetime.fromisoformat(values["scheduled"])
            assert output["moment"] == time(5, 6, 7)
        else:
            assert {key: output[key] for key in values} == values
    assert values["scheduled"] == "2025-03-04T05:06:00Z"
