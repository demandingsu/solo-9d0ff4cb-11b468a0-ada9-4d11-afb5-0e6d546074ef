#!/usr/bin/env python3
"""交付演示脚本：对正在运行的 API（默认 http://127.0.0.1:8000）跑完整业务剧情。

剧情：
  场景一  S2026001 老师暂选 R2→C21（看似满分覆盖），试算显示反而多补 40 学时；
          该暂选合规，确认成功。
  场景二  S2026002 先建旧试算（R1→C12），随后另一批确认占用其所需记录，
          再确认旧试算 → 409 整批退回，原有确认照旧。
  附加    混合批次一项无效 → 整批不写入；每生 16 条记录上限；重复记录拦截。
  场景三  退费核算：开预缴单（待结算）→ 课次回执幂等/改报与超额退回 →
          与整批确认交错（整批失败不结算、课次照旧）→ 合规批次只结算本批涉及的单 →
          财务查单给应退额/已上学时/抵认批次且回查不变 → 确认后拒绝新课次与新开单。

用法：python scripts/demo.py [BASE_URL]
退出码 0 表示全部断言通过。
"""
from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request

BASE = sys.argv[1].rstrip("/") if len(sys.argv) > 1 else "http://127.0.0.1:8000"
FAILURES: list[str] = []


def check(cond: bool, msg: str) -> None:
    tag = "PASS" if cond else "FAIL"
    print(f"  [{tag}] {msg}")
    if not cond:
        FAILURES.append(msg)


def call(method: str, path: str, body=None):
    url = BASE + path
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            status = resp.status
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        status = exc.code
        raw = exc.read().decode("utf-8")
    try:
        payload = json.loads(raw) if raw else None
    except json.JSONDecodeError:
        payload = raw
    print(f"\n>>> {method} {path} -> HTTP {status}")
    if body is not None:
        print("    请求: " + json.dumps(body, ensure_ascii=False))
    return status, payload


def show_plan(title: str, plan: dict) -> None:
    t = plan["totals"]
    print(f"  ▶ {title}：补修总学时 {t['makeup_hours']}，"
          f"补修课程 {t['makeup_course_count']} 门，"
          f"抵认 {t['recognized_hours']}/{t['required_hours']} 学时，"
          f"占用外校记录 {t['record_count_used']} 条")
    for it in plan["items"]:
        combo = f"{it['combo_id']} {it['combo_name']}" if it["combo_id"] else "（不抵认）"
        mark = {"confirmed": "已确认", "tentative": "暂选", "optimized": "自由最优", "none": "全补"}.get(
            it["status"], it["status"])
        print(f"      · [{mark}] {it['required_code']} {it['required_name']}："
              f"必修 {it['required_hours']} / 抵认 {it['recognized_hours']} / 补修 {it['makeup_hours']}"
              f"  ← {combo}")
    if not plan["makeup_list"]:
        print("      （补修清单为空：全部必修均被组合覆盖）")


def wait_for_health() -> None:
    print(f"等待服务就绪：{BASE}/health")
    for i in range(30):
        try:
            with urllib.request.urlopen(BASE + "/health", timeout=3) as resp:
                if resp.status == 200:
                    print("  服务已就绪。")
                    return
        except Exception:
            time.sleep(1)
    raise SystemExit("服务在 30 秒内未就绪，请先启动 API（docker compose up 或 uvicorn）")


