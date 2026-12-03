"""退费核算：预缴单、课次回执、确认结算与财务查单（TestClient + 临时 SQLite）。"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "test_refund.db"))
    from app.main import app

    with TestClient(app) as c:
        yield c


def err(resp):
    return resp.json()["error"]


def open_prepay(client, student_id, req_id, hours, price, expected=201):
    r = client.post("/api/prepayments", json={
        "student_id": student_id,
        "required_course_id": req_id,
        "prepaid_hours": hours,
        "unit_price_cents": price,
    })
    assert r.status_code == expected, r.text
    return r.json()


def add_session(client, prepayment_id, session_no, hours, expected=201):
    r = client.post(f"/api/prepayments/{prepayment_id}/sessions",
                    json={"session_no": session_no, "hours": hours})
    assert r.status_code == expected, r.text
    return r.json()


def statement(client, student_id, req_id):
    r = client.get(f"/api/students/{student_id}/prepayments/{req_id}")
    assert r.status_code == 200, r.text
    return r.json()


# ---------------------------------------------------------------- 开单与待结算

def test_open_prepayment_pending_finance_view(client):
    p = open_prepay(client, "S2026001", "R1", 40, 1200)
    assert p["prepayment_id"] >= 1
    assert p["status"] == "pending"
    assert p["status_label"] == "待结算"
    assert p["amount"]["settled"] is False
    assert p["amount"]["refund_cents"] is None
    assert p["settlement"] is None

    s = statement(client, "S2026001", "R1")
    assert s["status"] == "pending" and s["status_label"] == "待结算"
    assert s["prepaid_hours"] == 40 and s["unit_price_cents"] == 1200
    assert s["attended_hours"] == 0 and s["session_count"] == 0
    assert s["amount"]["refund_cents"] is None
    assert s["required_course"]["name"] == "高等数学A"

    # 另按单号查、按学号列单口径一致
    by_id = client.get(f"/api/prepayments/{p['prepayment_id']}").json()
    assert by_id["status"] == "pending"
    listed = client.get("/api/prepayments", params={"student_id": "S2026001"}).json()
    assert [x["prepayment_id"] for x in listed["prepayments"]] == [p["prepayment_id"]]


def test_open_prepayment_rejections(client):
    # 学号不存在 404；必修不存在 404
    r = client.post("/api/prepayments", json={
        "student_id": "NOPE", "required_course_id": "R1",
        "prepaid_hours": 40, "unit_price_cents": 1200,
    })
    assert r.status_code == 404 and err(r)["code"] == "STUDENT_NOT_FOUND"
    r = client.post("/api/prepayments", json={
        "student_id": "S2026001", "required_course_id": "R99",
        "prepaid_hours": 40, "unit_price_cents": 1200,
    })
    assert r.status_code == 404 and err(r)["code"] == "REQUIRED_NOT_FOUND"

    # 预缴学时/单价必须为正整数分
    for bad in ({"prepaid_hours": 0, "unit_price_cents": 1200},
                {"prepaid_hours": 40, "unit_price_cents": 0},
                {"prepaid_hours": 1.5, "unit_price_cents": 1200}):
        r = client.post("/api/prepayments", json={
            "student_id": "S2026001", "required_course_id": "R1", **bad,
        })
        assert r.status_code == 422

    # 同一学号同一必修只能开一笔
    open_prepay(client, "S2026001", "R1", 40, 1200)
    dup = client.post("/api/prepayments", json={
        "student_id": "S2026001", "required_course_id": "R1",
        "prepaid_hours": 20, "unit_price_cents": 900,
    })
    assert dup.status_code == 409 and err(dup)["code"] == "PREPAYMENT_EXISTS"


# ---------------------------------------------------------------- 课次登记回执

def test_session_receipt_idempotent_and_changed_hours(client):
    p = open_prepay(client, "S2026001", "R1", 40, 1200)
    pid = p["prepayment_id"]

    first = add_session(client, pid, "S-R1-01", 12)
    assert first["created"] is True and first["idempotent"] is False
    assert first["receipt_no"].startswith("RCPT-")
    assert first["hours"] == 12

    # 同一课次按原学时重报 → 200 原回执，累计不变
    again = add_session(client, pid, "S-R1-01", 12, expected=200)
    assert again["receipt_no"] == first["receipt_no"]
    assert again["idempotent"] is True and again["created"] is False
    s = statement(client, "S2026001", "R1")
    assert s["attended_hours"] == 12
    assert s["session_count"] == 1

    # 改报学时 → 409，原回执与累计照旧
    changed = client.post(f"/api/prepayments/{pid}/sessions",
                          json={"session_no": "S-R1-01", "hours": 20})
    assert changed.status_code == 409
    assert err(changed)["code"] == "SESSION_HOURS_MISMATCH"
    assert err(changed)["details"]["existing_receipt_no"] == first["receipt_no"]
    assert statement(client, "S2026001", "R1")["attended_hours"] == 12

    # 累计超出预缴 → 409，退回且不计入
    over = client.post(f"/api/prepayments/{pid}/sessions",
                       json={"session_no": "S-R1-02", "hours": 29})
    assert over.status_code == 409
    assert err(over)["code"] == "SESSION_HOURS_EXCEED"
    assert err(over)["details"]["would_exceed_by"] == 1
    assert statement(client, "S2026001", "R1")["attended_hours"] == 12

    # 恰好用满预缴学时允许
    add_session(client, pid, "S-R1-02", 28)
    assert statement(client, "S2026001", "R1")["attended_hours"] == 40

    # 未知预缴单 404
    r = client.post("/api/prepayments/9999/sessions",
                    json={"session_no": "X", "hours": 1})
    assert r.status_code == 404 and err(r)["code"] == "PREPAYMENT_NOT_FOUND"


# ---------------------------------------------------------------- 直接确认结算

def test_direct_confirm_settles_only_involved_prepayments(client):
    p1 = open_prepay(client, "S2026001", "R1", 40, 1200)
    p2 = open_prepay(client, "S2026001", "R2", 30, 900)
    add_session(client, p1["prepayment_id"], "S-R1-01", 12)
    add_session(client, p1["prepayment_id"], "S-R1-02", 8)
    add_session(client, p2["prepayment_id"], "S-R2-01", 10)

    assert statement(client, "S2026001", "R1")["attended_hours"] == 20

    c = client.post("/api/confirmations", json={
        "student_id": "S2026001",
        "selections": [{"required_course_id": "R1", "combo_id": "C11"}],
    })
    assert c.status_code == 201, c.text
    body = c.json()
    assert body["settlement_count"] == 1
    st = body["settlements"][0]
    assert st["prepayment_id"] == p1["prepayment_id"]
    assert st["attended_hours"] == 20 and st["unused_hours"] == 20
    assert st["unit_price_cents"] == 1200
    assert st["refund_cents"] == 24000 and st["refund_yuan"] == "240.00"
    assert st["batch_id"] == body["batch_id"]

    # 财务查单：已结算，按未用学时×单价列出应退额 + 已上学时 + 抵认批次
    s1 = statement(client, "S2026001", "R1")
    assert s1["status"] == "settled" and s1["status_label"] == "已结算"
    assert s1["attended_hours"] == 20 and s1["session_count"] == 2
    assert s1["amount"]["settled"] is True
    assert s1["amount"]["unused_hours"] == 20
    assert s1["amount"]["refund_cents"] == 24000
    assert s1["settlement"]["batch_id"] == body["batch_id"]
    assert s1["settlement"]["recognition"]["combo_id"] == "C11"
    assert s1["settlement"]["formula"].startswith("未用学时 (40 - 20 = 20)")

    # 未被本批涉及的 R2 仍是待结算
    s2 = statement(client, "S2026001", "R2")
    assert s2["status"] == "pending" and s2["attended_hours"] == 10
    assert s2["amount"]["refund_cents"] is None

    # 回查多次金额完全不变
    again = statement(client, "S2026001", "R1")
    assert again["amount"] == s1["amount"]
    assert again["settlement"] == s1["settlement"]


def test_confirm_via_trial_settles(client):
    p = open_prepay(client, "S2026001", "R5", 80, 1500)
    add_session(client, p["prepayment_id"], "S-R5-01", 30)
    t = client.post("/api/trials", json={
        "student_id": "S2026001",
        "tentative": [{"required_course_id": "R5", "combo_id": "C51"}],
    }).json()
    c = client.post(f"/api/trials/{t['trial_id']}/confirm")
    assert c.status_code == 201, c.text
    assert c.json()["settlement_count"] == 1
    s = statement(client, "S2026001", "R5")
    assert s["status"] == "settled"
    assert s["amount"]["unused_hours"] == 50
    assert s["amount"]["refund_cents"] == 75000
    assert s["settlement"]["recognition"]["combo_id"] == "C51"
    # 试算单状态照旧 confirmed
    assert client.get(f"/api/trials/{t['trial_id']}").json()["status"] == "confirmed"


# ---------------------------------------------------------------- 整批失败不结算

def test_failed_batch_leaves_prepayments_pending_and_sessions_intact(client):
    p1 = open_prepay(client, "S2026001", "R1", 40, 1200)
    p2 = open_prepay(client, "S2026001", "R2", 30, 900)
    add_session(client, p1["prepayment_id"], "S-R1-01", 12)
    add_session(client, p2["prepayment_id"], "S-R2-01", 5)

    # R1→C11 与 R2→C21 同批争用 MATH-EXT-01 → 整批退回
    r = client.post("/api/confirmations", json={
        "student_id": "S2026001",
        "selections": [
            {"required_course_id": "R1", "combo_id": "C11"},
            {"required_course_id": "R2", "combo_id": "C21"},
        ],
    })
    assert r.status_code == 409 and err(r)["code"] == "BATCH_INVALID"
    assert "RECORD_CONFLICT_IN_BATCH" in [e["code"] for e in err(r)["details"]["errors"]]

    # 两张单都还是待结算，课次记录原样，已上学时不丢
    for req_id, pid, attended, sess in (("R1", p1["prepayment_id"], 12, "S-R1-01"),
                                        ("R2", p2["prepayment_id"], 5, "S-R2-01")):
        s = statement(client, "S2026001", req_id)
        assert s["status"] == "pending"
        assert s["attended_hours"] == attended
        assert s["settlement"] is None
        assert s["amount"]["refund_cents"] is None
        assert [x["session_no"] for x in s["sessions"]] == [sess]
    # 确认态未新增
    stu = client.get("/api/students/S2026001").json()
    assert {g["required_course_id"] for g in stu["recognitions"]} == {"R3"}

    # 失败后仍可继续登记课次（交错），再换合规批次确认 → 此时才结算
    add_session(client, p1["prepayment_id"], "S-R1-02", 8)
    ok = client.post("/api/confirmations", json={
        "student_id": "S2026001",
        "selections": [{"required_course_id": "R1", "combo_id": "C11"}],
    })
    assert ok.status_code == 201
    s1 = statement(client, "S2026001", "R1")
    assert s1["status"] == "settled"
    assert s1["attended_hours"] == 20 and s1["amount"]["refund_cents"] == 24000
    assert statement(client, "S2026001", "R2")["status"] == "pending"


def test_batch_of_two_settles_both_only_when_whole_batch_ok(client):
    p1 = open_prepay(client, "S2026001", "R4", 40, 1000)
    p2 = open_prepay(client, "S2026001", "R6", 20, 800)
    add_session(client, p1["prepayment_id"], "S-R4-01", 4)
    add_session(client, p2["prepayment_id"], "S-R6-01", 3)

    ok = client.post("/api/confirmations", json={
        "student_id": "S2026001",
        "selections": [
            {"required_course_id": "R4", "combo_id": "C42"},
            {"required_course_id": "R6", "combo_id": "C61"},
        ],
    })
    assert ok.status_code == 201, ok.text
    assert ok.json()["settlement_count"] == 2
    s4 = statement(client, "S2026001", "R4")
    s6 = statement(client, "S2026001", "R6")
    assert s4["amount"]["refund_cents"] == (40 - 4) * 1000
    assert s6["amount"]["refund_cents"] == (20 - 3) * 800
    assert s4["settlement"]["batch_id"] == ok.json()["batch_id"]
    assert s6["settlement"]["batch_id"] == ok.json()["batch_id"]


# ---------------------------------------------------------------- 确认后拒绝

def test_after_confirmation_rejects_new_sessions_and_prepayments(client):
    p = open_prepay(client, "S2026001", "R5", 80, 1500)
    add_session(client, p["prepayment_id"], "S-R5-01", 20)
    c = client.post("/api/confirmations", json={
        "student_id": "S2026001",
        "selections": [{"required_course_id": "R5", "combo_id": "C51"}],
    })
    assert c.status_code == 201

    # 确认后登记新课次 → 409
    r = client.post(f"/api/prepayments/{p['prepayment_id']}/sessions",
                    json={"session_no": "S-R5-02", "hours": 5})
    assert r.status_code == 409 and err(r)["code"] == "PREPAYMENT_SETTLED"
    assert err(r)["details"]["batch_id"] == c.json()["batch_id"]

    # 同课次原学时重报仍返回原回执（幂等，不产生新计费）
    same = add_session(client, p["prepayment_id"], "S-R5-01", 20, expected=200)
    assert same["idempotent"] is True
    s = statement(client, "S2026001", "R5")
    assert s["attended_hours"] == 20 and s["amount"]["refund_cents"] == 90000

    # 确认后新开该必修预缴单 → 409
    r = client.post("/api/prepayments", json={
        "student_id": "S2026001", "required_course_id": "R5",
        "prepaid_hours": 10, "unit_price_cents": 700,
    })
    assert r.status_code == 409 and err(r)["code"] == "REQUIRED_ALREADY_CONFIRMED"


def test_snapshot_unchanged_by_later_batches(client):
    p = open_prepay(client, "S2026001", "R1", 50, 1100)
    add_session(client, p["prepayment_id"], "S-R1-01", 18)
    first = client.post("/api/confirmations", json={
        "student_id": "S2026001",
        "selections": [{"required_course_id": "R1", "combo_id": "C11"}],
    })
    assert first.status_code == 201
    snapshot = statement(client, "S2026001", "R1")

    # 之后另一批确认其他必修，再触发多次查单，R1 的快照与金额不变
    client.post("/api/confirmations", json={
        "student_id": "S2026001",
        "selections": [{"required_course_id": "R5", "combo_id": "C51"}],
    })
    later = statement(client, "S2026001", "R1")
    assert later["amount"] == snapshot["amount"]
    assert later["settlement"] == snapshot["settlement"]
    assert later["sessions"] == snapshot["sessions"]
    assert later["amount"]["refund_cents"] == (50 - 18) * 1100


def test_trial_confirm_failure_does_not_settle(client):
    p = open_prepay(client, "S2026001", "R1", 40, 1200)
    add_session(client, p["prepayment_id"], "S-R1-01", 10)
    t = client.post("/api/trials", json={
        "student_id": "S2026001",
        "tentative": [{"required_course_id": "R1", "combo_id": "C11"}],
    }).json()
    # 期间另一批占用 MATH-EXT-01，试算确认时整批退回
    client.post("/api/confirmations", json={
        "student_id": "S2026001",
        "selections": [{"required_course_id": "R2", "combo_id": "C21"}],
    })
    c = client.post(f"/api/trials/{t['trial_id']}/confirm")
    assert c.status_code == 409 and err(c)["code"] == "BATCH_INVALID"
    s = statement(client, "S2026001", "R1")
    assert s["status"] == "pending" and s["attended_hours"] == 10
    assert s["settlement"] is None
    # 试算单仍为 conflict（不是 confirmed），未触发结算
    assert client.get(f"/api/trials/{t['trial_id']}").json()["status"] == "conflict"


def test_confirmation_without_prepayment_settles_nothing(client):
    c = client.post("/api/confirmations", json={
        "student_id": "S2026002",
        "selections": [{"required_course_id": "R2", "combo_id": "C21"}],
    })
    assert c.status_code == 201
    assert c.json()["settlement_count"] == 0
    assert c.json()["settlements"] == []
    # 事后为同一必修开预缴单被拒（确认后不再新开）
    r = client.post("/api/prepayments", json={
        "student_id": "S2026002", "required_course_id": "R2",
        "prepaid_hours": 10, "unit_price_cents": 900,
    })
    assert r.status_code == 409 and err(r)["code"] == "REQUIRED_ALREADY_CONFIRMED"


def test_settlement_with_zero_sessions_refunds_full_prepayment(client):
    p = open_prepay(client, "S2026002", "R1", 40, 1200)
    c = client.post("/api/confirmations", json={
        "student_id": "S2026002",
        "selections": [{"required_course_id": "R1", "combo_id": "C11"}],
    })
    assert c.status_code == 201
    s = statement(client, "S2026002", "R1")
    assert s["status"] == "settled"
    assert s["attended_hours"] == 0 and s["amount"]["unused_hours"] == 40
    assert s["amount"]["refund_cents"] == 48000


def test_openapi_lists_refund_paths(client):
    spec = client.get("/openapi.json").json()
    paths = spec["paths"]
    assert "/api/prepayments" in paths
    assert "/api/prepayments/{prepayment_id}/sessions" in paths
    assert "/api/students/{student_id}/prepayments/{required_course_id}" in paths
    # 课次登记同时声明 201（新建）与 200（原回执重报）
    assert "201" in paths["/api/prepayments/{prepayment_id}/sessions"]["post"]["responses"]
    assert "200" in paths["/api/prepayments/{prepayment_id}/sessions"]["post"]["responses"]


def test_finance_query_without_prepayment_404(client):
    r = client.get("/api/students/S2026002/prepayments/R1")
    assert r.status_code == 404 and err(r)["code"] == "PREPAYMENT_NOT_FOUND"
