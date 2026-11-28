"""排班待核回执领域服务。

证书到期/未覆盖当班时段时，排班不再只返回失败提示，而是保留一份关联原排班
申请的待核回执：证书复审通过后由值班员在原申请上重试，重试只做状态流转，
绝不产生第二笔排班申请。同一船员同一时段只允许一个有效接班回执，后到的
申请进入同一回执排队，证书生效后只有队首一班可继续，其余班次由调度员改派。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.cross_module import (
    cert_coverage_for,
    check_crew_shift_overlap,
    find_open_receipt,
    parse_dt,
)
from app.store import store

OPEN_STATUSES = ("待核", "可继续", "需改派")


class ShiftReviewService(BaseModuleService):
    MODULE = "shift_review"
    ENTITY = "排班待核回执"
    OPERATION_TERM = "重试排班"
    LIST_FIELDS = [
        "船员姓名",
        "岗位",
        "当班开始",
        "当班结束",
        "原排班编号",
        "关联证书编号",
        "本岗可用时段",
        "回执原因",
        "排队序号",
        "调度指引",
    ]
    REQUIRED_FIELDS = ["船员姓名", "岗位", "当班开始", "当班结束", "原排班编号"]
    STATUS_ORDER = ["待核", "可继续", "需改派", "已结案"]
    # 重试排班的目标状态在 run_action 中按最新核验结果动态决定
    ACTION_RULES = {"改派他人": "已结案", "关闭回执": "已结案"}
    NEGATIVE_ACTIONS = ["改派他人"]

    # ------------------------------------------------------------------
    # 登记
    # ------------------------------------------------------------------
    def create_entry(
        self, values: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, list[str]] | tuple[dict[str, Any] | None, str]:
        missing = [
            field for field in self.REQUIRED_FIELDS
            if not str(values.get(field) or "").strip()
        ]
        if missing:
            return None, missing

        start_dt = parse_dt(values.get("当班开始"))
        end_dt = parse_dt(values.get("当班结束"))
        crew_name = str(values.get("船员姓名", ""))
        if start_dt is None or end_dt is None:
            return None, "当班开始/当班结束必须是可解析的日期时间"
        existing = find_open_receipt(crew_name, start_dt, end_dt)
        if existing is not None:
            return None, (
                f"同一船员同一时段已存在有效接班回执（编号 {existing['id']}，状态「"
                f"{existing.get('status')}」），不能重复登记，请在该回执上排队或改派其他人"
            )

        entry, missing = super().create_entry(values)
        if entry is None:
            return None, missing
        entry["回执原因"] = values.get("回执原因", "手工登记的排班待核回执")
        entry["排队序号"] = str(entry["原排班编号"])
        entry["调度指引"] = "证书补证复审通过前不得确认本班，请等待核验后重试原排班申请"
        self._evaluate(entry)
        return entry, []

    def register_receipt(
        self, shift_row: dict[str, Any], reason: str, cert_no: str = ""
    ) -> dict[str, Any]:
        """排班登记被证书拦截时调用：登记待核回执，或挂到同时段已有回执后排队。"""
        crew_name = str(shift_row.get("船员姓名", ""))
        start_dt = parse_dt(shift_row.get("当班开始") or shift_row.get("上船日期"))
        end_dt = parse_dt(shift_row.get("当班结束") or shift_row.get("下船日期"))

        if start_dt and end_dt:
            existing = find_open_receipt(crew_name, start_dt, end_dt)
        else:
            existing = None
        if existing is not None:
            existing["排队序号"] = self._append_queue(existing, int(shift_row["id"]))
            self._evaluate(existing)
            return existing

        rows = store.rows(self.MODULE)
        receipt: dict[str, Any] = {"id": max((int(r.get("id", 0)) for r in rows), default=0) + 1}
        receipt.update({field: "" for field in self.LIST_FIELDS})
        receipt.update({
            "船员姓名": crew_name,
            "岗位": shift_row.get("岗位", ""),
            "当班开始": shift_row.get("当班开始") or shift_row.get("上船日期", ""),
            "当班结束": shift_row.get("当班结束") or shift_row.get("下船日期", ""),
            "原排班编号": shift_row["id"],
            "关联证书编号": cert_no,
            "回执原因": reason,
            "排队序号": str(shift_row["id"]),
            "调度指引": "证书补证复审通过前不得确认本班，请等待核验后重试原排班申请",
            "status": "待核",
            "pending": True,
            "abnormal": True,
        })
        rows.append(receipt)
        self._evaluate(receipt)
        return receipt

    # ------------------------------------------------------------------
    # 证书核验后的重算
    # ------------------------------------------------------------------
    def reevaluate_crew(self, crew_name: str) -> None:
        """证书复审/核验后，重算该船员所有未结案回执的可继续/需改派状态。"""
        for receipt in store.rows(self.MODULE):
            if receipt.get("status") == "已结案":
                continue
            if str(receipt.get("船员姓名", "")) != crew_name:
                continue
            self._evaluate(receipt)

    def _evaluate(self, receipt: dict[str, Any]) -> None:
        """按最新补证覆盖结果和排队顺序刷新回执状态与调度指引。"""
        start_dt = parse_dt(receipt.get("当班开始"))
        end_dt = parse_dt(receipt.get("当班结束"))
        if start_dt is None or end_dt is None:
            return

        ok, message, window = cert_coverage_for(
            str(receipt.get("船员姓名", "")),
            str(receipt.get("岗位", "")),
            start_dt,
            end_dt,
        )
        if not ok:
            receipt["status"] = "待核"
            receipt["pending"] = True
            receipt["abnormal"] = True
            receipt["本岗可用时段"] = ""
            receipt["调度指引"] = message
            return

        receipt["本岗可用时段"] = window
        queued = self._queue(receipt)
        head_id = queued[0] if queued else str(receipt.get("原排班编号", ""))
        own_id = str(receipt.get("原排班编号", ""))
        # 原队首已办理完（其排班单已不在队列），当前回执只服务剩余班次
        head_already_handled = own_id not in queued and bool(queued)
        if head_already_handled:
            receipt["status"] = "需改派"
            receipt["pending"] = True
            receipt["abnormal"] = True
            waiting = "、".join(queued)
            receipt["调度指引"] = (
                f"{message}；前序排班单 {own_id} 已恢复审理，同一时段只能有一个有效接班回执，"
                f"排队中的排班单 {waiting} 须改找其他人或更换时段"
            )
            return
        trailing = [item for item in queued if item != head_id]
        if own_id == head_id:
            receipt["status"] = "可继续"
            receipt["pending"] = True
            receipt["abnormal"] = False
            if trailing:
                receipt["调度指引"] = (
                    f"{message}；本班（排班单 {head_id}）现在可以重试继续审理，"
                    "重试在原申请上流转，不会产生第二笔排班申请；"
                    f"同一时段只能有一个有效接班回执，排队在后的排班单 {'、'.join(trailing)} 须改找其他人或更换时段"
                )
            else:
                receipt["调度指引"] = (
                    f"{message}；本班（排班单 {head_id}）现在可以重试继续审理，"
                    "重试在原申请上流转，不会产生第二笔排班申请"
                )
        else:
            receipt["status"] = "需改派"
            receipt["pending"] = True
            receipt["abnormal"] = True
            receipt["调度指引"] = (
                f"{message}；同一时段只能有一个有效接班回执，排班单 {head_id} 可继续审理，"
                f"本班（排班单 {own_id}）须改找其他人或更换时段"
            )

    # ------------------------------------------------------------------
    # 动作
    # ------------------------------------------------------------------
    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        receipt = store.find(self.MODULE, entry_id)
        if receipt is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"

        if action in ("改派他人", "关闭回执"):
            receipt["status"] = "已结案"
            receipt["pending"] = False
            receipt["abnormal"] = action == "改派他人"
            receipt["调度指引"] = f"已{action}，该时段接班回执已释放，可重新安排人员"
            return receipt, f"{self.ENTITY}已{action}"

        if action != "重试排班":
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"

        if receipt.get("status") == "已结案":
            return None, "回执已结案，不能再重试，请重新登记排班"

        # 每次重试前重新核验：补证生效/失效都以最新证书状态为准
        self._evaluate(receipt)

        if receipt.get("status") == "待核":
            return None, f"证书复审尚未通过，暂不能重试：{receipt.get('调度指引', '')}"

        queued = self._queue(receipt)
        head_id = queued[0] if queued else str(receipt.get("原排班编号", ""))
        own_id = str(receipt.get("原排班编号", ""))
        # 队首已经办理完时，重试动作针对的是当前队列中仍待处理的第一班
        if own_id not in queued and queued:
            own_id = head_id
        if own_id != head_id or receipt.get("status") == "需改派":
            return None, (
                f"本班（排班单 {own_id}）不能继续：同一时段只能有一个有效接班回执，"
                f"{receipt.get('调度指引', '')}"
            )

        shift = store.find("crew_shift", int(own_id))
        if shift is None:
            return None, f"原排班申请 {own_id} 不存在，无法继续审理"
        if shift.get("status") != "待核":
            return None, (
                f"原排班申请 {shift['id']} 当前状态为「{shift.get('status')}」，"
                "重试是幂等操作，无需再次办理"
            )

        ok, overlap_msg = check_crew_shift_overlap(
            str(shift.get("船员姓名", "")),
            str(shift.get("上船日期", "")),
            str(shift.get("下船日期", "")),
            window_start=shift.get("当班开始"),
            window_end=shift.get("当班结束"),
        )
        if not ok:
            return None, f"原排班申请与其他有效排班冲突，不能恢复：{overlap_msg}"

        # 关键约束：只在原排班申请上原地流转，不新建任何排班单
        shift["status"] = "待确认"
        shift["pending"] = True
        shift["abnormal"] = False
        shift["待核指引"] = ""

        # 队首办理完出队；还有同班排队的其他申请时回执保持有效并转为需改派，
        # 让调度员继续看到另一班必须改找其他人，直到队列清空才结案。
        remaining = [item for item in queued if item != own_id]
        if remaining:
            receipt["排队序号"] = ",".join(remaining)
            receipt["status"] = "需改派"
            receipt["pending"] = True
            receipt["abnormal"] = True
            receipt["调度指引"] = (
                f"排班单 {own_id} 已凭补证恢复为待确认（未产生第二笔排班申请）；"
                f"同一时段只能有一个有效接班回执，排班单 {remaining[0]} 须改找其他人或更换时段"
            )
            return receipt, (
                f"原排班申请 {shift['id']} 已通过证书核验并恢复为待确认，未产生第二笔排班申请；"
                f"队列中仍有排班单 {remaining[0]} 等待改派"
            )

        receipt["排队序号"] = ""
        receipt["status"] = "已结案"
        receipt["pending"] = False
        receipt["abnormal"] = False
        receipt["调度指引"] = (
            f"重试成功：原排班申请 {shift['id']} 已恢复为待确认，全程未产生新的排班申请"
        )
        return receipt, (
            f"原排班申请 {shift['id']} 已通过证书核验并恢复为待确认，未产生第二笔排班申请"
        )

    # ------------------------------------------------------------------
    # 排队辅助
    # ------------------------------------------------------------------
    @staticmethod
    def _queue(receipt: dict[str, Any]) -> list[str]:
        return [
            part.strip()
            for part in str(receipt.get("排队序号", "")).split(",")
            if part.strip()
        ]

    @classmethod
    def _append_queue(cls, receipt: dict[str, Any], shift_id: int) -> str:
        queued = cls._queue(receipt)
        if str(shift_id) not in queued:
            queued.append(str(shift_id))
        return ",".join(queued)
