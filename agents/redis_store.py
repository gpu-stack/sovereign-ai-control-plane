"""Plain-Redis idempotency store and TTL checkpoint saver for LangGraph."""

import base64
from collections.abc import AsyncIterator, Iterator, Sequence
import fnmatch
import hashlib
import json
import os
import random
import re
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
import uuid

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import (
    WRITES_IDX_MAP,
    BaseCheckpointSaver,
    ChannelVersions,
    Checkpoint,
    CheckpointMetadata,
    CheckpointTuple,
    SerializerProtocol,
    get_checkpoint_id,
    get_checkpoint_metadata,
)
import redis


def _to_str(raw: Any) -> str:
    if isinstance(raw, (bytes, bytearray)):
        return raw.decode("utf-8")
    return str(raw)


def _encode_typed(typed_val: Tuple[str, bytes]) -> Tuple[str, str]:
    type_tag, payload = typed_val
    return type_tag, base64.b64encode(payload).decode("ascii")


def _decode_typed(type_tag: str, b64_payload: str) -> Tuple[str, bytes]:
    return type_tag, base64.b64decode(b64_payload.encode("ascii"))


class _TTLMemoryPipeline:
    """Minimal Redis pipeline wrapper for TTLMemoryRedis."""

    def __init__(self, target: "TTLMemoryRedis"):
        self._target = target
        self._ops: List[Callable[[], Any]] = []

    def hset(self, key: str, field: Any = None, value: Any = None, mapping: Optional[Dict[Any, Any]] = None):
        self._ops.append(lambda: self._target.hset(key, field=field, value=value, mapping=mapping))
        return self

    def expire(self, key: str, seconds: int):
        self._ops.append(lambda: self._target.expire(key, seconds))
        return self

    def execute(self) -> List[Any]:
        return [op() for op in self._ops]


class TTLMemoryRedis:
    """Thread-safe, TTL-aware in-memory Redis subset for offline unit tests."""

    def __init__(self, clock: Optional[Callable[[], float]] = None):
        self._clock = clock or time.monotonic
        self._lock = threading.Lock()
        self._strings: Dict[str, bytes] = {}
        self._hashes: Dict[str, Dict[bytes, bytes]] = {}
        self._expires_at: Dict[str, float] = {}

    def _purge_if_expired(self, key: str) -> None:
        exp = self._expires_at.get(key)
        if exp is not None and self._clock() >= exp:
            self._strings.pop(key, None)
            self._hashes.pop(key, None)
            self._expires_at.pop(key, None)

    def _to_bytes(self, val: Any) -> bytes:
        if isinstance(val, bytes):
            return val
        return str(val).encode("utf-8")

    def set(self, key: str, value: Any, *, nx: bool = False, ex: Optional[int] = None) -> bool:
        with self._lock:
            self._purge_if_expired(key)
            if nx and (key in self._strings or key in self._hashes):
                return False
            self._strings[key] = self._to_bytes(value)
            if ex is not None:
                self._expires_at[key] = self._clock() + ex
            else:
                self._expires_at.pop(key, None)
            return True

    def get(self, key: str) -> Optional[bytes]:
        with self._lock:
            self._purge_if_expired(key)
            return self._strings.get(key)

    def hset(self, key: str, field: Any = None, value: Any = None, mapping: Optional[Dict[Any, Any]] = None) -> int:
        with self._lock:
            self._purge_if_expired(key)
            bucket = self._hashes.setdefault(key, {})
            added = 0
            if mapping:
                for mk, mv in mapping.items():
                    fb = self._to_bytes(mk)
                    if fb not in bucket:
                        added += 1
                    bucket[fb] = self._to_bytes(mv)
            if field is not None:
                fb = self._to_bytes(field)
                if fb not in bucket:
                    added += 1
                bucket[fb] = self._to_bytes(value)
            return added

    def hget(self, key: str, field: Any) -> Optional[bytes]:
        with self._lock:
            self._purge_if_expired(key)
            bucket = self._hashes.get(key)
            if not bucket:
                return None
            return bucket.get(self._to_bytes(field))

    def hgetall(self, key: str) -> Dict[bytes, bytes]:
        with self._lock:
            self._purge_if_expired(key)
            return dict(self._hashes.get(key, {}))

    def hmget(self, key: str, keys: Sequence[Any]) -> List[Optional[bytes]]:
        with self._lock:
            self._purge_if_expired(key)
            bucket = self._hashes.get(key, {})
            return [bucket.get(self._to_bytes(k)) for k in keys]

    def expire(self, key: str, seconds: int) -> bool:
        with self._lock:
            self._purge_if_expired(key)
            if key not in self._strings and key not in self._hashes:
                return False
            self._expires_at[key] = self._clock() + seconds
            return True

    def ttl(self, key: str) -> int:
        with self._lock:
            self._purge_if_expired(key)
            if key not in self._strings and key not in self._hashes:
                return -2
            exp = self._expires_at.get(key)
            if exp is None:
                return -1
            return max(0, int(exp - self._clock()))

    def delete(self, *keys: str) -> int:
        with self._lock:
            removed = 0
            for key in keys:
                if key in self._strings or key in self._hashes:
                    removed += 1
                self._strings.pop(key, None)
                self._hashes.pop(key, None)
                self._expires_at.pop(key, None)
            return removed

    def compare_and_delete(self, key: str, expected_value: Any) -> bool:
        """Atomically delete `key` only if its current value equals `expected_value`."""
        with self._lock:
            self._purge_if_expired(key)
            if self._strings.get(key) != self._to_bytes(expected_value):
                return False
            self._strings.pop(key, None)
            self._expires_at.pop(key, None)
            return True

    def scan_iter(self, match: str = "*") -> Iterator[bytes]:
        with self._lock:
            all_keys = list(set(self._strings.keys()) | set(self._hashes.keys()))
            valid: List[bytes] = []
            for key in all_keys:
                self._purge_if_expired(key)
                if (key in self._strings or key in self._hashes) and fnmatch.fnmatch(key, match):
                    valid.append(key.encode("utf-8"))
        return iter(valid)


    def pipeline(self, transaction: bool = True) -> _TTLMemoryPipeline:
        return _TTLMemoryPipeline(self)


