"""Scripts for the isolated receipt-based Redis lease queue.

All seven keys must be colocated; script isolation is not rollback on failure.
"""

_TYPES = """
local types = {'zset', 'hash', 'hash', 'zset', 'hash', 'string', 'string'}
for i = 1, 7 do
    local kind = redis.call('TYPE', KEYS[i]).ok
    if kind ~= 'none' and kind ~= types[i] then
        return redis.error_reply('Invalid lease queue key type')
    end
    if kind ~= 'none' and redis.call('PTTL', KEYS[i]) ~= -1 then
        return redis.error_reply('Lease queue key has expiry')
    end
end
"""
_IDENTITY = """
if redis.call('GET', KEYS[7]) ~= ARGV[1] then
    return redis.error_reply('Lease queue identity missing or changed')
end
"""
_CLOCK = """
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
"""
_NEXT = """
local raw = redis.call('GET', KEYS[6])
if not raw and (redis.call('ZCARD', KEYS[1]) > 0
    or redis.call('HLEN', KEYS[2]) > 0 or redis.call('HLEN', KEYS[3]) > 0
    or redis.call('ZCARD', KEYS[4]) > 0 or redis.call('HLEN', KEYS[5]) > 0) then
    return redis.error_reply('Missing lease queue sequence')
end
if raw and (not string.match(raw, '^%d+$') or tonumber(raw) >= 999999999999) then
    return redis.error_reply('Invalid or exhausted lease queue sequence')
end
local sequence = redis.call('INCR', KEYS[6])
"""

INITIALIZE = (
    _TYPES
    + """
local existing = redis.call('GET', KEYS[7])
if existing then
    if existing ~= ARGV[1] then return redis.error_reply('Lease queue identity changed') end
    return 0
end
for i = 1, 6 do
    if redis.call('EXISTS', KEYS[i]) ~= 0 then
        return redis.error_reply('Lease queue is not empty')
    end
end
redis.call('SET', KEYS[7], ARGV[1])
return 1
"""
)

# Non-mutating attach check; this cannot prove history or detect partial loss.
CHECK_EXISTING = (
    _TYPES
    + _IDENTITY
    + """
local raw = redis.call('GET', KEYS[6])
if not raw then
    for i = 1, 5 do
        if redis.call('EXISTS', KEYS[i]) ~= 0 then
            return redis.error_reply('Missing lease queue sequence')
        end
    end
elseif not string.match(raw, '^%d+$') or #raw > 12
    or tonumber(raw) < 1 or tonumber(raw) > 999999999999
    or string.format('%.0f', tonumber(raw)) ~= raw then
    return redis.error_reply('Invalid lease queue sequence')
end
return 0
"""
)

ENQUEUE = (
    _TYPES
    + _IDENTITY
    + """
local id, body, priority = ARGV[2], ARGV[3], tonumber(ARGV[4])
if redis.call('HEXISTS', KEYS[2], id) == 1
   or redis.call('ZSCORE', KEYS[1], id)
   or redis.call('HEXISTS', KEYS[3], id) == 1
   or redis.call('ZSCORE', KEYS[4], id)
   or redis.call('HEXISTS', KEYS[5], id) == 1 then
    return 0
end
"""
    + _NEXT
    + """
redis.call('HSET', KEYS[2], id, body)
redis.call('HSET', KEYS[5], id, priority)
redis.call('ZADD', KEYS[1], -priority * 1000000000000 + sequence, id)
return 1
"""
)

