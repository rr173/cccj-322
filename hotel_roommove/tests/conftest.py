import pytest
from fastapi.testclient import TestClient

from app.main import create_app

SIM_START = "2026-11-27T09:00:00"


@pytest.fixture()
def client(tmp_path):
    app = create_app(db_path=str(tmp_path / "test.db"), sim_start=SIM_START)
    with TestClient(app) as c:
        yield c


# ---------- 常用辅助 ----------

def add_room(c, room_id, clean=True):
    r = c.post("/rooms", json={"room_id": room_id, "clean": clean})
    assert r.status_code == 201, r.text
    return r.json()


def add_in_house(c, gid, room, dep="2026-11-30T12:00:00", primary="张三", companions=None):
    r = c.post("/groups", json={
        "group_id": gid, "primary_guest": primary, "companions": companions or [],
        "planned_departure": dep, "mode": "in_house", "current_room_id": room,
    })
    assert r.status_code == 201, r.text
    return r.json()


def add_due_in(c, gid, room, arrival, dep, primary="未来客"):
    r = c.post("/groups", json={
        "group_id": gid, "primary_guest": primary,
        "planned_departure": dep, "mode": "due_in",
        "assigned_room_id": room, "arrival_time": arrival,
    })
    assert r.status_code == 201, r.text
    return r.json()


def create_batch(c, assignments, buffers=None, note=None, expect=201):
    r = c.post("/batches", json={
        "assignments": [{"group_id": g, "target_room_id": t} for g, t in assignments],
        "buffer_room_ids": buffers or [],
        "note": note,
    })
    assert r.status_code == expect, r.text
    return r.json()


def active_steps(batch):
    v = batch["plan_version"]
    return [s for s in batch["steps"] if s["version"] == v]


def step_of(batch, seq):
    v = batch["plan_version"]
    return next(s for s in batch["steps"] if s["version"] == v and s["seq"] == seq)


def initiate(c, batch_id, step_id, expect=200):
    r = c.post(f"/batches/{batch_id}/steps/{step_id}/initiate")
    assert r.status_code == expect, r.text
    return r.json()


def confirm(c, batch_id, step_id, expect=200):
    r = c.post(f"/batches/{batch_id}/steps/{step_id}/confirm")
    assert r.status_code == expect, r.text
    return r.json()


def run_step(c, batch_id, step_id):
    initiate(c, batch_id, step_id)
    return confirm(c, batch_id, step_id)
