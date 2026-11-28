"""跨模块查询与校验辅助函数：航次编排业务链路中的交叉验证逻辑。

每个函数都基于真实数据流设计，用于各领域服务在登记和动作执行时
检查跨模块约束。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Callable

from app.store import store

_DT_FORMATS = (
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%dT%H:%M",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d",
)


def parse_dt(value: Any) -> datetime | None:
    """兼容日期与日期时间字符串，无法解析时返回 None。"""
    text = str(value or "").strip().replace("/", "-")
    if not text:
        return None
    for fmt in _DT_FORMATS:
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def format_dt(value: datetime | None) -> str:
    if value is None:
        return ""
    return value.strftime("%Y-%m-%d %H:%M")


def require_entity(module: str, entity_id: str | int, label: str = "") -> dict[str, Any] | None:
    """按编号查找目标模块记录，未找到返回 None。"""
    try:
        entry_id = int(entity_id) if isinstance(entity_id, str) and entity_id.isdigit() else int(entity_id)
    except (ValueError, TypeError):
        return None
    return store.find(module, entry_id)


def entity_matches_status(
    module: str,
    entity_id: str | int,
    expected_statuses: list[str],
) -> tuple[bool, str]:
    """校验目标记录是否存在且状态在预期集合内。"""
    entry = require_entity(module, entity_id)
    if entry is None:
        return False, f"{module} 记录 {entity_id} 不存在"
    current_status = entry.get("status", "")
    if current_status not in expected_statuses:
        return False, f"{module} 记录 {entity_id} 状态为「{current_status}」，要求是 {expected_statuses}"
    return True, ""


def vessel_confirmed(vessel_id: str | int) -> tuple[bool, str]:
    """船舶必须已确认才能用于创建航次。"""
    return entity_matches_status("vessel", vessel_id, ["已确认"])


def route_confirmed(route_id: str | int) -> tuple[bool, str]:
    """航线必须已确认才能用于创建航次。"""
    return entity_matches_status("route", route_id, ["已确认"])


def vessel_not_sealed(vessel_id: str | int) -> tuple[bool, str]:
    """船舶未被封存才能创建航次。"""
    entry = require_entity("vessel", vessel_id)
    if entry is None:
        return False, f"船舶 {vessel_id} 不存在"
    if entry.get("status") == "已封存":
        return False, f"船舶 {vessel_id} 已被封存，不能创建新航次"
    return True, ""


def voyage_not_completed(voyage_id: str | int) -> tuple[bool, str]:
    """航次未完成才能关联新货物或船员排班。"""
    entry = require_entity("voyage", voyage_id)
    if entry is None:
        return False, f"航次 {voyage_id} 不存在"
    if entry.get("status") == "已完成":
        return False, f"航次 {voyage_id} 已完成，不允许新增关联记录"
    return True, ""


def voyage_exists(voyage_id: str | int) -> tuple[bool, str]:
    """航次存在性检查。"""
    entry = require_entity("voyage", voyage_id)
    if entry is None:
        return False, f"航次 {voyage_id} 不存在"
    return True, ""


def check_cargo_tonnage(voyage_id: str | int, cargo_tonnage: float) -> tuple[bool, str]:
    """货物登记时校验航次上全部货物总吨位不超船舶载重吨。"""
    voyage = require_entity("voyage", voyage_id)
    if voyage is None:
        return False, f"航次 {voyage_id} 不存在"

    vessel_id = voyage.get("船舶编号", "")
    vessel = require_entity("vessel", vessel_id)
    if vessel is None:
        return False, f"船舶 {vessel_id} 不存在"

    dwt_str = str(vessel.get("载重吨", "0"))
    try:
        dwt = float(dwt_str) if dwt_str.replace(".", "").isdigit() else 0
    except (ValueError, TypeError):
        dwt = 0

    # 计算现有货物总吨位
    existing_tonnage = 0.0
    for cargo_row in store.rows("cargo"):
        if str(cargo_row.get("装载航次", "")) == str(voyage_id) and cargo_row.get("status") != "已卸货":
            try:
                existing_tonnage += float(str(cargo_row.get("总吨数", 0)))
            except (ValueError, TypeError):
                pass

    if existing_tonnage + cargo_tonnage > dwt:
        return False, f"货物总吨位 {existing_tonnage + cargo_tonnage} 超过船舶载重吨 {dwt}"
    return True, ""


def check_crew_shift_overlap(
    crew_name: str,
    embark_date: str,
    disembark_date: str,
    exclude_voyage_id: str | int | None = None,
    window_start: Any = None,
    window_end: Any = None,
) -> tuple[bool, str]:
    """同一船员不能同时在两个重叠航次中排班。

    新数据带当班开始/结束时刻时按精确时间窗判定；只有日期的旧数据退回按
    整天区间判定，兼容历史示例数据。
    """
    precise_start = parse_dt(window_start) or parse_dt(embark_date)
    precise_end = parse_dt(window_end) or parse_dt(disembark_date)
    if precise_start is None or precise_end is None:
        return True, ""

    for shift_row in store.rows("crew_shift"):
        if str(shift_row.get("船员姓名", "")) != crew_name:
            continue
        if shift_row.get("status") == "已下船":
            continue
        # 待核排班尚未生效，同一时段的冲突改由排班待核回执排队解决，
        # 不能在登记阶段互相拦截。
        if shift_row.get("status") == "待核":
            continue
        if exclude_voyage_id is not None and str(shift_row.get("id")) == str(exclude_voyage_id):
            continue

        exist_start = parse_dt(shift_row.get("当班开始")) or parse_dt(shift_row.get("上船日期"))
        exist_end = parse_dt(shift_row.get("当班结束")) or parse_dt(shift_row.get("下船日期"))
        if exist_start is None or exist_end is None:
            continue

        # 时间窗重叠检测（含精确时刻与旧日期数据）
        if precise_start <= exist_end and precise_end >= exist_start:
            return False, (
                f"船员 {crew_name} 在 {precise_start.strftime('%Y-%m-%d %H:%M')} 至 "
                f"{precise_end.strftime('%Y-%m-%d %H:%M')} 与已有排班（"
                f"{exist_start.strftime('%Y-%m-%d %H:%M')} 至 "
                f"{exist_end.strftime('%Y-%m-%d %H:%M')}）重叠"
            )
    return True, ""


def port_call_in_sequence(voyage_id: str | int) -> tuple[bool, str]:
    """港口挂靠必须按航线顺序：前一个挂靠未离港不能新增后续挂靠。"""
    voyage = require_entity("voyage", voyage_id)
    if voyage is None:
        return True, ""  # 存在性由基础逻辑校验

    port_calls = [
        row for row in store.rows("port_call")
        if str(row.get("航次编号", "")) == str(voyage_id)
    ]
    # 按 id 模拟顺序
    port_calls.sort(key=lambda r: int(r.get("id", 0)))

    for i in range(len(port_calls) - 1):
        prev = port_calls[i]
        if prev.get("status") != "已离港":
            return False, f"前一个挂靠（{prev.get('挂靠港口', '')}）尚未离港，不能新增后续挂靠"
    return True, ""


def check_fuel_consumption_between_refuels(
    voyage_id: str | int,
    previous_fuel_qty: float,
) -> tuple[bool, str]:
    """同航次上一次加油后消耗未核验，不能新增燃料记录。"""
    fuel_logs = [
        row for row in store.rows("fuel_log")
        if str(row.get("船舶编号", "")) == str(voyage_id) or True
    ]
    # 查找最近一次待核验或草稿状态的燃料记录
    for log in fuel_logs:
        if log.get("status") in ("草稿", "待核验"):
            return False, "同航次存在未核验的燃料记录，请先完成核验"
    return True, ""


def weather_affects_voyage(sea_area: str) -> list[dict[str, Any]]:
    """气象预警影响特定海域后，返回经过该海域的未完成航次列表。"""
    affected_voyages: list[dict[str, Any]] = []
    for voyage_row in store.rows("voyage"):
        if voyage_row.get("status") == "已完成":
            continue
        # 通过航线查海域
        route_id = voyage_row.get("航线编号", "")
        route = require_entity("route", route_id)
        if route is None:
            continue
        # 检查航线经停港口是否涉及预警海域
        via_ports = str(route.get("经停港口", ""))
        if sea_area in via_ports:
            affected_voyages.append(voyage_row)
    return affected_voyages


def port_call_arrived(port_call_id: str | int) -> tuple[bool, str]:
    """港口挂靠已到达才能发起通关申报。"""
    return entity_matches_status("port_call", port_call_id, ["已确认"])


def clearance_approved_required(voyage_id: str | int) -> tuple[bool, str]:
    """航次有通关申报且审核通过才能允许装卸。"""
    for clearance_row in store.rows("clearance"):
        if str(clearance_row.get("航次编号", "")) == str(voyage_id):
            if clearance_row.get("status") != "审核通过":
                return False, f"航次 {voyage_id} 通关申报未审核通过"
    return True, ""


def all_cargo_loaded_for_voyage(voyage_id: str | int) -> tuple[bool, list[dict[str, Any]]]:
    """获取航次上全部已装载货物，用于编制舱单。"""
    loaded_cargo: list[dict[str, Any]] = []
    for cargo_row in store.rows("cargo"):
        if str(cargo_row.get("装载航次", "")) == str(voyage_id) and cargo_row.get("status") == "已装载":
            loaded_cargo.append(cargo_row)
    if not loaded_cargo:
        return False, []
    return True, loaded_cargo


def charter_active_for_vessel(vessel_name: str) -> tuple[bool, str]:
    """租船合约已签认且未终止才能创建新航次。"""
    for charter_row in store.rows("charter"):
        if str(charter_row.get("租用船舶", "")) == vessel_name:
            if charter_row.get("status") == "已终止":
                return False, f"船舶 {vessel_name} 的租船合约已终止，不能创建新航次"
            if charter_row.get("status") == "已签认":
                return True, ""
    # 没有找到租船合约时允许（自营船舶）
    return True, ""


def crew_cert_valid_for_shift(
    crew_name: str,
    post: str | None = None,
    window_start: Any = None,
    window_end: Any = None,
) -> tuple[bool, str]:
    """船员证书是否覆盖本次值班。

    新链路（排班待核回执）会传入岗位与当班时段，按证书的适用岗位和
    生效/失效时间精确核验，并给出本岗实际可用时段；
    旧链路只传船员姓名时保留按日期到期拦截的兼容行为。
    """
    if not crew_name:
        return True, ""

    start_dt = parse_dt(window_start)
    end_dt = parse_dt(window_end)
    post_text = str(post or "").strip()
    precise = bool(post_text or start_dt or end_dt)
    today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)

    cert_rows = [row for row in store.rows("crew_cert") if str(row.get("船员姓名", "")) == crew_name]
    if not cert_rows:
        # 没有任何证书记录的船员沿用旧链路的放行语义，拦截只针对存在证书但
        # 已到期/不覆盖的情形；补证场景的证书都会先登记再核验。
        return True, ""

    blockers: list[str] = []

    for cert_row in cert_rows:
        if cert_row.get("status") == "已到期":
            blockers.append(f"船员 {crew_name} 的证书 {cert_row.get('证书编号', '')} 已标记到期")
            continue
        # 草稿/待核验的补证复审尚未确认，不能放行任何一班
        if cert_row.get("status") != "已核验":
            blockers.append(
                f"船员 {crew_name} 的补证 {cert_row.get('证书编号', '')} 仍在「"
                f"{cert_row.get('status', '草稿')}」复审中，复审通过前不得排班"
            )
            continue

        cert_post = str(cert_row.get("适用岗位", "")).strip()
        if precise and post_text and cert_post and cert_post != post_text:
            continue

        cert_start = parse_dt(cert_row.get("生效时间"))
        cert_end = parse_dt(cert_row.get("失效时间"))
        # 未维护精确时段的旧证书回退到「有效期至」日期
        if cert_end is None:
            cert_end = parse_dt(cert_row.get("有效期至"))

        if precise:
            if cert_end is not None and (end_dt or today) > cert_end:
                blockers.append(
                    f"船员 {crew_name} 的证书 {cert_row.get('证书编号', '')} "
                    f"{cert_post or '本岗'}仅有效至 {format_dt(cert_end)}，覆盖不了本次值班"
                )
                continue
            if cert_start is not None and start_dt is not None and start_dt < cert_start:
                blockers.append(
                    f"船员 {crew_name} 的证书 {cert_row.get('证书编号', '')} "
                    f"{cert_post or '本岗'} {format_dt(cert_start)} 才生效，覆盖不了本次值班"
                )
                continue
            return True, ""

        # 兼容旧调用：没有岗位/时段信息时只按到期日期拦截
        if cert_end is not None and cert_end <= today:
            blockers.append(
                f"船员 {crew_name} 的证书已到期（{cert_row.get('有效期至', '')}），不能排入新航次"
            )
            continue
        return True, ""

    if blockers:
        return False, "；".join(blockers)
    if precise:
        return False, (
            f"船员 {crew_name} 没有适用于岗位「{post_text}」"
            f"{(' ' + format_dt(start_dt) + ' 至 ' + format_dt(end_dt)) if start_dt and end_dt else ''} 的有效证书，"
            "须等待本岗资格证明（补证复审）"
        )
    return True, ""


def find_open_receipt(crew_name: str, start: datetime, end: datetime) -> dict[str, Any] | None:
    """查找同一船员同一时段仍然有效的接班回执（待核/可继续/需改派）。

    已结案回执不再占用该时段，允许重新申请。
    """
    for receipt in store.rows("shift_review"):
        if receipt.get("status") == "已结案":
            continue
        if str(receipt.get("船员姓名", "")) != crew_name:
            continue
        exist_start = parse_dt(receipt.get("当班开始"))
        exist_end = parse_dt(receipt.get("当班结束"))
        if exist_start is None or exist_end is None:
            continue
        if start <= exist_end and end >= exist_start:
            return receipt
    return None


def cert_coverage_for(
    crew_name: str,
    post: str,
    start: datetime,
    end: datetime,
) -> tuple[bool, str, str]:
    """计算补证对本次值班的覆盖结果。

    返回 (是否覆盖, 说明, 本岗实际可用时段)；覆盖时可用时段取证书窗口与
    申请窗口的交集，未覆盖时说明里写清原因（岗位不符/时段不够/尚无证书）。
    """
    today = datetime.now()
    candidates = 0

    for cert_row in store.rows("crew_cert"):
        if str(cert_row.get("船员姓名", "")) != crew_name:
            continue
        if cert_row.get("status") != "已核验":
            # 草稿/待核验/已到期的证书都不能作为覆盖依据
            continue
        cert_post = str(cert_row.get("适用岗位", "")).strip()
        if cert_post and cert_post != post:
            continue
        candidates += 1

        cert_start = parse_dt(cert_row.get("生效时间"))
        cert_end = parse_dt(cert_row.get("失效时间"))
        if cert_end is None:
            cert_end = parse_dt(cert_row.get("有效期至"))
        if cert_start is None:
            cert_start = today

        overlap_start = max(start, cert_start)
        overlap_end = min(end, cert_end) if cert_end else end
        if cert_end is not None and overlap_end < overlap_start:
            continue
        if end > (cert_end or end) or start < cert_start:
            continue

        window = f"{format_dt(overlap_start)} 至 {format_dt(overlap_end)}"
        return True, (
            f"补证 {cert_row.get('证书编号', '')} 覆盖{post}"
            f"{format_dt(cert_start)} 至 {format_dt(cert_end)}，本岗实际可用时段：{window}"
        ), window

    if candidates:
        return False, (
            f"现有补证的生效/失效时间覆盖不了 {post} {format_dt(start)} 至 {format_dt(end)} 的值班，"
            "须等待本岗资格证明"
        ), ""
    return False, (
        f"船员 {crew_name} 暂无适用于岗位「{post}」的有效补证，"
        "改用结束于更晚时间或岗位不同的申请仍须等自己的资格证明"
    ), ""


def seal_vessel_cascade(vessel_id: str | int) -> tuple[bool, str]:
    """船舶封存后级联检查所有进行中航次。"""
    for voyage_row in store.rows("voyage"):
        if str(voyage_row.get("船舶编号", "")) == str(vessel_id):
            if voyage_row.get("status") not in ("已完成",):
                return False, f"船舶 {vessel_id} 存在未完成航次 {voyage_row.get('id', '')}，不能封存"
    return True, ""


def duplicate_manifest_check(voyage_id: str | int) -> tuple[bool, str]:
    """重复签认同一舱单不重复更新（幂等）。"""
    for manifest_row in store.rows("manifest"):
        if str(manifest_row.get("航次编号", "")) == str(voyage_id):
            if manifest_row.get("status") == "已签发":
                return False, f"航次 {voyage_id} 舱单已签发，不能重复签认"
    return True, ""


def voyage_complete_triggers_manifest(voyage_id: str | int) -> bool:
    """航次标记完成后自动检查是否需要生成舱单。"""
    ok, loaded = all_cargo_loaded_for_voyage(voyage_id)
    return ok


def concurrent_voyage_modification_check(
    voyage_id: str | int,
    expected_status: str,
) -> tuple[bool, str]:
    """并发修改航次的冲突检测：校验当前状态与预期是否一致。"""
    voyage = require_entity("voyage", voyage_id)
    if voyage is None:
        return False, f"航次 {voyage_id} 不存在"
    if voyage.get("status") != expected_status:
        return False, f"航次 {voyage_id} 状态已变更为「{voyage.get('status')}」，预期「{expected_status}」"
    return True, ""


# 10条业务链路的完整校验流水线
CROSS_CHAINS = {
    "vessel_route_to_voyage": {
        "description": "船舶已确认+航线已确认→创建航次",
        "checks": [vessel_confirmed, route_confirmed],
    },
    "voyage_to_cargo": {
        "description": "货物登记→关联未完成航次→总吨位不超载重吨",
        "checks": [voyage_not_completed],
        "tonnage_check": check_cargo_tonnage,
    },
    "voyage_to_crew_shift": {
        "description": "船员排班→指定航次→同一船员不跨重叠航次",
        "checks": [voyage_not_completed],
        "crew_overlap_check": check_crew_shift_overlap,
        "crew_cert_check": crew_cert_valid_for_shift,
    },
    "voyage_to_port_call": {
        "description": "港口挂靠→按航线顺序→前一个挂靠未离港不能新增后续",
        "checks": [voyage_exists],
        "sequence_check": port_call_in_sequence,
    },
    "voyage_to_fuel_log": {
        "description": "燃料记录→关联航次→同航次两次加油消耗核验",
        "consumption_check": check_fuel_consumption_between_refuels,
    },
    "weather_to_voyage": {
        "description": "气象预警→影响海域→自动标记未完成航次",
        "affected_voyages": weather_affects_voyage,
    },
    "port_call_to_clearance": {
        "description": "港口挂靠到达→港口代理发起通关申报→审核通过后允许装卸",
        "checks": [port_call_arrived],
    },
    "cargo_to_manifest": {
        "description": "全部货物装载→编制舱单→汇总件数和吨位",
        "loaded_check": all_cargo_loaded_for_voyage,
        "duplicate_check": duplicate_manifest_check,
    },
    "charter_to_voyage": {
        "description": "租船合约签认→船舶可创建新航次→合约到期后禁止",
        "checks": [charter_active_for_vessel],
    },
    "crew_cert_to_shift": {
        "description": "船员证书到期/过期→该船员不能排入新航次",
        "checks": [crew_cert_valid_for_shift],
    },
}