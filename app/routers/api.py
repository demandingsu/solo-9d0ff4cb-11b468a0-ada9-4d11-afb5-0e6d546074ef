"""HTTP 路由：学生/记录、目录、试算、确认、退费核算、演示重置。"""
from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, Query, Response

from app.db import get_conn
from app.schemas import (
    ConfirmBatchIn, PrepaymentCreate, RecordCreate, SessionCreate, StudentCreate, TrialCreate,
)
from app import service, refunds

router = APIRouter(prefix="/api", tags=["抵认试算与确认"])


# ---------------- 学生与已修记录 ----------------

@router.get("/students", summary="学生列表（含记录数/确认数）")
def list_students(conn: sqlite3.Connection = Depends(get_conn)):
    return {"students": service.list_students(conn)}


@router.post("/students", status_code=201, summary="新建学生")
def create_student(body: StudentCreate, conn: sqlite3.Connection = Depends(get_conn)):
    return service.create_student(conn, body.id, body.name)


@router.get("/students/{student_id}", summary="学生详情：外校记录 + 已确认抵认")
def student_detail(student_id: str, conn: sqlite3.Connection = Depends(get_conn)):
    return service.student_detail(conn, student_id)


@router.post(
    "/students/{student_id}/records",
    status_code=201,
    summary="添加一条外校修课记录（每生最多 16 条）",
)
def add_record(student_id: str, body: RecordCreate,
               conn: sqlite3.Connection = Depends(get_conn)):
    return service.add_record(conn, student_id, body)


@router.delete(
    "/students/{student_id}/records/{record_id}",
    summary="删除一条未被确认占用的外校记录",
)
def delete_record(student_id: str, record_id: int,
                  conn: sqlite3.Connection = Depends(get_conn)):
    return service.delete_record(conn, student_id, record_id)


# ---------------- 目录 ----------------

@router.get("/catalog", summary="必修学时、认可组合及外校课程目录")
def get_catalog(conn: sqlite3.Connection = Depends(get_conn)):
    return service.catalog(conn)


# ---------------- 试算 ----------------

@router.post(
    "/trials",
    status_code=201,
    summary="发起试算：沿用已确认抵认，对比有无老师暂选的最省补修清单与学时差",
)
def create_trial(body: TrialCreate, conn: sqlite3.Connection = Depends(get_conn)):
    return service.create_trial(conn, body)


@router.get("/trials/{trial_id}", summary="查看旧试算快照，并按当前记录做冲突复检")
def get_trial(trial_id: str, conn: sqlite3.Connection = Depends(get_conn)):
    return service.get_trial(conn, trial_id)


@router.post(
    "/trials/{trial_id}/confirm",
    status_code=201,
    summary="确认旧试算中的暂选：按当前记录整批核对，一项无效整批退回",
)
def confirm_trial(trial_id: str, conn: sqlite3.Connection = Depends(get_conn)):
    return service.confirm_trial(conn, trial_id)


# ---------------- 直接整批确认 ----------------

@router.post(
    "/confirmations",
    status_code=201,
    summary="直接提交一批抵认确认（同样按当前记录整批核对、事务写入）",
)
def confirm_batch(body: ConfirmBatchIn, conn: sqlite3.Connection = Depends(get_conn)):
    return service.confirm_selections(conn, body)


# ---------------- 退费核算：预缴单与课次登记 ----------------

@router.post(
    "/prepayments",
    status_code=201,
    summary="教务开预缴单（学号 + 必修课；预缴学时、每学时单价整数分）",
    tags=["退费核算"],
)
def open_prepayment(body: PrepaymentCreate, conn: sqlite3.Connection = Depends(get_conn)):
    return refunds.open_prepayment(conn, body)


@router.get("/prepayments", summary="预缴单列表（可按学号/必修课过滤）", tags=["退费核算"])
def list_prepayments(
    student_id: str | None = Query(default=None, examples=["S2026001"]),
    required_course_id: str | None = Query(default=None, examples=["R2"]),
    conn: sqlite3.Connection = Depends(get_conn),
):
    return {
        "prepayments": refunds.find_prepayments(conn, student_id, required_course_id),
    }


@router.get(
    "/students/{student_id}/prepayments/{required_course_id}",
    summary="财务查单：未确认显示待结算；确认后按未用学时×单价列应退额（快照不变）",
    tags=["退费核算"],
)
def finance_statement(student_id: str, required_course_id: str,
                      conn: sqlite3.Connection = Depends(get_conn)):
    return refunds.finance_statement(conn, student_id, required_course_id)


@router.get("/prepayments/{prepayment_id}", summary="按预缴单号查单（同财务口径）", tags=["退费核算"])
def get_prepayment(prepayment_id: int, conn: sqlite3.Connection = Depends(get_conn)):
    return refunds.get_prepayment(conn, prepayment_id)


@router.post(
    "/prepayments/{prepayment_id}/sessions",
    status_code=201,
    summary="按课次号登记已上学时；同课次原学时重报返回原回执（200）",
    responses={200: {"description": "同一课次按原学时重报：返回原回执，不重复计费"}},
    tags=["退费核算"],
)
def register_session(prepayment_id: int, body: SessionCreate,
                     response: Response, conn: sqlite3.Connection = Depends(get_conn)):
    receipt, created = refunds.register_session(conn, prepayment_id, body)
    if not created:
        response.status_code = 200
    return receipt


# ---------------- 演示辅助 ----------------

@router.post("/admin/reset-demo", summary="【演示】清空并重新播种标准演示数据")
def reset_demo(conn: sqlite3.Connection = Depends(get_conn)):
    from app.seed import reset_database
    return reset_database(conn)
