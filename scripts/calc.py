"""calc.py — 优惠券算术核验（v3：精准凑单指标 + 开卡单券回本口径）。

v3 定位：组合叠加只是背景核验（平台自己会自动选最优组合），
本脚本的核心输出是——
1. 凑单指标：满减券要「精准凑」（超出门槛越多等效折扣越差），
   满折券可以「随便凑」（折扣率不变）；每个组合输出 waste 与 effective_rate。
2. 开卡结论：按「单张最高价值券」口径分档（不是全部券加总），并区分
   折扣型卡 / 充值型卡（充值型 + 消费不足充值门槛 → 直接不建议）。

输入 JSON（v1/v2 字段全部向后兼容）:
{
  "price": 450,                        // 目标商品原价
  "category": "美妆",                  // 可选，目标商品品类
  "card": {                            // 可选，付费开卡
    "name": "PLUS 会员",
    "cost": 30,                        // 开卡费
    "grants": [3],                     // 开卡后解锁的券 id
    "kind": "discount",                // 可选: "discount"(默认,折扣/满减券卡) | "recharge"(充值型,充X当Y)
    "min_spend": 100                   // recharge 型：充值门槛（消费须达此值，充值额才有效）
  },
  "fillers": [                         // 可选，凑单候选商品
    {"id": "f1", "name": "毛巾", "price": 60, "applies_to": ["美妆"]}  // applies_to 可选
  ],
  "coupons": [
    {"id": 0, "type": "store", "threshold": 500, "discount": 80},   // 满减
    {"id": 2, "type": "percent", "threshold": 300, "rate": 0.9},    // 满折（打9折）
    {"id": 1, "type": "platform", "threshold": 200, "discount": 20,
     "applies_to": ["美妆", "个护"],    // 可选，适用品类；缺省 = 全部适用
     "card_required": false}            // 可选，是否必须开卡才能用
  ]
}

关键口径：
- 门槛按「下单时购物车总额」（目标商品 + 已选凑单品）逐张判定；
- 净成本（默认）= 目标商品分摊后实付 + 开卡费：平台把优惠按金额比例分摊到每件商品，
  退凑单品只退回其分摊后实付部分（= 实付总额 × 凑单品占比），
  因此**凑多了会稀释等效折扣（少赚），压线凑最划算**；
  「全额退款且优惠保留」仅个别平台存在，作为上界参考输出（net_cost_if_full_refund）；
- 退货运费、开卡费是否可退未计入，如涉及请人工补充。
"""

import argparse
import itertools
import json
import sys


def coupon_discount(c, current):
    """单张券在当前金额上的减免额。percent 型按比例，其余按固定减免。"""
    if c.get("type") == "percent":
        rate = c.get("rate")
        if rate is None or not (0 < rate < 1):
            return None  # 非法配置
        return round(current * (1 - rate), 2)
    return c.get("discount")


def apply_combo(combo, coupons, order_amount):
    """检查一个券组合：互斥 + 逐张门槛。
    返回 (违规原因, 优惠额, waste, effective_rate)。
    waste = 满减券触发时超出门槛的最大值（精准凑单指标，越大越亏）。
    """
    reasons = []
    ids = set(combo)
    current = order_amount
    waste = 0.0
    for cid in sorted(combo):
        c = coupons[cid]
        for j in c.get("exclusive_with", []):
            if j in ids:
                reasons.append(f"券 {cid} 与券 {j} 互斥")
        if current < c["threshold"]:
            reasons.append(
                f"券 {cid} 门槛 {c['threshold']} 未满足（下单总额 {current}）"
            )
            continue
        if c.get("type") != "percent" and current > c["threshold"]:
            waste = max(waste, current - c["threshold"])
        disc = coupon_discount(c, current)
        if disc is None:
            reasons.append(f"券 {cid} 配置非法（percent 型缺少合法 rate）")
            continue
        current -= disc
    discount = round(order_amount - current, 2)
    effective_rate = round(discount / order_amount, 4) if order_amount else 0
    return reasons, discount, waste, effective_rate


