.PHONY: install db setup run test lint eval backup update
install:        ## install the app and dev tools (use inside a virtualenv)
	python -m pip install -e ".[dev,ml,web]"
db:             ## start a local Postgres (needs Docker)
	docker compose up -d
setup:          ## first-time setup: keys + tables
	frontdesk keygen && frontdesk init-db
run:            ## start the server on http://localhost:8000
	python -m uvicorn frontdesk.main:app --reload
test:
	python -m pytest -q
lint:
	ruff check .
eval:
	python eval.py
backup:
	frontdesk backup
update:         ## after installing new code: backup, migrate, check
	frontdesk update
