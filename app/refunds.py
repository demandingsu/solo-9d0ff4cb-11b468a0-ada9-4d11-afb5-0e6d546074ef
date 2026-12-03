"""退费核算：预缴单、课次登记（回执）与整批确认后的结算。

业务口径：
- 教务按「学号 + 必修课」开一笔预缴单，填写预缴学时与每学时单价（整数分）；
  每生每门必修至多一笔预缴单。
- 按课次号登记已上学时。同一课次按原学时重报 → 返回原回执、不重复计费；
  改报学时 → 拒绝（保留原回执）；累计已上学时超出预缴学时 → 拒绝。
- 课次必须**先于确认**登记并计费；对应必修课一旦完成抵认确认，预缴单即结算，
  之后拒绝登记新课次、也拒绝再新开预缴单。
- 抵认确认（直接提交或凭试算单）只有**整批成功**才结算本批涉及的预缴单；
  整批退回时预缴单仍为待结算、课次记录原样保留。
- 结算时冻结「已上学时 / 未用学时 / 应退金额 / 抵认批次」快照，
  财务回查金额永远不变（应退额 = 未用学时 × 预缴单价，单位整数分）。
"""
from __future__ import annotations

import sqlite3
import uuid
from typing import Any

from app.errors import conflict, not_found
from app.schemas import PrepaymentCreate, SessionCreate

PREPAYMENT_STATUS_LABEL = {"pending": "待结算", "settled": "已结算"}


# ---------------------------------------------------------------- 小工具

def _money(cents: int) -> str:
    """整数分 → 人民币展示字符串（如 19200 → '192.00'）。"""
    return f"{cents // 100}.{cents % 100:02d}"


def _attended_hours(conn: sqlite3.Connection, prepayment_id: int) -> int:
    row = conn.execute(
        "SELECT COALESCE(SUM(hours), 0) AS h FROM prepayment_sessions WHERE prepayment_id=?",
        (prepayment_id,),
    ).fetchone()
    return int(row["h"])


def _receipt_view(row: sqlite3.Row, *, idempotent: bool, created: bool,
                  message: str) -> dict[str, Any]:
    return {
        "receipt_no": row["receipt_no"],
        "prepayment_id": int(row["prepayment_id"]),
        "session_no": row["session_no"],
        "hours": int(row["hours"]),
        "registered_at": row["registered_at"],
        "created": created,
        "idempotent": idempotent,
        "message": message,
    }