def category_block(c, category):
    """券的适用品类检查。返回 None=可用，否则返回排除原因。"""
    applies = c.get("applies_to")
    if not applies:
        return None
    if not category:
        return f"券 {c['id']} 限定品类 {applies}，但未提供目标商品品类（需人工确认）"
    if category in applies:
        return None
    return f"券 {c['id']} 仅适用品类 {applies}，不适用于目标商品（{category}）"


def filler_subsets(fillers):
    """凑单品的所有子集。超过 6 件时只枚举 0/1/2 件组合，防爆炸。"""
    n = len(fillers)
    max_r = n if n <= 6 else 2
    for r in range(max_r + 1):
        for combo in itertools.combinations(fillers, r):
            yield list(combo)


def best_single_card_coupon(grants, coupons, blocked, price):
    """开卡解锁的券中，可用于目标商品的最高单张减免额（门槛不足时按需凑单计）。"""
    best, note = 0, []
    for cid in grants:
        if cid in blocked:
            note.append(f"卡券 {cid} 因品类限制不可用")
            continue
        c = coupons.get(cid)
        if not c:
            continue
        need_filler = price < c["threshold"]
        val = coupon_discount(c, c["threshold"] if need_filler else price)
        if val is None:
            continue
        if need_filler:
            note.append(
                f"卡券 {cid} 门槛 {c['threshold']} 高于商品价，需凑单后可用（按门槛价计减免）"
            )
        best = max(best, val)
    return best, note


def card_verdict(card, grants_single, cost, price):
    """开卡分档结论（单券回本口径 + 充值型卡排除）。"""
    kind = card.get("kind", "discount")
    name = card.get("name", "卡")
    if kind == "recharge":
        min_spend = card.get("min_spend")
        if min_spend and price < min_spend:
            return (f"不建议开{name}：充值型卡（充 {min_spend} 当 {card.get('give', '—')}），"
                    f"目标商品仅 {price} 元，不足充值门槛；买了再退无意义")
        return (f"充值型卡{name}：目标商品 {price} 元已达充值门槛 {min_spend}，"
                f"按赠额折算是否划算需结合卡说明（建议截图确认）")

    if grants_single >= cost:
        return (f"明显值得开{name}：可用于目标商品的最高单张券减免 "
                f"{g(grants_single)} 元 ≥ 开卡费 {g(cost)} 元，单张即回本")
    if grants_single >= cost / 2:
        return (f"边缘情况：最高单张券减免 {g(grants_single)} 元，抵大半开卡费 "
                f"{g(cost)} 元但回不了本；若你近期还会在该平台消费，可考虑开")
    return (f"不建议开{name}：最高单张券减免仅 {g(grants_single)} 元，"
            f"远低于开卡费 {g(cost)} 元，靠单张券回不了本")


