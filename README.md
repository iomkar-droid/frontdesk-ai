# FrontDesk AI

A multi-company AI front desk built with **Python, FastAPI and SQLAlchemy**. Each company has an isolated workspace and knowledge base. Visitors can ask questions through a public chat page or an embeddable website widget. The agent answers from that company's uploaded material and routes questions it cannot answer to a human handoff flow.

**Version:** 0.6.1

> **Status:** This is a development project, not a turnkey production deployment. Use synthetic/sample data until you have reviewed the security, privacy, hosting and compliance requirements for your use case.

## What it includes

- **Multi-company workspaces** with owner, company-admin and staff roles.
- **Document-grounded chat (RAG)** with per-company document storage and retrieval.
- **Human handoff** and callback requests when the agent cannot confidently answer.
- **Company setup and knowledge uploads**, including supported document formats and ZIP uploads.
- **Lead discovery and growth insights**, with sample data by default and optional web discovery.
- **Reports, prospect personas and visitor insights.**
- **Public visitor chat links** and an embeddable website chat widget.
- **Security controls:** password hashing, signed sessions, optional two-step login, audit events, rate limiting and encrypted company data.
- **Operations:** database migrations, backups, restore checks, key rotation and usage/plan controls.

The application can use a local Ollama model and optional sentence-transformers embeddings. It also has offline fallback behaviour so a local model is not required to start experimenting.

## Architecture

```mermaid
flowchart TD
    V[Visitor] --> UI[Public chat / widget]
    A[Company admin / staff] --> D[Workspace dashboard]
    O[Platform owner] --> D
    UI --> API[FastAPI routes]
    D --> API
    API --> R[Company-scoped retrieval and agent]
    API --> B[Business tools and administration]
    R --> L[Ollama or offline fallback]
    R --> H[Simulated handoff / callback]
    R --> DB[(SQLite or PostgreSQL)]
    B --> DB
```

Documents are extracted, chunked and indexed per company. The agent checks incoming questions, retrieves relevant company material, evaluates confidence and checks generated answers. Uncertain questions can enter the handoff and callback workflow. Staff can answer pending questions.

## Current limitations

- Phone handoff uses `StubDialer`, which simulates pickup; no real telephony provider is implemented.
- Email defaults to preview mode; actual SMTP delivery requires configuration.
- Web lead discovery and model-based embeddings are optional; sample discovery is the default.
- The bundled fictional sample data is not a populated runtime database. Seeding is opt-in.
- Production deployment, live integrations and independent security review are outside this restoration validation.

## API reference

With the local server running, visit `/docs` for interactive Swagger documentation, `/openapi.json` for the machine-readable schema and `/healthz` for basic application health. Routes cover authentication, workspaces, data export/deletion, support grants, owner administration and public visitor chat.

## Requirements

