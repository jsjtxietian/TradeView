"""Shared human-readable public presentation of the detailed setup engine."""

from __future__ import annotations

from typing import Any

from trenddeck.setups.model import SetupModel
from trenddeck.setups.validity import base_invalidation_reason

COMPONENTS = {
    "trend": ("上升趋势", "检查价格与长期均线、均线方向及一年高低点的位置"),
    "structure": (
        "整理形态",
        "先识别有确认边界的基底，再评价恢复程度、持续时间、内部收缩和前段推进；VCP 是基底的一类特征",
    ),
    "tightness": ("价格收紧", "比较近期平台宽度与前期真实波幅，避免只把低波动当作好形态"),
    "volume": ("成交量收缩", "比较实际已确认整理全段均量与开始前五十日成交量中位数，观察供给是否减少"),
    "relative_strength": ("相对 SPY 强度", "比较个股与 SPY 在相同交易日的相对表现"),
    "location": ("接近突破位置", "衡量当前价格与观察时已经形成的阻力区域的距离"),
    "risk": ("结构距离", "衡量当前价格距整理支撑的距离，距离较近得到较高分"),
}

PATTERNS = {
    "vcp": "多轮波动收缩",
    "flat_base": "平底整理",
    "short_base": "短期基底",
    "range_base": "区间基底",
}

# Extend this mapping when the engine adds a new condition; raw machine codes
# remain available only in details, while optional engine reason_texts can
# introduce explanatory prose without changing the public response contract.
WARNING_TEXT = {
    "completed_base_needs_new_consolidation": "较早的基底已经完成突破，当前尚未识别出合格的新整理，不能沿用旧形态的收缩得分。",
    "early_trend_repair": "长期均线仍在修复，但价格已站上 MA20、MA50 和 MA200，短中均线向上，已确认的高低点连续抬高并收复最近反弹高点。",
    "core_stage2_not_met": "尚未满足长期上升趋势，也未完成价格、短中均线和连续高低点共同确认的趋势修复。",
    "prior_advance_weak_relative_to_own_volatility": "整理前的上涨相对自身波动偏弱，缺少明确的前段推动。",
    "zero_volume_in_last_60_bars": "最近六十个交易日存在零成交量记录，量能证据不完整。",
    "adjusted_prices_required": "缺少一致的复权价格，评分受到数据质量限制。",
    "aligned_benchmark_unavailable_no_rs_points": "缺少同期 SPY 数据，相对强度部分没有加分。",
    "extended_from_pivot_or_ma20": "价格偏离 MA20 或超过自身波动尺度的延伸限制，当前买点偏迟。",
    "unrepaired_lower_highs_and_lower_lows": "近期高点和低点逐步下移，下降结构尚未修复。",
    "failed_rebound_below_prior_low": "反弹后再次跌破前低，反弹支撑已经失守。",
    "material_lower_low_sequence": "连续更低低点伴随实质下跌，尚未收复此前水平。",
    "repeated_unrepaired_selloffs": "近期多次大幅下跌，价格仍未完成修复。",
    "falling_intermediate_trend": "短中期趋势仍在下行，长期均线的上行不足以抵消近期走弱。",
    "failed_frozen_pivot": "此前基底突破后跌破已冻结的整体支撑，当前仍存在相关结构损伤。",
    "serial_gapper_risk": "近半年存在多次大幅向下跳空（Serial Gapper），隔夜跳空风险偏高，需严控仓位。",
    "overhead_supply_shock_in_base": "当前基底周期内曾出现巨量砸盘或长上影反转且尚未收复，上方存在较重套牢供给。",
    "v_shaped_time_compression": "深度回调后呈 V 型快速拉回顶部且右侧消化不足（Time Compression），直接追破易受阻。",
    "wedging_handle_caution": "右侧小平台呈向上楔形漂移且伴有放量滞压，筹码清洗不够充分。",
}