def build_redis_client(
    host: Optional[str] = None,
    port: Optional[int] = None,
    password: Optional[str] = None,
) -> redis.Redis:
    """Create a plain Redis client compatible with redis:7-alpine."""
    return redis.Redis(
        host=host or os.getenv("REDIS_HOST", "127.0.0.1"),
        port=port or int(os.getenv("REDIS_PORT", "6379")),
        password=password if password is not None else os.getenv("REDIS_PASSWORD"),
        decode_responses=False,
        socket_connect_timeout=2.0,
        socket_timeout=2.0,
    )


_VOLATILE_ALERT_TOKENS = (
    re.compile(r"\b\d{4}-\d{2}-\d{2}[T\s]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b", re.IGNORECASE),
    re.compile(r"\b\d{4}-\d{2}-\d{2}\b"),
    re.compile(r"\b\d{2}:\d{2}:\d{2}(?:\.\d+)?\b"),
    re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE),
    re.compile(r"\b(?:ts|timestamp|event_id|request_id|trace_id)\s*=\s*[A-Za-z0-9_.:-]+\b", re.IGNORECASE),
    re.compile(r"\b\d{10,13}\b"),
)


class IdempotencyStore:
    """Redis SET NX EX idempotency guard using structured fingerprints and TTL-from-first-claim."""

    def __init__(self, client: Any, *, default_ttl_seconds: int = 600):
        self.client = client
        self.default_ttl_seconds = default_ttl_seconds

    @staticmethod
    def normalize_alert_name(incident_alert: str) -> str:
        cleaned = incident_alert
        for pattern in _VOLATILE_ALERT_TOKENS:
            cleaned = pattern.sub(" ", cleaned)
        # Strip empty punctuation wrappers left after removing volatile tokens like "( )"
        cleaned = re.sub(r"\(\s*\)|\[\s*\]", " ", cleaned)
        return " ".join(cleaned.split()).lower()

    @staticmethod
    def build_fingerprint(*, alert_name: str, service: str, namespace: str) -> str:
        canonical = json.dumps(
            [
                alert_name.strip().lower(),
                service.strip().lower(),
                namespace.strip().lower(),
            ],
            separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]

    def derive_key(
        self,
        *,
        team: str,
        alert_source: str,
        fingerprint: str,
    ) -> str:
        safe_team = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in team.strip().lower())
        safe_source = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in alert_source.strip().lower())
        safe_fp = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in fingerprint.strip().lower())
        return f"a4:idemp:{safe_team or 'no-team'}:{safe_source or 'unknown'}:{safe_fp}"

    def claim(self, key: str, *, value: str = "claimed", ttl_seconds: Optional[int] = None) -> bool:
        ttl = ttl_seconds if ttl_seconds is not None else self.default_ttl_seconds
        return bool(self.client.set(key, value, nx=True, ex=ttl))

    def is_claimed(self, key: str) -> bool:
        return self.client.get(key) is not None


