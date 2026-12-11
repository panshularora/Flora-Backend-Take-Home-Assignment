"""Run with: python -m app.migrate"""
from app import db

if __name__ == "__main__":
    print("applied:", db.migrate() or "nothing (up to date)")
