"""Experimental Redis queue with atomic, time-limited delivery claims.

This is a separate namespace and opt-in class; it does not migrate the legacy
RedisTaskQueue. Recovery is at least once, not exactly once: handlers can run
more than once when a lease expires. Redis persistence and an appropriate lease
duration are operator responsibilities.
"""

from __future__ import annotations

import asyncio
import math
import re
from typing import TYPE_CHECKING, Any
import uuid

from quadkit.contracts.infra.tasks import TaskQueueProtocol
from quadkit.contracts.infra.tasks.exceptions import TaskQueueError
from quadkit.result import Err, Ok, Result
from quadkit.serialization import dumps_str, loads
from quadkit.tasks.constants import (
    DEFAULT_MAX_PAYLOAD_BYTES,
    DEFAULT_REDIS_LEASE_SECONDS,
)
from quadkit.tasks.exceptions import (
    DuplicateTaskError,
    TaskError,
    TaskValidationError,
)
from quadkit.tasks.hooks import TaskEnqueuedHook
from quadkit.tasks.models.job import JobProtocol
from quadkit.tasks.payload import validate_payload_size

if TYPE_CHECKING:
    from quadkit.contracts.core import HookRegistryProtocol

try:
    import redis.asyncio as redis
except ImportError:
    redis = None  # type: ignore[assignment]

# All scripts use Redis server time. KEYS: ready, delayed, payloads, priorities,
# leases, tokens, sequence. Each queue uses one Redis hash tag for these keys.
_ENQUEUE = """
if redis.call('HEXISTS', KEYS[3], ARGV[1]) == 1 then return 0 end
if tonumber(redis.call('GET', KEYS[7]) or '0') >= 999999999999 then
  return redis.error_reply('queue sequence exhausted')
end
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local seq = redis.call('INCR', KEYS[7])
redis.call('HSET', KEYS[3], ARGV[1], ARGV[2])
redis.call('HSET', KEYS[4], ARGV[1], ARGV[3])
if tonumber(ARGV[4]) > now then
  redis.call('ZADD', KEYS[2], ARGV[4], ARGV[1])
else
  redis.call('ZADD', KEYS[1], -tonumber(ARGV[3]) * 1000000000000 + seq, ARGV[1])
end
return 1
"""

_CLAIM = """
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local function make_ready(id)
  local priority = redis.call('HGET', KEYS[4], id)
  if priority and redis.call('HEXISTS', KEYS[3], id) == 1 then
    local seq = redis.call('INCR', KEYS[7])
    redis.call('ZADD', KEYS[1], -tonumber(priority) * 1000000000000 + seq, id)
  end
end
local expired = redis.call('ZRANGEBYSCORE', KEYS[5], '-inf', now, 'LIMIT', 0, 100)
local due = redis.call('ZRANGEBYSCORE', KEYS[2], '-inf', now, 'LIMIT', 0, 100)
if tonumber(redis.call('GET', KEYS[7]) or '0') + #expired + #due >= 1000000000000 then
  return redis.error_reply('queue sequence exhausted')
end
for _, id in ipairs(expired) do
  redis.call('ZREM', KEYS[5], id)
  redis.call('HDEL', KEYS[6], id)
  make_ready(id)
end
for _, id in ipairs(due) do
  redis.call('ZREM', KEYS[2], id)
  make_ready(id)
end
local own = {}
for i = 3, #ARGV do own[ARGV[i]] = true end
local offset = 0
while true do
  local candidates = redis.call('ZRANGE', KEYS[1], offset, offset + 99)
  if #candidates == 0 then return nil end
  for _, id in ipairs(candidates) do
    if not own[id] then
      local payload = redis.call('HGET', KEYS[3], id)
      if payload then
        redis.call('ZREM', KEYS[1], id)
        redis.call('HSET', KEYS[6], id, ARGV[1])
        redis.call('ZADD', KEYS[5], now + tonumber(ARGV[2]), id)
        return {id, payload}
      end
      return redis.error_reply('queue state is inconsistent')
    end
  end
  offset = offset + #candidates
end
"""