def inflate_analysis(price, coupon, fillers):
    """膨胀券决策：原券(满t1减d1)可膨胀为(满t2减d2)，膨胀后不可撤销。
    输出凑单金额的划算区间——凑多少最划算、到多少开始不划算。
    两种退款口径分别给区间（口径差异必须留给用户确认，不替用户假设）：
    - 口径A：凑单品全额退款且优惠保留（理想）；
    - 口径B：优惠按比例分摊到商品，退凑单品仅退其实付部分（保守）。
    """
    if coupon.get("type") == "percent":
        return {"coupon_id": coupon["id"],
                "verdict": "满折券无需膨胀分析：折扣率与金额无关，膨胀只抬门槛不增优惠"}
    t1, d1 = coupon["threshold"], coupon["discount"]
    inf = coupon.get("inflate") or {}
    t2, d2 = inf.get("threshold"), inf.get("discount")
    if not t2 or not d2:
        return {"coupon_id": coupon["id"],
                "verdict": "缺少膨胀后门槛/减免额，需人工确认（膨胀弹窗截图）"}
    gain = d2 - d1
    res = {"coupon_id": coupon["id"],
           "original": f"满{g(t1)}减{g(d1)}",
           "inflated": f"满{g(t2)}减{g(d2)}",
           "extra_discount": g(gain), "price": g(price)}
    if gain <= 0:
        res["verdict"] = "膨胀后减免不增反减（或持平），不膨胀"
        return res
    if price >= t2:
        res["verdict"] = (f"商品价 {g(price)} 已达膨胀门槛 {g(t2)}，直接膨胀："
                          f"多减 {g(gain)} 元，无需凑单")
        return res

    gap = t2 - price
    res["gap"] = g(gap)
    # 口径A：净成本 = price - d2，与凑单金额无关
    net_a = price - d2
    # 口径B：净成本 = price - d2*price/(price+F)，随 F 单调上升
    net_b_gap = price - d2 * price / (price + gap)
    f_max = price * gain / d1  # 口径B下划算的凑单总价上界（不含）
    res["scenarios"] = {
        "A_full_refund": {
            "assumption": "凑单品全额退款且优惠保留（个别平台的上界参考，需截图确认）",
            "net_cost": g(net_a),
            "net_no_inflate": g(price - d1),
            "worth_range": f"凑单总价 ≥ {g(gap)} 元（过门槛即可），净成本与凑单金额无关",
            "best": f"精准凑 {g(gap)} 元最划算（资金占用与退货失败风险最小）",
            "note": "此口径下净收益不随凑单金额变化；仅个别平台支持，以比例分摊口径为准更稳妥",
        },
        "B_proportional": {
            "assumption": "优惠按比例分摊、退凑单品仅退其实付部分（主流默认口径）",
            "net_cost_at_gap": g(net_b_gap),
            "net_no_inflate": g(price - d1),
            "worth_range": f"凑单总价 ∈ [{g(gap)}, {g(round(f_max, 2))}) 元划算",
            "best": f"精准凑 {g(gap)} 元最划算（净成本随凑单金额上升变差）",
            "not_worth": f"凑单总价 ≥ {g(round(f_max, 2))} 元开始不划算（不如只用原券）",
        },
    }
    # 现实约束：实际能凑到的最小总额
    if fillers:
        best_f = None
        for combo in filler_subsets(fillers):
            s = sum(f["price"] for f in combo)
            if s >= gap and (best_f is None or s < best_f[0]):
                best_f = (s, [f["id"] for f in combo])
        if best_f:
            res["realistic_min_filler"] = {
                "total": g(best_f[0]), "items": best_f[1],
                "worth_in_A": True,
                "worth_in_B": best_f[0] < f_max,
                "waste": g(best_f[0] - gap),
            }
        else:
            reachable = sum(f["price"] for f in fillers)
            res["realistic_min_filler"] = {
                "total": None,
                "note": f"现有候选凑单品合计仅 {g(reachable)} 元，凑不到缺口 {g(gap)} 元，"
                        f"需另找价格 ≥ {g(gap)} 的可退货凑单品",
            }
    res["warnings"] = [
        "膨胀不可撤销（弹窗原文），确认膨胀前必须先算清本分析",
        "平台提示：膨胀后门槛提升可能导致部分商品价格变化，凑单前需重新核对商品价格",
        "退款口径默认按「比例分摊」计算；若平台支持凑单品全额退款且优惠保留则更划算，建议截图券规则确认",
    ]
    return res


def g(x):
    return int(x) if float(x).is_integer() else round(float(x), 2)


