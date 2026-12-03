"""Bounded document administration over the existing Chroma chunk metadata.

The shared write lock coordinates this application process only. Unverifiable
legacy or partially written records remain visible but cannot be deleted here.
"""
import re

from tooling.knowledge_chunks import LEGACY_CHUNKING, MARKDOWN_CHUNKING, content_version, evidence_id


class DocumentMissing(LookupError):
    pass


class DocumentConflict(ValueError):
    pass


class DocumentLimit(ValueError):
    pass


def valid_digest(value):
    return isinstance(value, str) and re.fullmatch(r'[0-9a-f]{64}', value) is not None


def chunk_storage_id(document_id, publication, index, edition=None):
    if edition:
        return f'{document_id}:{edition}:{index}'
    # Chunk zero doubles as the durable publication pointer. Older collections
    # store every chunk at document_id:index and have no publication metadata.
    if index == 0 or not publication:
        return f'{document_id}:{index}'
    return f'{document_id}:{publication}:{index}'


def published_chunk(storage_id, meta, head):
    if head is None or head.get('deleted'):
        return False
    index = meta.get('chunk_index')
    if type(index) is not int or index < 0:
        return False
    if type(head.get('total_chunks')) is int and index >= head['total_chunks']:
        return False
    title = meta.get('title')
    same_title = (isinstance(title, str) and content_version(title) == head['title_hash']
                  if 'title_hash' in head else title == head.get('title'))
    return (meta.get('edition') == head.get('edition')
            and meta.get('publication') == head.get('publication')
            and meta.get('version') == head.get('version')
            and same_title
            and storage_id == chunk_storage_id(meta.get('document_id'), meta.get('publication'), index, meta.get('edition')))


def published_rows(rows, other_heads=None, *, inspect_legacy=False):
    """Select one edition per document from a single Chroma read."""
    heads = {m['document_id']: m for sid, m, _ in rows
             if valid_digest(m.get('document_id')) and sid == f'{m["document_id"]}:0'}
    heads.update(other_heads or {})
    return [(sid, m, value) for sid, m, value in rows
            if m.get('superseded_by') not in heads and (
                not valid_digest(m.get('document_id')) or published_chunk(sid, m, heads.get(m['document_id']))
                or (inspect_legacy and not m.get('publication') and
                    not heads.get(m['document_id'], {}).get('publication') and
                    not heads.get(m['document_id'], {}).get('deleted')))]


