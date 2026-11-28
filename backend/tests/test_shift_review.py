"""排班待核回执全链路测试。

覆盖需求场景：
1. 证书到期排班不再只失败，原排班申请以「待核」保留并生成待核回执，
   证书核验后值班员在原申请上重试，重试不产生第二笔排班申请；
2. 同一船员同一时段两班（A 班、B 班）共用一个有效接班回执并排队，
   证书复审通过前任何一班都不能确认，通过后队首可继续、另一班须改派；
3. 补证只覆盖驾驶岗当日 14-16 点、17 点失效，复审回执写清本岗实际
   可用时段；结束于 18 点或岗位不同的申请仍须等自己的资格证明。
"""
from __future__ import annotations

from datetime import datetime, timedelta

from app.services.crew_cert import CrewCertService
from app.services.crew_shift import CrewShiftService
from app.services.shift_review import ShiftReviewService
from app.store import store

DAY = (datetime.now() + timedelta(days=30)).strftime("%Y-%m-%d")


def _shift_values(crew: str, post: str, start: str, end: str) -> dict:
    return {
        "船员姓名": crew,
        "岗位": post,
        "上船日期": start.split(" ")[0],
        "下船日期": end.split(" ")[0],
        "当班开始": start,
        "当班结束": end,
    }


def _add_cert(crew: str, post: str, start: str, end: str, *, expired: bool = False) -> int:
    svc = CrewCertService()
    entry, result = svc.create_entry({
        "船员姓名": crew,
        "证书类型": "适任证书（补证）",
        "证书编号": f"CERT-{crew}-{post}-{end}",
        "适用岗位": post,
        "生效时间": start,
        "失效时间": end,
        "有效期至": end.split(" ")[0],
    })
    assert entry is not None, result
    if expired:
        done, msg = svc.run_action(entry["id"], "标记到期")
        assert done is not None, msg
    return entry["id"]


def _register_pending_supplement(crew: str, post: str) -> int:
    """登记一份尚在复审、未承诺覆盖时段的补证（复审通过前不能放行排班）。"""
    svc = CrewCertService()
    entry, result = svc.create_entry({
        "船员姓名": crew,
        "证书类型": "适任证书（补证）",
        "证书编号": f"CERT-NEW-{crew}-{post}",
        "适用岗位": post,
    })
    assert entry is not None, result
    return entry["id"]


def _approve_supplement(cert_id: int, post: str, start: str, end: str) -> dict:
    """复审通过：写入本岗实际可用时段并核验，驱动待核回执重算。"""
    cert = store.find("crew_cert", cert_id)
    cert["生效时间"] = start
    cert["失效时间"] = end
    cert["有效期至"] = end.split(" ")[0]
    done, msg = CrewCertService().run_action(cert_id, "核验证书")
    assert done is not None, msg
    return done


def _shift_count(crew: str) -> int:
    return sum(1 for row in store.rows("crew_shift") if row.get("船员姓名") == crew)


def _open_receipts(crew: str) -> list[dict]:
    return [
        row for row in store.rows("shift_review")
        if row.get("船员姓名") == crew and row.get("status") != "已结案"
    ]


def _receipt_for_shift(shift_id: int) -> dict:
    matches = [
        row for row in store.rows("shift_review")
        if str(row.get("原排班编号")) == str(shift_id)
    ]
    assert matches, f"排班单 {shift_id} 应关联排班待核回执"
    return matches[0]


