"""Central access policy. Every endpoint that touches project data goes through here.

- Not a member of the project            -> 404 (we don't reveal that it exists)
- Member, but role not allowed           -> 403
"""
from fastapi import HTTPException

READ = ("owner", "field", "viewer")
WRITE_DATA = ("owner", "field")  # e.g. correcting a reading
ADMIN = ("owner",)               # adding plots, sensors and members


def _check(role: str | None, allowed: tuple[str, ...], what: str) -> None:
    if role is None:
        raise HTTPException(404, f"{what} not found")
    if role not in allowed:
        raise HTTPException(403, f"role '{role}' is not allowed to do this")


def authorize_project(conn, user_id: int, project_id: int, allowed: tuple[str, ...]) -> None:
    row = conn.execute(
        "SELECT role FROM project_members WHERE project_id = %s AND user_id = %s",
        (project_id, user_id),
    ).fetchone()
    _check(row["role"] if row else None, allowed, "project")


def authorize_plot(conn, user_id: int, plot_id: int, allowed: tuple[str, ...]) -> int:
    """Returns the plot's project_id."""
    row = conn.execute(
        """SELECT p.project_id, m.role
           FROM plots p
           JOIN project_members m ON m.project_id = p.project_id AND m.user_id = %s
           WHERE p.id = %s""",
        (user_id, plot_id),
    ).fetchone()
    _check(row["role"] if row else None, allowed, "plot")
    return row["project_id"]


def authorize_sensor(conn, user_id: int, sensor_id: int, allowed: tuple[str, ...]) -> None:
    row = conn.execute(
        """SELECT m.role
           FROM sensors s
           JOIN plots p ON p.id = s.plot_id
           JOIN project_members m ON m.project_id = p.project_id AND m.user_id = %s
           WHERE s.id = %s""",
        (user_id, sensor_id),
    ).fetchone()
    _check(row["role"] if row else None, allowed, "sensor")


def authorize_reading(conn, user_id: int, reading_id: int, allowed: tuple[str, ...]) -> dict:
    """Returns the reading row. Access follows the plot the reading belongs to."""
    row = conn.execute(
        """SELECT r.*, m.role
           FROM readings r
           JOIN plots p ON p.id = r.plot_id
           JOIN project_members m ON m.project_id = p.project_id AND m.user_id = %s
           WHERE r.id = %s""",
        (user_id, reading_id),
    ).fetchone()
    _check(row["role"] if row else None, allowed, "reading")
    return row
