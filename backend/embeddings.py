"""Hugging Face sentence-transformer embeddings and a per-user FAISS store."""

from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path

import faiss
import numpy as np
from flask import current_app
from sqlalchemy.orm import joinedload

from backend.database import Document, DocumentChunk, db

logger = logging.getLogger(__name__)


def vector_to_blob(vector) -> bytes:
    return np.asarray(vector, dtype=np.float32).tobytes()


def blob_to_vector(blob: bytes) -> np.ndarray:
    return np.frombuffer(blob, dtype=np.float32)


class EmbeddingService:
    """Lazy, thread-safe wrapper around LangChain's HuggingFaceEmbeddings."""

    def __init__(self, model_name: str, device: str = "cpu", batch_size: int = 32):
        self.model_name = model_name
        self.device = device
        self.batch_size = batch_size
        self._model = None
        self._load_lock = threading.Lock()
        self._embed_lock = threading.RLock()

    def _get_model(self):
        if self._model is None:
            with self._load_lock:
                if self._model is None:
                    from langchain_huggingface import HuggingFaceEmbeddings

                    model_kwargs = {}
                    if self.device and self.device.lower() != "auto":
                        model_kwargs["device"] = self.device
                    self._model = HuggingFaceEmbeddings(
                        model_name=self.model_name,
                        model_kwargs=model_kwargs,
                        encode_kwargs={
                            "normalize_embeddings": True,
                            "batch_size": self.batch_size,
                        },
                    )
                    logger.info("Loaded embedding model %s on %s", self.model_name, self.device)
        return self._model

    def warm_up(self) -> None:
        """Load the model without embedding a document."""
        with self._embed_lock:
            self._get_model()

    def embed_texts(self, texts: list[str], on_batch=None) -> list[list[float]]:
        """Embed texts in batches. on_batch(done, total) is called after each batch."""
        if not texts:
            return []
        vectors: list[list[float]] = []
        total = len(texts)
        with self._embed_lock:
            model = self._get_model()
            for start in range(0, total, self.batch_size):
                batch = texts[start : start + self.batch_size]
                raw = model.embed_documents(batch)
                array = np.asarray(raw, dtype=np.float32)
                if array.ndim == 1:
                    array = array.reshape(1, -1)
                norms = np.linalg.norm(array, axis=1, keepdims=True)
                norms[norms == 0] = 1.0
                array = array / norms
                vectors.extend(array.tolist())
                if on_batch is not None:
                    on_batch(min(start + len(batch), total), total)
        return vectors

    def embed_query(self, text: str) -> list[float]:
        return self.embed_texts([text])[0]


class OpenAIEmbeddingService:
    """Lazy, thread-safe wrapper around an OpenAI-compatible embeddings API."""

    def __init__(
        self,
        model_name: str,
        api_key: str,
        base_url: str,
        batch_size: int = 32,
        dimensions: int = 0,
        timeout: float = 60.0,
    ):
        self.model_name = model_name
        self.api_key = api_key
        self.base_url = base_url
        self.batch_size = max(1, int(batch_size))
        self.dimensions = max(0, int(dimensions))
        self.timeout = float(timeout)
        self._client = None
        self._load_lock = threading.Lock()
        self._embed_lock = threading.RLock()

    def _get_client(self):
        if self._client is None:
            with self._load_lock:
                if self._client is None:
                    if not self.api_key:
                        raise RuntimeError(
                            "EMBEDDING_API_KEY or LLM_API_KEY is required for API embeddings."
                        )
                    if not self.base_url:
                        raise RuntimeError(
                            "EMBEDDING_BASE_URL or LLM_BASE_URL is required for API embeddings."
                        )
                    from openai import OpenAI

                    self._client = OpenAI(
                        api_key=self.api_key,
                        base_url=self.base_url,
                        timeout=self.timeout,
                        max_retries=1,
                    )
                    logger.info("Using embedding API %s at %s", self.model_name, self.base_url)
        return self._client

    def warm_up(self) -> None:
        """Create the API client without embedding a document."""
        self._get_client()

    def embed_texts(self, texts: list[str], on_batch=None) -> list[list[float]]:
        """Embed texts in batches. on_batch(done, total) is called after each batch."""
        if not texts:
            return []
        vectors: list[list[float]] = []
        total = len(texts)
        with self._embed_lock:
            client = self._get_client()
            for start in range(0, total, self.batch_size):
                batch = texts[start : start + self.batch_size]
                kwargs = {"model": self.model_name, "input": batch}
                if self.dimensions:
                    kwargs["dimensions"] = self.dimensions
                response = client.embeddings.create(**kwargs)
                data = list(response.data)
                if len(data) != len(batch):
                    raise RuntimeError(
                        f"Embedding API returned {len(data)} vectors for {len(batch)} inputs."
                    )
                array = np.asarray([item.embedding for item in data], dtype=np.float32)
                if array.ndim == 1:
                    array = array.reshape(1, -1)
                norms = np.linalg.norm(array, axis=1, keepdims=True)
                norms[norms == 0] = 1.0
                array = array / norms
                vectors.extend(array.tolist())
                if on_batch is not None:
                    on_batch(min(start + len(batch), total), total)
        return vectors

    def embed_query(self, text: str) -> list[float]:
        return self.embed_texts([text])[0]


