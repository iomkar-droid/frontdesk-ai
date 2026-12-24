"""Fake sample companies for testing. Never use real customer data in dev."""
import secrets

from sqlalchemy import select
from sqlalchemy.orm import Session

from frontdesk import accounts, agent
from frontdesk.db.models import Company
from frontdesk.settings import ROOT

SAMPLES = {"brightsmile_dental": "BrightSmile Dental Clinic", "clouddesk_software": "CloudDesk Software", "swifthaul_logistics": "SwiftHaul Logistics"}


def load_samples(s: Session) -> dict[str, dict]:
    """Creates the 3 sample companies (and an admin login each). Returns {name: {company, password or None}}."""
    out = {}
    for folder, name in SAMPLES.items():
        c = s.scalar(select(Company).where(Company.name == name))
        pw = None
        if c is None:
            c = accounts.create_company(s, name)
            for f in sorted((ROOT / "sample_data" / "companies" / folder).iterdir()):
                agent.add_document(s, c, f.name, f.read_text())
            pw = "Sample-" + secrets.token_urlsafe(8) + "9"
            accounts.create_user(s, f"admin@{folder.replace('_', '')}.example", pw, "admin", c.id)
        out[name] = {"company": c, "password": pw, "email": f"admin@{folder.replace('_', '')}.example"}
    return out