class ApprovalTokenStore:
    """Single-use HITL approval tokens consumed via atomic compare-and-set in Redis."""

    _CAS_DELETE_LUA = (
        "if redis.call('GET', KEYS[1]) == ARGV[1] then "
        "return redis.call('DEL', KEYS[1]) "
        "end return 0"
    )

    def __init__(self, client: Any, *, default_ttl_seconds: int = 3600):
        self.client = client
        self.default_ttl_seconds = default_ttl_seconds

    @staticmethod
    def derive_key(thread_id: str) -> str:
        return f"a4:approval:{thread_id}"

    def issue(self, thread_id: str, *, ttl_seconds: Optional[int] = None) -> str:
        token = uuid.uuid4().hex
        ttl = ttl_seconds if ttl_seconds is not None else self.default_ttl_seconds
        self.client.set(self.derive_key(thread_id), token, ex=ttl)
        return token

    def consume_cas(self, thread_id: str, expected_token: str) -> bool:
        if not thread_id or not expected_token:
            return False
        key = self.derive_key(thread_id)
        if hasattr(self.client, "compare_and_delete"):
            return bool(self.client.compare_and_delete(key, expected_token))
        return bool(self.client.eval(self._CAS_DELETE_LUA, 1, key, expected_token.encode("utf-8")))