_embedding_service: EmbeddingService | OpenAIEmbeddingService | None = None
_embedding_service_lock = threading.Lock()


def get_embedding_service() -> EmbeddingService | OpenAIEmbeddingService:
    """Return the process-wide embedding service for the current Flask config."""
    global _embedding_service
    cfg = current_app.config
    provider = (cfg.get("EMBEDDING_PROVIDER") or "local").strip().lower()
    model_name = cfg["EMBEDDING_MODEL"]
    batch_size = max(1, int(cfg.get("EMBEDDING_BATCH_SIZE", 32)))
    if provider in {"openai", "api", "openai-compatible", "gemini"}:
        api_key = (cfg.get("EMBEDDING_API_KEY") or cfg.get("LLM_API_KEY") or "").strip()
        base_url = (cfg.get("EMBEDDING_BASE_URL") or cfg.get("LLM_BASE_URL") or "").strip()
        dimensions = max(0, int(cfg.get("EMBEDDING_DIMENSIONS", 0) or 0))
        timeout = float(cfg.get("EMBEDDING_TIMEOUT_SECONDS", 60.0))
        signature = ("openai", model_name, base_url, api_key, batch_size, dimensions, timeout)
        with _embedding_service_lock:
            if _embedding_service is None or getattr(_embedding_service, "_signature", None) != signature:
                _embedding_service = OpenAIEmbeddingService(
                    model_name, api_key, base_url, batch_size, dimensions, timeout
                )
                _embedding_service._signature = signature
            return _embedding_service
    device = cfg.get("EMBEDDING_DEVICE", "cpu")
    signature = ("local", model_name, device, batch_size)
    with _embedding_service_lock:
        if _embedding_service is None or getattr(_embedding_service, "_signature", None) != signature:
            _embedding_service = EmbeddingService(model_name, device, batch_size)
            _embedding_service._signature = signature
        return _embedding_service


def reset_embedding_service() -> None:
    """Drop the cached model (used by tests)."""
    global _embedding_service
    with _embedding_service_lock:
        _embedding_service = None


