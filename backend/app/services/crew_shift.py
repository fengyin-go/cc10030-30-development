"""船员排班领域服务：跨模块业务链路（航次→船员、证书→排班）校验。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.cross_module import (
    check_crew_shift_overlap,
    crew_cert_valid_for_shift,
    voyage_not_completed,
)
from app.services.shift_review import ShiftReviewService
from app.store import store


class CrewShiftService(BaseModuleService):
    MODULE = "crew_shift"
    ENTITY = "排班单"
    OPERATION_TERM = "确认排班"
    LIST_FIELDS = [
        "船员姓名", "岗位", "上船日期", "下船日期", "所属航次", "替班人员",
        "在船状态", "当班开始", "当班结束", "待核回执编号", "待核指引", "备注说明",
    ]
    REQUIRED_FIELDS = ["船员姓名", "岗位", "上船日期"]
    STATUS_ORDER = ["草稿", "待确认", "待核", "已确认", "已下船"]
    ACTION_RULES = {"确认排班": "已确认", "安排替班": "已确认", "标记下船": "已下船"}
    NEGATIVE_ACTIONS = []

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]] | tuple[dict[str, Any] | None, str]:
        # 基础必填先校验，避免缺字段时也产生待核数据
        missing = [
            field for field in self.REQUIRED_FIELDS
            if not str(values.get(field) or "").strip()
        ]
        if missing:
            return None, missing

        # 跨模块校验必须在创建条目之前执行，避免自身条目标志为重叠

        # 跨模块校验：所属航次必须存在且未完成
        voyage_id = values.get("所属航次", "")
        if voyage_id:
            ok, msg = voyage_not_completed(voyage_id)
            if not ok:
                return None, f"排班失败：{msg}"

        # 跨模块校验：同一船员不能跨重叠航次排班（待核中的申请不参与拦截）
        crew_name = values.get("船员姓名", "")
        embark_date = str(values.get("上船日期", ""))
        disembark_date = str(values.get("下船日期", ""))
        if crew_name and embark_date and disembark_date:
            ok, msg = check_crew_shift_overlap(
                crew_name,
                embark_date,
                disembark_date,
                window_start=values.get("当班开始"),
                window_end=values.get("当班结束"),
            )
            if not ok:
                return None, f"排班失败：{msg}"

        # 跨模块校验：船员证书必须覆盖本岗当班时段
        ok, msg = crew_cert_valid_for_shift(
            crew_name,
            values.get("岗位"),
            values.get("当班开始") or embark_date,
            values.get("当班结束") or disembark_date,
        )
        if not ok:
            # 不再只给失败提示：先把原排班申请以「待核」状态保存，再开/挂排班待核回执
            shift_row = self._create_pending_shift(values)
            receipt = ShiftReviewService().register_receipt(shift_row, msg)
            shift_row["待核回执编号"] = receipt["id"]
            shift_row["待核指引"] = receipt.get("调度指引", "")
            return None, (
                f"排班失败：{msg}。已保留原排班申请（排班单 {shift_row['id']}，状态「待核」）"
                f"并生成/并入排班待核回执 {receipt['id']}（状态「{receipt['status']}」），"
                "证书复审通过后可在回执上重试原申请，不会重复排班"
            )

        # 基础创建
        entry, missing = super().create_entry(values)
        if entry is None:
            return None, missing
        return entry, []

    def _create_pending_shift(self, values: dict[str, Any]) -> dict[str, Any]:
        rows = store.rows(self.MODULE)
        entry: dict[str, Any] = {"id": max((int(row.get("id", 0)) for row in rows), default=0) + 1}
        entry.update({field: values.get(field, "") for field in self.LIST_FIELDS})
        entry["status"] = "待核"
        entry["pending"] = True
        entry["abnormal"] = True
        rows.append(entry)
        return entry

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        if entry.get("status") == "待核":
            return None, (
                f"排班单 {entry_id} 仍是「待核」：证书复审通过前不得确认任何一班，"
                f"请到排班待核回执 {entry.get('待核回执编号', '')} 上重试原申请"
            )
        return super().run_action(entry_id, action)