def filler_range_advice(price, coupons, blocked):
    """凑单区间建议（强制区间，禁止只报单点）。
    缺口金额在真实货架很难刚好凑到，必须给 [缺口, 建议上限] 区间 + 最优值 + 超界后果。
    - 满折券：数学上无上界（比例分摊下目标商品净成本恒为 rate×price，凑多不亏），
      但凑越大资金占用与退货风险越大 → 建议贴线凑缺口；
    - 满减券：净成本随凑单额单调上升（趋近原价）但永远不亏于不用券
      → 最优区间 [缺口, 缺口×1.1]，贴线 waste 最小。
    """
    advices = []
    for cid in sorted(coupons):
        c = coupons[cid]
        if cid in blocked:
            continue
        t = c.get("threshold")
        if t is None or price >= t:
            continue
        gap = round(t - price, 2)
        if c.get("type") == "percent":
            rate = c.get("rate")
            advices.append({
                "coupon_id": cid,
                "gap": g(gap),
                "range": f"凑 ≥ {g(gap)} 元都行（满折：凑多不亏，目标商品净成本恒为 {rate}×price）",
                "best": f"贴线凑 {g(gap)} 元最省心（资金占用与退货失败风险最小）",
                "upper_bound": None,
                "note": "满折券凑单无数学上界；凑越大不亏钱但占资金、退货风险大，没必要刻意凑大",
            })
        else:
            d = c.get("discount")
            net_at_gap = round(price * (1 - d / t), 2)
            advices.append({
                "coupon_id": cid,
                "gap": g(gap),
                "range": f"凑 [{g(gap)}, {g(round(gap * 1.1, 2))}] 元最划算（贴门槛 waste 最小）",
                "best": f"贴线凑 {g(gap)} 元最划算，净成本 {g(net_at_gap)}",
                "upper_bound": g(round(gap * 1.1, 2)),
                "note": "满减券：数学上凑多少都不亏于不用券（优惠仍按比例分摊到目标商品），"
                        "但凑越大等效折扣越差、越接近原价",
            })
    return advices or None


def solve(data):
    price = data["price"]
    category = data.get("category")
    coupons = {c["id"]: c for c in data["coupons"]}
    card = data.get("card")
    fillers = data.get("fillers", [])
    card_cost = card["cost"] if card else 0

    blocked = {cid for cid, c in coupons.items() if category_block(c, category)}
    category_excluded = [category_block(coupons[cid]) for cid in sorted(blocked)]

    # 膨胀券决策分析（不可撤销，必须在膨胀前算清）
    inflate_reports = [
        inflate_analysis(price, coupons[cid], fillers)
        for cid in sorted(coupons)
        if coupons[cid].get("inflate") and cid not in blocked
    ]

    card_options = [False, True] if card else [False]
    assumptions = [
        "凑单退货按「优惠比例分摊」口径：退凑单品仅退回其分摊后实付部分（主流平台规则）",
        "凑多了会稀释等效折扣（少赚）；若平台支持凑单品全额退款且优惠保留，净成本会更低（上界参考 net_cost_if_full_refund，需截图确认）",
        "退货运费、开卡费是否可退未计入，如涉及请人工补充",
    ]

    results, invalid = [], []
    for open_card in card_options:
        pool = [
            cid for cid, c in coupons.items()
            if cid not in blocked
            and (open_card or not (c.get("card_required") or (card and cid in card.get("grants", []))))
        ]
        for coupon_combo in _subsets(pool):
            for chosen_fillers in filler_subsets(fillers):
                filler_sum = sum(f["price"] for f in chosen_fillers)
                order_amount = price + filler_sum
                reasons, discount, waste, eff = apply_combo(
                    coupon_combo, coupons, order_amount)
                if reasons:
                    invalid.append({
                        "open_card": open_card,
                        "coupons": coupon_combo,
                        "fillers": [f["id"] for f in chosen_fillers],
                        "reasons": reasons,
                    })
                    continue
                pay = order_amount - discount
                # 默认口径：优惠按比例分摊，退凑单品只退其分摊后实付部分
                # 凑单品实付 = pay × filler_sum / order_amount → 净成本 = pay × price / order_amount
                net_return = round(
                    pay * price / order_amount + (card_cost if open_card else 0), 2)
                net_full_refund = round(
                    pay - filler_sum + (card_cost if open_card else 0), 2)
                net_keep = round(pay + (card_cost if open_card else 0), 2)
                results.append({
                    "open_card": open_card,
                    "coupons": coupon_combo,
                    "fillers": [f["id"] for f in chosen_fillers],
                    "order_amount": order_amount,
                    "discount": discount,
                    "pay": pay,
                    "card_cost": card_cost if open_card else 0,
                    "net_cost_if_filler_returned": net_return,
                    "net_cost_if_full_refund": net_full_refund,
                    "net_cost_if_filler_kept": net_keep,
                    "waste": g(waste),
                    "effective_rate": eff,
                })

    if not results:
        return {
            "best": None, "all_invalid": invalid,
            "category_excluded": category_excluded, "assumptions": assumptions,
            "inflate_analysis": inflate_reports or None,
            "filler_range_advice": filler_range_advice(price, coupons, blocked),
        }

    # 主结论：优先按「退货口径净成本」选最优；
    # 同净成本时取 waste 更小（凑得更精准）的方案
    best = min(results, key=lambda x: (
        x["net_cost_if_filler_returned"], x["waste"]))
    no_card = [r for r in results if not r["open_card"]]
    with_card = [r for r in results if r["open_card"]]
    key = lambda x: (x["net_cost_if_filler_returned"], x["waste"])
    best_no_card = min(no_card, key=key) if no_card else None
    best_with_card = min(with_card, key=key) if with_card else None

    # 开卡结论（单券回本口径，优先于整组合对比）
    verdict = None
    if card:
        grants = card.get("grants", [])
        single, notes = best_single_card_coupon(grants, coupons, blocked, price)
        verdict = {
            "verdict": card_verdict(card, single, card_cost, price),
            "single_best_coupon_value": g(single),
            "card_cost": g(card_cost),
            "notes": notes,
            "advice": "开卡前优先截图卡说明原文并请用户确认：①是否支持等比例退款 "
                      "②退款后已用券是否收回（若可退且券不收回，折扣型卡先买先退可白赚）",
        }
        if best_no_card and best_with_card:
            diff = (best_no_card["net_cost_if_filler_returned"]
                    - best_with_card["net_cost_if_filler_returned"])
            verdict["whole_plan_diff"] = g(diff)

    # 凑单说明（针对最优解，区分满折/满减）
    filler_note = _filler_note(best, price, coupons, fillers)

    return {
        "best": best,
        "comparison": {
            "no_card_best": best_no_card,
            "with_card_best": best_with_card,
            "card": verdict,
        },
        "filler_note": filler_note,
        "filler_range_advice": filler_range_advice(price, coupons, blocked),
        "inflate_analysis": inflate_reports or None,
        "category_excluded": category_excluded,
        "assumptions": assumptions,
        "all_valid": results,
        "all_invalid": invalid,
    }


