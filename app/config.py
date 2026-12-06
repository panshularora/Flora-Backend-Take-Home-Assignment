import os

DATABASE_URL = os.environ.get("DATABASE_URL", "postgresql://awd:awd@localhost:5432/awd")
JWT_SECRET = os.environ.get("JWT_SECRET", "dev-only-change-me")
JWT_TTL_MINUTES = int(os.environ.get("JWT_TTL_MINUTES", "720"))
BCRYPT_ROUNDS = int(os.environ.get("BCRYPT_ROUNDS", "12"))
# How often the sealing job runs inside the API process. 0 disables it.
SEAL_INTERVAL_SECONDS = int(os.environ.get("SEAL_INTERVAL_SECONDS", "3600"))

# Ingestion rules
MAX_BATCH = 1000
LEVEL_MIN_CM = -50
LEVEL_MAX_CM = 40
FUTURE_TOLERANCE_MINUTES = 5
EXPECTED_PER_DAY = 96  # one reading every 15 minutes