_SETTLE = """
if redis.call('HGET', KEYS[6], ARGV[1]) ~= ARGV[2] then return 0 end
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local expiry = redis.call('ZSCORE', KEYS[5], ARGV[1])
if not expiry or tonumber(expiry) <= now then return 0 end
local priority = nil
if ARGV[3] == 'requeue' then
  priority = redis.call('HGET', KEYS[4], ARGV[1])
  if not priority or redis.call('HEXISTS', KEYS[3], ARGV[1]) == 0 then
    return redis.error_reply('queue state is inconsistent')
  end
  if tonumber(redis.call('GET', KEYS[7]) or '0') >= 999999999999 then
    return redis.error_reply('queue sequence exhausted')
  end
end
redis.call('HDEL', KEYS[6], ARGV[1])
redis.call('ZREM', KEYS[5], ARGV[1])
if ARGV[3] == 'requeue' then
  local seq = redis.call('INCR', KEYS[7])
  redis.call('ZADD', KEYS[1], -tonumber(priority) * 1000000000000 + seq, ARGV[1])
else
  redis.call('HDEL', KEYS[3], ARGV[1])
  redis.call('HDEL', KEYS[4], ARGV[1])
end
return 1
"""

_DELETE = """
local existed = redis.call('HDEL', KEYS[3], ARGV[1])
redis.call('HDEL', KEYS[4], ARGV[1])
redis.call('HDEL', KEYS[6], ARGV[1])
redis.call('ZREM', KEYS[1], ARGV[1])
redis.call('ZREM', KEYS[2], ARGV[1])
redis.call('ZREM', KEYS[5], ARGV[1])
return existed
"""


