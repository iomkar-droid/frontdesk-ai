"""Lead finder: company profile, lead sources, classifier, gap analysis, scoring and feedback.
Industries and keywords are learned from the documents and the market data, never hardcoded."""
import json
import re
from collections import Counter
from functools import lru_cache

import numpy as np
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from frontdesk import store, usage
from frontdesk.ai import get_embedder, get_llm
from frontdesk.company import get_company_settings, load_profile, store_profile
from frontdesk.db.models import Lead, LeadRun, Suppression
from frontdesk.security.vault import get_vault
from frontdesk.settings import ROOT, cfg
from frontdesk.text import tokens

MARKET_PATH = ROOT / "sample_data" / "market" / "market.json"


@lru_cache
def load_market() -> list[dict]:
    return json.loads(MARKET_PATH.read_text())


def phrase_in(phrase: str, seq: list[str]) -> bool:
    """The phrase must appear as adjacent words in the company's own text."""
    pt = tokens(phrase, keep_stop=True)
    n = len(pt)
    return n > 0 and any(seq[i:i + n] == pt for i in range(len(seq) - n + 1))


# ---------- Company profile ----------
def build_profile(s: Session, company) -> dict:
    text = store.all_text(s, company.id)
    country = get_company_settings(company).get("country") or company.country
    if not text:
        return {"industry": "unknown", "offerings": [], "keywords": [], "region": country, "ideal_customers": [], "strengths": [],
                "summary": "No documents yet.", "edited": False}
    market, emb = load_market(), get_embedder()
    toks, seq = tokens(text), tokens(text, keep_stop=True)
    inds = sorted({m["industry"] for m in market})
    cents = [emb.embed([i + " " + " ".join(m["description"] + " " + " ".join(m["has"]) for m in market if m["industry"] == i)])[0] for i in inds]
    sims = [float(emb.embed([text])[0] @ c) for c in cents]
    industry = inds[int(np.argmax(sims))] if max(sims) > 0.05 else "General business"
    vocab = {p for m in market for p in m["has"] + m["lacks"]}
    offerings = sorted(p for p in vocab if phrase_in(p, seq))
    keywords = [w for w, _ in Counter(t for t in toks if len(t) > 3).most_common(15)]
    buyers = sorted({m["industry"] for m in market if m["industry"] != industry and any(x in offerings for x in m["lacks"])})
    prof = {"industry": industry, "offerings": offerings, "keywords": keywords, "region": country, "ideal_customers": buyers,
            "strengths": offerings[:5], "summary": f"{company.name} appears to operate in {industry}.", "edited": False}
    llm = get_llm()
    if llm.name != "mock":                      # optional refinement with a real local model; silent fallback
        try:
            out = llm.complete("Reply with JSON only.", 'Return {"summary": "one sentence", "ideal_customers": ["..."]} for:\n' + text[:3000])
            j = json.loads(re.search(r"\{.*\}", out, re.S).group(0))
            prof["summary"] = j.get("summary", prof["summary"])
            prof["ideal_customers"] = j.get("ideal_customers") or buyers
        except Exception:
            pass
    return prof


def get_profile(s: Session, company, force: bool = False) -> dict:
    old = load_profile(company)
    if old and not company.profile_stale and not force:
        return old
    if old.get("edited") and not force:
        company.profile_stale = False
        return old
    p = build_profile(s, company)
    store_profile(s, company, p)
    return p


def save_profile_edit(s: Session, company, prof: dict) -> dict:
    keep = {k: prof.get(k) for k in ("industry", "offerings", "keywords", "region", "ideal_customers", "strengths", "summary")}
    keep["edited"] = True
    store_profile(s, company, keep)
    return keep