def _fetch_prepayment(conn: sqlite3.Connection, prepayment_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM prepayments WHERE id=?", (prepayment_id,)).fetchone()
    if row is None:
        raise not_found("PREPAYMENT_NOT_FOUND", f"预缴单 {prepayment_id} 不存在")
    return row


def _recognition_for(conn: sqlite3.Connection, student_id: str,
                     required_course_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM recognitions WHERE student_id=? AND required_course_id=?",
        (student_id, required_course_id),
    ).fetchone()


def _sessions(conn: sqlite3.Connection, prepayment_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM prepayment_sessions WHERE prepayment_id=? ORDER BY id",
        (prepayment_id,),
    ).fetchall()
    return [
        {
            "receipt_no": r["receipt_no"],
            "session_no": r["session_no"],
            "hours": int(r["hours"]),
            "registered_at": r["registered_at"],
        }
        for r in rows
    ]


def _statement(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    """把预缴单渲染成财务查单口径：待结算显示状态；已结算读冻结快照。"""
    student = conn.execute(
        "SELECT id, name FROM students WHERE id=?", (row["student_id"],)
    ).fetchone()
    course = conn.execute(
        "SELECT id, code, name, required_hours FROM required_courses WHERE id=?",
        (row["required_course_id"],),
    ).fetchone()
    sessions = _sessions(conn, int(row["id"]))
    status = row["status"]

    settlement: dict[str, Any] | None = None
    if status == "settled":
        attended = int(row["settled_attended_hours"] or 0)
        unused = max(0, int(row["prepaid_hours"]) - attended)
        refund_cents = int(row["refund_cents"] or 0)
        recognition = None
        if row["settlement_recognition_id"] is not None:
            r = conn.execute(
                """
                SELECT g.id, g.combo_id, g.batch_id, c.name AS combo_name
                FROM recognitions g JOIN combos c ON c.id = g.combo_id
                WHERE g.id=?
                """,
                (row["settlement_recognition_id"],),
            ).fetchone()
            if r is not None:
                recognition = {
                    "recognition_id": int(r["id"]),
                    "combo_id": r["combo_id"],
                    "combo_name": r["combo_name"],
                    "batch_id": r["batch_id"],
                }
        settlement = {
            "settled_at": row["settled_at"],
            "batch_id": row["settlement_batch_id"],
            "recognition": recognition,
            "attended_hours": attended,
            "unused_hours": unused,
            "unit_price_cents": int(row["unit_price_cents"]),
            "refund_cents": refund_cents,
            "refund_yuan": _money(refund_cents),
            "formula": (
                f"未用学时 ({int(row['prepaid_hours'])} - {attended} = {unused})"
                f" × 单价 {int(row['unit_price_cents'])} 分/学时 = {refund_cents} 分"
            ),
            "snapshot": True,
        }
        attended_now = attended
        amount = {
            "settled": True,
            "unused_hours": unused,
            "refund_cents": refund_cents,
            "refund_yuan": _money(refund_cents),
            "currency": "CNY",
        }
    else:
        attended_now = _attended_hours(conn, int(row["id"]))
        amount = {
            "settled": False,
            "unused_hours": None,
            "refund_cents": None,
            "refund_yuan": None,
            "currency": "CNY",
            "note": "预缴单待结算：对应必修课的抵认整批确认成功后，才按未用学时 × 单价结算应退额",
        }

    return {
        "prepayment_id": int(row["id"]),
        "student": {"id": student["id"], "name": student["name"]} if student else
                   {"id": row["student_id"], "name": None},
        "required_course": {
            "id": course["id"],
            "code": course["code"],
            "name": course["name"],
            "required_hours": int(course["required_hours"]),
        } if course else {"id": row["required_course_id"], "code": None, "name": None},
        "prepaid_hours": int(row["prepaid_hours"]),
        "unit_price_cents": int(row["unit_price_cents"]),
        "status": status,
        "status_label": PREPAYMENT_STATUS_LABEL.get(status, status),
        "created_at": row["created_at"],
        "attended_hours": attended_now,
        "session_count": len(sessions),
        "sessions": sessions,
        "settlement": settlement,
        "amount": amount,
    }


# ---------------------------------------------------------------- 开预缴单

def open_prepayment(conn: sqlite3.Connection, payload: PrepaymentCreate) -> dict[str, Any]:
    student = conn.execute("SELECT * FROM students WHERE id=?", (payload.student_id,)).fetchone()
    if student is None:
        raise not_found("STUDENT_NOT_FOUND", f"学号 {payload.student_id} 不存在")
    course = conn.execute(
        "SELECT * FROM required_courses WHERE id=?", (payload.required_course_id,)
    ).fetchone()
    if course is None:
        raise not_found(
            "REQUIRED_NOT_FOUND",
            f"必修课程 {payload.required_course_id} 不存在",
        )

    # 确认后拒绝新开预缴单（该生该必修已抵认）
    existing_rec = _recognition_for(conn, payload.student_id, payload.required_course_id)
    if existing_rec is not None:
        raise conflict(
            "REQUIRED_ALREADY_CONFIRMED",
            f"必修 {payload.required_course_id}（{course['name']}）已完成抵认确认"
            f"（组合 {existing_rec['combo_id']}，批次 {existing_rec['batch_id']}），"
            "确认后不能再新开预缴单",
            details={
                "student_id": payload.student_id,
                "required_course_id": payload.required_course_id,
                "combo_id": existing_rec["combo_id"],
                "batch_id": existing_rec["batch_id"],
            },
        )

    existing = conn.execute(
        "SELECT * FROM prepayments WHERE student_id=? AND required_course_id=?",
        (payload.student_id, payload.required_course_id),
    ).fetchone()
    if existing is not None:
        raise conflict(
            "PREPAYMENT_EXISTS",
            f"学号 {payload.student_id} 的必修 {payload.required_course_id} 已有预缴单"
            f"（#{existing['id']}，状态 {PREPAYMENT_STATUS_LABEL.get(existing['status'], existing['status'])}）；"
            "每生每门必修至多一笔预缴单",
            details={"prepayment_id": int(existing["id"]), "status": existing["status"]},
        )

    try:
        cur = conn.execute(
            "INSERT INTO prepayments(student_id, required_course_id, prepaid_hours, unit_price_cents)"
            " VALUES (?,?,?,?)",
            (payload.student_id, payload.required_course_id,
             payload.prepaid_hours, payload.unit_price_cents),
        )
        conn.commit()
    except sqlite3.IntegrityError as exc:
        # UNIQUE(student_id, required_course_id) 兜底并发重复开单
        conn.rollback()
        raise conflict(
            "PREPAYMENT_EXISTS",
            f"学号 {payload.student_id} 的必修 {payload.required_course_id} 已有预缴单；"
            "每生每门必修至多一笔预缴单",
            details={"student_id": payload.student_id,
                     "required_course_id": payload.required_course_id},
        ) from exc
    return _statement(conn, _fetch_prepayment(conn, int(cur.lastrowid)))


# ---------------------------------------------------------------- 课次登记

def register_session(conn: sqlite3.Connection, prepayment_id: int,
                     payload: SessionCreate) -> tuple[dict[str, Any], bool]:
    """登记课次；返回 (回执, 是否新建)。

    同一课次按原学时重报返回原回执（200，不重复计费）；改报学时 409；
    累计超出预缴学时 409；预缴单已结算（确认后）拒绝新登记课次 409。
    """
    prepayment = _fetch_prepayment(conn, prepayment_id)

    existing = conn.execute(
        "SELECT * FROM prepayment_sessions WHERE prepayment_id=? AND session_no=?",
        (prepayment_id, payload.session_no),
    ).fetchone()
    if existing is not None:
        if int(existing["hours"]) != payload.hours:
            raise conflict(
                "SESSION_HOURS_MISMATCH",
                f"课次 {payload.session_no} 已按 {existing['hours']} 学时登记"
                f"（回执 {existing['receipt_no']}），不能改报为 {payload.hours} 学时；原回执照旧",
                details={
                    "prepayment_id": prepayment_id,
                    "session_no": payload.session_no,
                    "registered_hours": int(existing["hours"]),
                    "requested_hours": payload.hours,
                    "existing_receipt_no": existing["receipt_no"],
                },
            )
        return _receipt_view(
            existing, idempotent=True, created=False,
            message="同一课次按原学时重报，返回原回执，未重复计费",
        ), False

    if prepayment["status"] == "settled":
        raise conflict(
            "PREPAYMENT_SETTLED",
            f"预缴单 #{prepayment_id} 已结算（抵认批次 {prepayment['settlement_batch_id']}），"
            "确认后拒绝登记新课次",
            details={
                "prepayment_id": prepayment_id,
                "batch_id": prepayment["settlement_batch_id"],
                "settled_at": prepayment["settled_at"],
            },
        )
    # 兜底：该必修已有确认时，不再接受新课次（正常流程下预缴单此时已结算）
    rec = _recognition_for(conn, prepayment["student_id"], prepayment["required_course_id"])
    if rec is not None:
        raise conflict(
            "REQUIRED_ALREADY_CONFIRMED",
            f"必修 {prepayment['required_course_id']} 已完成抵认确认（批次 {rec['batch_id']}），"
            "确认后拒绝登记新课次",
            details={"prepayment_id": prepayment_id, "batch_id": rec["batch_id"]},
        )

    attended = _attended_hours(conn, prepayment_id)
    prepaid = int(prepayment["prepaid_hours"])
    if attended + payload.hours > prepaid:
        raise conflict(
            "SESSION_HOURS_EXCEED",
            f"累计已上学时 {attended} + 本次 {payload.hours} = {attended + payload.hours}，"
            f"超出预缴学时 {prepaid}；本次登记退回",
            details={
                "prepayment_id": prepayment_id,
                "prepaid_hours": prepaid,
                "attended_hours": attended,
                "requested_hours": payload.hours,
                "would_exceed_by": attended + payload.hours - prepaid,
            },
        )

    receipt_no = "RCPT-" + uuid.uuid4().hex[:12].upper()
    try:
        cur = conn.execute(
            "INSERT INTO prepayment_sessions(prepayment_id, session_no, hours, receipt_no)"
            " VALUES (?,?,?,?)",
            (prepayment_id, payload.session_no, payload.hours, receipt_no),
        )
        conn.commit()
    except sqlite3.IntegrityError:
        # 并发下同一课次被同时登记：回读已有回执，按幂等/改报口径处理
        row = conn.execute(
            "SELECT * FROM prepayment_sessions WHERE prepayment_id=? AND session_no=?",
            (prepayment_id, payload.session_no),
        ).fetchone()
        conn.rollback()
        if row is not None and int(row["hours"]) == payload.hours:
            return _receipt_view(
                row, idempotent=True, created=False,
                message="同一课次按原学时重报，返回原回执，未重复计费",
            ), False
        raise conflict(
            "SESSION_HOURS_MISMATCH",
            f"课次 {payload.session_no} 登记发生并发冲突，原回执照旧",
            details={"prepayment_id": prepayment_id, "session_no": payload.session_no},
        )
    row = conn.execute(
        "SELECT * FROM prepayment_sessions WHERE id=?", (int(cur.lastrowid),)
    ).fetchone()
    return _receipt_view(
        row, idempotent=False, created=True,
        message="课次登记成功，已上学时已计入本预缴单，等待抵认整批确认后结算",
    ), True


# ---------------------------------------------------------------- 查询

def get_prepayment(conn: sqlite3.Connection, prepayment_id: int) -> dict[str, Any]:
    return _statement(conn, _fetch_prepayment(conn, prepayment_id))


def find_prepayments(conn: sqlite3.Connection, student_id: str | None,
                     required_course_id: str | None) -> list[dict[str, Any]]:
    sql = "SELECT * FROM prepayments WHERE 1=1"
    params: list[Any] = []
    if student_id:
        sql += " AND student_id=?"
        params.append(student_id)
    if required_course_id:
        sql += " AND required_course_id=?"
        params.append(required_course_id)
    sql += " ORDER BY id"
    rows = conn.execute(sql, params).fetchall()
    return [_statement(conn, r) for r in rows]


def finance_statement(conn: sqlite3.Connection, student_id: str,
                      required_course_id: str) -> dict[str, Any]:
    """财务按学号 + 必修课查单（未开单则 404）。

    未确认 → 状态「待结算」、应退额为空；已确认 → 按未用学时 × 预缴单价列出应退额，
    同时给出已上学时与抵认批次，金额取结算快照（回查不变）。
    """
    row = conn.execute(
        "SELECT * FROM prepayments WHERE student_id=? AND required_course_id=?",
        (student_id, required_course_id),
    ).fetchone()
    if row is None:
        raise not_found(
            "PREPAYMENT_NOT_FOUND",
            f"学号 {student_id} 的必修 {required_course_id} 没有预缴单",
        )
    return _statement(conn, row)


# ---------------------------------------------------------------- 结算（确认事务内调用）

def settle_prepayments_for_batch(
    conn: sqlite3.Connection,
    student_id: str,
    confirmed: list[dict[str, Any]],
    batch_id: str,
) -> list[dict[str, Any]]:
    """整批确认成功后，结算本批涉及的待结算预缴单（同一事务，不单独提交）。

    confirmed: [{required_course_id, recognition_id}]
    金额快照：attended = 确认前已登记课次学时合计；refund = (prepaid - attended) × unit_price。
    """
    settlements: list[dict[str, Any]] = []
    for item in confirmed:
        row = conn.execute(
            "SELECT * FROM prepayments WHERE student_id=? AND required_course_id=?"
            " AND status='pending'",
            (student_id, item["required_course_id"]),
        ).fetchone()
        if row is None:
            continue
        attended = _attended_hours(conn, int(row["id"]))
        unused = max(0, int(row["prepaid_hours"]) - attended)
        refund_cents = unused * int(row["unit_price_cents"])
        conn.execute(
            "UPDATE prepayments SET status='settled',"
            " settled_at=datetime('now','localtime'),"
            " settlement_batch_id=?, settlement_recognition_id=?,"
            " settled_attended_hours=?, refund_cents=?"
            " WHERE id=? AND status='pending'",
            (batch_id, item["recognition_id"], attended, refund_cents, int(row["id"])),
        )
        settlements.append({
            "prepayment_id": int(row["id"]),
            "student_id": student_id,
            "required_course_id": item["required_course_id"],
            "recognition_id": item["recognition_id"],
            "batch_id": batch_id,
            "prepaid_hours": int(row["prepaid_hours"]),
            "attended_hours": attended,
            "unused_hours": unused,
            "unit_price_cents": int(row["unit_price_cents"]),
            "refund_cents": refund_cents,
            "refund_yuan": _money(refund_cents),
        })
    return settlements