STATUS_TEXT = {
    "outside_stage2": "趋势尚未成立，当前形态得分受到趋势门槛限制。",
    "damaged": "当前结构受损，较早的强势表现没有抵消近期破坏。",
    "no_base": "尚未找到符合要求的整理结构。",
    "invalidated": "价格已跌破本次整理的支撑范围。",
    "extended": "价格已明显延伸，当前不属于靠近突破的买点。",
    "ready": "已接近整理区的突破位置，价格与量能达到模型的准备条件。",
    "breakout_confirmed": "本次突破已有收盘位置和成交量确认。",
    "breakout_unconfirmed": "价格已越过阻力，但成交量或收盘位置尚未充分确认。",
    "above_pivot": "价格已在原阻力上方，需要区分持续推进与新的整理机会。",
    "developing": "结构仍在形成，尚未同时满足临近突破与量能准备条件。",
}


def _shape_reason(report: dict[str, Any]) -> str | None:
    """Explain at most one supported boundary observation without implying a signal."""
    for window in report.get("shape_context", {}).get("windows", []):
        upper, lower = window.get("upper_boundary", {}), window.get("lower_boundary", {})
        if not (upper.get("usable") and lower.get("usable")):
            continue
        evidence = window.get("geometry_evidence", [])
        if window.get("flag_like_context"):
            description = "上沿下移，呈前段推进后下降整理的特征"
        elif "ascending_triangle_geometry" in evidence:
            description = "上沿较平、下沿抬高，呈上升三角形的几何特征"
        elif "converging_range" in evidence:
            description = "上下边界逐渐靠拢，呈区间收敛的特征"
        else:
            continue
        tentative = upper.get("tentative_two_touch_line") or lower.get("tentative_two_touch_line")
        return f"{'初步观察到' if tentative else '整理区'}{description}；这项形态背景诊断不额外加分。"
    return None


def _base_stage_reason(report: dict[str, Any]) -> str | None:
    stage = report.get("base_context", {}).get("stage", {})
    if not stage:
        return None
    if stage.get("reset_pending"):
        return "出现周期重置迹象，但新周期尚未确认，暂不判定基底早晚。"
    maturity = stage.get("maturity")
    if maturity == "late":
        return "已观察到较多独立基底，呈偏后期特征；这只是风险背景，不加分，也不放宽追价限制。"
    if maturity == "mature":
        return "已观察到多轮独立基底，周期逐渐成熟；这只是风险背景，不加分，也不放宽追价限制。"
    if stage.get("history_left_censored"):
        return "可见历史未覆盖完整周期，不能因观察到的基底较少就认定处于早期。"
    if maturity == "early":
        return "已观察到新周期的早期基底；早期背景不加分，也不放宽追价限制。"
    return "当前证据不足以判断基底早晚，阶段暂记为未知。"