# ---------- PRIVACY: only short generic keywords ever leave the machine ----------
def build_queries(profile: dict, country: str) -> list[str]:
    vocab = {w for m in load_market() for w in tokens(" ".join(m["has"] + m["lacks"]) + " " + m["industry"])}
    generic = [o for o in profile.get("offerings", []) if all(t in vocab for t in tokens(o))][:3]
    ind = re.sub(r"[^A-Za-z ]", " ", profile.get("industry", "")).replace(" and ", " ").strip()
    qs = [f"{ind} companies {country}"] + [f"{o} {ind.split()[0] if ind else ''} {country}".strip() for o in generic]
    return [" ".join(q.split()[:8]) for q in qs]


# ---------- Lead sources ----------
class SampleSource:
    name = "sample"

    def fetch(self, queries, country, limit=200):
        return [dict(m, source_ref="sample:" + m["id"]) for m in load_market() if m["country"].lower() == country.lower()][:limit]


class RecordingSource(SampleSource):          # used by the privacy test
    def __init__(self):
        self.seen: list[str] = []

    def fetch(self, queries, country, limit=200):
        self.seen += queries
        return super().fetch(queries, country, limit)


def get_source():
    if cfg("lead_finder")["source"] == "web":
        from frontdesk.websource import WebSource
        return WebSource()
    return SampleSource()


# ---------- Gap analysis (grounded in the source text) ----------
def gap_analysis(rec: dict, offerings: list[str]) -> list[dict]:
    gaps, desc = [], rec.get("description", "")
    for lack in rec.get("lacks", []):
        if lack not in offerings:
            continue                                       # only gaps THIS company can fill
        m = re.search(r"[^.]*" + re.escape(lack) + r"[^.]*\.", desc, re.I)
        gaps.append({"gap": lack, "status": "verified" if m else "unverified",
                     "evidence": m.group(0).strip() if m else "Listed in the dataset but not stated in the source text."})
    return gaps


def pitch_points(name: str, company_name: str, gaps: list[dict]) -> list[str]:
    pts = []
    for g in gaps[:2]:
        t = f"{name} does not appear to offer {g['gap']}; {company_name} does, so open with how it could help them."
        pts.append(t + (" (unverified, confirm before pitching)" if g["status"] == "unverified" else ""))
    return pts + ["Start by asking how they handle this today, then keep the pitch short and factual."]


# ---------- Suppression, feedback, scoring (per company only) ----------
def suppressed(s: Session, company_id: int) -> set[str]:
    return {n.lower() for n in s.scalars(select(Suppression.name).where(Suppression.company_id == company_id))}


def add_suppression(s: Session, company_id: int, name: str) -> None:
    name = name.strip()
    if name and name.lower() not in suppressed(s, company_id):
        s.add(Suppression(company_id=company_id, name=name))
        s.flush()


def rescore(s: Session, company_id: int) -> None:
    w: Counter = Counter()
    for ind, fb in s.execute(select(Lead.industry, Lead.feedback).where(Lead.company_id == company_id, Lead.feedback.in_(("good", "bad")))):
        w[ind] += 1 if fb == "good" else -1
    v = get_vault()
    for lead in s.scalars(select(Lead).where(Lead.company_id == company_id)):
        base = v.dec_json(company_id, lead.data_enc, {}).get("base_score", 0)
        adj = max(-0.3, min(0.3, 0.1 * w[lead.industry])) + (0.2 if lead.feedback == "good" else -0.5 if lead.feedback == "bad" else 0)
        lead.score = round(base + adj, 4)
    s.flush()


def set_feedback(s: Session, company, lead_id: int, fb: str) -> None:
    lead = s.scalar(select(Lead).where(Lead.id == lead_id, Lead.company_id == company.id))
    if lead is None:
        raise KeyError("lead not found")
    lead.feedback = fb
    if fb == "exclude":
        add_suppression(s, company.id, lead.name)
    s.flush()
    rescore(s, company.id)


