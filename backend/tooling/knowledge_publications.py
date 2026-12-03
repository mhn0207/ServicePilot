"""Durable, append-only publication order in the same Chroma store as the chunks."""
from contextvars import ContextVar
import threading
from uuid import uuid4

from core.concurrency import LeaseLostError
from core.knowledge_revision import PublicationUnconfirmed


active_publication = ContextVar("knowledge_publication", default=None)


class PublicationJournal:
    def __init__(self, collection):
        self.collection = collection
        self.last_seen = 0

    def _slot(self, sequence):
        result = self.collection.get(ids=[str(sequence)], include=["metadatas"])
        return next(iter(result["metadatas"]), None)

    def publication_token(self, sequence):
        record = self._slot(sequence)
        return record["token"] if record else None

    def _tip(self):
        # Slot IDs form a gapless sequence. Exponential search also bounds a cold
        # worker's reads after a long history, without relying on Chroma row order.
        low = self.last_seen
        high = low + 1
        while self._slot(high) is not None:
            low, high = high, high + 2 * (high - low)
        while high - low > 1:
            mid = (low + high) // 2
            if self._slot(mid) is None:
                high = mid
            else:
                low = mid
        return low

    def append(self, previous, metadata):
        sequence = previous + 1
        token = uuid4().hex
        # ADD preserves the first row at this ID. Never upsert/delete journal
        # rows: even a late HTTP write from a disconnected worker must lose.
        self.collection.add(ids=[str(sequence)], embeddings=[[1.0]],
                            metadatas=[dict(metadata, sequence=sequence, token=token)])
        winner = self._slot(sequence)
        if not winner:
            # The commit outcome is unknown; keep the private chunks for recovery.
            raise RuntimeError("未能核实知识库发布结果")
        if winner["token"] != token:
            raise LeaseLostError("知识库已有较新的写入，请刷新后重试")
        self.last_seen = max(self.last_seen, sequence)
        return sequence

    def begin(self):
        # A previous owner's in-flight publication can win the slot between the
        # tip read and our ADD. Retrying is safe only before any work is staged.
        for _ in range(3):
            try:
                return PublicationWrite(self, self.append(self._tip(), {"kind": "begin"}))
            except LeaseLostError:
                continue
        raise LeaseLostError("知识库正在发布其他变更，请刷新后重试")

    def begin_initial_seed(self):
        if self._slot(1) is not None:
            return None
        try:
            return PublicationWrite(self, self.append(0, {"kind": "begin"}))
        except LeaseLostError:
            return None

    def heads(self, identities):
        heads = {}
        identities = sorted(set(identities))
        for start in range(0, len(identities), 500):
            batch = identities[start:start + 500]
            result = self.collection.get(where={"document_id": {"$in": batch}}, include=["metadatas"])
            for meta in result["metadatas"]:
                key = meta["document_id"]
                if key not in heads or meta["sequence"] > heads[key]["sequence"]:
                    heads[key] = meta
        return heads


class PublicationWrite:
    def __init__(self, journal, sequence):
        self.journal = journal
        self.sequence = sequence
        self.unconfirmed_sequence = None
        self.closed = threading.Event()

    def publish(self, metadata):
        if self.closed.is_set():
            raise LeaseLostError("知识库写入已失效")
        self.unconfirmed_sequence = self.sequence + 1
        try:
            self.sequence = self.journal.append(self.sequence, metadata)
        except LeaseLostError:
            self.unconfirmed_sequence = None
            raise
        self.unconfirmed_sequence = None

    def revoke(self):
        self.closed.set()
        previous = self.sequence
        try:
            self.journal.append(previous, {"kind": "cancel"})
        except LeaseLostError:
            # Another claimant or a publication already occupied this exact slot.
            pass
        except Exception as ex:
            raise PublicationUnconfirmed(previous + 1) from ex
