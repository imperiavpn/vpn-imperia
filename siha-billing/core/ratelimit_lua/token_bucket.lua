-- token_bucket.lua — атомарный rate-limit с adaptive reputation.
-- Sprint 2.A — заменяет ratelimit_inmem (in-memory fixed-window).
--
-- KEYS[1] = bucket key   (rl:b:<rule>:<subject>)
-- KEYS[2] = reputation key (rl:r:<subject>) — НЕ привязан к rule
-- ARGV[1] = capacity (целое, базовая ёмкость bucket при reputation=100)
-- ARGV[2] = refill_per_sec (десятичное, токенов/сек при reputation=100)
-- ARGV[3] = now_ms (epoch milliseconds)
-- ARGV[4] = reputation_sensitive ("1" = вкл. адаптация, "0" = выкл.)
-- ARGV[5] = ttl_sec (TTL bucket-ключа, обычно window_sec*2)
--
-- Returns:
--   { allowed (0|1), retry_after_sec, reputation, effective_capacity }
--
-- Реализация:
--   - Бакет хранит tokens (float) и last_ms (когда последний раз пересчитывали)
--   - На каждый запрос: refill по elapsed, потом списываем 1 если есть
--   - Reputation масштабирует и capacity и refill_rate (адаптивно «душит»
--     bot/abuser'а, не теряя UX для нормального юзера)

local bucket_key = KEYS[1]
local rep_key    = KEYS[2]
local capacity     = tonumber(ARGV[1])
local refill_rate  = tonumber(ARGV[2])
local now_ms       = tonumber(ARGV[3])
local rep_sensitive = ARGV[4] == "1"
local ttl_sec      = tonumber(ARGV[5])

-- Reputation: 0..100, default 100 (full trust)
local rep = tonumber(redis.call("GET", rep_key) or "100")
if rep > 100 then rep = 100 end
if rep < 0 then rep = 0 end

-- Адаптивные параметры от reputation. Не трогаем если rep_sensitive=0
-- (например для admin_login — фиксированный лимит)
local eff_capacity = capacity
local eff_refill   = refill_rate
if rep_sensitive then
    local factor = 1.0
    if rep < 30 then
        factor = 0.1
    elseif rep < 60 then
        factor = 0.3
    elseif rep < 90 then
        factor = 0.7
    end
    eff_capacity = math.max(1, math.floor(capacity * factor))
    eff_refill   = refill_rate * factor
end

-- Текущее состояние bucket'а
local state = redis.call("HMGET", bucket_key, "tokens", "last_ms")
local tokens  = tonumber(state[1])
local last_ms = tonumber(state[2])

if tokens == nil then
    -- Новый bucket: полный
    tokens  = eff_capacity
    last_ms = now_ms
else
    -- Refill пропорционально прошедшему времени
    local elapsed_sec = (now_ms - last_ms) / 1000
    if elapsed_sec > 0 then
        tokens = math.min(eff_capacity, tokens + elapsed_sec * eff_refill)
    end
    last_ms = now_ms
end

if tokens < 1 then
    -- Заблокировано. Считаем когда отпустит (нужен ещё 1-tokens токенов).
    local needed = 1 - tokens
    local retry_sec = 1
    if eff_refill > 0 then
        retry_sec = math.max(1, math.ceil(needed / eff_refill))
    end
    -- Сохраняем обновлённое состояние (last_ms продвинули), не списываем токен
    redis.call("HMSET", bucket_key, "tokens", tokens, "last_ms", last_ms)
    redis.call("EXPIRE", bucket_key, ttl_sec)
    return {0, retry_sec, rep, eff_capacity}
end

-- Allowed — списываем 1 токен
tokens = tokens - 1
redis.call("HMSET", bucket_key, "tokens", tokens, "last_ms", last_ms)
redis.call("EXPIRE", bucket_key, ttl_sec)
return {1, 0, rep, eff_capacity}
