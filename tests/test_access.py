import pytest

from tests.conftest import readings

RANGE = {"from": "2026-07-01T00:00:00Z", "to": "2026-07-02T00:00:00Z"}
DAYS = {"from": "2026-07-01", "to": "2026-07-01"}


@pytest.fixture
def data(client, world):
    client.post("/ingest", headers=world["key_A"], json={"readings": readings(1, 10)})
    client.post("/ingest", headers=world["key_B"], json={"readings": readings(1, 10)})
    return world


def test_login_returns_a_token(client, world):
    r = client.post("/auth/login", json={"email": "owner_A@example.com", "password": "pw"})
    assert r.status_code == 200
    token = r.json()["access_token"]
    assert client.get("/projects", headers={"Authorization": f"Bearer {token}"}).status_code == 200
    assert client.post("/auth/login", json={"email": "owner_A@example.com", "password": "bad"}).status_code == 401


def test_requests_without_a_valid_token_are_rejected(client, data):
    assert client.get(f"/plots/{data['plot_A']}/readings", params=RANGE).status_code in (401, 403)
    bad = {"Authorization": "Bearer not-a-jwt"}
    assert client.get(f"/plots/{data['plot_A']}/readings", params=RANGE, headers=bad).status_code == 401


def test_members_can_read_their_own_plot(client, data):
    for user in ("owner_A", "field_A", "viewer_A"):
        r = client.get(f"/plots/{data['plot_A']}/readings", params=RANGE, headers=data[user])
        assert r.status_code == 200
        assert len(r.json()["items"]) == 10


@pytest.mark.parametrize("path,params", [
    ("/plots/{plot}/readings", RANGE),
    ("/plots/{plot}/daily", DAYS),
    ("/plots/{plot}/gaps", RANGE),
])
def test_user_cannot_read_another_projects_plot(client, data, path, params):
    # owner of project B asks for project A's plot: looks like it does not exist.
    r = client.get(path.format(plot=data["plot_A"]), params=params, headers=data["owner_B"])
    assert r.status_code == 404


def test_user_cannot_see_another_projects_reading_or_plots(client, conn, data):
    reading_id = conn.execute("SELECT id FROM readings WHERE sensor_id = %s LIMIT 1",
                              (data["sensor_A"],)).fetchone()["id"]
    assert client.get(f"/readings/{reading_id}/history", headers=data["owner_B"]).status_code == 404
    assert client.get(f"/projects/{data['project_A']}/plots", headers=data["owner_B"]).status_code == 404
    projects = client.get("/projects", headers=data["owner_B"]).json()
    assert [p["id"] for p in projects] == [data["project_B"]]


def test_viewer_cannot_write(client, conn, data):
    v = data["viewer_A"]
    p = data["project_A"]
    assert client.post(f"/projects/{p}/plots", headers=v,
                       json={"name": "x", "centre_lat": 1, "centre_lon": 1}).status_code == 403
    assert client.post(f"/projects/{p}/sensors", headers=v,
                       json={"plot_id": data["plot_A"], "serial": "x"}).status_code == 403
    assert client.post(f"/projects/{p}/members", headers=v,
                       json={"email": "owner_B@example.com", "role": "owner"}).status_code == 403
    assert client.post(f"/sensors/{data['sensor_A']}/revoke", headers=v).status_code == 403
    reading_id = conn.execute("SELECT id FROM readings WHERE sensor_id = %s LIMIT 1",
                              (data["sensor_A"],)).fetchone()["id"]
    assert client.post(f"/readings/{reading_id}/corrections", headers=v,
                       json={"level_cm": 1, "reason": "test"}).status_code == 403


def test_field_cannot_add_plots_sensors_members_or_revoke_keys(client, data):
    f = data["field_A"]
    p = data["project_A"]
    assert client.post(f"/projects/{p}/plots", headers=f,
                       json={"name": "x", "centre_lat": 1, "centre_lon": 1}).status_code == 403
    assert client.post(f"/projects/{p}/sensors", headers=f,
                       json={"plot_id": data["plot_A"], "serial": "x"}).status_code == 403
    assert client.post(f"/projects/{p}/members", headers=f,
                       json={"email": "owner_B@example.com", "role": "viewer"}).status_code == 403
    assert client.post(f"/sensors/{data['sensor_A']}/revoke", headers=f).status_code == 403


def test_owner_can_add_plot_sensor_and_member(client, data):
    o = data["owner_A"]
    p = data["project_A"]
    plot = client.post(f"/projects/{p}/plots", headers=o, json={"name": "new", "centre_lat": 1, "centre_lon": 2})
    assert plot.status_code == 201
    sensor = client.post(f"/projects/{p}/sensors", headers=o, json={"plot_id": plot.json()["id"], "serial": "NEW"})
    assert sensor.status_code == 201
    key = sensor.json()["device_key"]
    assert client.post("/ingest", headers={"X-Device-Key": key},
                       json={"readings": readings(1, 1)}).status_code == 200
    r = client.post(f"/projects/{p}/members", headers=o, json={"email": "owner_B@example.com", "role": "viewer"})
    assert r.status_code == 200
    assert client.get(f"/plots/{data['plot_A']}/readings", params=RANGE, headers=data["owner_B"]).status_code == 200


def test_owner_cannot_attach_sensor_to_another_projects_plot(client, data):
    r = client.post(f"/projects/{data['project_A']}/sensors", headers=data["owner_A"],
                    json={"plot_id": data["plot_B"], "serial": "sneaky"})
    assert r.status_code == 404


def test_owner_of_one_project_cannot_administer_another(client, data):
    r = client.post(f"/projects/{data['project_B']}/plots", headers=data["owner_A"],
                    json={"name": "x", "centre_lat": 1, "centre_lon": 1})
    assert r.status_code == 404
    assert client.post(f"/sensors/{data['sensor_B']}/revoke", headers=data["owner_A"]).status_code == 404
