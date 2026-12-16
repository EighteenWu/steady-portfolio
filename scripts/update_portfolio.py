#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Automated NAV tracker & rebalance monitor for the 100k steady portfolio.
Zero third-party dependencies (standard library only).
"""

import datetime
import json
import pathlib
import re
import time
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
PORTFOLIO_PATH = ROOT / "data" / "portfolio.json"
STATUS_PATH = ROOT / "data" / "status.json"
DOCS_DATA_PATH = ROOT / "docs" / "data.json"
README_PATH = ROOT / "README.md"

CN_TZ = datetime.timezone(datetime.timedelta(hours=8))


def _http_get_text(url: str, headers: dict[str, str], retries: int = 3, timeout: int = 20) -> str:
    last_exc: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8")
        except Exception as exc:
            last_exc = exc
            if attempt < retries:
                time.sleep(1.5 * attempt)
    raise RuntimeError(f"GET {url} failed after {retries} attempts: {last_exc}") from last_exc


def fetch_from_lsjz_api(code: str, page_size: int = 95) -> list[dict]:
    pages = (page_size + 19) // 20
    raw_list = []
    headers = {
        "Referer": "https://fundf10.eastmoney.com/",
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
        ),
    }
    for page_idx in range(1, pages + 1):
        url = (
            f"https://api.fund.eastmoney.com/f10/lsjz"
            f"?fundCode={code}&pageIndex={page_idx}&pageSize=20"
        )
        payload = json.loads(_http_get_text(url, headers=headers))
        chunk = (payload.get("Data") or {}).get("LSJZList") or []
        if not chunk:
            break
        raw_list.extend(chunk)
    rows = []
    for item in raw_list:
        dwjz_str = (item.get("DWJZ") or "").strip()
        fsrq = (item.get("FSRQ") or "").strip()
        if not dwjz_str or not fsrq:
            continue
        dwjz = float(dwjz_str)
        ljjz_str = (item.get("LJJZ") or "").strip()
        ljjz = float(ljjz_str) if ljjz_str else dwjz
        jzzzl_str = (item.get("JZZZL") or "").strip()
        daily_pct = float(jzzzl_str) if jzzzl_str else 0.0
        rows.append(
            {
                "date": fsrq,
                "dwjz": dwjz,
                "ljjz": ljjz,
                "daily_pct": daily_pct,
            }
        )
    rows.sort(key=lambda r: r["date"])
    return rows


def fetch_from_pingzhong_js(code: str, limit: int = 95) -> list[dict]:
    url = f"https://fund.eastmoney.com/pingzhongdata/{code}.js"
    js_text = _http_get_text(
        url,
        headers={"User-Agent": "Mozilla/5.0", "Referer": "https://fund.eastmoney.com/"},
    )

    m_net = re.search(r"Data_netWorthTrend\s*=\s*(\[.*?\]);", js_text, re.S)
    m_ac = re.search(r"Data_ACWorthTrend\s*=\s*(\[.*?\]);", js_text, re.S)
    if not m_net:
        raise RuntimeError(f"Cannot parse Data_netWorthTrend for {code}")

    net_list = json.loads(m_net.group(1))
    ac_map = {}
    if m_ac:
        for pair in json.loads(m_ac.group(1)):
            if isinstance(pair, list) and len(pair) >= 2 and pair[1] is not None:
                dt_str = datetime.datetime.fromtimestamp(
                    pair[0] / 1000.0, tz=CN_TZ
                ).strftime("%Y-%m-%d")
                ac_map[dt_str] = float(pair[1])

    rows = []
    for pt in net_list[-limit:]:
        dt_str = datetime.datetime.fromtimestamp(
            pt["x"] / 1000.0, tz=CN_TZ
        ).strftime("%Y-%m-%d")
        dwjz = float(pt["y"])
        ljjz = ac_map.get(dt_str, dwjz)
        daily_pct = float(pt.get("equityReturn") or 0.0)
        rows.append(
            {
                "date": dt_str,
                "dwjz": dwjz,
                "ljjz": ljjz,
                "daily_pct": daily_pct,
            }
        )
    rows.sort(key=lambda r: r["date"])
    return rows


def fetch_fund_history(code: str) -> list[dict]:
    lsjz_rows: list[dict] = []
    js_rows: list[dict] = []
    try:
        lsjz_rows = fetch_from_lsjz_api(code, page_size=95)
    except Exception as exc:
        print(f"[WARN] Primary lsjz API failed for {code}: {exc}")

    try:
        js_rows = fetch_from_pingzhong_js(code, limit=95)
    except Exception as exc:
        print(f"[WARN] Fallback pingzhong JS failed for {code}: {exc}")

    if not lsjz_rows and not js_rows:
        raise RuntimeError(f"No NAV rows fetched for {code} from either API")

    merged = {r["date"]: r for r in js_rows}
    merged.update({r["date"]: r for r in lsjz_rows})
    return [merged[d] for d in sorted(merged.keys())]


def calc_max_drawdown_pct(values: list[float]) -> float:
    peak = 0.0
    max_dd = 0.0
    for v in values:
        if v > peak:
            peak = v
        if peak > 0:
            dd = (v - peak) / peak * 100.0
            if dd < max_dd:
                max_dd = dd
    return round(max_dd, 3)


def build_90d_simulation(holdings: list[dict], histories: dict[str, list[dict]]) -> dict:
    all_dates = sorted(
        set.intersection(*(set(r["date"] for r in histories[h["code"]]) for h in holdings))
    )
    if len(all_dates) < 5:
        all_dates = sorted(set().union(*(set(r["date"] for r in histories[h["code"]]) for h in holdings)))
    dates = all_dates[-90:]

    indexed = {}
    for code, rows in histories.items():
        by_date = {}
        last_row = rows[0]
        row_Lookup = {r["date"]: r for r in rows}
        for d in dates:
            if d in row_Lookup:
                last_row = row_Lookup[d]
            by_date[d] = last_row
        indexed[code] = by_date

    total_p = sum(float(h["principal"]) for h in holdings)
    eq_code = next((h["code"] for h in holdings if h["category"] == "equity"), holdings[-1]["code"])
    bond_code = holdings[0]["code"]

    series = []
    for d in dates:
        port_val = 0.0
        for h in holdings:
            c = h["code"]
            p = float(h["principal"])
            r0 = indexed[c][dates[0]]
            rt = indexed[c][d]
            adj_nav = r0["dwjz"] + (rt["ljjz"] - r0["ljjz"])
            port_val += p * (adj_nav / r0["dwjz"])

        eq0, eqt = indexed[eq_code][dates[0]], indexed[eq_code][d]
        eq_val = total_p * ((eq0["dwjz"] + (eqt["ljjz"] - eq0["ljjz"])) / eq0["dwjz"])

        bd0, bdt = indexed[bond_code][dates[0]], indexed[bond_code][d]
        bd_val = total_p * ((bd0["dwjz"] + (bdt["ljjz"] - bd0["ljjz"])) / bd0["dwjz"])

        series.append(
            {
                "date": d,
                "portfolio_value": round(port_val, 2),
                "equity_only_value": round(eq_val, 2),
                "bond_only_value": round(bd_val, 2),
            }
        )

    port_vals = [s["portfolio_value"] for s in series]
    eq_vals = [s["equity_only_value"] for s in series]
    ret_90d = ((port_vals[-1] - total_p) / total_p * 100.0) if port_vals else 0.0
    return {
        "window_days": len(series),
        "start_date": dates[0] if dates else "",
        "end_date": dates[-1] if dates else "",
        "return_90d_pct": round(ret_90d, 2),
        "max_drawdown_90d_pct": calc_max_drawdown_pct(port_vals),
        "equity_only_max_drawdown_90d_pct": calc_max_drawdown_pct(eq_vals),
        "series": series,
    }


def fmt_signed_money(val: float) -> str:
    sign = "+" if val >= 0 else "-"
    return f"{sign}¥{abs(val):,.2f}"


def fmt_signed_pct(val: float) -> str:
    sign = "+" if val >= 0 else ""
    return f"{sign}{val:.2f}%"


def update_readme(status: dict) -> None:
    readme_text = README_PATH.read_text(encoding="utf-8")
    s = status["summary"]
    reb = status["rebalance_signal"]

    lines = [
        "<!-- PORTFOLIO_STATUS_START -->",
        f"> **最新净值基准日**：`{s['as_of_nav_date']}` ｜ **再平衡诊断**：**{reb['badge']}**  ",
        f"> {reb['advice']}",
        "",
        "### 📊 10 万元实盘总览",
        "",
        "| 初始投入本金 | 当前组合总资产 | 累计总盈亏（收益率） | 最新交易日盈亏 | 实时 固收 : 权益 | 建仓以来最大回撤 |",
        "| :---: | :---: | :---: | :---: | :---: | :---: |",
        (
            f"| `¥{s['total_principal']:,.2f}` "
            f"| **`¥{s['total_value']:,.2f}`** "
            f"| **`{fmt_signed_money(s['total_pnl'])}` (`{fmt_signed_pct(s['total_pnl_pct'])}`)** "
            f"| `{fmt_signed_money(s['daily_pnl'])}` (`{fmt_signed_pct(s['daily_pct'])}`) "
            f"| `{s['fixed_income_pct']:.2f}% : {s['equity_pct']:.2f}%` "
            f"| `{s['live_max_drawdown_pct']:.2f}%` |"
        ),
        "",
        "### 🧾 持仓明细账本",
        "",
        "| 基金代码 | 基金名称 | 角色定位 | 投入本金 | 最新净值(日期) | 当前持仓总值 | 当日盈亏 | 累计盈亏 | 实时占比(目标) |",
        "| :---: | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]

    for h in status["holdings"]:
        link = f"[{h['code']}](https://fund.eastmoney.com/{h['code']}.html)"
        lines.append(
            f"| **{link}** | {h['name']} | {h['role']} "
            f"| `¥{h['principal']:,.0f}` "
            f"| `{h['latest_dwjz']:.4f}` (`{h['nav_date'][5:]}`) "
            f"| **`¥{h['total_value']:,.2f}`** "
            f"| `{fmt_signed_money(h['daily_pnl'])}` (`{fmt_signed_pct(h['daily_pct'])}`) "
            f"| `{fmt_signed_money(h['pnl'])}` (`{fmt_signed_pct(h['pnl_pct'])}`) "
            f"| `{h['current_pct']:.2f}%` (`{h['target_pct']:.0f}%`) |"
        )

    lines.append("<!-- PORTFOLIO_STATUS_END -->")
    block = "\n".join(lines)

    pattern = re.compile(
        r"<!-- PORTFOLIO_STATUS_START -->.*?<!-- PORTFOLIO_STATUS_END -->", re.S
    )
    if pattern.search(readme_text):
        new_readme = pattern.sub(block, readme_text)
    else:
        new_readme = readme_text + "\n\n" + block + "\n"

    README_PATH.write_text(new_readme, encoding="utf-8", newline="\n")


def calc_holding_snapshot(h: dict, latest: dict, prev: dict | None) -> dict:
    """Compute dividend-adjusted position valuation and daily PnL for one holding."""
    principal = float(h["principal"])
    cost_dwjz = float(h["cost_dwjz"])
    cost_ljjz = float(h.get("cost_ljjz") or cost_dwjz)
    shares = (
        float(h["confirmed_shares"])
        if h.get("confirmed_shares")
        else (principal / cost_dwjz)
    )
    position_value = shares * latest["dwjz"]
    div_per_share = max(
        0.0, (latest["ljjz"] - cost_ljjz) - (latest["dwjz"] - cost_dwjz)
    )
    cash_dividend = shares * div_per_share
    total_value = position_value + cash_dividend
    pnl = total_value - principal
    pnl_pct = (pnl / principal * 100.0) if principal > 0 else 0.0
    daily_diff = (latest["ljjz"] - prev["ljjz"]) if prev is not None else 0.0
    daily_pnl = shares * daily_diff
    return {
        "principal": round(principal, 2),
        "cost_dwjz": cost_dwjz,
        "cost_ljjz": cost_ljjz,
        "shares": round(shares, 2),
        "position_value": round(position_value, 2),
        "cash_dividend": round(cash_dividend, 2),
        "total_value": round(total_value, 2),
        "pnl": round(pnl, 2),
        "pnl_pct": round(pnl_pct, 3),
        "daily_pnl": round(daily_pnl, 2),
    }


def main() -> None:
    portfolio = json.loads(PORTFOLIO_PATH.read_text(encoding="utf-8"))
    holdings_cfg = portfolio["holdings"]

    histories = {}
    for h in holdings_cfg:
        histories[h["code"]] = fetch_fund_history(h["code"])

    common_dates = sorted(
        set.intersection(*(set(r["date"] for r in histories[h["code"]]) for h in holdings_cfg))
    )
    align_date = None
    if common_dates:
        common_latest = common_dates[-1]
        max_extra_rows = max(
            sum(1 for r in histories[h["code"]] if r["date"] > common_latest)
            for h in holdings_cfg
        )
        if max_extra_rows <= 1:
            align_date = common_latest
            if max_extra_rows == 1:
                per_fund = ", ".join(
                    f"{h['code']}:{histories[h['code']][-1]['date']}" for h in holdings_cfg
                )
                print(
                    f"[WAIT] Partial NAV disclosure ({per_fund}); "
                    f"holding at aligned trading date {align_date} until all funds publish."
                )

    evaluated = []
    for h in holdings_cfg:
        code = h["code"]
        rows = (
            [r for r in histories[code] if r["date"] <= align_date]
            if align_date
            else histories[code]
        ) or histories[code]
        latest = rows[-1]
        prev = rows[-2] if len(rows) >= 2 else None
        snap = calc_holding_snapshot(h, latest, prev)

        evaluated.append(
            {
                "code": code,
                "name": h["name"],
                "category": h["category"],
                "role": h["role"],
                "principal": snap["principal"],
                "target_pct": float(h["target_pct"]),
                "cost_dwjz": snap["cost_dwjz"],
                "cost_ljjz": snap["cost_ljjz"],
                "confirmed_shares": h.get("confirmed_shares"),
                "shares": snap["shares"],
                "nav_date": latest["date"],
                "latest_dwjz": latest["dwjz"],
                "latest_ljjz": latest["ljjz"],
                "daily_pct": latest["daily_pct"],
                "daily_pnl": snap["daily_pnl"],
                "position_value": snap["position_value"],
                "accumulated_dividend": snap["cash_dividend"],
                "total_value": snap["total_value"],
                "pnl": snap["pnl"],
                "pnl_pct": snap["pnl_pct"],
                "lock_note": h.get("lock_note", ""),
            }
        )

    total_principal = sum(x["principal"] for x in evaluated)
    total_value = sum(x["total_value"] for x in evaluated)
    total_pnl = total_value - total_principal
    total_pnl_pct = (total_pnl / total_principal * 100.0) if total_principal > 0 else 0.0
    total_daily_pnl = sum(x["daily_pnl"] for x in evaluated)
    prev_total = total_value - total_daily_pnl
    total_daily_pct = (total_daily_pnl / prev_total * 100.0) if prev_total > 0 else 0.0

    for x in evaluated:
        x["current_pct"] = round(
            (x["total_value"] / total_value * 100.0) if total_value > 0 else x["target_pct"],
            2,
        )

    fixed_val = sum(x["total_value"] for x in evaluated if x["category"] == "fixed_income")
    equity_val = sum(x["total_value"] for x in evaluated if x["category"] == "equity")
    fixed_pct = (fixed_val / total_value * 100.0) if total_value > 0 else 88.0
    equity_pct = (equity_val / total_value * 100.0) if total_value > 0 else 12.0
    as_of_nav_date = max(x["nav_date"] for x in evaluated)

    reb_cfg = portfolio["rebalance"]
    target_eq = float(reb_cfg["target_equity_pct"])
    upper_eq = float(reb_cfg["equity_upper_trigger_pct"])
    lower_eq = float(reb_cfg["equity_lower_trigger_pct"])

    if equity_pct >= upper_eq:
        trim_amt = equity_val - (total_value * target_eq / 100.0)
        signal = {
            "level": "trim",
            "badge": "🟠 触发止盈再平衡",
            "advice": (
                f"红利低波仓位已升至 {equity_pct:.2f}%（达到 ≥{upper_eq:.0f}% 止盈线），"
                f"建议赎回约 ¥{trim_amt:,.0f} 转入 015822 同业存单锁定收益。"
            ),
        }
    elif equity_pct <= lower_eq:
        add_amt = (total_value * target_eq / 100.0) - equity_val
        signal = {
            "level": "add",
            "badge": "🔵 触发低位补仓",
            "advice": (
                f"红利低波回撤后占比降至 {equity_pct:.2f}%（触及 ≤{lower_eq:.0f}% 补仓线），"
                f"建议从 015822 同业存单抽出约 ¥{add_amt:,.0f} 低位补仓至 {target_eq:.0f}%。"
            ),
        }
    else:
        signal = {
            "level": "hold",
            "badge": "🟢 组合健康 · 安心持有",
            "advice": (
                f"当前固收 {fixed_pct:.2f}% : 权益 {equity_pct:.2f}%，"
                f"处于目标安全走廊（权益 {lower_eq:.0f}%～{upper_eq:.0f}%），无需任何操作。"
            ),
        }

    prev_live_history = []
    if STATUS_PATH.exists():
        try:
            prev_data = json.loads(STATUS_PATH.read_text(encoding="utf-8"))
            prev_live_history = prev_data.get("live_history") or []
        except Exception:
            prev_live_history = []

    hist_by_date = {
        item["date"]: item
        for item in prev_live_history
        if item.get("date") and item["date"] <= as_of_nav_date
    }
    live_start_date = min(
        h.get("base_nav_date") or portfolio["created_date"] for h in holdings_cfg
    )
    row_maps = {
        h["code"]: {r["date"]: r for r in histories[h["code"]]} for h in holdings_cfg
    }
    for d in common_dates:
        if live_start_date <= d <= as_of_nav_date:
            day_fixed = 0.0
            day_equity = 0.0
            for h in holdings_cfg:
                snap = calc_holding_snapshot(h, row_maps[h["code"]][d], None)
                if h["category"] == "fixed_income":
                    day_fixed += snap["total_value"]
                else:
                    day_equity += snap["total_value"]
            day_total = day_fixed + day_equity
            day_pnl = day_total - total_principal
            day_pnl_pct = (day_pnl / total_principal * 100.0) if total_principal > 0 else 0.0
            day_fixed_pct = (day_fixed / day_total * 100.0) if day_total > 0 else 88.0
            day_equity_pct = (day_equity / day_total * 100.0) if day_total > 0 else 12.0
            hist_by_date[d] = {
                "date": d,
                "total_value": round(day_total, 2),
                "pnl": round(day_pnl, 2),
                "pnl_pct": round(day_pnl_pct, 3),
                "fixed_income_pct": round(day_fixed_pct, 2),
                "equity_pct": round(day_equity_pct, 2),
            }

    hist_by_date[as_of_nav_date] = {
        "date": as_of_nav_date,
        "total_value": round(total_value, 2),
        "pnl": round(total_pnl, 2),
        "pnl_pct": round(total_pnl_pct, 3),
        "fixed_income_pct": round(fixed_pct, 2),
        "equity_pct": round(equity_pct, 2),
    }
    live_history = [hist_by_date[d] for d in sorted(hist_by_date.keys())]
    live_mdd = calc_max_drawdown_pct([pt["total_value"] for pt in live_history])

    backtest_90d = build_90d_simulation(holdings_cfg, histories)

    status = {
        "portfolio_name": portfolio["portfolio_name"],
        "strategy_tag": portfolio["strategy_tag"],
        "created_date": portfolio["created_date"],
        "review_date": portfolio["review_date"],
        "rebalance_config": reb_cfg,
        "summary": {
            "as_of_nav_date": as_of_nav_date,
            "total_principal": round(total_principal, 2),
            "total_value": round(total_value, 2),
            "total_pnl": round(total_pnl, 2),
            "total_pnl_pct": round(total_pnl_pct, 3),
            "daily_pnl": round(total_daily_pnl, 2),
            "daily_pct": round(total_daily_pct, 3),
            "fixed_income_value": round(fixed_val, 2),
            "equity_value": round(equity_val, 2),
            "fixed_income_pct": round(fixed_pct, 2),
            "equity_pct": round(equity_pct, 2),
            "live_max_drawdown_pct": live_mdd,
        },
        "rebalance_signal": signal,
        "holdings": evaluated,
        "live_history": live_history,
        "backtest_90d": backtest_90d,
    }

    STATUS_PATH.parent.mkdir(parents=True, exist_ok=True)
    DOCS_DATA_PATH.parent.mkdir(parents=True, exist_ok=True)
    json_bytes = (json.dumps(status, ensure_ascii=False, indent=2) + "\n")
    STATUS_PATH.write_text(json_bytes, encoding="utf-8", newline="\n")
    DOCS_DATA_PATH.write_text(json_bytes, encoding="utf-8", newline="\n")
    update_readme(status)
    print(
        f"[OK] Updated portfolio as of {as_of_nav_date}: "
        f"total=¥{total_value:,.2f} ({fmt_signed_pct(total_pnl_pct)})"
    )


if __name__ == "__main__":
    main()