class TestPendingReceiptKeepsOriginalApplication:
    """场景1：证书到期→待核回执→核验后在原申请上重试。"""

    def test_expired_creates_pending_shift_and_receipt(self):
        crew = "待核回执船员一"
        start, end = f"{DAY} 14:00", f"{DAY} 16:00"
        _add_cert(crew, "驾驶岗", "2020-01-01 00:00", f"{DAY} 00:00", expired=True)

        svc = CrewShiftService()
        entry, message = svc.create_entry(_shift_values(crew, "驾驶岗", start, end))
        assert entry is None, "证书未覆盖时登记应返回失败提示"
        assert "排班待核回执" in message

        shift = store.find("crew_shift", int(message.split("排班单 ")[1].split("，")[0]))
        assert shift["status"] == "待核", "原排班申请必须保留为待核而不是直接丢弃"
        assert shift["待核回执编号"]

        receipts = _open_receipts(crew)
        assert len(receipts) == 1
        receipt = receipts[0]
        assert receipt["原排班编号"] == shift["id"]
        assert receipt["status"] == "待核"

    def test_cannot_confirm_before_cert_review(self):
        crew = "待核回执船员二"
        start, end = f"{DAY} 14:00", f"{DAY} 16:00"
        _add_cert(crew, "驾驶岗", "2020-01-01 00:00", f"{DAY} 00:00", expired=True)

        svc = CrewShiftService()
        _, message = svc.create_entry(_shift_values(crew, "驾驶岗", start, end))
        shift_id = int(message.split("排班单 ")[1].split("，")[0])

        done, msg = svc.run_action(shift_id, "确认排班")
        assert done is None, "证书复审通过前不得确认任何一班"
        assert "待核" in msg

        review = ShiftReviewService()
        receipt = _receipt_for_shift(shift_id)
        retried, retry_msg = review.run_action(receipt["id"], "重试排班")
        assert retried is None, "补证复审未确认时重试必须被拒绝"
        assert "复审尚未通过" in retry_msg

    def test_retry_after_review_reuses_original_application(self):
        crew = "待核回执船员三"
        start, end = f"{DAY} 14:00", f"{DAY} 16:00"
        _add_cert(crew, "驾驶岗", "2020-01-01 00:00", f"{DAY} 00:00", expired=True)
        new_cert = _register_pending_supplement(crew, "驾驶岗")

        shift_svc = CrewShiftService()
        _, message = shift_svc.create_entry(_shift_values(crew, "驾驶岗", start, end))
        shift_id = int(message.split("排班单 ")[1].split("，")[0])
        receipt = _receipt_for_shift(shift_id)
        before = _shift_count(crew)

        # 补证复审通过：核验动作驱动回执重算
        cert_done = _approve_supplement(new_cert, "驾驶岗", f"{DAY} 14:00", f"{DAY} 17:00")
        assert cert_done["status"] == "已核验"

        review = ShiftReviewService()
        retried, retry_msg = review.run_action(receipt["id"], "重试排班")
        assert retried is not None, retry_msg
        assert retried["status"] == "已结案"

        shift = store.find("crew_shift", shift_id)
        assert shift["status"] == "待确认", "重试应让原排班申请恢复审理"
        assert _shift_count(crew) == before, "重试 A 不能分出第二笔排班申请"

        # 原申请恢复后即可由调度员确认
        confirmed, _ = shift_svc.run_action(shift_id, "确认排班")
        assert confirmed is not None and confirmed["status"] == "已确认"

        # 已结案回执的重试是幂等的，不会再动数据
        again, again_msg = review.run_action(receipt["id"], "重试排班")
        assert again is None and "已结案" in again_msg
        assert _shift_count(crew) == before

