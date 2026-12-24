"""Per-company vector store on top of the database. Text and vectors are stored encrypted with the company's key.

Search decrypts one company's vectors into memory (cached, rebuilt when chunks change). Fine for small and mid-size
companies. TODO paid tier: pgvector/Qdrant for very large collections.

Each company remembers which search model built its index. If the model changes, run: frontdesk reindex
"""
import numpy as np
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from frontdesk.ai import get_embedder
from frontdesk.db.models import Chunk, Company
from frontdesk.security.vault import get_vault

_cache: dict[int, tuple[tuple, list[int], np.ndarray]] = {}


class IndexMismatch(RuntimeError):
    """The company's search index was built with a different search model. Run: frontdesk reindex"""


def _check(s: Session, company_id: int) -> None:
    built = s.scalar(select(Company.index_embedder).where(Company.id == company_id))
    if built and built != get_embedder().id:
        raise IndexMismatch(f"Index built with {built}, current search model is {get_embedder().id}. Run: frontdesk reindex")


def _encrypt_vec(v, company_id: int, vec) -> bytes:
    return v.encrypt(company_id, vec.astype(np.float32).tobytes())


def add(s: Session, company_id: int, document_id: int, texts: list[str]) -> None:
    _check(s, company_id)
    emb, v = get_embedder(), get_vault()
    for t, e in zip(texts, emb.embed(texts), strict=True):
        s.add(Chunk(company_id=company_id, document_id=document_id, text_enc=v.enc_text(company_id, t), emb_enc=_encrypt_vec(v, company_id, e)))
    s.execute(update(Company).where(Company.id == company_id, Company.index_embedder.is_(None)).values(index_embedder=emb.id))
    s.flush()


def _matrix(s: Session, company_id: int):
    stamp = tuple(s.execute(select(func.count(Chunk.id), func.coalesce(func.max(Chunk.id), 0)).where(Chunk.company_id == company_id)).one())
    hit = _cache.get(company_id)
    if hit and hit[0] == stamp:
        return hit[1], hit[2]
    v = get_vault()
    rows = s.execute(select(Chunk.id, Chunk.emb_enc).where(Chunk.company_id == company_id).order_by(Chunk.id)).all()
    ids = [r[0] for r in rows]
    mat = np.vstack([np.frombuffer(v.decrypt(company_id, r[1]), dtype=np.float32) for r in rows]) if rows else np.zeros((0, 1))
    _cache[company_id] = (stamp, ids, mat)
    return ids, mat


def search(s: Session, company_id: int, query: str, k: int = 5) -> list[dict]:
    _check(s, company_id)
    ids, mat = _matrix(s, company_id)                       # only this company's rows are ever loaded
    if not ids:
        return []
    q = get_embedder().embed([query])[0]
    if mat.shape[1] != q.shape[0]:
        raise IndexMismatch("Search index has a different size than the current search model. Run: frontdesk reindex")
    scores = mat @ q
    v, out = get_vault(), []
    for i in np.argsort(-scores)[:k]:
        c = s.scalar(select(Chunk).where(Chunk.id == ids[i], Chunk.company_id == company_id))
        out.append({"text": v.dec_text(company_id, c.text_enc), "score": float(scores[i]), "document_id": c.document_id})
    return out


def all_text(s: Session, company_id: int) -> str:
    v = get_vault()
    return "\n".join(v.dec_text(company_id, t) for t in s.scalars(select(Chunk.text_enc).where(Chunk.company_id == company_id).order_by(Chunk.id)))


def reindex(s: Session, company_id: int, batch: int = 64) -> int:
    """Re-reads every stored chunk and rebuilds its vector with the CURRENT search model. Returns the number of chunks."""
    v, emb = get_vault(), get_embedder()
    rows = s.scalars(select(Chunk).where(Chunk.company_id == company_id).order_by(Chunk.id)).all()
    for i in range(0, len(rows), batch):
        part = rows[i:i + batch]
        for row, vec in zip(part, emb.embed([v.dec_text(company_id, r.text_enc) for r in part]), strict=True):
            row.emb_enc = _encrypt_vec(v, company_id, vec)
    s.execute(update(Company).where(Company.id == company_id).values(index_embedder=emb.id))
    s.flush()
    clear_cache(company_id)
    return len(rows)


def clear_cache(company_id: int | None = None) -> None:
    _cache.pop(company_id, None) if company_id else _cache.clear()
