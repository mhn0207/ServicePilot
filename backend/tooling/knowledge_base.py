"""
RAG 知识库 —— 基于 ChromaDB 的真实检索实现。

功能：
  1. 文档导入：将文本切片后存入 ChromaDB（自动生成 Embedding）
  2. 语义检索：根据 query 从知识库中检索最相关的文档片段
  3. 与 MCP 工具框架集成：作为 knowledge_search 工具的真实 handler

ChromaDB 在这里的角色：
  - memory/ 中用于存储对话记忆（情景记忆 + 用户画像）
  - 这里用于存储知识库文档（RAG 检索）
  两者是不同的 collection，互不干扰。
"""
import asyncio
import inspect
import json
import logging
import os
import threading
from uuid import uuid4
from typing import Any, Callable, Dict, List, Optional

import chromadb
from tooling.knowledge_chunks import (
    LEGACY_CHUNKING, ChunkStrategy, chunk_text, content_version, document_identity, evidence_id,
)
from tooling.lexical_index import LexicalIndex
from tooling.retrieval_ranking import RetrievalRanking
from core.env import env_bool, is_production
from core.concurrency import LeaseLostError
from core.storage_health import ChromaHealthProbe
from tooling.knowledge_documents import (
    KnowledgeDocuments, chunk_storage_id, published_chunk, published_rows, valid_digest,
)
from tooling.knowledge_publications import PublicationJournal, active_publication

logger = logging.getLogger(__name__)
_UNSET = object()