class RedisLeasedTaskQueue(TaskQueueProtocol):
    """Opt-in Redis queue with atomic claims, expiring leases and fenced settlement.

    Use one instance per event loop. It can be shared by workers on that loop.
    Only the claiming instance may settle a delivery. Expired jobs are recovered
    when another dequeue is attempted, and may execute concurrently with a slow
    original handler. This class does not renew leases or provide durable results
    or a durable dead-letter queue. It requires Redis with EVAL and redis-py.
    """

    # Class-level default so an instance created without ``__init__`` still
    # carries a bound (same pattern as the other backends).
    max_payload_bytes: int = DEFAULT_MAX_PAYLOAD_BYTES

    def __init__(
        self,
        redis_url: str = "redis://localhost:6379/0",
        queue_name: str = "tasks",
        *,
        lease_seconds: float = DEFAULT_REDIS_LEASE_SECONDS,
        max_payload_bytes: int = DEFAULT_MAX_PAYLOAD_BYTES,
    ) -> None:
        if redis is None:
            raise ImportError(
                "Install quadkit-tasks[redis] to use RedisLeasedTaskQueue"
            )
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", queue_name):
            raise ValueError(
                "queue_name must contain only letters, numbers, '.', '_' or '-'"
            )
        if not math.isfinite(lease_seconds) or not 0.05 <= lease_seconds <= 86400:
            raise ValueError("lease_seconds must be between 0.05 and 86400")
        self.queue_name = queue_name
        self.lease_ms = int(lease_seconds * 1000)
        self.max_payload_bytes = max_payload_bytes
        self._redis: Any = redis.from_url(redis_url)
        prefix = f"qk:tasks:leased:{{{queue_name}}}"
        self._keys = tuple(
            f"{prefix}:{suffix}"
            for suffix in (
                "ready",
                "delayed",
                "payloads",
                "priorities",
                "leases",
                "tokens",
                "seq",
            )
        )
        self._claims: dict[str, str] = {}
        self._lock = asyncio.Lock()
        self._hooks: HookRegistryProtocol | None = None

    def set_hook_registry(self, hooks: HookRegistryProtocol | None) -> None:
        """Attach an optional task hook registry."""
        self._hooks = hooks

    async def _eval(self, script: str, *args: Any) -> Any:
        return await self._redis.eval(script, len(self._keys), *self._keys, *args)

    async def enqueue(self, task: JobProtocol) -> Result[str, TaskQueueError]:
        """Atomically add a unique job, preserving priority and scheduled time."""
        if not isinstance(task.id, str) or not task.id:
            raise ValueError("job id must be a nonempty string")
        if (
            isinstance(task.priority, bool)
            or not isinstance(task.priority, int)
            or not -255 <= task.priority <= 255
        ):
            raise ValueError("job priority must be an integer between -255 and 255")
        scheduled = task.scheduled_at or 0
        if (
            not isinstance(scheduled, (int, float))
            or not math.isfinite(scheduled)
            or scheduled < 0
            or scheduled > 253402300799
        ):
            raise ValueError("scheduled_at must be a nonnegative finite timestamp")
        try:
            validate_payload_size(task, self.max_payload_bytes)
        except TaskValidationError as error:
            return Err(error)
        added = await self._eval(
            _ENQUEUE,
            task.id,
            dumps_str(task.to_dict()),
            task.priority,
            int(scheduled * 1000),
        )
        if not added:
            return Err(
                DuplicateTaskError("A job with this ID is already queued or leased")
            )
        if self._hooks is not None:
            await self._hooks.call_action(
                "task.queued",
                payload=TaskEnqueuedHook(
                    task_name=task.name, queue_name=self.queue_name
                ),
            )
        return Ok(task.id)

    async def dequeue(self) -> JobProtocol | None:
        """Atomically claim a ready job and lazily recover expired claims."""
        async with self._lock:
            token = uuid.uuid4().hex
            item = await self._eval(_CLAIM, token, self.lease_ms, *self._claims)
            if not item:
                return None
            job_id = item[0].decode() if isinstance(item[0], bytes) else item[0]
            # If decoding fails, leave the server lease to expire rather than
            # reserving an unreadable job in this instance's claims.
            job = JobProtocol.from_dict(loads(item[1]))
            self._claims[job_id] = token
            return job

    async def _settle(self, task_id: str, *, requeue: bool) -> None:
        async with self._lock:
            token = self._claims.get(task_id)
            if token is None:
                raise TaskError("Job is not claimed by this queue instance")
            try:
                settled = await self._eval(
                    _SETTLE, task_id, token, "requeue" if requeue else "delete"
                )
            finally:
                # A failed response may follow a committed settlement. Retrying
                # locally is unsafe; let an uncommitted lease expire instead.
                self._claims.pop(task_id, None)
            if not settled:
                raise TaskError("Job lease is no longer owned by this queue instance")

    async def ack(self, task_id: str) -> None:
        """Remove a successfully processed job if this instance owns its claim."""
        await self._settle(task_id, requeue=False)

    async def nack(self, task_id: str, requeue: bool = True) -> None:
        """Requeue or discard a failed job if this instance owns its claim."""
        await self._settle(task_id, requeue=requeue)

    async def get_task_count(self) -> int:
        """Count ready and delayed jobs, excluding active or expired leases."""
        result = await self._redis.eval(
            "return redis.call('ZCARD', KEYS[1]) + redis.call('ZCARD', KEYS[2])",
            2,
            *self._keys[:2],
        )
        return int(result)

    async def get_job(self, job_id: str) -> JobProtocol | None:
        """Read the original serialized job; this does not report lease status."""
        payload = await self._redis.hget(self._keys[2], job_id)
        return None if payload is None else JobProtocol.from_dict(loads(payload))

    async def delete_job(self, job_id: str) -> bool:
        """Delete a job and invalidate any active lease; it cannot stop a handler."""
        return bool(await self._eval(_DELETE, job_id))

    async def count(self, queue_name: str, status: Any | None = None) -> int:
        """Count pending or leased jobs; completed and discarded jobs are not kept."""
        if queue_name != self.queue_name:
            return 0
        value = getattr(status, "value", status)
        if value is None or value == "pending":
            return await self.get_task_count()
        if value == "running":
            return int(await self._redis.zcard(self._keys[4]))
        if value in ("completed", "failed", "cancelled"):
            return 0
        raise ValueError("Unsupported task status")

    async def clear(self) -> None:
        """Delete queue state, including claims; running handlers are not stopped."""
        await self._redis.delete(*self._keys)

    async def close(self) -> None:
        """Close Redis connections; outstanding claims expire rather than requeue."""
        closer = getattr(self._redis, "aclose", None) or self._redis.close
        await closer()