class KnowledgeDocuments:
    DOCUMENT_SCAN_LIMIT = 5000

    def _document_rows(self, document_id=None, *, content=False):
        kwargs = dict(include=['metadatas', 'documents'] if content else ['metadatas'],
                      limit=self.DOCUMENT_SCAN_LIMIT + 1)
        if document_id is not None:
            kwargs['where'] = {'document_id': document_id}
        result = self._collection.get(**kwargs)
        if len(result['ids']) > self.DOCUMENT_SCAN_LIMIT:
            raise DocumentLimit('知识片段超过管理界面扫描上限')
        docs = result.get('documents') if content else None
        return [(storage_id, meta or {}, docs[i] if docs else None)
                for i, (storage_id, meta) in enumerate(zip(result['ids'], result['metadatas']))]

    def _visible_document_rows(self, stored, *, single=False, journal_heads=None):
        replacements = {}
        if single:
            targets = sorted({f'{m["superseded_by"]}:0' for _, m, _ in stored if m.get('superseded_by')})
            replacements = {m['document_id']: m for _, m, _ in self._fetch_by_ids(targets, content=False)}
        replacements.update(self._journal_heads(stored) if journal_heads is None else journal_heads)
        return published_rows(stored, replacements, inspect_legacy=True)

    @staticmethod
    def _describe_document(document_id, rows):
        versions = {meta.get('version') for _, meta, _ in rows if valid_digest(meta.get('version'))}
        version = next(iter(versions)) if len(versions) == 1 else None
        indices = [m.get('chunk_index') for _, m, _ in rows]
        titles = [m.get('title') for _, m, _ in rows]
        strategies = [m.get('chunk_strategy', LEGACY_CHUNKING) for _, m, _ in rows]
        strategy = strategies[0] if strategies and all(s == strategies[0] for s in strategies) else None
        if strategy not in (LEGACY_CHUNKING, MARKDOWN_CHUNKING):
            strategy = None
        complete = (bool(rows) and version is not None and strategy is not None and
                    all(isinstance(t, str) and t.strip() and t == titles[0] for t in titles) and
                    all(type(i) is int and i >= 0 for i in indices) and
                    sorted(indices) == list(range(len(rows))) and
                    all(m.get('version') == version and type(m.get('total_chunks')) is int and
                        m['total_chunks'] == len(rows) and storage_id == chunk_storage_id(
                            document_id, m.get('publication'), m["chunk_index"], m.get('edition'))
                        for storage_id, m, _ in rows))
        title = next((t for t in titles if isinstance(t, str) and t.strip()), '未命名资料')
        # Each edition has a fresh ID even when the same material is reimported.
        # Hash it to preserve the delete API's existing 64-character contract.
        edition = rows[0][1].get('edition')
        preview_version = content_version(edition) if edition else rows[0][1].get('publication') or version
        return dict(document_id=document_id, title=title, version=preview_version, content_version=version,
                    chunk_strategy=strategy, chunk_count=len(rows), deletable=bool(complete),
                    restriction='' if complete else '身份、版本或片段信息不完整，仅可查看，请核验后重新导入。')

    def list_documents(self):
        with self._write_lock:
            groups, unmanaged = {}, []
            for row in self._visible_document_rows(self._document_rows()):
                storage_id, meta, _ = row
                document_id = meta.get('document_id')
                if valid_digest(document_id):
                    groups.setdefault(document_id, []).append(row)
                else:
                    unmanaged.append(dict(title=str(meta.get('title') or '未命名资料'), storage_id=storage_id))
            documents = [self._describe_document(i, rows) for i, rows in groups.items()]
            documents.sort(key=lambda d: (d['title'], d['document_id']))
            return dict(documents=documents, unmanaged_chunks=unmanaged)

    def get_document(self, document_id):
        if not valid_digest(document_id):
            raise ValueError('无效的文档身份')
        with self._write_lock:
            for _ in range(3):
                before = self._journal_heads([], document_ids=[document_id]).get(document_id)
                stored = self._document_rows(document_id, content=True)
                after = self._journal_heads(stored, document_ids=[document_id])
                if before == after.get(document_id):
                    rows = self._visible_document_rows(stored, single=True, journal_heads=after)
                    break
            else:
                raise RuntimeError('文档正在更新，请重试')
            if not rows:
                raise DocumentMissing('文档不存在')
            result = self._describe_document(document_id, rows)
            rows.sort(key=lambda row: (row[1].get('chunk_index') if type(row[1].get('chunk_index')) is int else self.DOCUMENT_SCAN_LIMIT, row[0]))
            # A damaged legacy group without a publication pointer may contain
            # several versions. Keep the diagnosis visible without mixing their text.
            if len({m.get('version') for _, m, _ in rows}) > 1:
                rows = published_rows(rows)
            result['chunks'] = [dict(chunk_index=m.get('chunk_index'),
                                     chunk_id=evidence_id(document_id, m.get('version', ''), m.get('chunk_index', 0))
                                     if valid_digest(m.get('version')) and type(m.get('chunk_index')) is int else '',
                                     content=text) for _, m, text in rows]
            return result

    def delete_document(self, document_id, expected_version):
        if not valid_digest(document_id) or not valid_digest(expected_version):
            raise ValueError('无效的文档身份或版本')
        with self._write_lock:
            write = self._publication_write()
            stored = self._document_rows(document_id)
            rows = self._visible_document_rows(stored, single=True)
            if not rows:
                head = write.journal.heads([document_id]).get(document_id)
                if not head or not head.get('deleted') or head.get('preview') != expected_version:
                    raise DocumentMissing('文档不存在')
                count = head['removed_count']
            else:
                current = self._describe_document(document_id, rows)
                if not current['deletable'] or current['version'] != expected_version:
                    raise DocumentConflict('文档已变化或片段信息不完整，请刷新核验后再删除')
                count = len(rows)
            aliases = self._collection.get(where={'superseded_by': document_id}, include=['metadatas'])['ids']
            active = {sid for sid, _, _ in rows}
            retired = {sid for sid, _, _ in stored if sid not in active} | set(aliases)
            write.publish(dict(document_id=document_id, deleted=True, preview=expected_version, removed_count=count))
            self._delete_chunks(retired)
            self._delete_chunks(active)
            invalidate = getattr(self, "_invalidate_lexical_index", None)
            if invalidate is not None:
                invalidate()
            return count