class KnowledgeBase(RetrievalRanking, KnowledgeDocuments):
    """
    基于 ChromaDB 的 RAG 知识库。

    ChromaDB 内置了 Embedding 模型（all-MiniLM-L6-v2），
    调用 add() 时自动生成向量，query() 时自动做语义匹配。
    不需要额外调用 Anthropic Embeddings API。
    """

    COLLECTION_NAME = "knowledge_base"
    _INDEX_SCAN_BATCH = 1000

    def __init__(
        self,
        chroma_host: str = "localhost",
        chroma_port: int = 8000,
        chroma_path: str = "./data/chroma",
        revision_provider: Optional[Callable[[], Any]] = None,
        lexical_candidate_limit: Optional[int] = None,
    ):
        # 优先连接独立 ChromaDB 服务；默认 embedding_function 在客户端生成向量。
        self._write_lock = threading.RLock()
        self._index_lock = threading.RLock()
        self._revision_provider = revision_provider
        self._lexical_candidate_limit = lexical_candidate_limit
        self._lexical_index: Optional[LexicalIndex] = None
        self._published_count: Optional[tuple[str, int]] = None
        self._use_server = False
        try:
            # HttpClient 默认也会初始化 ChromaDB telemetry；显式关闭避免 posthog 兼容性错误日志。
            self._client = chromadb.HttpClient(
                host=chroma_host,
                port=chroma_port,
                settings=chromadb.Settings(anonymized_telemetry=False),
            )
            self._client.heartbeat()
            self._use_server = True
            logger.info(f"知识库 ChromaDB 已连接: {chroma_host}:{chroma_port}")
        except Exception as ex:
            if is_production():
                raise RuntimeError("生产环境知识库 ChromaDB 不可用，禁止切换到本地库") from ex
            logger.info(f"知识库 ChromaDB 服务不可用，使用本地模式: {chroma_path}")
            self._client = chromadb.PersistentClient(
                path=chroma_path,
                settings=chromadb.Settings(anonymized_telemetry=False),
            )

        # 不传 embedding_function 时使用 ChromaDB 客户端默认模型；
        # Docker 已预下载模型，本地运行首次使用可能触发下载。
        self._collection = self._client.get_or_create_collection(
            name=self.COLLECTION_NAME,
            metadata={"description": "ServicePilot RAG 知识库", "hnsw:space": "cosine"},
        )
        self._journal = PublicationJournal(self._client.get_or_create_collection(
            name=f"{self.COLLECTION_NAME}_publications", embedding_function=None,
        ))
        self._health_probe = ChromaHealthProbe(
            self._collection, host=chroma_host if self._use_server else None, port=chroma_port,
            api_path=self._client.get_settings().chroma_server_api_default_path if self._use_server else '/api/v2',
        )

        # 如果知识库为空，导入默认文档
        seed_demo = env_bool("SERVICEPILOT_SEED_DEMO_DOCS", True)
        if not is_production() and seed_demo and self._collection.count() == 0:
            seed = self._journal.begin_initial_seed()
            if seed is not None:
                token = active_publication.set(seed)
                try:
                    self._load_default_docs()
                except LeaseLostError:
                    logger.info("已有其他知识库变更，停止自动导入示例")
                finally:
                    active_publication.reset(token)

    # ── 文档管理 ──────────────────────────────────────────────────────────────

    def add_documents(self, documents: List[Dict[str, str]]) -> int:
        """
        批量导入文档到知识库。

        documents 格式: [{"title": "...", "content": "..."}, ...]
        长文档会自动切片（每片至多 500 字），可按文档指定 chunk_strategy。
        """
        # 相同文档身份在同一批次只采用最后一个版本，避免重复 ID。
        prepared = {}
        for doc in documents:
            title, content = doc.get("title", ""), doc.get("content", "")
            if not isinstance(title, str) or not isinstance(content, str):
                raise ValueError("文档 title 和 content 必须是字符串")
            if not title.strip() or not content.strip():
                raise ValueError("文档标题和内容不能为空")
            explicit_id = doc.get("document_id")
            if explicit_id is not None and (not isinstance(explicit_id, str) or not explicit_id.strip()):
                raise ValueError("document_id 必须是非空字符串")
            strategy = doc.get("chunk_strategy", LEGACY_CHUNKING)
            identity = document_identity(title, explicit_id, strategy=strategy)
            prepared[identity] = (title, content, strategy)

        # Reject the entire input before any existing publication is replaced.
        plans = []
        for identity, (title, content, strategy) in prepared.items():
            chunks = self._chunk_text(content, strategy=strategy)
            if not chunks:
                raise ValueError("文档没有可导入的片段")
            plans.append((identity, title, content_version(content), strategy, chunks))
        count = 0
        with self._write_lock:
            try:
                write = self._publication_write()
                for identity, title, version, strategy, chunks in plans:
                    document_id = content_version(identity)
                    publication = content_version(json.dumps([title, version, chunks], ensure_ascii=False))
                    edition = uuid4().hex
                    ids = [chunk_storage_id(document_id, publication, i, edition) for i in range(len(chunks))]
                    existing = self._collection.get(where={"document_id": document_id}, include=["metadatas"])
                    old_ids = set(existing["ids"])
                    legacy_ids = set()
                    if strategy == LEGACY_CHUNKING:
                        # 旧片段只归入 legacy 命名空间，并且必须能验证归属。
                        kind, value = json.loads(identity)
                        explicit = kind == "explicit"
                        if not explicit or not value.startswith("title:"):
                            legacy_id = content_version(value if explicit else f"title:{title}")
                            previous = self._collection.get(where={"document_id": legacy_id}, include=["metadatas"])
                            legacy_ids.update(i for i, meta in zip(previous["ids"], previous["metadatas"])
                                           if meta and meta.get("title") == title
                                           and meta.get("chunk_strategy", LEGACY_CHUNKING) == LEGACY_CHUNKING)
                        if not explicit:
                            # 兼容旧版只有 title/chunk_index 元数据的片段。
                            legacy = self._collection.get(where={"title": title}, include=["metadatas"])
                            legacy_ids.update(i for i, meta in zip(legacy["ids"], legacy["metadatas"])
                                           if not (meta or {}).get("document_id"))
                    metadata = [
                        {"title": title, "document_id": document_id, "version": version,
                         "publication": publication, "chunk_strategy": strategy, "edition": edition,
                         "chunk_index": i, "total_chunks": len(chunks)}
                        for i in range(len(chunks))
                    ]
                    # Every chunk, including chunk zero, is private to this edition until the
                    # journal accepts the writer's exact successor slot.
                    batch_size = self._mutation_batch_size()
                    for start in range(0, len(chunks), batch_size):
                        page = slice(start, start + batch_size)
                        self._collection.upsert(ids=ids[page], documents=chunks[page], metadatas=metadata[page])
                    if legacy_ids:
                        aliases = sorted(legacy_ids)
                        for start in range(0, len(aliases), batch_size):
                            batch = aliases[start:start + batch_size]
                            self._collection.update(ids=batch, metadatas=[{"superseded_by": document_id} for _ in batch])
                    try:
                        write.publish(dict(document_id=document_id, edition=edition, publication=publication,
                                           version=version, total_chunks=len(chunks), title_hash=content_version(title)))
                    except LeaseLostError:
                        # A confirmed loser owns only its private staging IDs. Never
                        # clean up a previous publication or a newer worker's rows.
                        try:
                            self._delete_chunks(ids)
                        except Exception as ex:
                            logger.warning("暂存片段清理失败，下次导入时重试: %s", type(ex).__name__)
                        raise
                    stale = (old_ids - set(ids)) | legacy_ids
                    self._delete_chunks(stale)
                    count += len(chunks)
            finally:
                self._invalidate_lexical_index()
        logger.info("知识库写入 %s 个文档片段", count)
        return count

    def _publication_write(self):
        journal = self._journal
        write = active_publication.get()
        if write is not None and write.journal is journal:
            return write
        return journal.begin()

    def _mutation_batch_size(self):
        client = getattr(self, "_client", None)
        maximum = client.get_max_batch_size() if client is not None else self._INDEX_SCAN_BATCH
        return min(maximum, self._INDEX_SCAN_BATCH)

    def _delete_chunks(self, ids):
        ids = sorted(ids)
        if ids:
            size = self._mutation_batch_size()
            for start in range(0, len(ids), size):
                self._collection.delete(ids=ids[start:start + size])

    def _journal_heads(self, rows, *, document_ids=()):
        journal = getattr(self, "_journal", None)
        if journal is None:
            return {}
        identities = set(document_ids)
        identities.update(key for _, m, _ in rows for key in (m.get("document_id"), m.get("superseded_by"))
                          if valid_digest(key))
        return journal.heads(identities)

    async def add_documents_async(self, documents: List[Dict[str, str]]) -> int:
        """异步导入文档；ChromaDB 客户端为同步实现，因此放入线程池执行。"""
        return await asyncio.to_thread(self.add_documents, documents)

    def _get_index_lock(self) -> threading.RLock:
        lock = getattr(self, "_index_lock", None)
        if lock is None:
            lock = threading.RLock()
            self._index_lock = lock
        return lock

    def _invalidate_lexical_index(self) -> None:
        with self._get_index_lock():
            self._lexical_index = None
            self._published_count = None

    def _resolve_sync_revision(self) -> Optional[str]:
        provider = getattr(self, "_revision_provider", None)
        if provider is None or inspect.iscoroutinefunction(provider):
            return None
        try:
            value = provider()
        except Exception as ex:
            logger.warning("读取知识库版本失败，回退即时词面检索: %s", type(ex).__name__)
            return None
        if inspect.isawaitable(value):
            if inspect.iscoroutine(value):
                value.close()
            return None
        return value if isinstance(value, str) and value and not value.startswith("dirty:") else None

    async def _resolve_async_revision(self) -> Optional[str]:
        provider = getattr(self, "_revision_provider", None)
        if provider is None:
            return None
        try:
            value = provider()
            if inspect.isawaitable(value):
                value = await value
        except Exception as ex:
            logger.warning("异步读取知识库版本失败，回退即时词面检索: %s", type(ex).__name__)
            return None
        return value if isinstance(value, str) and value and not value.startswith("dirty:") else None

    def _scan_collection_rows(self, *, content=True) -> List[tuple]:
        rows: List[tuple] = []
        offset = 0
        seen_ids: set[str] = set()
        include = ["metadatas", "documents"] if content else ["metadatas"]
        while True:
            try:
                batch = self._collection.get(
                    include=include,
                    limit=self._INDEX_SCAN_BATCH,
                    offset=offset,
                )
            except TypeError:
                if offset > 0:
                    break
                batch = self._collection.get(include=include)
                ids = batch.get("ids") or []
                docs = batch.get("documents") or []
                metas = batch.get("metadatas") or []
                for idx, sid in enumerate(ids):
                    if sid not in seen_ids:
                        seen_ids.add(sid)
                        rows.append((sid, (metas[idx] or {}) if idx < len(metas) else {}, docs[idx] if idx < len(docs) else None))
                break
            ids = batch.get("ids") or []
            docs = batch.get("documents") or []
            metas = batch.get("metadatas") or []
            added = 0
            for idx, sid in enumerate(ids):
                if sid not in seen_ids:
                    seen_ids.add(sid)
                    rows.append((sid, (metas[idx] or {}) if idx < len(metas) else {}, docs[idx] if idx < len(docs) else None))
                    added += 1
            if len(ids) < self._INDEX_SCAN_BATCH or added == 0:
                break
            offset += len(ids)
        return published_rows(rows, self._journal_heads(rows))

    def _sync_lexical_index(self, revision: str) -> LexicalIndex:
        with self._get_index_lock():
            current = getattr(self, "_lexical_index", None)
            if current is not None and current.revision == revision:
                return current
            rows = self._scan_collection_rows()
            rebuilt = LexicalIndex.build(revision, ((sid, doc, meta) for sid, meta, doc in rows), previous=current)
            self._lexical_index = rebuilt
            return rebuilt

    def _fetch_by_ids(self, ids, *, content=True):
        rows = []
        for start in range(0, len(ids), self._INDEX_SCAN_BATCH):
            batch_ids = ids[start:start + self._INDEX_SCAN_BATCH]
            batch = self._collection.get(ids=batch_ids, include=["documents", "metadatas"] if content else ["metadatas"])
            rows.extend(zip(batch["ids"], batch["metadatas"], batch["documents"] if content else [None] * len(batch["ids"])))
        return rows

    def _published_search_rows(self, rows):
        # Vector and lexical reads can straddle a publication or deletion. Check one
        # current head per document after both reads. Recheck unversioned legacy IDs
        # themselves: migration can remove them before publishing a replacement.
        lookup = set()
        for sid, meta, _ in rows:
            if meta.get("superseded_by"):
                lookup.add(f'{meta["superseded_by"]}:0')
            if valid_digest(meta.get("document_id")):
                lookup.add(f'{meta["document_id"]}:0')
            elif sid:
                lookup.add(sid)
        current = {sid: m for sid, m, _ in self._fetch_by_ids(sorted(lookup), content=False)}
        current.update({f"{doc}:0": head for doc, head in self._journal_heads(rows).items()})
        visible = []
        for sid, meta, item in rows:
            document_id = meta.get("document_id")
            if meta.get("superseded_by") and f'{meta["superseded_by"]}:0' in current:
                continue
            if valid_digest(document_id):
                head = current.get(f"{document_id}:0")
                if not published_chunk(sid, meta, head) or meta.get("superseded_by") != head.get("superseded_by"):
                    continue
            elif sid and (sid not in current or (current[sid] or {}) != meta):
                continue
            visible.append(item)
        return visible

    @staticmethod
    def _search_row(sid, meta, text):
        meta = meta or {}
        doc, version, index = meta.get("document_id", ""), meta.get("version", ""), meta.get("chunk_index", 0)
        if not sid and valid_digest(doc):
            sid = chunk_storage_id(doc, meta.get("publication"), index, meta.get("edition"))
        item = {"title": meta.get("title", ""), "content": text, "chunk": index,
                "document_id": doc, "version": version, "chunk_id": evidence_id(doc, version, index)}
        return sid, meta, item

    def _vector_rows(self, query, limit):
        result = self._collection.query(query_texts=[query], n_results=limit)
        docs = (result.get("documents") or [[]])[0]
        if not docs:
            return []
        ids = (result.get("ids") or [[None] * len(docs)])[0]
        rows = []
        for sid, meta, text, distance in zip(ids, result["metadatas"][0], docs, result["distances"][0]):
            row = self._search_row(sid, meta, text)
            row[2]["score"] = round(max(0.0, min(1.0, 1.0 - float(distance))), 4)
            rows.append(row)
        return rows

    def _lexical_rows(self, query, terms, revision, limit, vector_ids):
        if revision is not None:
            index = self._sync_lexical_index(revision)
            ids = [sid for sid in index.query_candidates(query, limit=limit) if sid not in vector_ids]
            return self._fetch_by_ids(ids)
        clauses = [{"$contains": term} for term in terms]
        result = self._collection.get(
            where_document=clauses[0] if len(clauses) == 1 else {"$or": clauses},
            include=["documents", "metadatas"],
        )
        docs = result.get("documents") or []
        return zip(result.get("ids") or [None] * len(docs), result.get("metadatas") or [], docs)

    def search(
        self,
        query: str,
        top_k: int = 5,
        *,
        revision: Optional[str] = _UNSET,  # type: ignore[assignment]
        lexical_limit: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """
        向量与词面混合检索；先按相关性计分，再截取 Top-K。
        """
        if type(top_k) is not int or not 1 <= top_k <= 20:
            raise ValueError("top_k 必须是 1–20 的整数")
        if not isinstance(query, str) or not query.strip() or len(query) > 2000:
            raise ValueError("query 必须是 1–2000 字符的非空文本")
        count = self._collection.count()
        if not count:
            return []
        resolved = self._resolve_sync_revision() if revision is _UNSET else revision
        if not isinstance(resolved, str) or not resolved or resolved.startswith("dirty:"):
            resolved = None

        target = min(max(20, top_k * 3), count)
        window = target
        vector_rows = self._vector_rows(query, window)
        terms = list(dict.fromkeys(self._search_terms(query)))[:64]
        use_hybrid = count > 1 and bool(terms)
        lexical_rows = []
        if use_hybrid:
            cap = lexical_limit if lexical_limit is not None else getattr(self, "_lexical_candidate_limit", None)
            if cap is None:
                cap = max(200, top_k * 20)
            try:
                raw = self._lexical_rows(query, terms, resolved, cap, {sid for sid, _, _ in vector_rows})
                lexical_rows = [self._search_row(sid, meta, text) for sid, meta, text in raw]
            except Exception as ex:
                logger.warning("词面召回不可用，保留向量结果: %s", type(ex).__name__)
                use_hybrid = False

        while True:
            visible = self._published_search_rows(vector_rows + lexical_rows)
            items = [item for item in visible if "score" in item]
            if len(items) >= target or len(vector_rows) < window or window >= count:
                break
            # Retired rows left by an interrupted cleanup can fill Chroma's
            # nearest-N window. Expand only while they displace published hits.
            window = min(count, 2 * window)
            vector_rows = self._vector_rows(query, window)
        if not use_hybrid:
            return items[:top_k]
        candidates = {}
        for item in visible:
            key = (item["document_id"], item["title"], item["chunk"], item["content"])
            candidates.setdefault(key, item)
        return self._hybrid_rank(query, list(candidates.values()), items)[:top_k]

    async def search_async(self, query: str, top_k: int = 5) -> List[Dict[str, Any]]:
        """异步检索；ChromaDB 客户端为同步实现，因此放入线程池执行。"""
        before_rev = await self._resolve_async_revision()
        previous_index = getattr(self, "_lexical_index", None)
        result = await asyncio.to_thread(self.search, query, top_k, revision=before_rev)
        if before_rev is not None and previous_index is not getattr(self, "_lexical_index", None):
            after_rev = await self._resolve_async_revision()
            if after_rev != before_rev:
                self._invalidate_lexical_index()
                result = await asyncio.to_thread(self.search, query, top_k, revision=after_rev)
        return result

    @property
    def doc_count(self) -> int:
        return len(self._scan_collection_rows(content=False))

    def _count_for_revision(self, revision: Optional[str]) -> int:
        if revision is None:
            return self.doc_count
        with self._get_index_lock():
            cached = getattr(self, "_published_count", None)
            if cached is not None and cached[0] == revision:
                return cached[1]
            count = self.doc_count
            self._published_count = (revision, count)
            return count

    async def doc_count_async(self) -> int:
        """只在共享知识版本稳定时复用已发布片段数。"""
        revision = await self._resolve_async_revision()
        if revision is not None:
            cached = getattr(self, "_published_count", None)
            if cached is not None and cached[0] == revision:
                return cached[1]
        count = await asyncio.to_thread(self._count_for_revision, revision)
        if revision is not None and await self._resolve_async_revision() != revision:
            # A publication crossed the paged scan. Read current rows again.
            return await asyncio.to_thread(lambda: self.doc_count)
        return count

    async def check_health(self) -> bool:
        return await self._health_probe.check()

    # ── MCP 工具 handler ─────────────────────────────────────────────────────

    async def search_handler(self, params: Dict[str, Any], context: Any) -> List[Dict]:
        """
        作为 MCP 工具的 handler 注册。

        MCPToolManager.register(Tool(
            name="knowledge_search",
            handler=kb.search_handler,
            ...
        ))
        """
        query = params.get("query", "")
        top_k = params.get("top_k", 5)
        return await self.search_async(query, top_k=top_k)

    # ── 内部方法 ──────────────────────────────────────────────────────────────

    def _chunk_text(self, text: str, chunk_size: int = 500, *,
                    strategy: ChunkStrategy = LEGACY_CHUNKING) -> List[str]:
        return chunk_text(text, chunk_size, strategy=strategy)

    def _load_default_docs(self) -> None:
        """导入企业服务协同示例知识（仅用于开发演示）。"""
        from pathlib import Path
        corpus = Path(__file__).resolve().parents[1] / "data" / "demo_docs" / "sample_knowledge.json"
        default_docs = json.loads(corpus.read_text(encoding="utf-8"))
        self.add_documents(default_docs)
        logger.info(f"已导入默认知识库: {len(default_docs)} 篇文档")