def score_reasons(report: dict[str, Any], model: SetupModel) -> list[str]:
    """Explain observed evidence, including score restrictions, without leaking diagnostics."""
    if report.get("status") == "insufficient_history":
        return [
            f"历史数据不足：目前 {report.get('bars', 0)} 个交易日，"
            f"至少需要 {report.get('required_bars', 253)} 个交易日，暂不评分。"
        ]
    reasons = []
    base_stage_reason = _base_stage_reason(report)

    def add(text: str) -> None:
        if text and text not in reasons:
            reasons.append(text)

    for warning in report.get("warnings", []):
        if warning == "average_dollar_volume_below_2m":
            add(
                f"近期平均日成交额低于模型要求的 {model.parameters['min_dollar_volume']:,.0f} 美元，流动性不足。"
            )
        elif warning in WARNING_TEXT:
            add(WARNING_TEXT[warning])
    for explanation in report.get("reason_texts", []):
        if isinstance(explanation, str):
            add(explanation)
    add(STATUS_TEXT.get(report.get("status"), "分数综合反映当前趋势和整理形态的证据。"))
    geometry = report.get("geometry", {})
    base_identified = geometry.get("base_id") and report.get("pattern") != "none"
    if base_identified:
        pattern = report.get("pattern")
        if pattern == "short_base":
            add("已识别出短期基底；整理时间较短，尚不能称为平底。")
        elif pattern == "vcp":
            evidence = geometry.get("vcp_evidence", {})
            depths = " → ".join(f"{d:.1%}" for d in evidence.get("depths", []))
            if evidence.get("qualified"):
                add(
                    f"已先识别出基底，内部已确认回调逐次收窄（{depths}），末轮回调量低于首轮，末端缩量且支撑保持；符合 VCP 标签条件。"
                )
            else:
                add("已识别出基底，但缺少完整的 VCP 标签验证证据。")
        else:
            add(f"已识别出{PATTERNS.get(pattern, '基底')}，整体边界与末端平台分别衡量。")
    add(base_stage_reason or "")
    if report.get("penalties", {}).get("distribution", 0) > 0:
        add("近期出现多次放量弱收盘下跌，评分已扣除相应分数。")
    if report.get("relative_context", {}).get("rs_new_high_before_price"):
        add("相对 SPY 强弱线已先于股价创新高，显示相对大盘率先走强。")
    breakout = report.get("breakout") or {}
    if breakout.get("multi_day_confirmed"):
        add("突破后 1–3 日内获得机构补量跟进确认，量价配合有效。")
    elif breakout.get("consecutive_high_vol_up_days", 0) >= 2:
        add(f"连续 {breakout['consecutive_high_vol_up_days']} 日放量推升，呈现机构持续吸筹特征。")
    if breakout.get("reversal_recovery_session") == report.get("as_of_session"):
        add("突破下蹲（Squat）后迅速完成反转收复（Reversal Recovery），属于强势化解抛压信号。")
    elif breakout.get("squat_session") and not breakout.get("reversal_recovery_session"):
        add(f"右侧平台曾于 {breakout['squat_session']} 出现突破下蹲（Squat），观察能否在守住支撑前提下完成反转收复。")
    if report.get("early_entry_actionable") and report.get("tactical_pivot"):
        kind_cn = {
            "handle_pivot": "柄部枢轴（90–95% 区间）",
            "cheat_pivot": "3-C Cheat 早买点",
            "low_cheat_pivot": "Low Cheat 低位早买点",
        }.get(report.get("tactical_pivot_kind", ""), "右侧次级枢轴")
        add(f"右侧{kind_cn}位于 {report['tactical_pivot']:.2f}，已具备提前试单/早买观察条件。")
    if geometry.get("dryup_days_below_50pct", 0) >= 1:
        add(f"末端整理出现 {geometry['dryup_days_below_50pct']} 天低于前期均量 50% 的极致缩量日（卖压真空特征）。")
    if (report.get("shape_context") or {}).get("weekly_tightness", {}).get("three_weeks_tight"):
        add("周线呈现 3 Weeks Tight（连续三周收盘极度收紧），属强势机构锁筹特征。")
    if (report.get("invalidation") or {}).get("pivot_reset_watching"):
        add("末端小平台失守但外层大基底底边仍完整，进入枢轴失败重置（Pivot-Failure Reset）观察。")
    exit_risk = report.get("exit_risk") or {}
    if exit_risk.get("early_stage_power_move"):
        add("早期基底强势加速（Early Stage Exception），短期急涨偏向机构抢筹而非见顶，宜倾向持有。")
    elif exit_risk.get("tennis_ball_action"):
        add("突破后缩量轻回踩并迅速弹回新高（Tennis Ball Action），属于领涨股健康走势。")
    if exit_risk.get("low_vol_out_high_vol_in"):
        add("警惕：突破量能偏弱但随后放量反杀回落（Low Volume Out, High Volume In），属典型违规信号。")
    if exit_risk.get("key_reversal_bar"):
        add("警惕：近期高位出现放量关键反转日（Key Reversal Bar），留意资金高位派发。")
    if exit_risk.get("churning_day"):
        add("警惕：高位出现放量滞涨（Churning），量能放大但收盘推进乏力。")
    add(_shape_reason(report) or "")
    components = report.get("components", {})
    supportive = {
        "trend": "价格与均线位置等趋势检查通过较多，提供了趋势支持。",
        "structure": f"识别到{PATTERNS.get(report.get('pattern'), '整理结构')}，结构证据较完整。",
        "tightness": "近期价格区间和真实波幅有所收紧，整理趋于稳定。",
        "volume": "整理阶段成交量明显减少，提供了量能收缩证据。",
        "relative_strength": "个股相对 SPY 的强度对本次评分有较明显贡献。",
    }
    if report.get("trend_phase") == "repairing":
        supportive["trend"] = "短中期趋势和已确认波段正在改善，长期均线尚未全部形成标准上升排列。"
    if base_identified:
        supportive.pop("structure")
    weaknesses = {
        "trend": "趋势条件通过较少，上升趋势的支持不足。",
        "structure": "整理结构证据偏弱，单纯窄幅波动不足以得到高分。",
        "tightness": "近期价格仍较松散，波动收紧的证据不足。",
        "volume": "整理期间量能收缩不足，尚未看到明显缩量。",
        "relative_strength": "相对 SPY 的强度加分较少，价格领导性不足或数据尚不完整。",
    }
    ratios = {
        key: value["points"] / value["maximum"]
        for key, value in components.items()
        if value.get("maximum", 0) > 0
    }
    weakest = sorted((key for key in weaknesses if ratios.get(key, 1) < 0.35), key=ratios.get)
    for key in weakest[:1]:
        add(weaknesses[key])
    strongest = sorted(
        (key for key in supportive if ratios.get(key, 0) >= 0.7),
        key=lambda key: components[key]["points"],
        reverse=True,
    )
    for key in strongest[:2]:
        add(supportive[key])
    if geometry.get("terminal_contraction_intact") is False and report.get("pattern") == "none":
        add("最后一轮收缩仍不完整，当前不能认定为成熟的多轮收缩形态。")
    # Invalidation must survive compact output; it is not an optional positive.
    from trenddeck.setups.right_side import right_side_reason

    required = [x for x in [base_invalidation_reason(report), right_side_reason(report.get("right_side")),
                           base_stage_reason] if x]
    compact = [x for x in reasons if x not in required][: max(0, 6 - len(required))] + required
    return compact