# ---------- Pipeline ----------
def run_leads(s: Session, company, source=None) -> dict:
    lf, v = cfg("lead_finder"), get_vault()
    prof = get_profile(s, company)
    country = get_company_settings(company).get("country") or company.country or lf["country"]
    source = source or get_source()
    queries = build_queries(prof, country)
    recs = source.fetch(queries, country)
    sup, seen, out = suppressed(s, company.id), set(), []
    prev_fb = {n.lower(): fb for n, fb in s.execute(select(Lead.name, Lead.feedback).where(Lead.company_id == company.id, Lead.feedback.is_not(None)))}
    emb, mine = get_embedder(), None
    for r in recs:
        key = (r["name"].lower(), r.get("website", ""))
        if r["name"].lower() in sup or key in seen or not r.get("source_ref"):     # NO HALLUCINATED LEADS: a real source is required
            continue
        seen.add(key)
        same = r.get("industry") == prof["industry"] or not r.get("industry")           # web results have no industry: treated as candidates
        if same:
            mine = mine if mine is not None else emb.embed([" ".join(prof["offerings"] + prof["keywords"])])[0]
            sim = float(emb.embed([r["description"]])[0] @ mine)
            why = f"Same industry ({prof['industry']}), sells similar services" + (f" in {r['city']}." if r.get("city") else ".")
            out.append({"kind": "competitor", "rec": r, "gaps": [], "base": round(0.5 + sim, 4), "why": why, "pitch": []})
        else:
            gaps = gap_analysis(r, prof["offerings"])
            if not gaps:
                continue
            ver = sum(g["status"] == "verified" for g in gaps) / len(gaps)
            size = {"large": 1, "medium": .6, "small": .3}.get(r.get("size"), .3)
            out.append({"kind": "prospect", "rec": r, "gaps": gaps, "base": round(0.5 * min(1.0, len(gaps) / 2) + 0.4 * ver + 0.1 * size, 4),
                        "why": f"Different industry ({r['industry']}) that lacks: " + ", ".join(g["gap"] for g in gaps) + f", which {company.name} offers.",
                        "pitch": pitch_points(r["name"], company.name, gaps)})
    pick = lambda kind: sorted((o for o in out if o["kind"] == kind), key=lambda o: -o["base"])[:lf["max_leads"]]  # noqa: E731
    chosen = pick("prospect") + pick("competitor")
    run = LeadRun(company_id=company.id, source=source.name, queries=queries, n_leads=len(chosen))
    s.add(run)
    s.flush()
    for o in chosen:
        r = o["rec"]
        data = {"why": o["why"], "gaps": o["gaps"], "pitch": o["pitch"], "base_score": o["base"], "description": r["description"], "size": r.get("size")}
        s.add(Lead(company_id=company.id, run_id=run.id, kind=o["kind"], name=r["name"][:300], website=r.get("website"), industry=r.get("industry"),
                   city=r.get("city"), country=r.get("country"), score=o["base"], data_enc=v.enc_json(company.id, data),
                   feedback=prev_fb.get(r["name"].lower()), source=r["source_ref"]))
    s.flush()
    rescore(s, company.id)
    usage.bump(s, company.id, "lead_runs")
    return {"run_id": run.id, "queries": queries, "competitors": len(pick("competitor")), "prospects": len(pick("prospect"))}


def get_leads(s: Session, company, kind: str | None = None) -> list[dict]:
    run = s.scalar(select(func.max(LeadRun.id)).where(LeadRun.company_id == company.id))
    if not run:
        return []
    q = select(Lead).where(Lead.company_id == company.id, Lead.run_id == run).order_by(Lead.score.desc())
    if kind:
        q = q.where(Lead.kind == kind)
    v = get_vault()
    return [{"id": x.id, "company_id": x.company_id, "kind": x.kind, "name": x.name, "website": x.website, "industry": x.industry, "city": x.city,
             "country": x.country, "score": x.score, "feedback": x.feedback, "source": x.source, "data": v.dec_json(company.id, x.data_enc, {})}
            for x in s.scalars(q)]
