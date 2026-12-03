"""In-memory stand-in for Chroma metadata calls. Real Chroma contract tests live alongside it."""
from tooling.knowledge_publications import PublicationJournal


class MetadataCollection:
    def __init__(self):
        self.rows = {}

    def add(self, ids, embeddings, metadatas):
        for sid, metadata in zip(ids, metadatas):
            self.rows.setdefault(sid, dict(metadata))

    def get(self, *, ids=None, where=None, include=None):
        if ids is not None:
            entries = [self.rows[sid] for sid in ids if sid in self.rows]
        else:
            docs = set(where['document_id']['$in'])
            entries = [m for m in self.rows.values() if m.get('document_id') in docs]
        return {'metadatas': entries}


def journal_for(collection):
    metadata = getattr(collection, '_test_publications', None)
    if metadata is None:
        metadata = MetadataCollection()
        # Real Chroma Collection is a Pydantic model with restricted attributes.
        object.__setattr__(collection, '_test_publications', metadata)
    return PublicationJournal(metadata)
