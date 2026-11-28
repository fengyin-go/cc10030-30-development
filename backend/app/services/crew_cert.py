"""船员证书领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。

补证（复审通过后的证书）通过「适用岗位 + 生效时间 + 失效时间」描述它能
覆盖的实际当班时段；核验动作会同步重算关联的排班待核回执。
"""
from __future__ import annotations

from app.services.base import BaseModuleService
from app.services.cross_module import format_dt, parse_dt
from app.services.shift_review import ShiftReviewService
from app.store import store


class CrewCertService(BaseModuleService):
    MODULE = "crew_cert"
    ENTITY = "证书记录"
    OPERATION_TERM = "核验证书"
    LIST_FIELDS = [
        "船员姓名", "证书类型", "证书编号", "签发机构", "签发日期", "有效期至",
        "适用岗位", "生效时间", "失效时间", "下次复审", "备注说明",
    ]
    REQUIRED_FIELDS = ["船员姓名", "证书类型", "证书编号"]
    STATUS_ORDER = ["草稿", "待核验", "已核验", "已到期"]
    ACTION_RULES = {"核验证书": "已核验", "安排复审": "待核验", "标记到期": "已到期"}
    NEGATIVE_ACTIONS = []

    def run_action(self, entry_id: int, action: str):
        entry, message = super().run_action(entry_id, action)
        if entry is None:
            return None, message

        crew_name = str(entry.get("船员姓名", ""))
        if action == "核验证书":
            window = self._coverage_text(entry)
            entry["备注说明"] = self._with_coverage_note(entry.get("备注说明", ""), window)
        # 证书状态的任何变化（复审通过、退回复审、标记到期）都要让关联的
        # 排班待核回执按最新资格重新关联可继续审理的原申请
        ShiftReviewService().reevaluate_crew(crew_name)
        return entry, message

    @staticmethod
    def _coverage_text(entry: dict) -> str:
        post = str(entry.get("适用岗位", "")).strip() or "未限定岗位"
        start = parse_dt(entry.get("生效时间"))
        end = parse_dt(entry.get("失效时间")) or parse_dt(entry.get("有效期至"))
        if end is None:
            return f"复审回执：本证书适用于{post}，未登记失效时间，请以证书原件为准"
        return (
            f"复审回执：本证书适用于{post}，本岗可用实际时段为 "
            f"{format_dt(start) if start else '即时生效'} 至 {format_dt(end)}；"
            "结束时间更晚或岗位不同的排班申请仍须等各自的资格证明"
        )

    @staticmethod
    def _with_coverage_note(existing: object, window: str) -> str:
        existing_text = str(existing or "").strip()
        if window in existing_text:
            return existing_text
        return f"{existing_text} {window}".strip()