def conditions_markdown(model: SetupModel) -> str:
    """Use the selected model's weights and thresholds, never a stale static table."""
    p = model.parameters
    lines = [
        f"### 买点评分条件（{model.version}）",
        "",
        "分数评价观察日的整体趋势与整理形态；突破时机另外标记。它不预测盈利，也不规定卖出方式。",
        "",
        "| 项目 | 满分 | 依据 |",
        "| --- | ---: | --- |",
    ]
    for key, weight in model.weights.items():
        if weight == 0:
            continue
        name, description = COMPONENTS.get(key, (key, "按所选模型的对应证据计算"))
        if key == "relative_strength":
            description += (
                "；综合六十三日表现、二十一日表现与相对强度线距近期高点的位置"
                if p.get("relative_context_enabled")
                else "；使用六十三日相对表现"
            )
        points = f"{weight:.2f}".rstrip("0").rstrip(".")
        lines.append(f"| {name} | {points} | {description} |")
    lines.extend(
        [
            "",
            "各项按证据强弱连续计分，再扣除深度回撤和分配压力；数据、趋势、结构状态也可能限制总分。",
            "",
            "- 长期趋势：价格高于 MA150/MA200、MA150 高于 MA200，且 MA200 较二十一日前上升。",
            f"- 临近突破：价格距阻力不超过下方 {p['ready_distance']:.0%}；"
            f"末端平台宽度不超过 {p['max_pause_width']:.0%}，并满足形态和缩量门槛。"
            "ready 只供观察。主枢轴确认突破且通过前段推进、数据和风险检查后才标记 actionable。",
            f"- 放量确认：当日收盘越过事先形成的阻力，成交量至少为此前五十日均量的 "
            f"{p['breakout_volume_ratio']:g} 倍，收盘位于当日区间上方 "
            f"{1 - p['breakout_close_location']:.0%} 内。",
            f"- 延伸限制：高于 MA20 {p['max_ma20_extension']:.0%}，形态得分受到限制；"
            "仅越过局部平台阻力不单独视为过度延伸。",
            f"- 数据：至少二百五十三个交易日、一致复权价格，平均日成交额至少 "
            f"{p['min_dollar_volume']:,.0f} 美元；相对强度使用同期 SPY。",
        ]
    )
    lines.extend(
        [
            "- 趋势修复路径：长期均线尚未完全转好时，须同时站上 MA20、MA50、MA200，"
            "MA20/MA50 上行，已确认波段连续形成更高高点和更高低点，并收复最近反弹高点；仍接受全部损伤和延伸检查。",
            "- VCP 标签：至少两轮已确认回调、幅度逐次缩小、末轮回调成交量中位数低于首轮、"
            "实际末端整理均量低于整理前基准、末端区间不超过10%且支撑完整；仅影响标签，不额外加分。"
            "低点是否抬高单独记录，不要求每轮低点机械抬高。",
            "- 失效：末端平台收盘跌破含缓冲支撑，与整体基底最近三日中两次收盘跌破冻结底边容差线，分别说明。"
            "原尝试失败后保留记录；同一结构锚点重建至少等待15日，并重新满足形成条件。",
            "- 基底优先：先确认锚点与反复整理，再识别 VCP、平底、短期基底或一般区间基底；"
            "短期基底不等同于平底，基底可以存在而没有 VCP 特征。整体支撑、阻力带与末端平台分开记录。",
            "- 分数与时机：上述有效权重归一至 100 分；枢轴距离和结构距离不直接加分。"
            "形成中、已越过阻力、尚未放量确认三种状态不单独封顶，趋势不足、无形态、受损、失效和明确延伸仍限制分数。",
            "- 形态背景诊断单独返回，不额外加分。表内小数为展示舍入，计算使用完整权重。",
            "- 右侧结构：已确认的浅基底或回升后的独立停顿，至少5日、宽度不超过10%，"
            "需要区间内反复运动与回升证据；识别后小平台上下沿冻结，分别记录下探、收复、连续站稳、"
            "突破和失效。连续站稳需至少3日收盘守住支撑且区间重新收窄；收复不撤销已确认失效。"
            "用实际整理区间计算原有收紧与量能分，不再使用固定5／10日末端窗口；"
            "突破当天不参与整理质量评分，主基底突破位不变，形态名称不重复加分。"
            "没有有效整理不获末端质量分；正在下探或刚收复尚未稳定时不标记 ready。",
            f"- 基底识别：锚点使用前 {p['base_left_bars']:g} 日与后 {p['base_confirm_bars']:g} 日确认，"
            f"至少观察 {p['base_min_bars']:g} 日整理，识别时深度不超过 {p['base_max_depth']:.0%}；"
            "还需回转、恢复和横向运动证据。锚点日期不等于当时可知日期，识别后外部边界冻结。",
            f"- 周期背景：基底计数区分重叠、嵌套与独立推进，独立推进使用 {p['base_count_min_advance']:.0%} 的工程门槛；"
            f"观察到至少 {p['base_late_ordinal']:g} 个独立基底可提示偏后期。"
            "历史未覆盖周期起点时不能凭少量基底判断早期；重置待确认时保持未知。",
            "- 早期、成熟、偏后期与未知都是风险背景，不额外加分，也不放宽追价限制；"
            "阶段计数不是作者人工判图的精确复刻。",
        ]
    )
    if p.get("damage_filters_enabled"):
        lines.append(
            "- 结构受损：未修复的下降高低点、失败反弹、连续实质下跌、重复大跌或原突破失效会限制分数；"
            "当前相关基底的失败事件按其冻结边界追踪。"
        )
        lines.append(
            f"- 自身波动延伸：高于 MA20 的距离超过此前平均日真实波幅的 "
            f"{p['risk_extension_atr']:g} 倍，也会限制买点评分。"
        )
    lines.extend(["", "只使用截至观察日的 OHLCV；不按证券是否为 ETF 排除。未来走势仅用于独立验证。"])
    return "\n".join(lines)


