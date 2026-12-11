"""Access rules. Every endpoint that touches project data calls `authorize` first.

1. Find which project the thing (project, plot, sensor or reading) belongs to.
2. Look up the caller's role in that project.
   - not a member      -> 404 (we don't even reveal that it exists)
   - role not allowed  -> 403
"""
from fastapi import HTTPException

READ = ("owner", "field", "viewer")
WRITE_DATA = ("owner", "field")  # correcting a reading
ADMIN = ("owner",)               # adding plots, sensors and members, revoking keys

PROJECT_OF = {
    "project": "SELECT id AS project_id FROM projects WHERE id = %s",
    "plot": "SELECT project_id FROM plots WHERE id = %s",
    "sensor": "SELECT p.project_id FROM sensors s JOIN plots p ON p.id = s.plot_id WHERE s.id = %s",
    "reading": "SELECT p.project_id FROM readings r JOIN plots p ON p.id = r.plot_id WHERE r.id = %s",
}


def authorize(conn, user_id: int, kind: str, object_id: int, allowed: tuple[str, ...]) -> None:
    found = conn.execute(PROJECT_OF[kind], (object_id,)).fetchone()
    member = None
    if found:
        member = conn.execute(
            "SELECT role FROM project_members WHERE project_id = %s AND user_id = %s",
            (found["project_id"], user_id),
        ).fetchone()
    if member is None:
        raise HTTPException(404, f"{kind} not found")
    if member["role"] not in allowed:
        raise HTTPException(403, f"role '{member['role']}' is not allowed to do this")
