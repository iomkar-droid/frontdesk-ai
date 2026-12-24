"""Growth report: build the HTML, store it encrypted, and email it (preview mode = store only)."""
import html
import smtplib
import ssl
from datetime import timedelta
from email.message import EmailMessage

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from frontdesk import advisor, leads, personas, usage
from frontdesk.company import get_company_settings
from frontdesk.db.base import session_scope
from frontdesk.db.models import Company, Report, aware, utcnow
from frontdesk.security.vault import get_vault
from frontdesk.settings import cfg, get_settings

_e = html.escape


def build_html(s: Session, company) -> str:
    prof = leads.get_profile(s, company)
    sup = leads.suppressed(s, company.id)
    keep = lambda L: [x for x in L if x["name"].lower() not in sup and x["feedback"] != "exclude"]  # noqa: E731
    comps, pros = keep(leads.get_leads(s, company, "competitor")), keep(leads.get_leads(s, company, "prospect"))
    sug, segs, pers = advisor.analyze(s, company), advisor.visitor_segments(s, company), personas.prospect_personas(s, company)
    h = [f"<html><body style='font-family:Arial,sans-serif;max-width:760px;margin:auto;color:#222'><h1>Growth report: {_e(company.name)}</h1>",
         f"<h2>Summary</h2><p>Industry: <b>{_e(prof['industry'])}</b>. Found <b>{len(comps)}</b> competitors and <b>{len(pros)}</b> prospects worth pitching. "
         f"Offerings detected: {_e(', '.join(prof['offerings']) or 'n/a')}.</p>",
         "<h2>Competitors</h2><table border='1' cellpadding='6' cellspacing='0' style='border-collapse:collapse;width:100%'>"
         "<tr><th>Name</th><th>City</th><th>Website</th><th>Why</th><th>Source</th></tr>"]
    h += [f"<tr><td>{_e(x['name'])}</td><td>{_e(x['city'])}</td><td>{_e(x['website'])}</td><td>{_e(x['data']['why'])}</td><td>{_e(x['source'])}</td></tr>" for x in comps]
    h.append("</table><h2>Top Prospects</h2>")
    for i, x in enumerate(pros, 1):
        h.append(f"<div style='border:1px solid #ccc;padding:10px;margin:8px 0'><h3>{i}. {_e(x['name'])} <small>({_e(x['industry'])}, {_e(x['city'])}) "
                 f"score {x['score']:.2f}</small></h3><p>{_e(x['data']['why'])}</p><b>Likely gaps</b><ul>")
        h += [f"<li><b>{_e(g['gap'])}</b> [{_e(g['status'])}]: {_e(g['evidence'])}</li>" for g in x["data"]["gaps"]]
        h.append("</ul><b>Pitch points</b><ul>" + "".join(f"<li>{_e(p)}</li>" for p in x["data"]["pitch"]) + f"</ul><small>Source: {_e(x['source'])}</small></div>")
    h.append("<h2>Prospect personas</h2><ul>" + ("".join(f"<li>{_e(p['summary'])}</li>" for p in pers) or "<li>None yet.</li>") + "</ul>")
    h.append("<h2>Visitor segments</h2><ul>" + ("".join(f"<li><b>{_e(x['segment'])}</b>: {x['share_pct']}% of questions, {x['answered_pct']}% answered, "
                                                      f"{x['handoff_pct']}% needed a human</li>" for x in segs) or "<li>No conversation data yet.</li>") + "</ul>")
    h.append("<h2>Improvement Suggestions</h2><ul>" + ("".join(f"<li>{_e(x['text'])}</li>" for x in sug) or "<li>No conversation data yet.</li>") + "</ul>")
    h.append("<hr><small>Only public business information is used. To exclude a company from future reports, add it to your suppression list in the dashboard. "
             "Check data-protection and cold-outreach rules (e.g. India's DPDP Act) before contacting anyone.</small></body></html>")
    return "".join(h)


def send_email(smtp: dict, to: str, subject: str, html_body: str) -> None:
    """Plain SMTP using the standard library. smtp = {host, port, user, password, security: starttls|ssl|none}."""
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, smtp.get("from") or smtp.get("user") or "reports@localhost", to
    msg.set_content("Your report is attached as HTML. Please view this email in an HTML-capable client.")
    msg.add_alternative(html_body, subtype="html")
    host, port, sec = smtp["host"], int(smtp.get("port", 587)), smtp.get("security", "starttls")
    ctx = ssl.create_default_context()
    srv = smtplib.SMTP_SSL(host, port, context=ctx, timeout=20) if sec == "ssl" else smtplib.SMTP(host, port, timeout=20)
    with srv:
        if sec == "starttls":
            srv.starttls(context=ctx)
        if smtp.get("user") and smtp.get("password"):
            srv.login(smtp["user"], smtp["password"])
        srv.send_message(msg)


def send_report(s: Session, company) -> dict:
    st, ecfg = get_company_settings(company), cfg("email")
    mode, to = st.get("email_mode") or ecfg["mode"], st.get("report_email") or ecfg["default_to"]
    body = build_html(s, company)
    if mode == "smtp":
        if not st.get("smtp", {}).get("host"):
            raise ValueError("Email mode is 'smtp' but no SMTP details are saved in Settings.")
        send_email(st["smtp"], to, f"Growth report: {company.name}", body)
    r = Report(company_id=company.id, sent_to=to, mode=mode, html_enc=get_vault().enc_text(company.id, body))
    s.add(r)
    s.flush()
    usage.bump(s, company.id, "reports")
    return {"report_id": r.id, "sent_to": to, "mode": mode}


def run_now(s: Session, company) -> dict:
    return {**leads.run_leads(s, company), **send_report(s, company)}


def run_due() -> list[int]:
    """Called hourly by the scheduler: runs companies whose daily/weekly schedule is due."""
    ran = []
    with session_scope() as s:
        for c in s.scalars(select(Company).where(Company.active.is_(True))):
            sch = get_company_settings(c).get("schedule", "off")
            if sch not in ("daily", "weekly"):
                continue
            last = s.scalar(select(func.max(Report.created_at)).where(Report.company_id == c.id))
            if last is None or utcnow() - aware(last) >= timedelta(days=1 if sch == "daily" else 7):
                run_now(s, c)
                ran.append(c.id)
    return ran


def _backup_job() -> None:
    """Scheduled backup. A failure is recorded for the owner health page instead of disappearing."""
    from frontdesk import backup
    from frontdesk.db.models import ErrorEvent
    try:
        backup.run_scheduled()
    except Exception as e:
        with session_scope() as s:
            s.add(ErrorEvent(company_id=None, route="scheduler:backup", error_type=type(e).__name__[:120]))


def _drill_job() -> None:
    """Weekly restore practice. A failed drill is shown to the owner like any other error."""
    from frontdesk import drill
    from frontdesk.db.models import ErrorEvent
    try:
        err = "" if drill.run_drill()["ok"] else "DrillFailed"
    except Exception as e:
        err = type(e).__name__[:120]
    if err:
        with session_scope() as s:
            s.add(ErrorEvent(company_id=None, route="scheduler:restore-drill", error_type=err))


def start_scheduler():
    from apscheduler.schedulers.background import BackgroundScheduler
    sc = BackgroundScheduler()
    sc.add_job(run_due, "interval", hours=1)
    conf = get_settings().yaml.get("backup", {})
    if conf.get("enabled"):
        sc.add_job(_backup_job, "interval", hours=int(conf.get("every_hours", 24)))
        if conf.get("drill", True):
            sc.add_job(_drill_job, "interval", days=int(conf.get("drill_every_days", 7)))
    sc.start()
    return sc