class PlainRedisSaver(BaseCheckpointSaver[str]):
    """Durable LangGraph checkpointer with native TTL on plain redis:7-alpine (no modules)."""

    def __init__(
        self,
        client: Any,
        *,
        ttl_seconds: int = 3600,
        key_prefix: str = "a4:lg",
        serde: Optional[SerializerProtocol] = None,
    ) -> None:
        super().__init__(serde=serde)
        self.client = client
        self.ttl_seconds = ttl_seconds
        self.key_prefix = key_prefix

    def _ckpt_key(self, thread_id: str, checkpoint_ns: str) -> str:
        return f"{self.key_prefix}:ckpt:{thread_id}:{checkpoint_ns}"

    def _blobs_key(self, thread_id: str, checkpoint_ns: str) -> str:
        return f"{self.key_prefix}:blobs:{thread_id}:{checkpoint_ns}"

    def _writes_key(self, thread_id: str, checkpoint_ns: str, checkpoint_id: str) -> str:
        return f"{self.key_prefix}:writes:{thread_id}:{checkpoint_ns}:{checkpoint_id}"

    def _load_blobs(self, thread_id: str, checkpoint_ns: str, versions: ChannelVersions) -> Dict[str, Any]:
        if not versions:
            return {}
        fields = [f"{k}:{v}" for k, v in versions.items()]
        raw_vals = self.client.hmget(self._blobs_key(thread_id, checkpoint_ns), fields)
        channel_values: Dict[str, Any] = {}
        for (k, _), raw in zip(versions.items(), raw_vals):
            if raw is None:
                continue
            type_tag, b64_payload = json.loads(_to_str(raw))
            if type_tag != "empty":
                channel_values[k] = self.serde.loads_typed(_decode_typed(type_tag, b64_payload))
        return channel_values

    def _load_writes(self, thread_id: str, checkpoint_ns: str, checkpoint_id: str) -> List[Tuple[str, str, Any]]:
        raw_map = self.client.hgetall(self._writes_key(thread_id, checkpoint_ns, checkpoint_id))
        if not raw_map:
            return []
        parsed_entries: List[Tuple[int, str, str, Any]] = []
        for field_b, val_b in raw_map.items():
            field_s = _to_str(field_b)
            try:
                idx_order = int(field_s.rsplit(":", 1)[-1])
            except ValueError:
                idx_order = 0
            task_id, channel, type_tag, b64_payload, _ = json.loads(_to_str(val_b))
            parsed_entries.append(
                (idx_order, task_id, channel, self.serde.loads_typed(_decode_typed(type_tag, b64_payload)))
            )
        parsed_entries.sort(key=lambda item: item[0])
        return [(task_id, channel, val) for _, task_id, channel, val in parsed_entries]

    def _build_tuple(
        self,
        *,
        thread_id: str,
        checkpoint_ns: str,
        checkpoint_id: str,
        raw_entry: Any,
        config_override: Optional[RunnableConfig] = None,
    ) -> CheckpointTuple:
        ckpt_type, ckpt_b64, meta_type, meta_b64, parent_id = json.loads(_to_str(raw_entry))
        checkpoint_: Checkpoint = self.serde.loads_typed(_decode_typed(ckpt_type, ckpt_b64))
        metadata = self.serde.loads_typed(_decode_typed(meta_type, meta_b64))
        cfg = config_override or {
            "configurable": {
                "thread_id": thread_id,
                "checkpoint_ns": checkpoint_ns,
                "checkpoint_id": checkpoint_id,
            }
        }
        return CheckpointTuple(
            config=cfg,
            checkpoint={
                **checkpoint_,
                "channel_values": self._load_blobs(thread_id, checkpoint_ns, checkpoint_["channel_versions"]),
            },
            metadata=metadata,
            pending_writes=self._load_writes(thread_id, checkpoint_ns, checkpoint_id),
            parent_config=(
                {
                    "configurable": {
                        "thread_id": thread_id,
                        "checkpoint_ns": checkpoint_ns,
                        "checkpoint_id": parent_id,
                    }
                }
                if parent_id
                else None
            ),
        )

    def get_tuple(self, config: RunnableConfig) -> Optional[CheckpointTuple]:
        thread_id: str = config["configurable"]["thread_id"]
        checkpoint_ns: str = config["configurable"].get("checkpoint_ns", "")
        ckpt_key = self._ckpt_key(thread_id, checkpoint_ns)

        if checkpoint_id := get_checkpoint_id(config):
            raw = self.client.hget(ckpt_key, checkpoint_id)
            if raw is None:
                return None
            return self._build_tuple(
                thread_id=thread_id,
                checkpoint_ns=checkpoint_ns,
                checkpoint_id=checkpoint_id,
                raw_entry=raw,
                config_override=config,
            )

        all_entries = self.client.hgetall(ckpt_key)
        if not all_entries:
            return None
        latest_id = max(_to_str(k) for k in all_entries.keys())
        raw = all_entries.get(latest_id.encode("utf-8")) or all_entries.get(latest_id)
        if raw is None:
            return None
        return self._build_tuple(
            thread_id=thread_id,
            checkpoint_ns=checkpoint_ns,
            checkpoint_id=latest_id,
            raw_entry=raw,
        )

    def list(
        self,
        config: Optional[RunnableConfig],
        *,
        filter: Optional[Dict[str, Any]] = None,
        before: Optional[RunnableConfig] = None,
        limit: Optional[int] = None,
    ) -> Iterator[CheckpointTuple]:
        if config:
            thread_id = config["configurable"]["thread_id"]
            cfg_ns = config["configurable"].get("checkpoint_ns")
            pattern = (
                self._ckpt_key(thread_id, cfg_ns)
                if cfg_ns is not None
                else f"{self.key_prefix}:ckpt:{thread_id}:*"
            )
        else:
            pattern = f"{self.key_prefix}:ckpt:*"

        cfg_ckpt_id = get_checkpoint_id(config) if config else None
        before_id = get_checkpoint_id(before) if before else None
        remaining = limit

        prefix = f"{self.key_prefix}:ckpt:"
        for redis_key_raw in self.client.scan_iter(match=pattern):
            redis_key = _to_str(redis_key_raw)
            if not redis_key.startswith(prefix):
                continue
            rest = redis_key[len(prefix) :]
            if ":" not in rest:
                continue
            thread_id, checkpoint_ns = rest.split(":", 1)
            all_entries = self.client.hgetall(redis_key)
            sorted_items = sorted(
                ((_to_str(k), v) for k, v in all_entries.items()),
                key=lambda item: item[0],
                reverse=True,
            )
            for checkpoint_id, raw in sorted_items:
                if cfg_ckpt_id and checkpoint_id != cfg_ckpt_id:
                    continue
                if before_id and checkpoint_id >= before_id:
                    continue
                tup = self._build_tuple(
                    thread_id=thread_id,
                    checkpoint_ns=checkpoint_ns,
                    checkpoint_id=checkpoint_id,
                    raw_entry=raw,
                )
                if filter and not all(v == tup.metadata.get(k) for k, v in filter.items()):
                    continue
                if remaining is not None:
                    if remaining <= 0:
                        return
                    remaining -= 1
                yield tup

    def put(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> RunnableConfig:
        c = checkpoint.copy()
        thread_id = config["configurable"]["thread_id"]
        checkpoint_ns = config["configurable"].get("checkpoint_ns", "")
        values: Dict[str, Any] = c.pop("channel_values")  # type: ignore[misc]

        blobs_key = self._blobs_key(thread_id, checkpoint_ns)
        blob_mapping: Dict[str, str] = {}
        for k, v in new_versions.items():
            typed = self.serde.dumps_typed(values[k]) if k in values else ("empty", b"")
            blob_mapping[f"{k}:{v}"] = json.dumps(_encode_typed(typed))
        ckpt_type, ckpt_b64 = _encode_typed(self.serde.dumps_typed(c))
        meta_type, meta_b64 = _encode_typed(self.serde.dumps_typed(get_checkpoint_metadata(config, metadata)))
        parent_id = config["configurable"].get("checkpoint_id")
        ckpt_key = self._ckpt_key(thread_id, checkpoint_ns)

        pipe = self.client.pipeline()
        if blob_mapping:
            pipe.hset(blobs_key, mapping=blob_mapping)
            pipe.expire(blobs_key, self.ttl_seconds)

        pipe.hset(
            ckpt_key,
            checkpoint["id"],
            json.dumps([ckpt_type, ckpt_b64, meta_type, meta_b64, parent_id]),
        )
        pipe.expire(ckpt_key, self.ttl_seconds)
        pipe.execute()

        return {
            "configurable": {
                "thread_id": thread_id,
                "checkpoint_ns": checkpoint_ns,
                "checkpoint_id": checkpoint["id"],
            }
        }

    def put_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[Tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        thread_id = config["configurable"]["thread_id"]
        checkpoint_ns = config["configurable"].get("checkpoint_ns", "")
        checkpoint_id = config["configurable"]["checkpoint_id"]
        writes_key = self._writes_key(thread_id, checkpoint_ns, checkpoint_id)
        existing = self.client.hgetall(writes_key)
        existing_fields = {_to_str(k) for k in existing.keys()}

        updates: Dict[str, str] = {}
        for idx, (channel, val) in enumerate(writes):
            write_idx = WRITES_IDX_MAP.get(channel, idx)
            field = f"{task_id}:{write_idx}"
            if write_idx >= 0 and field in existing_fields:
                continue
            val_type, val_b64 = _encode_typed(self.serde.dumps_typed(val))
            updates[field] = json.dumps([task_id, channel, val_type, val_b64, task_path])

        if updates:
            pipe = self.client.pipeline()
            pipe.hset(writes_key, mapping=updates)
            pipe.expire(writes_key, self.ttl_seconds)
            pipe.execute()

    def delete_thread(self, thread_id: str) -> None:
        keys = []
        for kind in ("ckpt", "blobs", "writes"):
            keys.extend(_to_str(k) for k in self.client.scan_iter(match=f"{self.key_prefix}:{kind}:{thread_id}:*"))
        if keys:
            self.client.delete(*keys)

    async def aget_tuple(self, config: RunnableConfig) -> Optional[CheckpointTuple]:
        return self.get_tuple(config)

    async def alist(
        self,
        config: Optional[RunnableConfig],
        *,
        filter: Optional[Dict[str, Any]] = None,
        before: Optional[RunnableConfig] = None,
        limit: Optional[int] = None,
    ) -> AsyncIterator[CheckpointTuple]:
        for item in self.list(config, filter=filter, before=before, limit=limit):
            yield item

    async def aput(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> RunnableConfig:
        return self.put(config, checkpoint, metadata, new_versions)

    async def aput_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[Tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        self.put_writes(config, writes, task_id, task_path)

    async def adelete_thread(self, thread_id: str) -> None:
        self.delete_thread(thread_id)

    def get_next_version(self, current: Optional[str], channel: Any) -> str:
        if current is None:
            current_v = 0
        elif isinstance(current, int):
            current_v = current
        else:
            current_v = int(current.split(".")[0])
        next_v = current_v + 1
        next_h = random.random()
        return f"{next_v:032}.{next_h:016}"