class TestConcurrentApplicationsOneValidReceipt:
    """场景2：A 班先保存待核，B 班同时段再申请，核验后分别重试。"""

    def test_two_shares_share_one_receipt_and_queue(self):
        crew = "并发待核船员四"
        start, end = f"{DAY} 14:00", f"{DAY} 16:00"
        _add_cert(crew, "驾驶岗", "2020-01-01 00:00", f"{DAY} 00:00", expired=True)
        new_cert = _register_pending_supplement(crew, "驾驶岗")

        shift_svc = CrewShiftService()
        _, msg_a = shift_svc.create_entry(_shift_values(crew, "驾驶岗", start, end))
        shift_a = int(msg_a.split("排班单 ")[1].split("，")[0])
        _, msg_b = shift_svc.create_entry(_shift_values(crew, "驾驶岗", start, end))
        shift_b = int(msg_b.split("排班单 ")[1].split("，")[0])

        assert shift_a != shift_b
        open_receipts = _open_receipts(crew)
        assert len(open_receipts) == 1, "同一时段只能有一个有效的接班回执"
        receipt = open_receipts[0]
        assert str(shift_a) in receipt["排队序号"] and str(shift_b) in receipt["排队序号"]

        # 核验前两班都不能确认/重试
        for shift_id in (shift_a, shift_b):
            assert shift_svc.run_action(shift_id, "确认排班")[0] is None
        assert ShiftReviewService().run_action(receipt["id"], "重试排班")[0] is None

        # 补证生效后回执重算：队首 A 可继续，B 在同一回执排队
        _approve_supplement(new_cert, "驾驶岗", f"{DAY} 14:00", f"{DAY} 17:00")
        receipt = store.find("shift_review", receipt["id"])
        assert receipt["status"] == "可继续"
        assert f"排班单 {shift_a}" in receipt["调度指引"]

        review = ShiftReviewService()
        ok_a, msg_a_retry = review.run_action(receipt["id"], "重试排班")
        assert ok_a is not None, msg_a_retry
        assert store.find("crew_shift", shift_a)["status"] == "待确认"
        assert store.find("crew_shift", shift_b)["status"] == "待核"
        # A 班重试后回执仍有效（同一时段唯一接班回执），转为需改派给 B
        assert ok_a["status"] == "需改派"
        assert str(shift_b) in ok_a["排队序号"]
        assert _open_receipts(crew) == [ok_a]

        # B 班重试被明确告知要改找其他人
        ok_b, msg_b_retry = review.run_action(receipt["id"], "重试排班")
        assert ok_b is None
        assert "改找其他人" in msg_b_retry or "改派" in msg_b_retry

        # B 班改派后回执结案，原 B 申请保留待核痕迹，未新增排班单
        total_before = _shift_count(crew)
        closed, _ = review.run_action(receipt["id"], "改派他人")
        assert closed["status"] == "已结案"
        assert store.find("crew_shift", shift_b)["status"] == "待核"
        assert _shift_count(crew) == total_before
        assert not _open_receipts(crew)

    def test_manual_duplicate_receipt_registration_blocked(self):
        crew = "并发待核船员五"
        start, end = f"{DAY} 14:00", f"{DAY} 16:00"
        _add_cert(crew, "驾驶岗", "2020-01-01 00:00", f"{DAY} 00:00", expired=True)
        shift_svc = CrewShiftService()
        _, msg = shift_svc.create_entry(_shift_values(crew, "驾驶岗", start, end))
        shift_id = int(msg.split("排班单 ")[1].split("，")[0])

        review = ShiftReviewService()
        duplicate, dup_msg = review.create_entry({
            "船员姓名": crew,
            "岗位": "驾驶岗",
            "当班开始": start,
            "当班结束": end,
            "原排班编号": shift_id + 999,
        })
        assert duplicate is None
        assert "已存在有效接班回执" in dup_msg