def main() -> int:
    wait_for_health()

    # /docs 可访问
    try:
        with urllib.request.urlopen(BASE + "/docs", timeout=5) as resp:
            docs_html = resp.read().decode("utf-8", errors="replace")
        check(resp.status == 200 and "swagger" in docs_html.lower(), "GET /docs 返回 Swagger UI")
    except Exception as exc:  # noqa: BLE001
        check(False, f"GET /docs 可访问：{exc}")

    # 0. 重置标准演示数据，保证可重复
    status, data = call("POST", "/api/admin/reset-demo")
    check(status == 200 and data.get("reset") is True, "重置演示数据成功")
    print("    播种计数：" + json.dumps(data.get("seeded", {}), ensure_ascii=False))

    # ============================================================
    # 场景一：老师暂选导致多补课（合规但更差，仍可确认）
    # ============================================================
    print("\n" + "=" * 78)
    print("场景一：S2026001 林晓 —— 暂选 R2→C21（单门高数抵认，表面满分覆盖）")
    print("=" * 78)

    status, stu = call("GET", "/api/students/S2026001")
    check(status == 200, "读取 S2026001 详情")
    print(f"    外校记录 {stu['record_count']}/{stu['max_records']} 条；"
          f"已有确认 {[g['required_course_id'] + '→' + g['combo_id'] for g in stu['recognitions']]}")

    body = {"student_id": "S2026001",
            "tentative": [{"required_course_id": "R2", "combo_id": "C21"}]}
    status, trial = call("POST", "/api/trials", body)
    check(status == 201, "创建试算单成功")
    tid1 = trial["trial_id"]
    print(f"    试算单 {tid1}；创建时暂选校验错误：{trial['result']['creation_errors']}")
    check(trial["live_check"]["valid"] is True, "暂选 R2→C21 当前合规（记录存在且未被占用）")

    res = trial["result"]
    cmp_ = res["comparison"]
    print("\n  --- 无老师暂选：全局最省学时方案（沿用已确认 R3→C31）---")
    show_plan("基线", res["baseline"])
    print("\n  --- 带老师暂选 R2→C21：其余课程继续最优 ---")
    show_plan("带暂选", res["with_tentative"])

    print(f"\n  学时差：带暂选 {cmp_['with_tentative_makeup_hours']} - "
          f"基线 {cmp_['baseline_makeup_hours']} = {cmp_['delta_makeup_hours']} 学时")
    for d in cmp_["course_diffs"]:
        print(f"    课程差异 {d['required_code'] if 'required_code' in d else d['required_course_id']} "
              f"{d['required_name']}：{d['baseline_combo_id']} 补修 {d['baseline_makeup_hours']} → "
              f"{d['tentative_combo_id']} 补修 {d['tentative_makeup_hours']} "
              f"(Δ{d['makeup_delta']:+d})")

    check(cmp_["baseline_makeup_hours"] == 56, "基线最省补修 = 56 学时（R1→C11 补16 + R2→C22 补40）")
    check(cmp_["with_tentative_makeup_hours"] == 96, "带暂选补修 = 96 学时（R1 被锁死只能全补 96）")
    check(cmp_["delta_makeup_hours"] == 40, "学时差 = +40（暂选导致多补 40 学时）")
    check(cmp_["tentative_causes_more"] is True, "标记 tentative_causes_more=true")

    # 试算不占记录
    status, stu2 = call("GET", "/api/students/S2026001")
    check({g["required_course_id"] for g in stu2["recognitions"]} == {"R3"},
          "试算后 S2026001 仍只有种子确认 R3（试算不占记录）")

    # 合规的更差暂选也能确认
    status, confirmed = call("POST", f"/api/trials/{tid1}/confirm")
    check(status == 201 and confirmed["confirmed_count"] == 1,
          "合规但增加补修的暂选确认成功（201，1 项）")
    print("    确认结果：" + json.dumps(confirmed, ensure_ascii=False))

    status, stu3 = call("GET", "/api/students/S2026001")
    conf_map = {g["required_course_id"]: g["combo_id"] for g in stu3["recognitions"]}
    check(conf_map == {"R3": "C31", "R2": "C21"},
          f"确认后 S2026001 抵认态为 {conf_map}")
    status, t1again = call("GET", f"/api/trials/{tid1}")
    check(t1again["status"] == "confirmed", "试算单状态已置为 confirmed")
    status, dup = call("POST", f"/api/trials/{tid1}/confirm")
    check(status == 409 and dup["error"]["code"] == "TRIAL_ALREADY_CONFIRMED",
          "重复确认同一试算被拒（409 TRIAL_ALREADY_CONFIRMED）")

    # ============================================================
    # 场景二：旧试算遇到冲突
    # ============================================================
    print("\n" + "=" * 78)
    print("场景二：S2026002 陈晨 —— 旧试算 T_old（R1→C12）事后遇到记录冲突")
    print("=" * 78)

    status, stu = call("GET", "/api/students/S2026002")
    seed_conf = {g["required_course_id"]: g["combo_id"] for g in stu["recognitions"]}
    check(seed_conf == {"R3": "C31"}, f"初始已有种子确认 {seed_conf}（原有确认）")
    print(f"    外校记录 {[r['ext_code'] for r in stu['records']]}")

    status, told = call("POST", "/api/trials", {
        "student_id": "S2026002",
        "tentative": [{"required_course_id": "R1", "combo_id": "C12"}],
    })
    check(status == 201, "旧试算创建成功（当时 R1→C12 所需 MATH-EXT-01/02 均空闲）")
    tid_old = told["trial_id"]
    old_cmp = told["result"]["comparison"]
    print(f"    旧试算 {tid_old}：基线补修 {old_cmp['baseline_makeup_hours']}，"
          f"带暂选 {old_cmp['with_tentative_makeup_hours']}，Δ{old_cmp['delta_makeup_hours']:+d}")
    check(told["live_check"]["valid"] is True, "旧试算创建时暂选合规")

    # 事后状态变化：另一批确认 R2→C21，占用旧试算需要的 MATH-EXT-01
    status, newconf = call("POST", "/api/confirmations", {
        "student_id": "S2026002",
        "selections": [{"required_course_id": "R2", "combo_id": "C21"}],
    })
    check(status == 201, "期间另一批确认 R2→C21 成功（占用 MATH-EXT-01）")

    status, told_now = call("GET", f"/api/trials/{tid_old}")
    lc = told_now["live_check"]
    print(f"    旧试算复检：stale={lc['stale']} valid={lc['valid']} "
          f"fingerprint {lc['base_fingerprint']} → {lc['current_fingerprint']}")
    for e in lc["errors"]:
        print(f"      冲突预检：[{e['code']}] {e['message']}")
    check(lc["stale"] is True and lc["valid"] is False, "GET 旧试算已能检出状态过期与冲突")
    check(any(e["code"] == "RECORD_ALREADY_USED" for e in lc["errors"]),
          "冲突原因包含 RECORD_ALREADY_USED（MATH-EXT-01 已被 R2→C21 占用）")

    status, reject = call("POST", f"/api/trials/{tid_old}/confirm")
    check(status == 409 and reject["error"]["code"] == "BATCH_INVALID",
          "确认旧试算被整批退回（HTTP 409 BATCH_INVALID）")
    err_codes = [e["code"] for e in reject["error"]["details"]["errors"]]
    print("    退回明细错误码：" + json.dumps(err_codes, ensure_ascii=False))
    print("    退回信息：" + reject["error"]["message"])
    check("RECORD_ALREADY_USED" in err_codes, "退回明细含 RECORD_ALREADY_USED")
    check(reject["error"]["details"]["trial_id"] == tid_old, "退回响应带旧试算 id")

    status, stu = call("GET", "/api/students/S2026002")
    now_conf = {g["required_course_id"]: g["combo_id"] for g in stu["recognitions"]}
    print(f"    冲突后 S2026002 确认态：{now_conf}")
    check(now_conf == {"R3": "C31", "R2": "C21"},
          "旧试算的 R1→C12 未写入；种子 R3 与期间 R2 确认均照旧保留")
    status, told_final = call("GET", f"/api/trials/{tid_old}")
    check(told_final["status"] == "conflict", "旧试算状态标记为 conflict")

    # ============================================================
    # 附加：混合批次一项无效 → 整批退回，合法项也不写入
    # ============================================================
    print("\n" + "=" * 78)
    print("附加：S2026001 混合批次 [R1→C11（记录已被占用，无效）, R4→C41（合法）]")
    print("=" * 78)
    status, mixed = call("POST", "/api/confirmations", {
        "student_id": "S2026001",
        "selections": [
            {"required_course_id": "R1", "combo_id": "C11"},
            {"required_course_id": "R4", "combo_id": "C41"},
        ],
    })
    check(status == 409 and mixed["error"]["code"] == "BATCH_INVALID",
          "混合批次被拒（409 BATCH_INVALID）")
    codes = [e["code"] for e in mixed["error"]["details"]["errors"]]
    print("    错误码：" + json.dumps(codes, ensure_ascii=False))
    check("RECORD_ALREADY_USED" in codes, "R1→C11 因 MATH-EXT-01 被 R2 占用而无效")
    status, stu = call("GET", "/api/students/S2026001")
    final_conf = {g["required_course_id"]: g["combo_id"] for g in stu["recognitions"]}
    check(final_conf == {"R3": "C31", "R2": "C21"},
          f"整批回退后合法的 R4→C41 也未写入（当前确认态 {final_conf}）")

    # ============================================================
    # 附加：16 条外校记录上限
    # ============================================================
    print("\n" + "=" * 78)
    print("附加：每生最多 16 条外校记录")
    print("=" * 78)
    sid = "S900001"
    call("POST", "/api/students", {"id": sid, "name": "上限测试生"})
    status, cat = call("GET", "/api/catalog")
    codes = [c["code"] for c in cat["ext_courses"]]
    check(len(codes) >= 17, f"外校目录至少 17 个代码（实际 {len(codes)}），可测上限")

    ok = 0
    for i, code in enumerate(codes[:15]):
        st, _ = call("POST", f"/api/students/{sid}/records", {"ext_code": code})
        if st == 201:
            ok += 1
    check(ok == 15, f"前 15 条记录添加成功（{ok}/15）")

    st, dup = call("POST", f"/api/students/{sid}/records", {"ext_code": codes[0]})
    check(st == 409 and dup["error"]["code"] == "RECORD_DUPLICATE",
          "同一外校课程代码重复添加被拒（RECORD_DUPLICATE）")

    st, _ = call("POST", f"/api/students/{sid}/records", {"ext_code": codes[15]})
    check(st == 201, "第 16 条记录添加成功（达到上限）")

    st, over = call("POST", f"/api/students/{sid}/records", {"ext_code": codes[16]})
    check(st == 409 and over["error"]["code"] == "RECORD_LIMIT",
          "第 17 条被拒（409 RECORD_LIMIT，最多 16 条）")
    print("    上限拦截信息：" + over["error"]["message"])

    # ============================================================
    # 场景三：退费核算 —— 报课次与确认交错、整批失败不结算、确认后拒绝
    # ============================================================
    print("\n" + "=" * 78)
    print("场景三：S2026002 陈晨 —— 预缴单 + 课次登记与整批确认交错")
    print("=" * 78)

    status, pp1 = call("POST", "/api/prepayments", {
        "student_id": "S2026002", "required_course_id": "R1",
        "prepaid_hours": 40, "unit_price_cents": 1200,
    })
    check(status == 201 and pp1["status"] == "pending", "教务开 R1 预缴单：40 学时 × 12.00 元/学时")
    p1 = pp1["prepayment_id"]

    status, pp2 = call("POST", "/api/prepayments", {
        "student_id": "S2026002", "required_course_id": "R4",
        "prepaid_hours": 30, "unit_price_cents": 900,
    })
    check(status == 201, "再开 R4 预缴单：30 学时 × 9.00 元/学时")
    p2 = pp2["prepayment_id"]

    status, stmt = call("GET", "/api/students/S2026002/prepayments/R1")
    check(status == 200 and stmt["status_label"] == "待结算",
          "未确认时财务查单显示「待结算」，应退额为空")
    check(stmt["amount"]["refund_cents"] is None, "待结算时不给应退金额")

    # 课次登记：首报 / 原学时重报同一回执 / 改报学时拒绝 / 累计超预缴拒绝
    status, r1 = call("POST", f"/api/prepayments/{p1}/sessions",
                      {"session_no": "S-R1-01", "hours": 12})
    check(status == 201 and r1["created"] is True, "课次 S-R1-01 首次登记 12 学时，出回执")
    status, r1b = call("POST", f"/api/prepayments/{p1}/sessions",
                       {"session_no": "S-R1-01", "hours": 12})
    check(status == 200 and r1b["receipt_no"] == r1["receipt_no"] and r1b["idempotent"] is True,
          "同一课次按原学时重报 → 200 原回执，不重复计费")
    status, bad = call("POST", f"/api/prepayments/{p1}/sessions",
                       {"session_no": "S-R1-01", "hours": 20})
    check(status == 409 and bad["error"]["code"] == "SESSION_HOURS_MISMATCH",
          "同一课次改报学时被拒（409 SESSION_HOURS_MISMATCH），原回执照旧")
    status, over_s = call("POST", f"/api/prepayments/{p1}/sessions",
                          {"session_no": "S-R1-02", "hours": 29})
    check(status == 409 and over_s["error"]["code"] == "SESSION_HOURS_EXCEED",
          "累计 12+29=41 超出预缴 40，本次登记退回（SESSION_HOURS_EXCEED）")
    status, stmt = call("GET", f"/api/students/S2026002/prepayments/R1")
    check(stmt["attended_hours"] == 12 and stmt["session_count"] == 1,
          "被拒的登记未计入：已上学时仍为 12、课次 1 条")

    status, _ = call("POST", f"/api/prepayments/{p2}/sessions",
                     {"session_no": "S-R4-01", "hours": 6})
    check(status == 201, "R4 登记课次 S-R4-01 已上 6 学时")

    # 整批确认失败：前序场景 R2→C21 已占用 MATH-EXT-01，R1→C11 无效；R4→C41 合法
    status, failed = call("POST", "/api/confirmations", {
        "student_id": "S2026002",
        "selections": [
            {"required_course_id": "R1", "combo_id": "C11"},
            {"required_course_id": "R4", "combo_id": "C41"},
        ],
    })
    check(status == 409 and failed["error"]["code"] == "BATCH_INVALID",
          "含无效项的整批确认被退回（409 BATCH_INVALID）")
    err_codes = [e["code"] for e in failed["error"]["details"]["errors"]]
    check("RECORD_ALREADY_USED" in err_codes,
          "退回原因含 RECORD_ALREADY_USED（MATH-EXT-01 已被前序 R2→C21 占用）")

    status, s1 = call("GET", "/api/students/S2026002/prepayments/R1")
    status, s2 = call("GET", "/api/students/S2026002/prepayments/R4")
    check(s1["status"] == "pending" and s2["status"] == "pending",
          "整批失败后两张预缴单都仍是「待结算」（只有整批成功才结算）")
    check(s1["attended_hours"] == 12 and s2["attended_hours"] == 6,
          "整批失败后课次记录照旧、已上学时不丢")
    status, stu_now = call("GET", "/api/students/S2026002")
    conf_now = {g["required_course_id"]: g["combo_id"] for g in stu_now["recognitions"]}
    check(conf_now == {"R3": "C31", "R2": "C21"},
          f"整批失败后确认态未新增（合法的 R4 也未写入，当前 {conf_now}）")

    # 确认前继续交错登记新课次，再提交合规批次 → 只有本批涉及的预缴单结算
    status, _ = call("POST", f"/api/prepayments/{p1}/sessions",
                     {"session_no": "S-R1-02", "hours": 8})
    check(status == 201, "失败批之后继续登记新课次 S-R1-02 8 学时（交错允许）")
    status, ok = call("POST", "/api/confirmations", {
        "student_id": "S2026002",
        "selections": [{"required_course_id": "R4", "combo_id": "C41"}],
    })
    check(status == 201 and ok["settlement_count"] == 1,
          "合规批次（仅 R4→C41）确认成功，只结算本批涉及的 R4 预缴单")
    st = ok["settlements"][0]
    check(st["attended_hours"] == 6 and st["unused_hours"] == 24
          and st["refund_cents"] == 21600 and st["refund_yuan"] == "216.00",
          "结算快照：已上 6 学时、未用 24 学时、应退 216.00 元（24 × 900 分）")

    status, stmt1 = call("GET", "/api/students/S2026002/prepayments/R4")
    check(stmt1["status_label"] == "已结算", "财务查单 R4 显示「已结算」")
    check(stmt1["amount"]["refund_cents"] == 21600,
          "应退额 = 未用学时 × 预缴单价 = 21600 分")
    check(stmt1["settlement"]["batch_id"] == ok["batch_id"],
          "查单给出抵认批次号（与本次确认批次一致）")
    check(stmt1["settlement"]["recognition"]["combo_id"] == "C41", "查单给出抵认组合 R4→C41")
    check(stmt1["attended_hours"] == 6, "查单给出已上学时 6")
    status, stmt1_r1 = call("GET", "/api/students/S2026002/prepayments/R1")
    check(stmt1_r1["status"] == "pending" and stmt1_r1["attended_hours"] == 20,
          "未被本批涉及的 R1 预缴单仍待结算（已上学时 20 照常累计）")

    # 确认后拒绝新登记课次、拒绝新开预缴单；回查金额不变
    status, late = call("POST", f"/api/prepayments/{p2}/sessions",
                        {"session_no": "S-R4-02", "hours": 3})
    check(status == 409 and late["error"]["code"] == "PREPAYMENT_SETTLED",
          "确认后登记新课次被拒（409 PREPAYMENT_SETTLED）")
    status, same = call("POST", f"/api/prepayments/{p2}/sessions",
                        {"session_no": "S-R4-01", "hours": 6})
    check(status == 200 and same["idempotent"] is True,
          "确认后同课次原学时重报仍返回原回执（幂等，不产生新计费）")
    status, newpp = call("POST", "/api/prepayments", {
        "student_id": "S2026002", "required_course_id": "R4",
        "prepaid_hours": 10, "unit_price_cents": 700,
    })
    check(status == 409 and newpp["error"]["code"] == "REQUIRED_ALREADY_CONFIRMED",
          "确认后新开同必修预缴单被拒（409 REQUIRED_ALREADY_CONFIRMED）")
    status, stmt1b = call("GET", "/api/students/S2026002/prepayments/R4")
    check(stmt1b["amount"] == stmt1["amount"] and stmt1b["settlement"] == stmt1["settlement"],
          "回查金额与结算快照完全不变")

    # 凭试算单确认也同样结算
    status, pp3 = call("POST", "/api/prepayments", {
        "student_id": "S2026002", "required_course_id": "R5",
        "prepaid_hours": 80, "unit_price_cents": 1500,
    })
    check(status == 201, "再开 R5 预缴单：80 学时 × 15.00 元/学时")
    p3 = pp3["prepayment_id"]
    status, _ = call("POST", f"/api/prepayments/{p3}/sessions",
                     {"session_no": "S-R5-01", "hours": 20})
    status, trial3 = call("POST", "/api/trials", {
        "student_id": "S2026002",
        "tentative": [{"required_course_id": "R5", "combo_id": "C51"}],
    })
    check(status == 201, "凭 R5→C51 发起试算单")
    status, conf3 = call("POST", f"/api/trials/{trial3['trial_id']}/confirm")
    check(status == 201 and conf3["settlement_count"] == 1,
          "凭试算单确认成功，同样结算 R5 预缴单")
    status, stmt3 = call("GET", "/api/students/S2026002/prepayments/R5")
    check(stmt3["status"] == "settled" and stmt3["amount"]["refund_cents"] == (80 - 20) * 1500,
          "凭试算单确认的结算结果：应退 (80-20)×1500 = 90000 分")

    # ============================================================
    print("\n" + "=" * 78)
    if FAILURES:
        print(f"演示完成，但有 {len(FAILURES)} 项断言失败：")
        for f in FAILURES:
            print("  - " + f)
        return 1
    print("全部演示断言通过 ✅  （抵认两场景 + 整批退回 + 16 条上限 + 退费核算交错场景均符合预期）")
    print("=" * 78)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
