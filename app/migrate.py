"""Run with: python -m app.migrate"""
from app import config, db

if __name__ == "__main__":
    applied = db.migrate(config.DATABASE_URL)
    print("applied:", applied or "nothing (up to date)")
