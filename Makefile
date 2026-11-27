# PCCMS - Partner Clinic Claim Management System
# Makefile for common development and deployment tasks

.PHONY: help install run run-debug stop init-db test clean lint

# Default target
help:
	@echo "PCCMS - Partner Clinic Claim Management System"
	@echo ""
	@echo "Available commands:"
	@echo "  make install       - Install dependencies"
	@echo "  make run           - Run the application (production mode)"
	@echo "  make run-debug     - Run the application with debug mode (auto-reload)"
	@echo "  make stop          - Stop the running application"
	@echo "  make init-db       - Initialize the database with demo data"
	@echo "  make init-db-empty - Initialize empty database (no demo data)"
	@echo "  make test          - Run tests"
	@echo "  make clean         - Clean temporary files"
	@echo "  make lint          - Run code linting (if available)"
	@echo ""
	@echo "Demo credentials (after init-db with --seed):"
	@echo "  Officer: officer / Officer@2026"
	@echo "  Clinics: sunrise, riverside, angkor, mekong / Clinic@2026"

# Install dependencies
install:
	pip install -r requirements.txt

# Run application in production mode
run:
	export FLASK_APP=run.py
	python run.py

# Run application in debug mode (auto-reload enabled)
run-debug:
	export PCCMS_DEBUG=1
	export FLASK_APP=run.py
	python run.py

# Stop the running application
stop:
	@echo "Stopping PCCMS server..."
	@if command -v pkill >/dev/null 2>&1; then \
		pkill -f "python run.py" 2>/dev/null || echo "No running server found (Unix)."; \
		lsof -ti:5000 | xargs kill -9 2>/dev/null || echo "Port 5000 is free."; \
	else \
		taskkill /F /IM python.exe 2>nul || echo "No running server found (Windows)."; \
	fi


# Initialize database with demo data
init-db:
	export FLASK_APP=run.py
	flask init-db --seed

# Initialize empty database (no demo data)
init-db-empty:
	export FLASK_APP=run.py
	flask init-db

# Run tests
test:
	pytest

# Clean temporary files
clean:
	@echo "Cleaning temporary files..."
	@find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
	@find . -type f -name "*.pyc" -delete 2>/dev/null || true
	@find . -type f -name "*.pyo" -delete 2>/dev/null || true
	@echo "Clean complete."

# Run linting (if tools are available)
lint:
	@echo "Running code linting..."
	@command -v ruff >/dev/null 2>&1 && ruff check . || echo "ruff not installed, skipping..."
	@command -v mypy >/dev/null 2>&1 && mypy pccms/ || echo "mypy not installed, skipping..."

# Create first officer on empty database
create-officer:
	python - <<'PY'
	from pccms import create_app
	from pccms.core import now
	from pccms.db import init_db
	from werkzeug.security import generate_password_hash as h
	app = create_app()
	con = init_db(app.config["DATABASE"])
	con.execute(
		"INSERT INTO users(username,email,password_hash,role,created_at) VALUES (?,?,?,?,?)",
		("admin", "you@company.com", h("ChangeMe123"), "claims_officer", now())
	)
	con.commit()
	print("Officer created: admin / ChangeMe123")
	PY
