# Changelog

## [0.6.1] - 2026-12-24

### Added
- Restored the complete project structure.
- Comprehensive README and architecture documentation.
- Installation and configuration instructions.
- Database migrations and frontend assets.
- Automated tests and AI evaluation framework.
- Optional fictional sample data.

### Changed
- Improved developer onboarding and setup documentation.
- Updated package version to 0.6.1.

### Security
- Runtime databases, generated secrets, credentials,
  and local environment files remain excluded from Git.

### Compatibility
- No changes to core application logic.



## 0.6.0
- Plan enforcement: warn at 80%, owner chooses warn-only or pause per company with grace days. Pause stops visitor chat only (callback form kept, nothing deleted).
- QR code for two-step setup (drawn locally, unique per setup).
- `frontdesk restore-drill` and a weekly in-app drill. Database migration 0004. New package: segno. 119 automated tests (also on Postgres).

## 0.5.0
- Search safety: companies remember which search model built their index; `frontdesk reindex` rebuilds it.
- Upload many files or a zip at once.
- Monthly usage counters per company, plan / status / limit fields, owner Usage tab.
- Daily in-app backups with retention (`frontdesk backup --keep N`).
- Support access: time-limited, read-only, logged in the company's audit log.
- Optional two-step login with recovery codes.
- Embeddable website chat widget with a per-company list of allowed websites.
- Database migration 0003. New package: pyotp. 96 automated tests (also on Postgres).

## 0.4.0
- Fix: a question with no content words (for example "tell me about it") now goes to a person instead of getting a random answer.
- Company admins can export all their data and delete all their data (typed confirmation, receipt, audit entry).
- Admin-assisted password reset (temporary password, forced change) and owner recovery of a lost admin login.
- Active sessions list: end one device or all others. Database migration 0002 (run `frontdesk update`; everyone logs in again once).
- 68 automated tests (also on Postgres).

## 0.3.0
- Login and company accounts (owner, admin, staff). Argon2 passwords, signed httpOnly session cookie, lockout after 5 failed logins.
- Postgres (SQLAlchemy 2 + Alembic migrations). SQLite still works for quick dev.
- Level 1 encryption: per-company data keys wrapped by a master key file. Text, vectors, chats, settings, reports are stored encrypted.
- Audit log (company admins see their own) and an owner health page (counts, version, errors; never content).
- Version number, `frontdesk update`, backup and restore with checksums, master key rotation.
- Real SMTP email sending (tested against a local mail server) and a safer live web lead source (robots.txt, rate limits, scrubbing).
- Prospect personas and visitor segments. Public chat link per company, rate limited.
- 57 automated tests (also run on Postgres) and a 70-question eval with many more attack variants.

## 0.2.0
- Greetings, thanks and "tell me about your company" questions. Safer handling when the local model is missing.

## 0.1.0
- Free MVP: per-company RAG agent, human handoff, lead finder, report, advisor, dashboard.