CLAIM = (
    _TYPES
    + _IDENTITY
    + _CLOCK
    + """
local expired = redis.call('ZRANGEBYSCORE', KEYS[4], '-inf', now, 'LIMIT', 0, 1)
local id = expired[1]
if id then
    if not redis.call('HGET', KEYS[3], id) or redis.call('ZSCORE', KEYS[1], id) then
        return redis.error_reply('Invalid expired delivery')
    end
else
    local pending = redis.call('ZRANGE', KEYS[1], 0, 0)
    id = pending[1]
    if not id then return nil end
    if redis.call('HGET', KEYS[3], id) or redis.call('ZSCORE', KEYS[4], id) then
        return redis.error_reply('Invalid pending delivery')
    end
end
local body = redis.call('HGET', KEYS[2], id)
local priority = redis.call('HGET', KEYS[5], id)
if not body or not priority or not string.match(priority, '^%d+$')
   or tonumber(priority) > 255 then
    return redis.error_reply('Invalid delivery payload or priority')
end
local deadline = now + tonumber(ARGV[3])
redis.call('HSET', KEYS[3], id, ARGV[2])
redis.call('ZADD', KEYS[4], deadline, id)
redis.call('ZREM', KEYS[1], id)
return {id, body, deadline}
"""
)

_CHECK_CLAIM = (
    _TYPES
    + _IDENTITY
    + _CLOCK
    + """
local id, token = ARGV[2], ARGV[3]
local current = redis.call('HGET', KEYS[3], id)
if current ~= token then return 0 end
local deadline = redis.call('ZSCORE', KEYS[4], id)
if not deadline or not redis.call('HGET', KEYS[2], id)
   or not redis.call('HGET', KEYS[5], id) or redis.call('ZSCORE', KEYS[1], id) then
    return redis.error_reply('Invalid in-flight delivery')
end
if tonumber(deadline) <= now then return 0 end
"""
)
ACK = (
    _CHECK_CLAIM
    + """
redis.call('HDEL', KEYS[2], id)
redis.call('HDEL', KEYS[3], id)
redis.call('ZREM', KEYS[4], id)
redis.call('HDEL', KEYS[5], id)
return 1
"""
)
RENEW = (
    _CHECK_CLAIM
    + """
local deadline = now + tonumber(ARGV[4])
redis.call('ZADD', KEYS[4], deadline, id)
return deadline
"""
)
RELEASE = (
    _CHECK_CLAIM
    + """
local priority = redis.call('HGET', KEYS[5], id)
if not string.match(priority, '^%d+$') or tonumber(priority) > 255 then
    return redis.error_reply('Invalid delivery priority')
end
"""
    + _NEXT
    + """
redis.call('ZADD', KEYS[1], -tonumber(priority) * 1000000000000 + sequence, id)
redis.call('HDEL', KEYS[3], id)
redis.call('ZREM', KEYS[4], id)
return 1
"""
)

# A single-ID observation only, never an ownership token or proof of effects.
INSPECT = (
    _TYPES
    + _IDENTITY
    + _CLOCK
    + """
local id = ARGV[2]
local pending = redis.call('ZSCORE', KEYS[1], id)
local body = redis.call('HGET', KEYS[2], id)
local receipt = redis.call('HGET', KEYS[3], id)
local deadline = redis.call('ZSCORE', KEYS[4], id)
local priority = redis.call('HGET', KEYS[5], id)
if not pending and not body and not receipt and not deadline and not priority then
    return {0}
end
local sequence = redis.call('GET', KEYS[6])
if not sequence or not string.match(sequence, '^%d+$')
   or tonumber(sequence) < 1 or tonumber(sequence) > 999999999999 then
    return redis.error_reply('Invalid lease queue sequence')
end
if not body or not priority or not string.match(priority, '^%d+$')
   or tonumber(priority) > 255 then
    return redis.error_reply('Invalid delivery payload or priority')
end
if pending then
    local score = tonumber(pending)
    local serial = score + tonumber(priority) * 1000000000000
    if receipt or deadline or serial ~= math.floor(serial)
       or serial < 1 or serial > tonumber(sequence) then
        return redis.error_reply('Invalid pending delivery')
    end
    return {1, body, priority}
end
if not receipt or not deadline then
    return redis.error_reply('Invalid in-flight delivery')
end
local expires = tonumber(deadline)
if not expires or expires ~= math.floor(expires) or expires < 1
   or expires > 9007199254740991 then
    return redis.error_reply('Invalid in-flight deadline')
end
local status = 2
if expires <= now then status = 3 end
return {status, body, priority, expires, receipt}
"""
)