class TestCertCoverageWindow:
    """场景3：补证覆盖驾驶岗 14-16 点、17 点失效的时段语义。"""

    def test_receipt_states_actual_available_window(self):
        crew = "覆盖时段船员六"
        start, end = f"{DAY} 14:00", f"{DAY} 16:00"
        _add_cert(crew, "驾驶岗", "2020-01-01 00:00", f"{DAY} 00:00", expired=True)
        new_cert = _register_pending_supplement(crew, "驾驶岗")

        shift_svc = CrewShiftService()
        _, msg = shift_svc.create_entry(_shift_values(crew, "驾驶岗", start, end))
        shift_id = int(msg.split("排班单 ")[1].split("，")[0])
        receipt = _receipt_for_shift(shift_id)

        _approve_supplement(new_cert, "驾驶岗", f"{DAY} 14:00", f"{DAY} 17:00")
        receipt = store.find("shift_review", receipt["id"])
        assert receipt["status"] == "可继续"
        assert receipt["本岗可用时段"] == f"{DAY} 14:00 至 {DAY} 16:00"
        assert "14:00" in receipt["调度指引"] and "16:00" in receipt["调度指引"]

        cert = store.find("crew_cert", new_cert)
        assert "本岗可用实际时段" in str(cert["备注说明"])
        assert f"{DAY} 17:00" in str(cert["备注说明"])

    def test_application_ending_at_18_still_blocked(self):
        crew = "覆盖时段船员七"
        _add_cert(crew, "驾驶岗", f"{DAY} 14:00", f"{DAY} 17:00")
        shift_svc = CrewShiftService()
        _, msg = shift_svc.create_entry(
            _shift_values(crew, "驾驶岗", f"{DAY} 14:00", f"{DAY} 18:00")
        )
        shift_id = int(msg.split("排班单 ")[1].split("，")[0])
        receipt = _receipt_for_shift(shift_id)
        assert receipt["status"] == "待核"
        assert "资格证明" in receipt["调度指引"]
        assert ShiftReviewService().run_action(receipt["id"], "重试排班")[0] is None

    def test_different_post_still_waits_for_own_qualification(self):
        crew = "覆盖时段船员八"
        _add_cert(crew, "驾驶岗", f"{DAY} 14:00", f"{DAY} 17:00")
        shift_svc = CrewShiftService()
        _, msg = shift_svc.create_entry(
            _shift_values(crew, "轮机岗", f"{DAY} 14:00", f"{DAY} 16:00")
        )
        shift_id = int(msg.split("排班单 ")[1].split("，")[0])
        receipt = _receipt_for_shift(shift_id)
        assert receipt["status"] == "待核"
        assert "轮机岗" in receipt["调度指引"]
        assert ShiftReviewService().run_action(receipt["id"], "重试排班")[0] is None

    def test_review_pending_cert_does_not_unblock(self):
        crew = "覆盖时段船员九"
        start, end = f"{DAY} 14:00", f"{DAY} 16:00"
        _add_cert(crew, "驾驶岗", "2020-01-01 00:00", f"{DAY} 00:00", expired=True)
        pending_cert = _register_pending_supplement(crew, "驾驶岗")
        # 新补证停留在待核验（安排复审），不能放行
        CrewCertService().run_action(pending_cert, "安排复审")

        shift_svc = CrewShiftService()
        _, msg = shift_svc.create_entry(_shift_values(crew, "驾驶岗", start, end))
        shift_id = int(msg.split("排班单 ")[1].split("，")[0])
        receipt = _receipt_for_shift(shift_id)
        assert receipt["status"] == "待核"
        assert ShiftReviewService().run_action(receipt["id"], "重试排班")[0] is None

    def test_cert_sent_back_to_review_reblocks_receipt(self):
        crew = "覆盖时段船员十一"
        start, end = f"{DAY} 14:00", f"{DAY} 16:00"
        _add_cert(crew, "驾驶岗", "2020-01-01 00:00", f"{DAY} 00:00", expired=True)
        new_cert = _register_pending_supplement(crew, "驾驶岗")

        shift_svc = CrewShiftService()
        _, msg = shift_svc.create_entry(_shift_values(crew, "驾驶岗", start, end))
        shift_id = int(msg.split("排班单 ")[1].split("，")[0])
        receipt = _receipt_for_shift(shift_id)

        _approve_supplement(new_cert, "驾驶岗", f"{DAY} 14:00", f"{DAY} 17:00")
        receipt = store.find("shift_review", receipt["id"])
        assert receipt["status"] == "可继续"

        # 证书被退回复审：回执必须回到待核，重试重新被拒
        CrewCertService().run_action(new_cert, "安排复审")
        receipt = store.find("shift_review", receipt["id"])
        assert receipt["status"] == "待核"
        assert store.find("crew_shift", shift_id)["status"] == "待核"
        assert ShiftReviewService().run_action(receipt["id"], "重试排班")[0] is None

        # 再次核验通过后又能继续，原申请仍是同一笔
        _approve_supplement(new_cert, "驾驶岗", f"{DAY} 14:00", f"{DAY} 17:00")
        ok, retry_msg = ShiftReviewService().run_action(receipt["id"], "重试排班")
        assert ok is not None, retry_msg
        assert store.find("crew_shift", shift_id)["status"] == "待确认"


class TestDispatchVisibility:
    """调度员要能看清哪一班可继续、哪一班要改派。"""

    def test_dispatch_guidance_names_both_shifts(self):
        crew = "调度可视船员十"
        start, end = f"{DAY} 14:00", f"{DAY} 16:00"
        _add_cert(crew, "驾驶岗", "2020-01-01 00:00", f"{DAY} 00:00", expired=True)
        new_cert = _register_pending_supplement(crew, "驾驶岗")

        shift_svc = CrewShiftService()
        _, msg_a = shift_svc.create_entry(_shift_values(crew, "驾驶岗", start, end))
        shift_a = int(msg_a.split("排班单 ")[1].split("，")[0])
        _, msg_b = shift_svc.create_entry(_shift_values(crew, "驾驶岗", start, end))
        shift_b = int(msg_b.split("排班单 ")[1].split("，")[0])

        _approve_supplement(new_cert, "驾驶岗", f"{DAY} 14:00", f"{DAY} 17:00")
        receipt = _open_receipts(crew)[0]
        assert receipt["status"] == "可继续"
        guidance = receipt["调度指引"]
        assert str(shift_a) in guidance and str(shift_b) in guidance
        # 先到的 A 班可继续；B 班在队尾，指引里要出现改派语义
        assert "改找其他人" in guidance or "改派" in guidance