def _filler_note(best, price, coupons, fillers):
    if not best:
        return None
    parts = []
    if best["coupons"]:
        has_percent = any(coupons[c].get("type") == "percent" for c in best["coupons"])
        has_flat = any(coupons[c].get("type") != "percent" for c in best["coupons"])
        if has_flat and best["waste"]:
            parts.append(
                f"含满减券：当前凑单超出门槛 {best['waste']} 元（超出越多等效折扣越差，"
                f"建议尽量凑到贴近门槛）")
        elif has_flat:
            parts.append("含满减券：当前下单金额刚好压线，无需再抠")
        if has_percent:
            parts.append("含满折券：折扣率与凑单金额无关，可放心随便凑")
        parts.append(f"等效优惠率 {best['effective_rate']:.1%}")
    if best["fillers"]:
        fids = set(best["fillers"])
        fsum = sum(f["price"] for f in fillers if f["id"] in fids)
        parts.append(
            f"已选凑单品 {best['fillers']}（{fsum} 元）；比例分摊退货口径净成本 "
            f"{best['net_cost_if_filler_returned']} 元"
            + (f"（若平台全额退款可低至 {best['net_cost_if_full_refund']} 元）"
               if best["net_cost_if_full_refund"] < best["net_cost_if_filler_returned"] else ""))
    elif not best["coupons"]:
        parts.append("未使用任何券；如券门槛略高于商品价，可考虑凑单")
    return "；".join(parts)


def _subsets(items):
    for r in range(len(items) + 1):
        for combo in itertools.combinations(items, r):
            yield list(combo)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", required=True, help="输入 JSON 文件路径")
    args = parser.parse_args()
    with open(args.input, "r", encoding="utf-8") as f:
        data = json.load(f)
    result = solve(data)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    sys.exit(0 if result["best"] else 1)


if __name__ == "__main__":
    main()
