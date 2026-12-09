"""Atomic Redis task queue transitions (all keys must share a Redis hash slot)."""

# Each script checks key types and relevant preconditions before changing data.
# Redis scripts provide isolation, not rollback for resource/server failures.
_CHECK_TYPES = """
local expected = {'zset', 'hash', 'hash', 'string'}
for i = 1, 4 do
    local actual = redis.call('TYPE', KEYS[i]).ok
    if actual ~= 'none' and actual ~= expected[i] then
        return redis.error_reply('Invalid task queue key type')
    end
end
"""

_NEXT_SEQUENCE = """
local raw = redis.call('GET', KEYS[4])
if raw and (not string.match(raw, '^%d+$') or tonumber(raw) >= 999999999999) then
    return redis.error_reply('Invalid or exhausted task queue sequence')
end
local sequence = redis.call('INCR', KEYS[4])
"""

ENQUEUE = (
    _CHECK_TYPES
    + """
local id, data, priority = ARGV[1], ARGV[2], tonumber(ARGV[3])
if redis.call('ZSCORE', KEYS[1], id) or redis.call('HEXISTS', KEYS[2], id) == 1
   or redis.call('HEXISTS', KEYS[3], id) == 1 then
    return 0
end
"""
    + _NEXT_SEQUENCE
    + """
redis.call('HSET', KEYS[2], id, data)
redis.call('ZADD', KEYS[1], -priority * 1000000000000 + sequence, id)
return 1
"""
)

DEQUEUE = (
    _CHECK_TYPES
    + """
local next = redis.call('ZRANGE', KEYS[1], 0, 0)
if #next == 0 then return nil end
local id = next[1]
local data = redis.call('HGET', KEYS[2], id)
if not data or redis.call('HEXISTS', KEYS[3], id) == 1 then
    return redis.error_reply('Inconsistent task queue delivery')
end
redis.call('HSET', KEYS[3], id, data)
redis.call('HDEL', KEYS[2], id)
redis.call('ZREM', KEYS[1], id)
return {id, data}
"""
)

REQUEUE = (
    _CHECK_TYPES
    + """
local id, expected, priority = ARGV[1], ARGV[2], tonumber(ARGV[3])
if redis.call('HGET', KEYS[3], id) ~= expected then
    return redis.error_reply('Task queue delivery changed or missing')
end
if redis.call('ZSCORE', KEYS[1], id) or redis.call('HEXISTS', KEYS[2], id) == 1 then
    return redis.error_reply('Inconsistent task queue requeue')
end
"""
    + _NEXT_SEQUENCE
    + """
redis.call('HSET', KEYS[2], id, expected)
redis.call('ZADD', KEYS[1], -priority * 1000000000000 + sequence, id)
redis.call('HDEL', KEYS[3], id)
return 1
"""
)
