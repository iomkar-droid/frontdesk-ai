"""Per-company encrypted settings and profile storage."""
from sqlalchemy.orm import Session

from frontdesk.db.models import Company
from frontdesk.security.vault import get_vault

SETTINGS_KEYS = {"numbers", "report_email", "schedule", "email_mode", "smtp", "country", "allowed_origins"}


def get_company_settings(company: Company) -> dict:
    return get_vault().dec_json(company.id, company.settings_enc, {})


def save_company_settings(company: Company, updates: dict) -> dict:
    cur = get_company_settings(company)
    cur.update({k: v for k, v in updates.items() if k in SETTINGS_KEYS})
    if cur.get("country"):
        company.country = str(cur["country"])[:100]
    company.settings_enc = get_vault().enc_json(company.id, cur)
    return cur


def public_settings(company: Company) -> dict:
    """Settings safe to send to the browser: SMTP password is never returned."""
    s = dict(get_company_settings(company))
    if s.get("smtp"):
        s["smtp"] = {**s["smtp"], "password": "********" if s["smtp"].get("password") else ""}
    return s


def load_profile(company: Company) -> dict:
    return get_vault().dec_json(company.id, company.profile_enc, {})


def store_profile(s: Session, company: Company, profile: dict, stale: bool = False) -> None:
    company.profile_enc = get_vault().enc_json(company.id, profile)
    company.profile_stale = stale
