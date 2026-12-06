"""Re-send one day's batch for a sensor, to show duplicates are skipped.

    docker compose exec api python scripts/resend_batch.py S3 20
"""
import json
import os
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from scripts.generate import day_batch  # noqa: E402

sensor, day = sys.argv[1], int(sys.argv[2])
keys = json.loads((Path(__file__).resolve().parent.parent / "demo_keys.json").read_text())["device_keys"]
r = httpx.post(f"{os.environ.get('API_URL', 'http://localhost:8000')}/ingest",
               headers={"X-Device-Key": keys[sensor]}, json={"readings": day_batch(sensor, day)})
print(r.status_code, r.json())