class VectorStore:
    """Per-user FAISS index (inner product on normalized vectors = cosine similarity).

    The index and its chunk-id metadata are persisted under
    ``vector_store/user_<id>/``. Chunk text and embedding vectors are also kept
    in SQLite so an index can be rebuilt safely after a delete or crash.
    """

    def __init__(self):
        self._lock = threading.RLock()
        self._cache: dict[tuple[str, int], dict] = {}

    @property
    def lock(self) -> threading.RLock:
        return self._lock

    @staticmethod
    def _base_dir() -> Path:
        return Path(current_app.config["VECTOR_STORE_DIR"]).resolve()

    def _key(self, user_id: int) -> tuple[str, int]:
        return (str(self._base_dir()), int(user_id))

    def _user_dir(self, user_id: int) -> Path:
        path = self._base_dir() / f"user_{int(user_id)}"
        path.mkdir(parents=True, exist_ok=True)
        return path

    @staticmethod
    def _eligible_ids(user_id: int) -> list[int]:
        rows = db.session.execute(
            db.select(DocumentChunk.id)
            .join(Document, DocumentChunk.document_id == Document.id)
            .where(Document.user_id == user_id, Document.status == Document.STATUS_COMPLETED)
            .order_by(DocumentChunk.id)
        ).all()
        return [row[0] for row in rows]

    @staticmethod
    def _eligible_rows(user_id: int) -> list[DocumentChunk]:
        return list(
            db.session.execute(
                db.select(DocumentChunk)
                .options(joinedload(DocumentChunk.document))
                .join(Document, DocumentChunk.document_id == Document.id)
                .where(Document.user_id == user_id, Document.status == Document.STATUS_COMPLETED)
                .order_by(DocumentChunk.id)
            )
            .scalars()
            .all()
        )

    def _remove_files(self, user_dir: Path) -> None:
        for name in ("index.faiss", "index.meta.json"):
            try:
                (user_dir / name).unlink(missing_ok=True)
            except OSError as exc:  # pragma: no cover - filesystem edge case
                logger.warning("Could not remove %s: %s", name, exc)

    def _build_entry(self, user_id: int, rows: list[DocumentChunk]) -> dict:
        ids = [row.id for row in rows]
        user_dir = self._user_dir(user_id)
        self._remove_files(user_dir)

        matrix = np.vstack([blob_to_vector(row.embedding) for row in rows]).astype(np.float32)
        if matrix.ndim == 1:
            matrix = matrix.reshape(1, -1)
        faiss.normalize_L2(matrix)
        index = faiss.IndexFlatIP(matrix.shape[1])
        index.add(matrix)

        try:
            tmp_index = user_dir / "index.faiss.tmp"
            faiss.write_index(index, str(tmp_index))
            os.replace(tmp_index, user_dir / "index.faiss")
            tmp_meta = user_dir / "index.meta.json.tmp"
            tmp_meta.write_text(
                json.dumps({"chunk_ids": ids, "dimension": int(matrix.shape[1])}),
                encoding="utf-8",
            )
            os.replace(tmp_meta, user_dir / "index.meta.json")
        except Exception as exc:  # pragma: no cover - disk errors
            logger.warning("Could not persist FAISS index for user %s: %s", user_id, exc)

        return {"index": index, "chunk_ids": ids}

    def _load_entry(self, user_id: int, ids: list[int], rows: list[DocumentChunk]) -> dict | None:
        user_dir = self._base_dir() / f"user_{int(user_id)}"
        index_path = user_dir / "index.faiss"
        meta_path = user_dir / "index.meta.json"
        if not index_path.exists() or not meta_path.exists():
            return None
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if meta.get("chunk_ids") != ids:
                return None
            index = faiss.read_index(str(index_path))
            dimension = int(blob_to_vector(rows[0].embedding).shape[0])
            if index.ntotal != len(ids) or index.d != dimension:
                return None
            return {"index": index, "chunk_ids": ids}
        except Exception as exc:
            logger.warning("Rebuilding unreadable FAISS index for user %s: %s", user_id, exc)
            return None

    def _entry_for(self, user_id: int, ids: list[int], rows: list[DocumentChunk]) -> dict | None:
        key = self._key(user_id)
        entry = self._cache.get(key)
        if entry is not None and entry["chunk_ids"] == ids:
            return entry
        if not ids:
            self._cache.pop(key, None)
            self._remove_files(self._user_dir(user_id))
            return None
        entry = self._load_entry(user_id, ids, rows)
        if entry is None:
            entry = self._build_entry(user_id, rows)
        self._cache[key] = entry
        return entry

    def rebuild_user_index(self, user_id: int) -> int:
        """Rebuild and persist the FAISS index from SQLite. Returns chunk count."""
        with self._lock:
            rows = self._eligible_rows(user_id)
            ids = [row.id for row in rows]
            if not rows:
                self._cache.pop(self._key(user_id), None)
                self._remove_files(self._user_dir(user_id))
                return 0
            entry = self._build_entry(user_id, rows)
            self._cache[self._key(user_id)] = entry
            return len(entry["chunk_ids"])

    def invalidate(self, user_id: int) -> None:
        with self._lock:
            self._cache.pop(self._key(user_id), None)

    def search(self, user_id: int, query_vector: list[float], top_k: int) -> list[tuple[DocumentChunk, float]]:
        """Return up to top_k (chunk, cosine similarity) pairs for one user."""
        with self._lock:
            ids = self._eligible_ids(user_id)
            if not ids:
                self._cache.pop(self._key(user_id), None)
                return []
            key = self._key(user_id)
            entry = self._cache.get(key)
            if entry is None or entry["chunk_ids"] != ids:
                rows = self._eligible_rows(user_id)
                entry = self._entry_for(user_id, ids, rows)
            if entry is None or entry["index"].ntotal == 0:
                return []
            query = np.asarray([query_vector], dtype=np.float32)
            faiss.normalize_L2(query)
            limit = min(max(1, top_k), entry["index"].ntotal)
            scores, indices = entry["index"].search(query, limit)

            wanted_ids: list[int] = []
            hits: list[tuple[int, float]] = []
            for position, score in zip(indices[0], scores[0]):
                if position < 0:
                    continue
                chunk_id = entry["chunk_ids"][int(position)]
                wanted_ids.append(chunk_id)
                hits.append((chunk_id, float(score)))
            if not hits:
                return []

            rows = db.session.execute(
                db.select(DocumentChunk)
                .options(joinedload(DocumentChunk.document))
                .where(DocumentChunk.id.in_(wanted_ids))
            ).scalars().all()
            rows_by_id = {row.id: row for row in rows}
            results: list[tuple[DocumentChunk, float]] = []
            for chunk_id, score in hits:
                chunk = rows_by_id.get(chunk_id)
                if chunk is not None:
                    results.append((chunk, score))
            return results


_vector_store = VectorStore()


def get_vector_store() -> VectorStore:
    return _vector_store
