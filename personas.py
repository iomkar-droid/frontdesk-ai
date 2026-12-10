"""Prospect personas: groups this company's prospect leads by industry and summarises what they need.
Built only from public lead data and the company's own offerings."""
from collections import Counter

from sqlalchemy.orm import Session

from frontdesk.leads import get_leads


def prospect_personas(s: Session, company) -> list[dict]:
    groups: dict[str, list] = {}
    for lead in get_leads(s, company, "prospect"):
        if lead["feedback"] in ("bad", "exclude"):
            continue
        groups.setdefault(lead["industry"] or "Unknown", []).append(lead)
    out = []
    for industry, leads in groups.items():
        gaps = Counter(g["gap"] for lead in leads for g in lead["data"]["gaps"])
        verified = Counter(g["gap"] for lead in leads for g in lead["data"]["gaps"] if g["status"] == "verified")
        sizes = Counter(lead["data"].get("size") or "n/a" for lead in leads)
        top, k = gaps.most_common(1)[0]
        out.append({"industry": industry, "count": len(leads), "typical_size": sizes.most_common(1)[0][0],
                    "cities": sorted({lead["city"] for lead in leads if lead["city"]})[:5],
                    "needs": [{"gap": g, "organisations": n, "verified": verified[g]} for g, n in gaps.most_common(3)],
                    "examples": [lead["name"] for lead in leads[:3]],
                    "summary": (f"{industry}: {len(leads)} organisations, mostly {sizes.most_common(1)[0][0]}. The most common gap is {top} "
                                f"({k} of {len(leads)}). Open with how {company.name} helps with {top}."),
                    "avg_score": round(sum(lead["score"] for lead in leads) / len(leads), 3)})
    return sorted(out, key=lambda p: -p["avg_score"])