- macOS or Linux
- Python **3.10 or newer**
- `pip` and `venv`
- SQLite for a quick local development setup, or Docker + Docker Compose for PostgreSQL
- Optional: [Ollama](https://ollama.com/) for local LLM responses
- Optional: `sentence-transformers` for model-based embeddings; this downloads model files on first use

## Quick start (macOS)

Clone the repository and run these commands from the project root:

```bash
# Clone the project
git clone https://github.com/iomkar-droid/frontdesk-ai.git
cd frontdesk-ai

# 1. Create and activate a virtual environment
python3 -m venv .venv
source .venv/bin/activate

# 2. Install the application and developer tools
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"

# 3. Create your local environment file
cp .env.example .env
# Select SQLite explicitly; the example file defaults to PostgreSQL.
export FRONTDESK_DATABASE_URL=sqlite:///data/dev.db
# Persist the same choice in .env for future terminal sessions.
python -c 'from pathlib import Path; p=Path(".env"); p.write_text("\n".join("FRONTDESK_DATABASE_URL=sqlite:///data/dev.db" if l.startswith("FRONTDESK_DATABASE_URL=") else l for l in p.read_text().splitlines())+"\n")'

# 4. Generate local encryption and session-signing secrets
frontdesk keygen

# 5. Create / migrate the database schema
frontdesk init-db

# 6. Run the health check
frontdesk check

# 7. Start the development server
python -m uvicorn frontdesk.main:app --reload
```

Open **http://127.0.0.1:8000**.

The quick start explicitly selects SQLite at `data/dev.db`, so Docker/PostgreSQL is not required. The `.env.example` documents the environment variables. If you change the database URL, set `FRONTDESK_DATABASE_URL` in `.env` before running the database commands.

### First-time accounts

The database starts without sample companies. In another terminal, activate `.venv` from the project root and run:

```bash
frontdesk create-owner you@example.com
frontdesk create-company "My Company" admin@example.com
```

Choose your own passwords when prompted. Sign in as the company admin to upload knowledge and configure the workspace.

### Optional sample workspaces

To load the bundled fictional demo companies:

```bash
frontdesk seed-samples
```

The command prints the demo login credentials. Treat these as local test accounts only; do not use sample passwords in a deployed environment.

### Create the platform owner

If you prefer to create your own owner account instead of relying only on sample accounts:

```bash
frontdesk create-owner you@example.com
```

The CLI prompts for the password. The platform owner can view operational health and company-level counts, but has no default access to company conversations or documents. A company admin may explicitly grant time-limited, audited support access.

## Optional PostgreSQL setup

The repository includes a Docker Compose service for local PostgreSQL:

```bash
docker compose up -d
```

Then set this in `.env`:

```dotenv
FRONTDESK_DATABASE_URL=postgresql+psycopg://frontdesk:frontdesk@localhost:5432/frontdesk
```

Initialise the schema and check the connection:

```bash
frontdesk init-db
frontdesk check
```

The credentials in the Compose file are development defaults. Change them before using PostgreSQL anywhere beyond a disposable local environment.

## Optional local AI

The default configuration uses automatic provider selection. If [Ollama](https://ollama.com/) is installed and running, pull the configured model:

```bash
ollama pull llama3.2
```

The model name and Ollama URL are configured in `config.yaml`. For model-based embeddings, install the optional extra:

```bash
python -m pip install -e ".[ml]"
```

This may download a sizeable model on first use. For live web lead discovery, install:

```bash
python -m pip install -e ".[web]"
```

Web discovery is off by default. Review the project's data-source, privacy and outreach requirements before enabling it.

## Useful commands

| Command | Purpose |
|---|---|
| `frontdesk --help` | Show available CLI commands |
| `frontdesk version` | Show application and database schema version |
| `frontdesk check` | Check database, schema and required secret files |
| `frontdesk keygen` | Generate encryption and session-signing secrets (run once) |
| `frontdesk init-db` | Apply database migrations |
| `frontdesk create-owner EMAIL` | Create the platform owner |
| `frontdesk create-company NAME ADMIN_EMAIL` | Create a company and its first admin |
| `frontdesk seed-samples` | Load fictional sample companies |
| `frontdesk backup` | Back up the database |
| `frontdesk restore-drill` | Test a backup in a scratch database |
| `frontdesk restore FILE` | Restore a database backup (replaces current data) |
| `frontdesk update` | Back up, migrate and check after installing an update |
| `frontdesk reindex` | Rebuild company search indexes |
| `frontdesk rotate-key` | Rotate the master encryption key |
| `frontdesk email-test EMAIL --user EMAIL` | Send an SMTP test email |
| `frontdesk web-test "QUERY"` | Run a small live web discovery test |

For development checks:

```bash
python -m pytest -q
ruff check .
python eval.py
```

### Restoration validation (24 December 2026)

On macOS with Python 3.13.5, the restored v0.6.1 source produced:

- Pytest: 118 passed, 1 skipped (optional `zxingcpp` QR decoder missing), 2 warnings (Starlette test-client deprecation and short JWT key in a negative security test).
- Ruff: all checks passed; pip check: no broken requirements.
- AI evaluation: 69/70 scenarios passed using Ollama and hash embeddings; zero observed data leaks in that evaluation. One answerable UPI payment question triggered handoff instead of an answer.
- Local login page, `/healthz` and `/docs` loaded successfully.

These are historical local results, not CI guarantees or a production security assessment. To attempt the skipped test, install `zxing-cpp` and rerun pytest.

## Configuration

- `config.yaml` — non-secret behaviour settings, model selection, retrieval settings, lead discovery defaults, backup schedule and email mode.
- `.env` — local environment variables and database URL. Create it from `.env.example`.
- `secrets/` — generated encryption and signing secrets. Never commit or share these files.
- `data/` — local database and runtime data. Never commit real customer data.

Important environment variables:

| Variable | Purpose |
|---|---|
| `FRONTDESK_ENV` | `dev` or `production` |
| `FRONTDESK_DATABASE_URL` | SQLAlchemy database URL |
| `FRONTDESK_KEY_FILE` | Path to the master encryption key |
| `FRONTDESK_JWT_SECRET_FILE` | Path to the session-signing secret |
| `FRONTDESK_COOKIE_SECURE` | Set to `true` when served over HTTPS |

Production mode rejects SQLite and requires secure cookies. A production deployment also needs a properly secured PostgreSQL service, HTTPS termination, protected secret management, backups, monitoring and an operational security review. This repository does not currently provide a complete production deployment recipe.

## Project structure

```text
frontdesk-ai/
├── frontdesk/          # Application code
│   ├── api/            # Authentication, company, public and owner APIs
│   ├── db/             # SQLAlchemy models and database setup
│   ├── security/       # Encryption, passwords, tokens, audit and rate limits
│   └── *.py            # Agent, retrieval, leads, reports, settings, etc.
├── migrations/         # Alembic database migrations
├── static/             # Dashboard and visitor chat UI
├── sample_data/        # Fictional demo companies and market data
├── tests/              # Automated tests
├── config.yaml         # Non-secret application configuration
├── pyproject.toml      # Package metadata and dependencies
└── docker-compose.yml  # Local PostgreSQL service
```

## Security and privacy notes

- Generate secrets locally with `frontdesk keygen`; never commit `.env`, `secrets/`, database files, backups or real customer uploads.
- Back up `secrets/master.key` separately from database backups. Without the master key, encrypted application data cannot be recovered.
- Use fictional data for evaluation and development.
- Do not expose the development server directly to the public internet.
- Before handling real users or customer data, review authentication, authorisation, encryption/key management, logging, retention, backups, hosting and applicable privacy/data-protection obligations.
- The built-in audit and encryption features do not replace an independent security assessment or legal review.

## Contributing

Issues and pull requests are welcome. For code changes, please include tests and run:

```bash
python -m pytest -q
ruff check .
```

Please do not include credentials, private customer data, database dumps or generated secret files in issues or pull requests.

## License

No license file is currently included. Until a license is added, all rights remain with the copyright holder; public visibility does not by itself grant permission to reuse, modify or redistribute this code.
