# ADR-002: Durable Agent State & TTL Checkpointing on Plain Redis

## Context
Workstream A4 (`agents/triage_agent.py`) previously used LangGraph's `MemorySaver`, which keeps Human-in-the-Loop (HITL) checkpoints solely in process memory. A process restart or worker replacement drops pending approvals, and `MemorySaver` provides no time-to-live (TTL) expiration.

We evaluated three options for durable checkpointing with TTL on our existing stack (`docker-compose.yml`):
1. `langgraph-checkpoint-redis` (`RedisSaver`)
2. `langgraph-checkpoint-postgres` (`PostgresSaver`)
3. A lightweight `BaseCheckpointSaver` backed by plain Redis (`redis:7-alpine`)

## Empirical Check on `redis:7-alpine`
Checking our running `poc-redis` container (`redis_version: 7.4.10`, `redis:7-alpine`) showed:
- `redis-cli MODULE LIST` returns zero loaded modules.
- `langgraph-checkpoint-redis` requires **RedisJSON** and **RediSearch** (`FT.SEARCH`), which are only bundled in Redis Stack (`redis/redis-stack-server`) or Redis 8.0+—not in `redis:7-alpine`.

## Decision
Implement a small, dependency-light `PlainRedisSaver(BaseCheckpointSaver[str])` in `agents/redis_store.py` using `redis` (`redis-py`) against standard Redis hashes and `EXPIRE` TTL, sharing the same `redis:7-alpine` instance used for gateway rate limits, response caching, and `SET NX EX` idempotency keys.

## Why Plain Redis Over PostgresSaver or Swapping to Redis Stack
- **Native TTL:** Standard Redis `EXPIRE` expires thread checkpoints, channel blobs, and pending writes automatically after `ttl_seconds` (e.g. `3600s`) without building a custom PostgreSQL cleanup cron.
- **Zero Container Churn:** Keeps our pinned `redis:7-alpine` image (`docker-compose.yml`) unchanged and avoids adding heavy Redis Stack modules or `psycopg` pool dependencies.
- **Offline Testability:** `PlainRedisSaver` and `IdempotencyStore` accept any Redis-compatible client, allowing `make test-unit` to test real `SET NX EX` and checkpoint TTL expiration against an in-memory clock-injectable `TTLMemoryRedis` with zero Docker dependency.

## Trade-offs & Production Path
- `PlainRedisSaver` supports exact `thread_id` checkpoint retrieval, resume across restarts, `list` filtering, `delete_thread`, and per-thread TTL. It does not support RediSearch full-text/vector queries across checkpoint contents; if cross-thread semantic search or multi-month audit retention is needed later, checkpoint archival can move to PostgreSQL (`PostgresSaver`) while keeping Redis `SET NX EX` for short-lived idempotency locks.
