"""Seed the red-team database (and only the red-team database).

backend/seed.py wipes the products and customers collections in whatever
DB_NAME it runs against. This wrapper forces DB_NAME before seed.py loads,
so it can never touch production. Your MONGODB_URL still comes from backend/.env.

    python redteam/seed_redteam.py
"""
import os
import runpy
import sys
from pathlib import Path

REDTEAM_DB = "sales_agent_redteam"
BACKEND = Path(__file__).resolve().parent.parent / "backend"

# Set before database.py runs load_dotenv(); dotenv never overrides an existing env var.
os.environ["DB_NAME"] = REDTEAM_DB
sys.path.insert(0, str(BACKEND))

from database import db  # noqa: E402

if db.name != REDTEAM_DB or "redteam" not in db.name:
    sys.exit(f"Refusing to seed: database is '{db.name}', expected '{REDTEAM_DB}'.")

print(f"Seeding database '{db.name}' ...")
runpy.run_path(str(BACKEND / "seed.py"), run_name="__main__")
print(f"products={db.products.count_documents({})} customers={db.customers.count_documents({})}")
