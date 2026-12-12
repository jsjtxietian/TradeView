"""Causal base catalogue. A range is recognized before it can break out.

Anchor highs require right-side confirmation. Recognition freezes the outer
support/resistance; subsequent bars cannot move a broken floor downwards.
Local pauses are measured separately from the full base. No outcome fitting.
"""

from __future__ import annotations

import numpy as np

from trenddeck.setups.right_side import right_side_context
from trenddeck.setups.vcp import vcp_evidence


def clip(x, lo, hi):
    return float(np.clip((x - lo) / (hi - lo), 0, 1))


class BaseSeries:
    def __init__(self, series):
        self.s = series
        self.records = None
        self.cache = {}
        self.selection_merits = {}

    def _catalogue(self):
        s = self.s
        h, low, c, p = s.h, s.low, s.c, s.p
        records = []
        left, right = int(p["base_left_bars"]), int(p["base_confirm_bars"])
        for a in range(left, len(c) - right):
            # Earliest equal high owns a plateau. Availability is a+right.
            if h[a] <= h[a - left : a].max() or h[a] < h[a + 1 : a + right + 1].max():
                continue
            atr = max(float(np.mean(s.trp[max(0, a - 20) : a + 1])), 0.001)
            zone = float(np.clip(atr * p["base_zone_atr"], 0.005, 0.03))
            upper = float(h[a])
            advance = s.prior_advance(a)
            for scale in ["local", "structural"]:
                known = None
                rec = None
                restart_after = None
                for t in range(a + right, min(len(c), a + int(p["base_max_bars"]))):
                    n = t - a + 1
                    prices = c[a : t + 1]
                    accepted = t >= a + 2 and np.sum(c[t - 2 : t + 1] > upper * (1 + zone)) >= 2
                    if rec is None:
                        # Leaving before a range forms is an impulse, not a base.
                        if accepted:
                            break
                        if scale == "local" and n > 25:
                            break
                        if restart_after is not None and t < restart_after + 15:
                            continue
                        if n < (p["base_min_bars"] if scale == "local" else 25):
                            continue
                        bottom = float(low[a : t + 1].min())
                        depth = 1 - bottom / upper
                        if depth <= 0 or depth > p["base_max_depth"]:
                            continue
                        efficiency = abs(prices[-1] - prices[0]) / max(
                            float(np.abs(np.diff(prices)).sum()), 1e-9
                        )
                        recovered = (c[t] - bottom) / max(upper - bottom, 1e-9)
                        bottom_i = a + int(np.argmin(low[a : t + 1]))
                        rotated = bottom_i < t and recovered >= 0.4 and depth >= 0.5 * atr
                        short = (
                            scale == "local"
                            and n <= 25
                            and depth <= 0.16
                            and advance["prior_advance_quality"] >= 0.5
                        )
                        established = scale == "structural" and n >= 25
                        if not (
                            rotated
                            and (short or established)
                            and efficiency <= 0.65
                            and c[t] <= upper * (1 + zone)
                        ):
                            continue
                        known = t
                        rec = {
                            "base_id": f"base:{s.date(a)}:{scale}:{s.date(known)}",
                            "start_index": a,
                            "known_index": known,
                            "reformed_after_index": restart_after,
                            "scale": scale,
                            "upper": upper,
                            "lower": bottom,
                            "zone": zone,
                            "atr": atr,
                            "recognition_bars": n,
                            "recognition_width": depth,
                            "breakout_index": None,
                            "breakout_start_index": None,
                            "first_cross_index": None,
                            "invalidated_index": None,
                            **advance,
                        }
                    else:
                        if rec["first_cross_index"] is None and c[t] > upper:
                            rec["first_cross_index"] = t
                        if rec["breakout_index"] is None and accepted:
                            rec["breakout_index"] = t
                            start = t - 2 + int(np.flatnonzero(c[t - 2 : t + 1] > upper * (1 + zone))[0])
                            while start > known + 1 and c[start - 1] > upper:
                                start -= 1
                            rec["breakout_start_index"] = start
                        # Two closes, rather than a wick, constitute outer-base damage.
                        if np.sum(c[max(known + 1, t - 2) : t + 1] < rec["lower"] * (1 - zone)) >= 2:
                            rec["invalidated_index"] = t
                            if scale == "local":
                                break
                            records.append(rec)
                            rec = None
                            restart_after = t
                if rec:
                    records.append(rec)
        self.records = records

    def snapshot(self, end):
        if end in self.cache:
            return self.cache[end]
        if self.records is None:
            self._catalogue()
        s = self.s
        records, candidates = [], []
        for original in self.records:
            if original["known_index"] >= end:
                continue
            r = dict(original)
            for field in ["breakout_index", "first_cross_index", "invalidated_index"]:
                if r[field] is not None and r[field] >= end:
                    r[field] = None
            if r["breakout_index"] is None:
                r["breakout_start_index"] = None
            stop = min(end, r["breakout_index"] + 1 if r["breakout_index"] is not None else end)
            if r["invalidated_index"] is not None:
                stop = min(stop, r["invalidated_index"] + 1)
            r["base_bars"] = stop - r["start_index"]
            r["width"] = r["recognition_width"]
            r["expired"] = end - r["start_index"] > s.p["base_max_bars"]
            r["lifecycle"] = (
                "invalidated"
                if r["invalidated_index"] is not None
                else "expired"
                if r["expired"]
                else "broken_out"
                if r["breakout_index"] is not None
                else "forming"
            )
            r["parent_id"] = None
            # Older overlapping ranges remain parents, not extra sequential bases.
            parents = [
                x
                for x in records
                if x["start_index"] < r["start_index"]
                and (x["breakout_index"] is None or x["breakout_index"] >= r["start_index"])
                and x["known_index"] <= r["known_index"]
                and (x["invalidated_index"] is None or x["invalidated_index"] > r["known_index"])
                and r["known_index"] - x["start_index"] <= s.p["base_max_bars"]
                and r["upper"] <= x["upper"] * (1 + x["zone"])
                and r["lower"] >= x["lower"]
            ]
            if parents:
                r["parent_id"] = max(parents, key=lambda x: x["start_index"])["base_id"]
            records.append(r)
            if r["lifecycle"] in {"invalidated", "expired"}:
                continue
            if r["breakout_index"] is not None and end - 1 - r["breakout_index"] > 5:
                continue
            geometry = self._geometry(r, end)
            # Choose between bases using evidence frozen at each recognition.
            # Daily quality still changes, but cannot make two existing ranges
            # swap back and forth merely because price/volume moved slightly.
            if r["base_id"] not in self.selection_merits:
                self.selection_merits[r["base_id"]] = self._geometry(r, r["known_index"] + 1)["merit"]
            geometry["selection_merit"] = self.selection_merits[r["base_id"]]
            geometry["selection_basis"] = "quality_at_recognition"
            candidates.append(geometry)
        # A contained shelf supplies terminal evidence inside its active outer
        # base; it does not compete with that base as an unrelated alternative.
        active_ids = {g["base_id"] for g in candidates}
        parents = {r["base_id"]: r["parent_id"] for r in records}
        roots = []
        for geometry in candidates:
            ancestor = geometry["parent_id"]
            contained = False
            while ancestor:
                contained |= ancestor in active_ids
                ancestor = parents.get(ancestor)
            if not contained:
                roots.append(geometry)
        selected = max(roots, key=lambda g: g["selection_merit"]) if roots else {}
        result = {
            "selected": selected,
            "catalogue": records,
            "active_count": len(candidates),
            "completed_count": sum(r["breakout_index"] is not None for r in records),
        }
        self.cache[end] = result
        return result

    def _geometry(self, r, end):
        s = self.s
        # Freeze pre-departure geometry for already accepted breakouts.
        departure = r["breakout_start_index"]
        e = min(end, departure) if r["breakout_index"] is not None and departure is not None else end
        e = max(e, r["known_index"] + 1)
        a = r["start_index"]
        observed_depth = float(1 - s.low[a:e].min() / s.h[a:e].max())
        context = right_side_context(s, {
            **r, "role": "selected_base", "allow_base_pause": True,
        }, end)
        context.update(diagnostic_only=False, score_effect="existing_tightness_and_volume")
        pause = context["pause"]
        usable = bool(pause and not pause["historical_only"] and pause["state"] != "invalidated")
        metrics = pause["metrics"] if pause else {}
        ps = pause["start_index"] if pause else a
        # Support freezes at recognition; widening does not redefine a broken stop.
        floor = pause["lower"] if pause else r["lower"]
        width = metrics.get("width", observed_depth)
        dry = metrics.get("volume_ratio")
        min_dry = metrics.get("min_volume_ratio")
        atr_ratio = metrics.get("true_range_ratio")
        tight = (0.35 * (1 - clip(width, 0.03, 0.12))
                 + 0.65 * (1 - clip(atr_ratio, 0.5, 1.2))) if usable else 0.
        if usable and dry is not None:
            mean_vol_score = 1 - clip(dry, 0.4, 1.2)
            # Blend in Minervini's "selling vacuum" dry-up pocket (lowest single-day volume in pause)
            pocket_vol_score = (1 - clip(min_dry, 0.25, 0.90)) if min_dry is not None else mean_vol_score
            tail_dist_penalty = 0.12 * min(2, int(metrics.get("recent_distribution_bars", 0)))
            volume = max(0.0, 0.75 * mean_vol_score + 0.25 * pocket_vol_score - tail_dist_penalty)
        else:
            volume = 0.0
        # Tactical (early) pivot: Ryan 90-95% handle / Minervini 3-C Cheat / Low Cheat
        tactical_pivot = float(r["upper"])
        tactical_pivot_kind = "outer_pivot"
        if usable and pause and pause["role"] != "standalone_base" and pause["upper"] < r["upper"] * 0.995:
            tactical_pivot = float(pause["upper"])
            pos = float(pause.get("lower_position_in_parent", 0.5))
            if pos >= 0.5:
                tactical_pivot_kind = "handle_pivot"
            elif pos >= 0.33:
                tactical_pivot_kind = "cheat_pivot"
            else:
                tactical_pivot_kind = "low_cheat_pivot"
        # Scan the ENTIRE current base (a..e) for unrecovered heavy-volume supply shocks (Ryan FRGI lesson)
        overhead_supply_shocks = []
        for j in range(max(a, 50), e):
            p_vol = float(np.mean(s.v[j - 50 : j]))
            if p_vol <= 0:
                continue
            vr = float(s.v[j] / p_vol)
            ret = float(s.c[j] / s.c[j - 1] - 1) if j > 0 and s.c[j - 1] > 0 else 0.0
            clv = float((s.c[j] - s.low[j]) / max(s.h[j] - s.low[j], 1e-9))
            if vr >= 2.0 and (ret <= -0.04 or (ret < 0 and clv <= 0.25)) and s.c[e - 1] < s.h[j]:
                overhead_supply_shocks.append({
                    "date": s.date(j),
                    "volume_ratio": round(vr, 2),
                    "return": round(ret, 4),
                    "high": float(s.h[j]),
                })
        # V-shaped Time Compression warning (Wizard Ch.10 p.226-227)
        base_low_rel_idx = int(np.argmin(s.low[a:e]))
        bars_from_low = (e - 1) - (a + base_low_rel_idx)
        recovered_now = float(np.clip((s.c[e - 1] - r["lower"]) / max(r["upper"] - r["lower"], 1e-9), 0, 1))
        time_compression_v_shape = bool(
            observed_depth >= 0.18
            and recovered_now >= 0.85
            and bars_from_low <= 8
            and (not usable or metrics.get("bars", 0) < 5)
        )
        # Base-level shakeout detection (undercut of prior swing low or settled right-side support test)
        base_shakeout_observed = bool(pause and pause.get("shakeout_reclaimed"))
        known = [x for x in s.base_swings if x["confirmed_index"] < e and x["index"] >= a]
        legs = []
        low_indices = []
        for hi, lo in zip(known, known[1:]):
            if hi["kind"] == "high" and lo["kind"] == "low":
                legs.append(
                    {
                        "peak_date": s.date(hi["index"]),
                        "low_date": s.date(lo["index"]),
                        "confirmed_at": s.date(lo["confirmed_index"]),
                        "low_price": float(s.low[lo["index"]]),
                        "median_volume": float(np.median(s.v[hi["index"] : lo["index"] + 1])),
                        "depth": float(1 - s.low[lo["index"]] / s.h[hi["index"]]),
                    }
                )
                low_indices.append(lo["index"])
        if not base_shakeout_observed and len(legs) >= 2:
            # Check if a later leg undercut an earlier leg's low and recovered above it (classic double-bottom shakeout)
            for idx_leg in range(1, len(legs)):
                if legs[idx_leg]["low_price"] < legs[idx_leg - 1]["low_price"] and s.c[e - 1] > legs[idx_leg - 1]["low_price"]:
                    base_shakeout_observed = True
                    break
        # When an already-confirmed right-side pause forms after an earlier deeper leg,
        # include it as the terminal contraction if coarse swings did not already capture it.
        if (
            usable
            and pause
            and pause["role"] != "standalone_base"
            and pause["known_index"] < e
            and legs
            and legs[-1]["low_date"] < pause["start_session"]
            and legs[-1]["peak_date"] < pause["start_session"]
            and width < legs[-1]["depth"]
        ):
            pause_end = pause["known_index"] + 1
            pause_low_idx = ps + int(np.argmin(s.low[ps:pause_end]))
            if ps < pause_low_idx < pause["known_index"]:
                legs.append(
                    {
                        "peak_date": pause["start_session"],
                        "low_date": s.date(pause_low_idx),
                        "confirmed_at": pause["known_session"],
                        "low_price": float(s.low[pause_low_idx]),
                        "median_volume": float(np.median(s.v[ps:pause_end])),
                        "depth": float(width),
                    }
                )
                low_indices.append(pause_low_idx)
        depths = [x["depth"] for x in legs]
        contraction = float(np.mean(np.diff(depths) < 0)) if len(depths) >= 2 else 0.0
        terminal_intact = bool(len(depths) >= 2 and depths[-1] < depths[-2] and depths[-1] <= 0.10)
        if low_indices:
            last_low_index = low_indices[-1]
            terminal_intact = terminal_intact and bool(
                s.low[last_low_index:e].min() >= s.low[last_low_index] * 0.99
            )
        recovered = float(np.clip((s.c[e - 1] - r["lower"]) / (r["upper"] - r["lower"]), 0, 1))
        strength = 0.35 + 0.25 * recovered + 0.2 * min(1.0, (e - a) / 25) + 0.2 * contraction
        strength *= 0.5 + 0.5 * r["prior_advance_quality"]
        vcp = vcp_evidence(legs, terminal_intact and usable, width, dry if dry is not None else 1.)
        pattern = (
            "vcp"
            if vcp["qualified"]
            else "flat_base"
            if e - a >= 25 and observed_depth <= 0.15
            else "short_base"
            if e - a < 25
            else "range_base"
        )
        proximity = 1 - clip(abs(s.c[end - 1] / r["upper"] - 1), 0.02, 0.20)
        return {
            **{
                k: r[k]
                for k in [
                    "base_id",
                    "parent_id",
                    "lifecycle",
                    "prior_advance_return",
                    "prior_advance_atr_units",
                    "prior_advance_bars",
                    "prior_advance_quality",
                ]
            },
            "pattern": pattern,
            "pattern_strength": float(strength),
            "merit": 0.65 * strength + 0.15 * tight + 0.1 * volume + 0.1 * proximity,
            "base_start": s.date(a),
            "base_known_session": s.date(r["known_index"]),
            "base_bars": e - a,
            "base_depth": observed_depth,
            "base_low_price": r["lower"],
            "base_low_date": s.date(a + int(np.argmin(s.low[a : r["known_index"] + 1]))),
            "pivot": r["upper"],
            "tactical_pivot": tactical_pivot,
            "tactical_pivot_kind": tactical_pivot_kind,
            "floor": floor,
            "upper_zone": [r["upper"] * (1 - r["zone"]), r["upper"] * (1 + r["zone"])],
            "pause_start": s.date(ps),
            "pause_bars": metrics.get("bars", 0),
            "pause_width": width,
            "pause_drift": float(s.c[ps + metrics["bars"] - 1] / s.c[ps] - 1) if metrics else 0.,
            "volume_ratio_to_prior50_median": dry,
            "min_volume_ratio_to_prior50_median": min_dry,
            "dryup_days_below_50pct": int(metrics.get("dryup_days_below_50pct", 0)),
            "inside_days": int(metrics.get("inside_days", 0)),
            "wedging_handle": bool(metrics.get("wedging_up", False)),
            "lower_half_pause": bool(pause and pause.get("role") == "lower_repair_pause"),
            "overhead_supply_shocks": overhead_supply_shocks,
            "time_compression_v_shape": time_compression_v_shape,
            "base_shakeout_observed": base_shakeout_observed,
            "true_range_ratio_to_prior30": atr_ratio,
            "terminal_available": usable,
            "right_side": context,
            "tightness": tight,
            "volume_quality": volume,
            "contractions": legs,
            "contraction_quality": contraction,
            "terminal_contraction_intact": terminal_intact,
            "vcp_evidence": vcp,
            "base_invalidation_level": r["lower"] * (1 - r["zone"]),
            "breakout_session": s.date(r["breakout_index"]) if r["breakout_index"] is not None else None,
            "breakout_index": r["breakout_index"],
            "recognition_basis": "confirmed_anchor_rotation_and_sideways_travel",
        }

    def failures(self, end):
        """One outer-structure failure per accepted base; persistent event history."""
        events = []
        catalogue = self.snapshot(end)["catalogue"]
        for r in catalogue:
            b, f = r["breakout_index"], r["invalidated_index"]
            if b is None or f is None or f <= b:
                continue
            recovered = np.flatnonzero(self.s.c[f + 1 : end] > r["upper"])
            resolved = f + 1 + int(recovered[0]) if len(recovered) else None
            repairs = [
                x
                for x in catalogue
                if x["start_index"] > f
                and x["known_index"] >= f + 15
                and x["lower"] > float(self.s.low[f : x["start_index"] + 1].min())
                and self.s.c[x["known_index"]]
                > self.s.ma[20][x["known_index"]]
                > self.s.ma[20][max(0, x["known_index"] - 5)]
            ]
            repair = min((x["known_index"] for x in repairs), default=None)
            reset = repair is not None and (resolved is None or repair < resolved)
            if reset:
                resolved = repair
            events.append(
                {
                    "base_id": r["base_id"],
                    "attempt_id": f"{r['base_id']}:{b}",
                    "breakout_session": self.s.date(b),
                    "failure_session": self.s.date(f),
                    "pivot": r["upper"],
                    "stop": r["lower"] * (1 - r["zone"]),
                    "base_invalidation_level": r["lower"] * (1 - r["zone"]),
                    "failure_kind": "base_failure",
                    "reclaimed": resolved is not None and not reset,
                    "resolved_session": self.s.date(resolved) if resolved is not None else None,
                    "new_base_reset": reset,
                    "active": resolved is None,
                }
            )
        return events
