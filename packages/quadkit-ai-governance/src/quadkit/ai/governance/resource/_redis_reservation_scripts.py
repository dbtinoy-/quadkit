"""Lua scripts for the opt-in, single-key Redis reservation ledger."""

_INITIALIZE = r"""
local key, marker = KEYS[1], ARGV[1]
if redis.call('EXISTS', key) == 0 then
    redis.call('HSET', key, 'identity', marker)
    return 1
end
if redis.call('TYPE', key).ok ~= 'hash' or redis.call('HGET', key, 'identity') ~= marker or redis.call('PTTL', key) ~= -1 then
    return redis.error_reply('invalid reservation ledger')
end
return 0
"""

# All ledger fields are validated before any write. The ledger intentionally
# has no key TTL: eviction/loss must not be mistaken for a fresh ledger.
_COMMON = r"""
local key, marker = KEYS[1], ARGV[1]
if redis.call('TYPE', key).ok ~= 'hash' or redis.call('HGET', key, 'identity') ~= marker or redis.call('PTTL', key) ~= -1 then
    return redis.error_reply('invalid reservation ledger')
end
local entries = redis.call('HGETALL', key)
if #entries > 2050 then return redis.error_reply('oversized reservation ledger') end
local clock = redis.call('TIME')
local now = tonumber(clock[1]) * 1000 + math.floor(tonumber(clock[2]) / 1000)
local capacity = tonumber(ARGV[2])
local used, active = 0, 0
local expired, live = {}, {}
local target_amount, target_deadline = nil, nil
local target = ARGV[3]
for i = 1, #entries, 2 do
    local field, value = entries[i], entries[i + 1]
    if field ~= 'identity' then
        local id = string.match(field, '^lease:([0-9a-f%-]+)$')
        local a, d = string.match(value, '^(%d+):(%d+)$')
        if not id or #id ~= 36 or id:sub(9,9) ~= '-' or id:sub(14,14) ~= '-'
            or id:sub(19,19) ~= '-' or id:sub(24,24) ~= '-'
            or #id:gsub('%-', '') ~= 32 or id:sub(15,15) ~= '4'
            or not string.match(id:sub(20,20), '[89ab]')
            or not a or not d or #a > 10 or #d > 16 then
            return redis.error_reply('invalid reservation entry')
        end
        local amount, deadline = tonumber(a), tonumber(d)
        if not amount or amount < 1 or amount > capacity or not deadline or deadline < 1 or deadline > 9007199254740991
            or string.format('%.0f', amount) ~= a or string.format('%.0f', deadline) ~= d then
            return redis.error_reply('invalid reservation entry')
        end
        if deadline > now then
            active = active + 1
            used = used + amount
            live[#live + 1] = {id, amount, deadline}
            if field == target then target_amount, target_deadline = amount, deadline end
        else
            expired[#expired + 1] = field
        end
    end
end
if used > capacity then return redis.error_reply('invalid reservation total') end
"""

# Validate existing contents without creating, pruning, or otherwise changing them.
_CHECK_EXISTING = _COMMON + "\nreturn 0\n"

_PRUNE = r"""
for _, field in ipairs(expired) do redis.call('HDEL', key, field) end
"""

_ACQUIRE = (
    _COMMON
    + r"""
local amount, duration = tonumber(ARGV[4]), tonumber(ARGV[5])
if target_amount then return {-1, used, target_deadline} end
"""
    + _PRUNE
    + r"""
if active >= 1024 or used + amount > capacity then return {0, used, 0} end
local deadline = now + duration + 1
redis.call('HSET', key, target, tostring(amount) .. ':' .. string.format('%.0f', deadline))
return {1, used + amount, deadline}
"""
)

_RENEW = (
    _COMMON
    + r"""
local expected, duration, expected_deadline = tonumber(ARGV[4]), tonumber(ARGV[5]), tonumber(ARGV[6])
"""
    + _PRUNE
    + r"""
if not target_amount or target_amount ~= expected or target_deadline ~= expected_deadline then return 0 end
local deadline = math.max(now + duration + 1, target_deadline + 1)
if deadline > 9007199254740991 then return redis.error_reply('invalid reservation deadline') end
redis.call('HSET', key, target, tostring(target_amount) .. ':' .. string.format('%.0f', deadline))
return deadline
"""
)

_RELEASE = (
    _COMMON
    + r"""
local expected, expected_deadline = tonumber(ARGV[4]), tonumber(ARGV[5])
"""
    + _PRUNE
    + r"""
if not target_amount or target_amount ~= expected or target_deadline ~= expected_deadline then return 0 end
redis.call('HDEL', key, target)
return 1
"""
)

_INSPECT = (
    _COMMON
    + r"""
if not target_amount then return {0, used, active, 0, 0} end
return {1, used, active, target_amount, target_deadline}
"""
)

_USAGE = (
    _COMMON
    + r"""
return {used, active}
"""
)

_LIST_ACTIVE = (
    _COMMON
    + r"""
return {used, active, live}
"""
)