def build_stock_guidance(
    result: dict[str, Any],
    stage_context: dict[str, Any] | None = None,
    trend_pullback: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Synthesize pure price-volume guidance: trend, breakout buyability, pullback buyability, sell risk."""
    status = str(result.get("status", "unknown"))
    if status == "insufficient_history":
        return {
            "trend": "历史不足（< 253 根日线），若为近期次新股可改用 setup_type='ipo' 评估首基底。",
            "breakout_buyable": False,
            "breakout_summary": "数据不足，暂不做标准 Stage 2 突破买点判断。",
            "pullback_buyable": False,
            "pullback_status": "insufficient_history",
            "pullback_summary": "数据不足，暂不做回调买点判断。",
            "buy_verdict": "not_ready",
            "buy_summary": "数据不足，暂不做标准 Stage 2 买点判断。",
            "sell_verdict": "unknown",
            "sell_summary": "缺少完整均线历史，暂无法给出标准持仓卖点评估。",
            "risk_notes": [],
        }

    trend_phase = result.get("trend_phase", "unconfirmed")
    w_stage = (stage_context or {}).get("stage", "unknown")
    base_stage = ((result.get("base_context") or {}).get("stage") or {}).get("maturity", "unknown")
    rs_rating = result.get("market_rs_rating")
    rs_text = f"RS {rs_rating}/99" if rs_rating is not None else "RS 待全市场库补充"

    if trend_phase == "stage2":
        trend_cn = f"明确 Stage 2 上升趋势（Weinstein={w_stage}，基底周期={base_stage}，{rs_text}）。"
    elif trend_phase == "repairing":
        trend_cn = f"早期趋势修复中（站上 MA20/50/200 且短中期向上，基底周期={base_stage}，{rs_text}）。"
    else:
        trend_cn = f"未处于健康上升趋势（Weinstein={w_stage}，{rs_text}），整体偏弱或处于筑底/下跌阶段。"

    # 1. Breakout lens (突破可买吗)
    actionable = bool(result.get("actionable") and status == "breakout_confirmed")
    early_actionable = bool(result.get("early_entry_actionable") and result.get("entry_signal") != "tactical_ready")
    entry_signal = result.get("entry_signal", "none")
    geometry = result.get("geometry") or {}
    pivot = geometry.get("pivot")
    tactical_pivot = result.get("tactical_pivot")
    shakeout_seen = bool(geometry.get("base_shakeout_observed"))
    stop = result.get("invalidation_level")
    risk = result.get("risk_to_structure")
    risk_atr = result.get("risk_in_atr")
    close = result.get("close")

    breakout_buyable = bool(actionable or early_actionable)
    shakeout_tag = "基底内已见洗盘收复" if shakeout_seen else "基底内未见明显洗盘"
    if actionable and status == "breakout_confirmed":
        breakout_cn = (
            f"突破可买（已确认）：放量收强站上枢轴 {pivot:.2f}，止损参考 {stop:.2f}（风险 {risk:.1%}，{shakeout_tag}）。"
        )
    elif early_actionable and tactical_pivot:
        breakout_cn = (
            f"次级枢轴 {tactical_pivot:.2f} 已确认突破，主枢轴 {pivot:.2f} 尚未确认，"
            f"止损参考 {stop:.2f}（风险 {risk:.1%}，{shakeout_tag}）。"
        )
    elif status == "ready" and pivot:
        breakout_cn = f"接近主枢轴 {pivot:.2f}，尚未确认突破，仅供观察。"
    elif entry_signal == "tactical_ready" and tactical_pivot:
        breakout_cn = f"接近次级枢轴 {tactical_pivot:.2f}，尚未确认突破，仅供观察。"
    elif status == "breakout_unconfirmed":
        breakout_cn = "价格已越过主枢轴，量能或收盘强度尚未确认。"
    elif status == "breakout_confirmed":
        breakout_cn = "主枢轴突破已确认，尚未通过全部前段推进、数据和风险检查。"
    elif status == "extended":
        breakout_cn = "突破角度不可追：价格已偏离枢轴或 MA20 过远，不适合追高。"
    elif entry_signal == "squat_watching":
        breakout_cn = "突破暂观望：近期出现突破下蹲（Squat），等待守住支撑并放量收复下蹲日高点（Reversal Recovery）。"
    elif status in {"outside_stage2", "damaged", "invalidated"}:
        breakout_cn = "突破角度不可买：趋势未成立或基底结构受损/失守。"
    else:
        breakout_cn = "突破角度暂未到位：结构仍在构筑，等待右侧进一步收紧缩量并靠近枢轴。"

    # 2. Pullback lens (回调可买吗)
    tp = trend_pullback or {}
    tp_status = str(tp.get("status", "none"))
    pullback_buyable = bool(tp.get("actionable"))
    if pullback_buyable:
        pullback_status = "turned_up"
        pullback_cn = (
            f"Stage 2 回踩 {tp.get('support_ma')}（{tp.get('support_level'):.2f}）后向上拐头，"
            f"结构失效参考 {tp.get('invalidation_level'):.2f}（距离 {tp.get('risk_to_structure'):.1%}）。"
        )
    elif tp_status == "turned_up":
        pullback_status = "turned_up"
        pullback_cn = "价格已向上拐头，尚未满足全部回踩条件。"
    elif tp_status == "stabilizing":
        pullback_status = "stabilizing"
        pullback_cn = "出现止跌迹象，等待收复支撑并有效越过前日高点。"
    elif tp_status == "waiting_turn":
        pullback_status = "waiting_turn"
        pullback_cn = (
            f"正在回踩 {tp.get('support_ma')}（{tp.get('support_level'):.2f}）附近（回撤 {tp.get('pullback_depth', 0):.1%}），"
            "但尚未向上拐头确认，暂不接飞刀，等放量/强阳转折。"
        )
    elif tp_status == "damaged" or (status in {"outside_stage2", "damaged"} and w_stage in {"stage_1", "stage_2_pullback"}):
        pullback_status = "deep_repair_candidate"
        pullback_cn = "回撤偏深或处于大调整修复段，不属于温和均线回踩；若看深调后第一修复基底，可调用 setup_type='pullback' 检查。"
    else:
        pullback_status = "none"
        pullback_cn = "当前未处于标准的 Stage 2 均线回踩买点区间。"

    # 3. Combined entry verdict (突破可买 / 回调可买 / 两者皆可 / 观望)
    if breakout_buyable and pullback_buyable:
        buy_verdict = "buy_breakout_or_pullback"
        buy_cn = f"突破与回调维度均具备可买条件。{breakout_cn} 同时：{pullback_cn}"
    elif actionable and status == "breakout_confirmed":
        buy_verdict = "buy_breakout"
        buy_cn = breakout_cn
    elif pullback_buyable:
        buy_verdict = "buy_pullback"
        buy_cn = pullback_cn
    elif early_actionable:
        buy_verdict = "early_tactical_entry"
        buy_cn = breakout_cn
    elif status == "ready" or entry_signal == "tactical_ready":
        buy_verdict = "ready_breakout"
        buy_cn = breakout_cn
    elif pullback_status in {"waiting_turn", "stabilizing"}:
        buy_verdict = "watch_pullback_turn"
        buy_cn = pullback_cn
    elif status == "extended":
        buy_verdict = "do_not_chase"
        buy_cn = "不适合追买：价格已明显延伸，等待向 MA10/20 回踩拐头或构筑新基底。"
    elif entry_signal == "squat_watching":
        buy_verdict = "wait_recovery"
        buy_cn = breakout_cn
    elif status in {"outside_stage2", "damaged", "invalidated"}:
        buy_verdict = "avoid"
        buy_cn = "当前不适合买入：趋势未成立或结构受损/失守；若属深调修复观察，请查 setup_type='pullback'。"
    else:
        buy_verdict = "wait_setup"
        buy_cn = "暂不急买：既未到位突破买点，也未出现确认拐头的均线回踩。"

    # 4. Sell / hold posture (适合卖吗)
    exit_risk = result.get("exit_risk") or {}
    posture = exit_risk.get("sell_posture", "hold_normal")
    if posture == "defensive_exit_risk":
        sell_verdict = "sell_or_cut_risk"
        sell_cn = f"卖出/风控警示偏高（信号：{', '.join(exit_risk.get('signals', [])) or '趋势破坏'}）：若持仓应严守止损或果断减仓离场。"
    elif posture == "trim_into_strength":
        sell_verdict = "trim_into_strength"
        sell_cn = "高位逢强减仓窗口：出现加速高潮、放量反转或放量滞涨特征，可考虑分批落袋（如卖出一半 + 移动保本止损）。"
    elif posture == "watch_closely":
        sell_verdict = "tighten_stop"
        sell_cn = f"需密切盯盘/收紧保护线（{', '.join(exit_risk.get('signals', []))}）：若放量失守支撑或再添违规信号应减仓。"
    elif posture == "hold_strong_leader":
        sell_verdict = "hold_leader"
        sell_cn = "强势领涨表现（网球反弹或早期强启动）：以顺势持有为主，避免被正常小幅震荡提前洗出。"
    else:
        sell_verdict = "hold_normal"
        sell_cn = "当前未见显著破位或高位派发卖点，已持仓按原定止损/均线计划跟踪即可。"

    risk_notes: list[str] = []
    if risk_atr is not None and risk_atr < 1.0 and (actionable or early_actionable):
        risk_notes.append(f"结构止损仅 {risk_atr:.2f}x ATR，小于正常日内波动噪音，注意防止盘中杂波扫损。")
    if close is not None and close < 12.0:
        risk_notes.append(f"当前股价 {close:.2f} 美元偏低（低于大师常规 $12–$15 门槛），波动与跳空风险通常更高。")
    if base_stage == "late":
        risk_notes.append("当前处于第 4+ 阶段偏后期基底，突破失败率高于早期基底，不宜重仓追高。")
    if (result.get("risk_evidence") or {}).get("downside_gap_risk", {}).get("is_serial_gapper"):
        risk_notes.append("近半年多次大幅向下跳空（Serial Gapper），严防隔夜跳空风险。")
    if geometry.get("overhead_supply_shocks"):
        risk_notes.append("当前基底内存在未收复的巨量砸盘日，临近前高时需更大买盘消化。")
    if result.get("recent_gap_breakout"):
        gb = result["recent_gap_breakout"]
        gap_high = gb["gap_day_high"]
        gap_tail = "已突破跳空日高点" if gb.get("cleared_gap_high") else f"可观察能否突破跳空日高点 {gap_high:.2f}"
        risk_notes.append(
            f"近期存在向上跳空事件（{gb['date']}，跳空 {gb['gap']:.1%}，低点 {gb['gap_day_low']:.2f} 守住）；{gap_tail}。"
        )

    return {
        "trend": trend_cn,
        "breakout_buyable": breakout_buyable,
        "breakout_summary": breakout_cn,
        "pullback_buyable": pullback_buyable,
        "pullback_status": pullback_status,
        "pullback_summary": pullback_cn,
        "buy_verdict": buy_verdict,
        "buy_summary": buy_cn,
        "sell_verdict": sell_verdict,
        "sell_summary": sell_cn,
        "risk_notes": risk_notes,
    }
