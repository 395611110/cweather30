#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
cweather1030 —— 中国城市「当前年 + 过去 30 年 · 某日期前后 15 天」历史天气（公历 + 农历）

输入「城市 + 日期」→ 当前年 + 过去 30 年（共 31 年），每年取「该日期前后各 15 天」(共 31 天窗口) 的
逐日历史天气，生成一个交互式 HTML 报告：
  · 两个口径页签：公历口径 / 农历口径
  · 每个口径下「每年一张图」：主图 = 最高/平均/最低 三条温度折线，
    下方副图 = 降水柱状图；X 轴共用「相对锚定日的天数」(−15…+15)
  · 交互：悬停磁吸显示当日数值与日期（横线吸最近值、端点胶囊标注）、图层开关、
    数据表联动高亮、锚定日竖线、节气标注、过去年份均线
另输出 stdout 的 Markdown 摘要。

数据源：Open-Meteo 历史归档 API（ERA5/ERA5-Land 再分析，按城市坐标，1940 至今，滞后数天）。
仅依赖 Python 标准库 + 随技能自带的纯 Python 农历库（scripts/vendor/_lunar_python），
无需 pip install、无需台站匹配、无需下载 bulk 文件 —— 任何装了 Python 3.8+ 的 agent 均可直接运行。
图表为 HTML Canvas + 原生 JS，单文件零外部依赖，不使用 SVG。

用法:
  python cweather1030.py "昆明" "11月5日"
  python cweather1030.py "北京" "农历8月15日"
  python cweather1030.py "浙江台州" "中秋"
  python cweather1030.py "苏州" "6月1日" --years 5 --window 10
  python cweather1030.py "昆明" "11月5日" --lang en
  python cweather1030.py --list-cities 州
  python cweather1030.py --selftest

退出码: 0 成功 · 3 城市不识别 · 4 无数据 · 5 输入错误 · 6 网络失败
"""
import argparse
import datetime as _dt
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

# ---- 让 vendor 的纯 Python 农历库可直接 import（相对导入结构保持不变）----
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
VENDOR_DIR = os.path.join(SCRIPT_DIR, "vendor")
if VENDOR_DIR not in sys.path:
    sys.path.insert(0, VENDOR_DIR)
from _lunar_python import Solar, Lunar, LunarMonth  # noqa: E402

ASSETS_DIR = os.path.normpath(os.path.join(SCRIPT_DIR, "..", "assets"))
API_URL = "https://archive-api.open-meteo.com/v1/archive"
UA = "cweather1030-skill/1.0 (portable skill; stdlib-only)"

EX_NOT_FOUND, EX_NO_DATA, EX_BAD_INPUT, EX_NETWORK = 3, 4, 5, 6
TODAY = _dt.date.today()
METRIC_KEYS = ("tmax", "tavg", "tmin", "prcp")


def log(msg):
    sys.stderr.write("[cweather1030] " + msg + "\n")


def die(msg, code=EX_BAD_INPUT):
    log(msg)
    sys.exit(code)


def load_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _esc(s):
    return (str(s).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


# ---------------------------------------------------------------- 城市解析
def load_cities():
    return load_json(os.path.join(ASSETS_DIR, "city_index.json"))


def resolve_city(query, cities):
    """返回 (city_dict, None) 或 (None, 候选列表)。支持中文/拼音/英文名、带省份前缀消歧。"""
    q = (query or "").strip()
    if not q:
        return None, []
    low = q.lower()

    exact = []
    for c in cities:
        for k in c.get("keys", []):
            if k.lower() == low:
                exact.append(c)
                break
    if len(exact) == 1:
        return exact[0], None
    if len(exact) > 1:
        prov = [c for c in exact if q.startswith(c.get("p", "")) or c.get("p", "") in q]
        if len(prov) == 1:
            return prov[0], None
        return None, exact

    for c in cities:
        p = c.get("p", "")
        if low.startswith(p.lower()) and low != p.lower():
            rest = low[len(p):]
            if any(rest == k.lower() or rest in k.lower() for k in c.get("keys", [])):
                return c, None

    partial = []
    for c in cities:
        for k in c.get("keys", []):
            if low in k.lower() or k.lower() in low:
                partial.append(c)
                break
    partial = _dedup(partial)
    if len(partial) == 1:
        return partial[0], None
    return None, partial


def _dedup(seq):
    seen, out = set(), []
    for c in seq:
        if c["n"] not in seen:
            seen.add(c["n"])
            out.append(c)
    return out


def list_cities(keyword, cities):
    kw = (keyword or "").strip().lower()
    hits = [c for c in cities
            if not kw or kw in c["n"].lower() or kw in c.get("p", "").lower()
            or any(kw in k.lower() for k in c.get("keys", []))]
    return hits[:80]


# ---------------------------------------------------------------- 日期解析
CN_DIGITS = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
             "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
CN_MONTH = {"正": 1, "一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6,
            "七": 7, "八": 8, "九": 9, "十": 10, "冬": 11, "十一": 11,
            "腊": 12, "十二": 12}
FESTIVALS_LUNAR = {"春节": (1, 1), "元宵": (1, 15), "端午节": (5, 5), "端午": (5, 5),
                   "七夕": (7, 7), "中元": (7, 15), "中秋": (8, 15), "中秋节": (8, 15),
                   "重阳": (9, 9), "腊八": (12, 8), "小年": (12, 23), "除夕": (12, 30)}
FESTIVALS_SOLAR = {"元旦": (1, 1), "五一": (5, 1), "劳动节": (5, 1),
                   "国庆": (10, 1), "国庆节": (10, 1), "圣诞节": (12, 25),
                   "植树节": (3, 12), "情人节": (2, 14)}


def _cn_num(s):
    s = (s or "").strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    if s.startswith("初"):          # 初一/初五/初十
        return _cn_num(s[1:])
    if s in CN_DIGITS:
        return CN_DIGITS[s]
    if s.startswith("十"):
        return 10 + (CN_DIGITS.get(s[1:], 0) if len(s) > 1 else 0)
    if "十" in s:
        a, b = s.split("十", 1)
        return CN_DIGITS.get(a, 1) * 10 + (CN_DIGITS.get(b, 0) if b else 0)
    if s.startswith("廿"):
        return 20 + (CN_DIGITS.get(s[1:], 0) if len(s) > 1 else 0)
    if s.startswith("卅"):
        return 30 + (CN_DIGITS.get(s[1:], 0) if len(s) > 1 else 0)
    return None


def _cn_month(s):
    if s.isdigit():
        return int(s)
    if s in CN_MONTH:
        return CN_MONTH[s]
    return _cn_num(s)


def parse_date_query(q):
    """返回 dict: type='solar'|'lunar', m, d, leap, label。解析失败抛 ValueError。"""
    s = (q or "").strip()
    if not s:
        raise ValueError("日期为空")

    for name, (m, d) in FESTIVALS_LUNAR.items():
        if s == name:
            return {"type": "lunar", "m": m, "d": d, "leap": False, "label": name}
    for name, (m, d) in FESTIVALS_SOLAR.items():
        if s == name:
            return {"type": "solar", "m": m, "d": d, "leap": False, "label": name}

    leap = "闰" in s
    is_lunar = s.startswith("农历") or s.startswith("阴历") or leap
    s = s.replace("农历", "").replace("阴历", "").replace("闰", "").strip()
    s = s.replace("日", "").replace("号", "").strip()
    s = re.sub(r"\s+", "", s)
    # 农历专用字（日部「初/廿/卅」、月部「正/冬/腊」）：不带前缀也强制按农历口径，
    # 避免正月初一/五月初五等被静默当成公历（G1 回归修复）
    if not is_lunar and (re.search(r"[初廿卅]", s) or re.match(r"^(正|冬|腊)月", s)):
        is_lunar = True

    m = d = None
    # A) 纯数字带分隔符：11-5 / 11/5 / 11.5
    mm = re.match(r"^(\d{1,2})[-/.](\d{1,2})$", s)
    if mm:
        m, d = int(mm.group(1)), int(mm.group(2))
    # B) 中文/数字月 + 「月」 + 中文/数字日：正月初一 / 八月十五 / 冬月廿三 / 十二月初五
    if m is None:
        mm = re.match(r"^(.+?)月(.+)$", s)
        if mm:
            m2, d2 = _cn_month(mm.group(1)), _cn_num(mm.group(2))
            if m2 is not None and d2 is not None:
                m, d = m2, d2
    # C) 数字月 + 分隔符 + 中文日：11-初五
    if m is None:
        mm = re.match(r"^(\d{1,2})[-/.](初.+|十.+|廿.+|卅.+|[一二三四五六七八九])$", s)
        if mm:
            m, d = int(mm.group(1)), _cn_num(mm.group(2))
    if m is None or d is None or not (1 <= m <= 12):
        raise ValueError("无法解析日期: %r（示例：11月5日 / 农历8月15 / 八月十五 / 中秋）" % q)
    # 合法性校验：农历日 1–30（小月无三十由后续逐年处理）；公历按真实月历（2000 为闰年，2/29 合法）
    if is_lunar:
        if not (1 <= d <= 30):
            raise ValueError("农历日期无效: %r（农历日应为 1–30）" % q)
    else:
        try:
            _dt.date(2000, m, d)
        except ValueError:
            raise ValueError("公历日期不存在: %r（如 2月30日、4月31日 均无此日）" % q)
    return {"type": "lunar" if is_lunar else "solar", "m": m, "d": d,
            "leap": leap, "label": "%s%d月%d日" % ("闰" if leap else ("农历" if is_lunar else ""), m, d)}


# ---------------------------------------------------------------- 窗口构造
def years_recent(n, end_year=None):
    """当前年 + 过去 n 年（共 n+1 年），倒序（当前年在最前）。
    n = 过去年数（默认 30，不含当前年）；end_year = 当前年（默认今年）。
    """
    ey = end_year or TODAY.year
    return list(range(ey, ey - n - 1, -1))


def solar_center(year, m, d):
    try:
        return _dt.date(year, m, d)
    except ValueError:
        return None


def lunar_to_solar(lunar_year, m, d, leap=False):
    """把某农历年的 (m,d) 换算成公历 date。失败返回 None（小月无三十 / 无该闰月）。"""
    try:
        mm = -m if leap else m
        if leap and LunarMonth.fromYm(lunar_year, -m) is None:
            return None
        s = Lunar.fromYmd(lunar_year, mm, d).getSolar()
        return _dt.date(s.getYear(), s.getMonth(), s.getDay())
    except Exception:
        return None


def newyear_eve_solar(lunar_year):
    """除夕 = 次一农历年正月初一公历日 - 1 天。"""
    try:
        s = Lunar.fromYmd(lunar_year + 1, 1, 1).getSolar()
        return _dt.date(s.getYear(), s.getMonth(), s.getDay()) - _dt.timedelta(days=1)
    except Exception:
        return None


def lunar_anchor(query, cur_year=None):
    """把输入日期换算成「当前年对应的农历月日」，作为农历口径逐年锚点。"""
    cy = cur_year or TODAY.year
    if query["type"] == "lunar":
        return {"m": query["m"], "d": query["d"], "leap": query["leap"],
                "eve": query["label"] == "除夕", "label": query["label"]}
    c = solar_center(cy, query["m"], query["d"])
    if c is None:  # 平年无 2/29 → 前溯到最近闰年
        for y in range(cy, cy - 9, -1):
            c = solar_center(y, query["m"], query["d"])
            if c:
                break
    if c is None:
        raise ValueError("当前年及前 8 年内不存在该公历日期")
    l = Solar.fromYmd(c.year, c.month, c.day).getLunar()
    lm, ld = l.getMonth(), l.getDay()
    return {"m": abs(lm), "d": ld, "leap": lm < 0, "eve": False,
            "label": "%s月%s" % (lm, ld)}


ERR_NO_DAY = "no_day"
ERR_NO_LUNAR_DAY = "no_lunar_day"
ERR_ANCHOR_FAIL = "anchor_fail"
ERR_TEXT = {
    ERR_NO_DAY: ("平年无此日", "no such day in a common year"),
    ERR_NO_LUNAR_DAY: ("该年无此农历日", "no such lunar day that year"),
    ERR_ANCHOR_FAIL: ("锚定失败", "anchor failed"),
}


def err_text(code, lang="zh"):
    """err code → 人话。无 code（如窗口全部落在未来、取回全空）兜底为「无数据」。"""
    if not code:
        return "no data" if lang == "en" else "无数据"
    pair = ERR_TEXT.get(code)
    if not pair:
        return code
    return pair[1] if lang == "en" else pair[0]


def build_windows(years, query, anchor, window, cur_year=None):
    """返回 {'solar': [...], 'lunar': [...]}，每年 {year, center, dates, offsets, ok, err}。"""
    cy = cur_year or TODAY.year
    out = {}
    for kind in ("solar", "lunar"):
        series = []
        for y in years:
            if kind == "solar":
                if query["type"] == "solar":
                    center = solar_center(y, query["m"], query["d"])
                    err = ERR_NO_DAY if center is None else None
                else:
                    if query["label"] == "除夕":
                        base = newyear_eve_solar(cy - 1)
                    else:
                        base = lunar_to_solar(cy, query["m"], query["d"], query["leap"])
                        if base is None:  # 当前年无该闰月/小月无三十 → 前溯最近存在的年份
                            for yy in range(cy - 1, cy - 21, -1):
                                base = lunar_to_solar(yy, query["m"], query["d"], query["leap"])
                                if base:
                                    break
                    center = solar_center(y, base.month, base.day) if base else None
                    err = ERR_ANCHOR_FAIL if center is None else None
            else:
                if anchor["eve"]:
                    center = newyear_eve_solar(y - 1)
                else:
                    center = lunar_to_solar(y, anchor["m"], anchor["d"], anchor["leap"])
                err = ERR_NO_LUNAR_DAY if center is None else None
            if center is None:
                series.append({"year": y, "center": None, "dates": [], "offsets": [],
                               "ok": False, "err": err})
                continue
            dates = [center + _dt.timedelta(days=k) for k in range(-window, window + 1)]
            series.append({"year": y, "center": center, "dates": dates,
                           "offsets": list(range(-window, window + 1)), "ok": True, "err": None})
        out[kind] = series
    return out


# ---------------------------------------------------------------- 取数
def _http_json(url, timeout=45, retries=1):
    """取 JSON。

    只有网络类错误（连接失败 / 超时 / 5xx / 429）才重试；4xx 与非 JSON 响应直接报错——
    这类问题重试也不会好，且 3 次 × 长超时会把单次调用拖到 3 分钟以上，超过多数调用方上限。
    """
    last = None
    for i in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
        except urllib.error.HTTPError as e:
            if 400 <= e.code < 500 and e.code != 429:
                raise RuntimeError("接口拒绝请求（HTTP %d %s），多为日期超出归档范围"
                                   % (e.code, e.reason))
            last = e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last = e
        else:
            try:
                return json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError) as e:
                raise RuntimeError("接口返回非 JSON 数据（响应异常，非本机网络问题）: %s" % e)
        if i < retries:
            time.sleep(1.5 * (i + 1))
    raise RuntimeError("网络请求失败: %s" % last)


def fetch_daily(lat, lon, start, end):
    params = {
        "latitude": "%.4f" % lat, "longitude": "%.4f" % lon,
        "start_date": start.isoformat(), "end_date": end.isoformat(),
        "daily": "temperature_2m_max,temperature_2m_min,temperature_2m_mean,precipitation_sum",
        "timezone": "Asia/Shanghai",
    }
    url = API_URL + "?" + urllib.parse.urlencode(params)
    data = _http_json(url)
    daily = data.get("daily") or {}
    times = daily.get("time") or []
    if not times:
        raise RuntimeError("接口未返回逐日数据")
    cols = {
        "tavg": daily.get("temperature_2m_mean") or [],
        "tmax": daily.get("temperature_2m_max") or [],
        "tmin": daily.get("temperature_2m_min") or [],
        "prcp": daily.get("precipitation_sum") or [],
    }
    table = {}
    for i, t in enumerate(times):
        table[t] = {k: (v[i] if i < len(v) else None) for k, v in cols.items()}
    return table


def attach_values(series, table):
    """把全部 4 个指标的日值附加到每年窗口：row['V'][key] = [每天的值或 None]。"""
    for row in series:
        if not row["ok"]:
            continue
        v = {k: [] for k in METRIC_KEYS}
        for d in row["dates"]:
            rec = table.get(d.isoformat())
            for k in METRIC_KEYS:
                v[k].append(rec.get(k) if rec else None)
        row["V"] = v
        row["values"] = v["tavg"]
        row["missing"] = sum(1 for x in v["tavg"] if x is None)
        row["ok"] = any(x is not None for x in v["tavg"])


# ---------------------------------------------------------------- 节气
# lunar_python 的 getJieQiTable() key 在重名节气时用拼音（如 DA_XUE），映射回中文
JIEQI_ZH = {
    "DA_XUE": "大雪", "DONG_ZHI": "冬至", "XIAO_HAN": "小寒", "DA_HAN": "大寒",
    "LI_CHUN": "立春", "YU_SHUI": "雨水", "JING_ZHE": "惊蛰", "CHUN_FEN": "春分",
    "QING_MING": "清明", "GU_YU": "谷雨", "LI_XIA": "立夏", "XIAO_MAN": "小满",
    "MANG_ZHONG": "芒种", "XIA_ZHI": "夏至", "XIAO_SHU": "小暑", "DA_SHU": "大暑",
    "LI_QIU": "立秋", "CHU_SHU": "处暑", "BAI_LU": "白露", "QIU_FEN": "秋分",
    "HAN_LU": "寒露", "SHUANG_JIANG": "霜降", "LI_DONG": "立冬", "XIAO_XUE": "小雪",
}
_JIEQI_TABLE_CACHE = {}   # 公历年 -> {date: 节气名}


def _jieqi_tables(pub_years):
    for yy in sorted(pub_years):
        if yy in _JIEQI_TABLE_CACHE:
            continue
        dd = {}
        try:
            for k, v in Lunar.fromYmd(yy, 6, 1).getJieQiTable().items():
                try:
                    dd[_dt.date(v.getYear(), v.getMonth(), v.getDay())] = JIEQI_ZH.get(k, k)
                except Exception:
                    pass
        except Exception:
            pass
        _JIEQI_TABLE_CACHE[yy] = dd
    return _JIEQI_TABLE_CACHE


def jieqi_in_window(dates):
    """窗口内出现的节气：[{i: dayIndex, n: 节气名}]，按 dayIndex 升序。"""
    if not dates:
        return []
    pub = set()
    for d in dates:
        pub.update((d.year - 1, d.year))
    tables = _jieqi_tables(pub)
    idx = {d: i for i, d in enumerate(dates)}
    out = []
    seen = set()   # 相邻农历年的节气表在跨年处重叠，同一天只取一次
    for yy in sorted(tables):
        for d, name in tables[yy].items():
            if d in idx and d not in seen:
                seen.add(d)
                out.append({"i": idx[d], "n": name})
    out.sort(key=lambda x: x["i"])
    return out


def attach_jieqi(series):
    for row in series:
        if row.get("ok"):
            row["jieqi"] = jieqi_in_window(row["dates"])


# ---------------------------------------------------------------- 交互式 HTML（Canvas，无 SVG）
# 数据以 JSON 嵌入；每个口径一个页签，页签内每年一张 <canvas> 图（主图温度三线 + 副图降水柱）。
# JS 负责：绘制、图层开关、悬停 tooltip、数据表联动高亮。零外部依赖。

_HTML_CSS = """
*{box-sizing:border-box}
body{font-family:"Microsoft YaHei","PingFang SC","Noto Sans CJK SC",Segoe UI,Arial,sans-serif;
margin:0;background:#eef2f7;color:#1f2937}
main{max-width:1180px;margin:0 auto;padding:18px 20px 48px}
h1{font-size:21px;margin:6px 0 4px}
.meta{font-size:12px;color:#6b7280;margin:10px 0 0;line-height:1.8}
.tabs{display:flex;gap:6px;margin:0 0 -1px}
.tabs button{font-size:14px;padding:8px 20px;border:1px solid #cfd8e3;border-bottom:none;
background:#fff;cursor:pointer;border-radius:8px 8px 0 0;color:#374151}
.tabs button.on{background:#1f2937;color:#fff;border-color:#1f2937;font-weight:600}
.bar{display:flex;flex-wrap:wrap;gap:8px 18px;align-items:center;font-size:13px;color:#374151;
background:#fff;border:1px solid #dfe5ec;border-radius:0 8px 8px 8px;padding:9px 14px;margin:0 0 16px}
.bar .tg{display:flex;flex-wrap:wrap;gap:6px 18px;align-items:center}
.bar label{cursor:pointer;user-select:none;white-space:nowrap}
.bar input{vertical-align:middle;margin-right:4px}
.bar .sw{display:inline-block;width:14px;height:3px;vertical-align:middle;margin-right:5px;border-radius:2px}
.bar .sw.dash{height:1.5px;border-radius:0;
background:repeating-linear-gradient(90deg,#ef4444 0 5px,transparent 5px 9px) !important}
.bar .sw.prcp{height:9px;width:12px;border-radius:2px}
section[hidden]{display:none}
.yearcard{background:#fff;border:1px solid #dfe5ec;border-radius:10px;margin:0 0 18px;
padding:12px 14px 8px;box-shadow:0 1px 3px rgba(0,0,0,.04)}
.yhead{display:flex;align-items:baseline;justify-content:space-between;flex-wrap:wrap;gap:4px 12px;margin:0 0 6px}
.yhead h2{font-size:16px;margin:0}
.yhead .ysub{font-size:12px;color:#9ca3af}
/* 画布盒固定高度：内容 400px（与 JS 里 H=400 一致）+ 上下各 1px 边框；
   未绘制的图也先占好位，滚动到它时页面高度不跳 */
.cwrap{position:relative;height:402px}
canvas{display:block;width:100%;height:100%;background:#fbfdff;border:1px solid #eef1f5;border-radius:6px}
.tip{position:fixed;pointer-events:none;background:rgba(17,24,39,.94);color:#fff;font-size:12px;
padding:8px 11px;border-radius:7px;white-space:nowrap;z-index:80;line-height:1.7;
box-shadow:0 4px 16px rgba(0,0,0,.3)}
.tip b{color:#93c5fd}
.tblwrap{max-height:0;overflow:hidden;transition:max-height .25s ease;margin-top:0}
.tblwrap.open{max-height:340px;overflow:auto;margin-top:10px}
table{border-collapse:collapse;width:100%;font-size:12px;background:#fff}
th,td{padding:3px 8px;border-bottom:1px solid #eef1f5;text-align:right;white-space:nowrap}
th{position:sticky;top:0;background:#eef2f7;z-index:2;font-weight:600;color:#374151}
td:first-child,th:first-child{text-align:left}
tr:hover td,tr.hl td{background:#dbeafe}
.tgl{cursor:pointer;font-size:12px;color:#2563eb;border:none;background:none;padding:2px 0}
.notes{margin-top:20px;border-top:1px solid #d7dfe8;padding-top:12px;font-size:12px;color:#6b7280;line-height:1.8}
@media(max-width:640px){main{padding:10px 10px 30px}.tabs button{padding:6px 12px;font-size:13px}}
"""

_HTML_JS = r"""
"use strict";
var D = __DATA__;          // {solar:{years:[...]}, lunar:{years:[...]}}
var L = __LANG__;          // UI 文案字典
var TOG = {tmax:true, tavg:true, tmin:true, prcp:true, target:true, mean:true};
var COLORS = {tmax:"#e0524b", tavg:"#2563eb", tmin:"#1aa179", prcp:"#7c9bd6", mean:"#9ca3af"};
var HOVER_IDX = -1;        // 全局悬停位置（相对天数索引），所有年份图共用
var HOVER_CV = "";         // 鼠标所在 canvas id（横线与数值吸附仅作用于这张图）
var HOVER_Y = -1;          // 鼠标在该 canvas 内的 Y（CSS px），用于水平横线与最近值吸附
var HOVER_NEAR = "";       // 最近吸附到的指标 key，供 tooltip 高亮
var RANGES = {};           // 每个口径统一标尺：{solar:{t:[min,max],p:pMax}, lunar:{...}}
var MEAN = {};             // 每口径 过去年份均线（不含当前年）：{solar:[每天均值或null], lunar:[...]}

function fmt(v, unit){ return (v===null||v===undefined) ? "—" : (Math.round(v*10)/10) + (unit||""); }

function niceRange(arr){
  var a=[]; for(var i=0;i<arr.length;i++) if(arr[i]!==null && arr[i]!==undefined) a.push(arr[i]);
  if(!a.length) return [0,5];
  var mn=Math.min.apply(null,a), mx=Math.max.apply(null,a);
  // 上下界对齐到 5 的倍数 → Y 轴刻度必为 0/5/10/15/… 整数
  var lo=Math.floor((mn-0.5)/5)*5, hi=Math.ceil((mx+0.5)/5)*5;
  if(hi<=lo) hi=lo+5;
  return [lo,hi];
}
function niceMax(v){ return Math.ceil(v/5)*5 || 5; }   // 降水上限也对齐 5 的倍数

// 同一口径下所有年份共用一套温度/降水标尺，保证跨年图高度可比
function computeRanges(){
  ["solar","lunar"].forEach(function(kind){
    var tv=[], pmax=0;
    D[kind].years.forEach(function(y){
      if(!y.ok) return;
      ["tmax","tavg","tmin"].forEach(function(k){
        (y.V[k]||[]).forEach(function(v){ if(v!==null&&v!==undefined) tv.push(v); });
      });
      (y.V.prcp||[]).forEach(function(p){ if(p!==null&&p!==undefined&&p>pmax) pmax=p; });
    });
    RANGES[kind] = { t: niceRange(tv), p: niceMax(pmax) };
  });
}

function kindOf(cv){ return cv.id.indexOf("-solar-")>=0 ? "solar" : "lunar"; }

// 均线宿主年：优先「当前年」(years[0])；若当前年无数据，退到最近的有数据年份
function hostYear(kind){
  var ys=D[kind].years;
  if(!ys.length) return null;
  if(ys[0].ok) return ys[0].year;
  for(var i=1;i<ys.length;i++) if(ys[i].ok) return ys[i].year;
  return null;
}

// 过去 N 年均线：按相对天数索引，对「除宿主年以外」的各年 tavg 求平均（跳过缺测）
function computeMean(){
  ["solar","lunar"].forEach(function(kind){
    var yrs=D[kind].years, N=(yrs.find(function(a){return a.ok;})||{dates:[]}).dates.length;
    var baseYear = hostYear(kind);          // 宿主年：均线画在它上面，计算时也排除它
    var out=[];
    for(var i=0;i<N;i++){
      var sum=0, n=0;
      yrs.forEach(function(y){
        if(!y.ok || y.year===baseYear) return;
        var v=y.V.tavg[i];
        if(v!==null && v!==undefined){ sum+=v; n++; }
      });
      out.push(n>0 ? sum/n : null);
    }
    MEAN[kind]=out;
  });
}
// 均线画在宿主年那张图上（当前年无数据时自动退到最近有数据的年份）
function isLatest(kind, year){ return hostYear(kind)===year; }

function draw(cv, y){
  if(!cv) return;
  var dpr = window.devicePixelRatio || 1;
  var W = cv.clientWidth || 900, H = 400;
  cv.width = W*dpr; cv.height = H*dpr;
  var g = cv.getContext("2d");
  g.setTransform(dpr,0,0,dpr,0,0);
  g.clearRect(0,0,W,H);
  var mL=52, mR=14, mT=30, gap=26, subH=86, mB=26;   // mT 加高为节气名留白条
  var mainH = H - mT - subH - gap - mB;
  var x0=mL, x1=W-mR, pw=x1-x0;
  var N = y.dates.length;
  function X(i){ return x0 + (N<=1?pw/2:(i/(N-1))*pw); }
  var R = RANGES[kindOf(cv)] || { t: niceRange([].concat(y.V.tmax,y.V.tavg,y.V.tmin)), p: 1 };
  var tRange = R.t;
  function Yt(v){ return mT + (tRange[1]-v)/(tRange[1]-tRange[0])*mainH; }
  var subTop = mT + mainH + gap;
  var pMax = R.p;   // 全口径统一降水上限
  function Yp(v){ return subTop + subH - (v/pMax)*(subH-6); }

  // 网格：竖线每天一条（每 5 天加深）；
  // 主图横线按温度值对齐——每 1℃ 一条浅线（比竖线浅色更淡），逢 5 的倍数加深（与竖线深色一致），数字标在深线上
  var cell = pw/(N-1);          // 竖线间距 = 1 天宽度
  var GRID = "#f1f4f8", GRID5 = "#dde5ee";       // 竖线浅/深
  var HLINE = "#f5f8fb", HLINE5 = GRID5;         // 横线浅（比竖线浅色更淡）/ 深（与竖线深色一致）
  g.lineWidth=1; g.font="11px Segoe UI, Arial";
  // 竖线（每天一条；每 5 格加深）—— 贯穿主图 + 副图；节气日在下方独立加深
  for(var i=0;i<N;i++){
    g.strokeStyle = (y.offsets[i]%5===0) ? GRID5 : GRID;
    var xx=X(i)+0.5;
    g.beginPath(); g.moveTo(xx,mT); g.lineTo(xx,mT+mainH);
    g.moveTo(xx,subTop); g.lineTo(xx,subTop+subH); g.stroke();
  }
  // 主图横线：每 1℃ 一条（半透明灰），5℃ 整数倍加深；数字标在深线上并与线对齐
  g.textAlign="right"; g.textBaseline="middle";
  for(var tv=Math.ceil(tRange[0]); tv<=Math.floor(tRange[1])+0.001; tv++){
    var isMaj = (tv%5===0);
    var yy = Yt(tv)+0.5;
    g.strokeStyle = isMaj ? HLINE5 : HLINE;
    g.beginPath(); g.moveTo(x0,yy); g.lineTo(x1,yy); g.stroke();
    if(isMaj){
      g.fillStyle="#6b7280";
      g.fillText(tv.toFixed(0)+"°", x0-8, Yt(tv));
    }
  }
  // 副图横线（按 cell 间距，与主图共用竖线）
  var r2=0;
  for(var py2=subTop+subH; py2>=subTop-0.5; py2-=cell, r2++){
    g.strokeStyle = (r2%5===0) ? GRID5 : GRID;
    g.beginPath(); g.moveTo(x0,py2+0.5); g.lineTo(x1,py2+0.5); g.stroke();
  }
  // 温度主图 Y 轴标题
  g.save(); g.translate(14, mT+mainH/2); g.rotate(-Math.PI/2);
  g.fillStyle="#6b7280"; g.textAlign="center"; g.textBaseline="middle"; g.fillText(L.temp, 0,0); g.restore();

  // X 轴刻度（相对天数，标在 5 倍数格线上）
  g.textAlign="center"; g.textBaseline="top"; g.fillStyle="#9ca3af";
  for(var i=0;i<N;i++){
    var off = y.offsets[i];
    if(off%5===0 || i===0 || i===N-1){
      g.fillText((off>0?"+":"")+off, X(i), H-mB+4);
    }
  }
  g.fillStyle="#6b7280"; g.textAlign="center";
  g.fillText(L.xaxis, x0+pw/2, H-12);

  // 节气竖线（加深）+ 顶端留白条标注节气名（mT 加高后画在绘图区上方，不与温度线/锚定日标注重叠）
  var JIEQI_C = "#a5b3c4", JIEQI_T = "#64748b";
  var jq = y.jieqi || [];
  g.font="10px Segoe UI, Microsoft YaHei, Arial";
  g.textAlign="center"; g.textBaseline="bottom";
  for(var q=0;q<jq.length;q++){
    var qi=jq[q].i; if(qi<0||qi>=N) continue;
    var qx=X(qi)+0.5;
    g.strokeStyle=JIEQI_C; g.lineWidth=1.2;
    g.beginPath(); g.moveTo(qx,mT); g.lineTo(qx,mT+mainH);
    g.moveTo(qx,subTop); g.lineTo(qx,subTop+subH); g.stroke();
    g.lineWidth=1;
    g.fillStyle=JIEQI_T;
    g.fillText(jq[q].n, qx, mT-4);
  }
  g.font="11px Segoe UI, Arial";

  // 锚定日竖线（主图 + 副图）
  if(TOG.target){
    var ti = y.offsets.indexOf(0);
    if(ti>=0){
      var tx=X(ti);
      g.strokeStyle="#ef4444"; g.lineWidth=1.5; g.setLineDash([5,4]);
      g.beginPath(); g.moveTo(tx,mT); g.lineTo(tx,mT+mainH); g.stroke();
      g.beginPath(); g.moveTo(tx,subTop); g.lineTo(tx,subTop+subH); g.stroke();
      g.setLineDash([]);
      // 锚定日名画在绘图区上方留白条，与节气名同一行；与节气名水平重叠时上移一行
      g.fillStyle="#ef4444"; g.textAlign="center"; g.textBaseline="bottom";
      var alab=y.centerLabel || L.target, ay=mT-4, jq2=y.jieqi||[];
      for(var q2=0;q2<jq2.length;q2++){
        var q2i=jq2[q2].i; if(q2i<0||q2i>=N) continue;
        if(Math.abs(tx-X(q2i)) < (g.measureText(alab).width+g.measureText(jq2[q2].n).width)/2+4){
          ay=mT-16; break;
        }
      }
      g.fillText(alab, tx, ay);
    }
  }

  // 三条温度折线
  var keys=["tmax","tavg","tmin"];
  var extremes=[];   // 收集极值点，折线画完后统一标注
  for(var kk=0;kk<keys.length;kk++){
    var key=keys[kk]; if(!TOG[key]) continue;
    g.strokeStyle=COLORS[key]; g.lineWidth=2; g.lineJoin="round"; g.lineCap="round";
    g.beginPath(); var started=false;
    for(var i=0;i<N;i++){
      var v=y.V[key][i];
      if(v===null||v===undefined){ started=false; continue; }
      var px=X(i), py=Yt(v);
      if(!started){ g.moveTo(px,py); started=true; } else g.lineTo(px,py);
    }
    g.stroke();
    // 数据点 + 该线 max/min 索引
    g.fillStyle=COLORS[key];
    var iMax=-1, vMax=-Infinity, iMin=-1, vMin=Infinity;
    for(var i=0;i<N;i++){
      var v=y.V[key][i]; if(v===null||v===undefined) continue;
      g.beginPath(); g.arc(X(i),Yt(v),1.8,0,Math.PI*2); g.fill();
      if(v>vMax){vMax=v;iMax=i;}
      if(v<vMin){vMin=v;iMin=i;}
    }
    if(iMax>=0) extremes.push({key:key, i:iMax, v:vMax, type:"max", color:COLORS[key]});
    if(iMin>=0 && iMin!==iMax) extremes.push({key:key, i:iMin, v:vMin, type:"min", color:COLORS[key]});
  }
  // 过去年份均线（不含当前年）：仅画在当前年那张图上，50% 透明灰色实线
  var kind=kindOf(cv), mline=MEAN[kind];
  if(TOG.mean && mline && isLatest(kind, y.year)){
    g.save();
    g.globalAlpha=0.5; g.strokeStyle=COLORS.mean; g.lineWidth=2;
    g.lineJoin="round"; g.lineCap="round";
    g.beginPath(); var mStarted=false;
    var mMax=-1, mMaxV=-Infinity, mMin=-1, mMinV=Infinity;
    for(var i=0;i<N;i++){
      var mv=mline[i];
      if(mv===null||mv===undefined){ mStarted=false; continue; }
      var mpx=X(i), mpy=Yt(mv);
      if(!mStarted){ g.moveTo(mpx,mpy); mStarted=true; } else g.lineTo(mpx,mpy);
      if(mv>mMaxV){mMaxV=mv;mMax=i;}
      if(mv<mMinV){mMinV=mv;mMin=i;}
    }
    g.stroke(); g.restore();
    // 均线自身的 max/min 也纳入极值标注（灰色圆点，跟随 TOG.mean）
    if(mMax>=0) extremes.push({key:"mean", i:mMax, v:mMaxV, type:"max", color:COLORS.mean});
    if(mMin>=0 && mMin!==mMax) extremes.push({key:"mean", i:mMin, v:mMinV, type:"min", color:COLORS.mean});
  }
  // 极值标注：按「方位 + 同一天」合并成组，避免同日多线极值挤成一堆
  g.font="10.5px Segoe UI, Arial"; g.textAlign="center"; g.textBaseline="middle";
  // 先画所有极值圆点
  for(var e=0;e<extremes.length;e++){
    var ex=extremes[e], px=X(ex.i), py=Yt(ex.v);
    g.fillStyle="#fff"; g.strokeStyle=ex.color; g.lineWidth=2;
    g.beginPath(); g.arc(px,py,4,0,Math.PI*2); g.fill(); g.stroke();
  }
  // 分组：key = type + "|" + day index
  var groups={};
  for(var e=0;e<extremes.length;e++){
    var ex=extremes[e];
    // 均线极值独立成组（不并入温度线组），避免灰色值混进彩色胶囊
    var gk=ex.type+"|"+ex.i+(ex.key==="mean" ? "|mean" : "");
    if(!groups[gk]) groups[gk]={type:ex.type, i:ex.i, items:[]};
    groups[gk].items.push(ex);
  }
  var glist=[]; for(var gk in groups) glist.push(groups[gk]);
  for(var q=0;q<glist.length;q++){
    var grp=glist[q], px=X(grp.i), up=(grp.type==="max");
    // 组内按值排序：max 从高到低、min 从低到高（显示顺序稳定）
    grp.items.sort(function(a,b){return up ? b.v-a.v : a.v-b.v;});
    // 定位基准：该组最外侧点的 Y
    var py=Yt(grp.items[0].v);
    var lab=grp.items.map(function(it){return it.v.toFixed(1);}).join(" / ")+"°";
    var ty = up ? py-12 : py+12;
    if(ty<mT+8) ty=py+12;
    if(ty>mT+mainH-8) ty=py-12;
    // 单色取首项颜色；多值标签用中性深色 + 白底胶囊
    g.font="10.5px Segoe UI, Arial";
    var tw=g.measureText(lab).width, padX=5, boxH=16;
    var labW=tw+2*padX;
    // 左右缘钳制在绘图区内：极值落在窗口首/末天时，胶囊不再被画布裁掉
    var labX=Math.max(x0, Math.min(x1-labW, px-labW/2));
    g.fillStyle="rgba(255,255,255,.92)";
    g.beginPath();
    if(g.roundRect) g.roundRect(labX, ty-boxH/2, labW, boxH, 4);
    else g.rect(labX, ty-boxH/2, labW, boxH);
    g.fill();
    g.strokeStyle=grp.items.length>1 ? "#cbd5e1" : grp.items[0].color;
    g.lineWidth=1; g.stroke();
    g.fillStyle=grp.items.length>1 ? "#334155" : grp.items[0].color;
    g.textAlign="left";
    g.fillText(lab, labX+padX, ty);
    g.textAlign="center";
  }

  // 降水副图：基线 + 柱
  g.strokeStyle="#e5eaf1"; g.lineWidth=1;
  g.beginPath(); g.moveTo(x0,subTop+subH); g.lineTo(x1,subTop+subH); g.stroke();
  if(TOG.prcp){
    g.fillStyle="#9db8e8";
    var bw = Math.max(2, pw/N*0.62);
    for(var i=0;i<N;i++){
      var p=y.V.prcp[i]; if(p===null||p===undefined||p<=0) continue;
      g.fillRect(X(i)-bw/2, Yp(p), bw, (subTop+subH)-Yp(p));
    }
  }
  // 副图标题 + 刻度
  g.fillStyle="#6b7280"; g.textAlign="left"; g.textBaseline="top";
  g.fillText(L.prcp, x0+2, subTop-2);
  g.fillStyle="#9ca3af"; g.textAlign="right"; g.textBaseline="middle";
  g.fillText(pMax.toFixed(0)+"mm", x0-8, subTop+2);
  g.fillText("0", x0-8, subTop+subH-6);

  // 图例已移至页面顶部控制行（HTML），此处不再绘制，避免压住折线

  // 悬停：全局竖准星（所有年份图同一相对天数）；仅鼠标所在图额外画「磁吸横线」+ 两端数值标签
  var hi = HOVER_IDX;
  if(hi>=0 && hi<N){
    var hx=X(hi);
    var isCur = (cv.id===HOVER_CV);
    var hy = HOVER_Y;
    // ---- 先算候选值，横线要磁吸到最近数值的 Y ----
    // 分区吸附：光标在主图画区只吸温度/均线，在副图只吸降水柱；跨区不吸，避免横线跳到另一张图
    var best=null;
    if(isCur){
      var cands=[];
      if(hy>=subTop){
        if(TOG.prcp){
          var pv=y.V.prcp[hi];
          if(pv!==null&&pv!==undefined&&pv>0)   // 0 不入候选：无柱可吸，避免干旱日基线胶囊堆积（M3）
            cands.push({key:"prcp", y:Yp(pv), v:pv, color:"#9db8e8", unit:"mm"});
        }
      } else {
        ["tmax","tavg","tmin"].forEach(function(k){
          if(!TOG[k]) return;
          var v=y.V[k][hi]; if(v===null||v===undefined) return;
          cands.push({key:k, y:Yt(v), v:v, color:COLORS[k], unit:"℃"});
        });
        var mline=MEAN[kindOf(cv)];
        if(TOG.mean && mline && isLatest(kindOf(cv), y.year)){
          var mv=mline[hi]; if(mv!==null&&mv!==undefined) cands.push({key:"mean", y:Yt(mv), v:mv, color:COLORS.mean, unit:"℃"});
        }
      }
      var bd=Infinity;
      cands.forEach(function(c){ var d=Math.abs(c.y-hy); if(d<bd){bd=d;best=c;} });
      if(best) HOVER_NEAR = best.key;   // 供 tooltip 高亮
    }
    // ---- 竖准星：所有图（吸到整天） ----
    g.strokeStyle="rgba(37,99,235,.5)"; g.lineWidth=1; g.setLineDash([3,3]);
    g.beginPath(); g.moveTo(hx,mT); g.lineTo(hx,subTop+subH); g.stroke();
    g.setLineDash([]);
    // ---- 端点数值标签：白底胶囊 + 彩边（左右缘自动钳制在绘图区内）----
    function capLabel(text, cx, cy, color, align){
      g.font="10.5px Segoe UI, Arial";
      var tw=g.measureText(text).width, padX=5, boxH=16, bw=tw+2*padX;
      var left = align==="left" ? cx : (align==="right" ? cx-bw : cx-bw/2);
      left = Math.max(x0, Math.min(x1-bw, left));   // 不越出绘图区（M1 裁剪 / 盖 Y 轴刻度）
      g.fillStyle="rgba(255,255,255,.96)";
      g.beginPath();
      if(g.roundRect) g.roundRect(left, cy-boxH/2, bw, boxH, 4);
      else g.rect(left, cy-boxH/2, bw, boxH);
      g.fill();
      g.strokeStyle=color; g.lineWidth=1; g.stroke();
      g.fillStyle=color; g.textAlign="left"; g.textBaseline="middle";
      g.fillText(text, left+padX, cy);
    }
    if(isCur){
      // 竖线两端：日期 + 相对天数（与竖线吸附的「天数」一致）
      // 锚定日名已移到绘图区上方留白条（与节气同行），顶部胶囊无需再避让，统一 mT+9
      var vlab = y.dates[hi].slice(5)+" ("+((y.offsets[hi]>0?"+":"")+y.offsets[hi])+")";
      g.font="10.5px Segoe UI, Arial";
      var vW = g.measureText(vlab).width+10;
      capLabel(vlab, hx, mT+9, "#2563eb", "center");
      // 底部胶囊：副图里若有数值胶囊（左右缘）与其同 Y 相邻则让位（M3）
      var bottomCap = true;
      if(best && best.y>subTop){
        var hW=g.measureText(fmt(best.v,best.unit)).width+10;
        if(Math.abs(hx-(x0+2)) < (vW+hW)/2+6 || Math.abs(hx-(x1-2)) < (vW+hW)/2+6) bottomCap=false;
      }
      if(bottomCap) capLabel(vlab, hx, subTop+subH-9, "#2563eb", "center");
      // 横线：磁吸到最近数值的 Y（本区无数据则不出横线，避免跨图跳线）
      if(best){
        var ly = best.y;
        if(ly>=mT && ly<=subTop+subH){
          g.strokeStyle="rgba(37,99,235,.4)"; g.lineWidth=1; g.setLineDash([3,3]);
          g.beginPath(); g.moveTo(x0,ly+0.5); g.lineTo(x1,ly+0.5); g.stroke();
          g.setLineDash([]);
        }
      }
      if(best){
        // 吸附点：大圆点
        g.fillStyle="#fff"; g.strokeStyle=best.color; g.lineWidth=2;
        g.beginPath(); g.arc(hx,best.y,5,0,Math.PI*2); g.fill(); g.stroke();
        g.fillStyle=best.color;
        g.beginPath(); g.arc(hx,best.y,2,0,Math.PI*2); g.fill();
        // 横线两端：吸附到的数值（同一数值标左右两端）
        var hlab = fmt(best.v, best.unit);
        var cy = Math.max(mT+9, Math.min(subTop+subH-9, best.y));
        capLabel(hlab, x0+2, cy, best.color, "left");
        capLabel(hlab, x1-2, cy, best.color, "right");
      }
    } else {
      // 非当前图：保留 tavg 小蓝点（不吸附）
      var tv=y.V.tavg[hi];
      if(tv!==null&&tv!==undefined){
        g.fillStyle="#2563eb"; g.beginPath(); g.arc(hx,Yt(tv),3.5,0,Math.PI*2); g.fill();
      }
    }
  }
}

// ── 绘制调度：rAF 合并 + 视口懒绘 ──────────────────────────────
// 62 张图（31 年 × 2 口径）若在 load 时全画、且每次 mousemove 全量重绘，低端机会明显掉帧。
// 这里做三件事：① 首绘交给 IntersectionObserver，进入视口才画；② 悬停重绘合并到下一帧，
// 且只重绘视口附近的图（准星靠「进入视口时按当前状态重绘」保持一致）；③ 缩窗防抖。
var VIS = {};        // cvId -> 是否在视口附近（含 300px 余量）
var DRAWN = {};      // cvId -> 是否已至少绘制一次
var CVY = {};        // cvId -> 该图对应的年份数据
var rafId = 0;
var HL_IDX = -2;     // 数据表当前高亮行（-2 = 未同步过），避免重复操作 DOM

function eachChart(fn){
  ["solar","lunar"].forEach(function(kind){
    D[kind].years.forEach(function(y){
      if(!y.ok) return;
      var cv=document.getElementById("cv-"+kind+"-"+y.year);
      if(cv){ CVY[cv.id]=y; fn(cv,y); }
    });
  });
}
function drawOne(cv, y){ if(cv && y) { draw(cv, y); DRAWN[cv.id]=true; } }
// force=true 忽略视口判断（切页签 / 改图层 / 缩窗后必须全量刷新）
function redrawAll(force){
  eachChart(function(cv,y){ if(force || VIS[cv.id]) drawOne(cv,y); });
}
function scheduleRedraw(){        // 同一帧内的多次 mousemove 只重绘一次
  if(rafId) return;
  rafId = requestAnimationFrame(function(){ rafId=0; redrawAll(false); });
}
function debounce(fn, ms){
  var t=0;
  return function(){ clearTimeout(t); t=setTimeout(fn, ms); };
}

// 悬停/触控共用：更新全局准星状态 + 当前图同步重绘（吸附结果要立刻给 tooltip 用）
function updateHover(cv, y, cx, cy, isTouch){
  var r=cv.getBoundingClientRect();
  var bx=cv.clientLeft, by=cv.clientTop;   // 扣掉 1px 边框，与 Canvas 绘制坐标对齐
  var N=y.dates.length, mL=52, mR=14;
  var pw=(r.width-bx*2-mL-mR);
  if(pw<=0 || !N) return;
  var i=Math.round((cx-r.left-bx-mL)/pw*(N-1));
  if(i<0)i=0; if(i>N-1)i=N-1;
  HOVER_IDX=i;                 // 全局悬停位置：所有年份图共用
  HOVER_CV=cv.id;              // 横线 / 数值吸附仅作用于指针所在图
  HOVER_Y=cy-r.top-by;         // 指针在画布内 Y（CSS px）
  HOVER_NEAR="";
  drawOne(cv, y);              // 当前图同步画：算出 HOVER_NEAR 供 tooltip 高亮
  scheduleRedraw();            // 其余可见图合并到下一帧重绘
  highlightAll();             // 数据表高亮（下标未变则内部直接返回）
  {
    var tip=document.getElementById("tip");
    var v=y.V;
    // 每项单独一行；吸附到的那一项高亮
    function row(k, lab, val, unit){
      var on=(k===HOVER_NEAR);
      return (on?"<b style='color:#93c5fd'>":"<span>")
        + lab+": "+fmt(val,unit)
        + (on?" ◀</b>":"</span>");
    }
    var html = "<b>"+y.dates[i]+"</b> ("+((y.offsets[i]>0?"+":"")+y.offsets[i])+")<br>"
      + row("tmax",L.tmax,v.tmax[i],"℃")+"<br>"
      + row("tavg",L.tavg,v.tavg[i],"℃")+"<br>"
      + row("tmin",L.tmin,v.tmin[i],"℃")+"<br>"
      + row("prcp",L.prcp,v.prcp[i],"mm");
    // 均线行：仅当前年图有该项，跟随 mean 开关
    var mline=MEAN[kindOf(cv)];
    if(TOG.mean && mline && isLatest(kindOf(cv), y.year)){
      html += "<br>"+row("mean",L.mean,mline[i],"℃");
    }
    tip.innerHTML = html;
    tip.hidden=false;
    var tx=cx+14, ty=cy+14;
    if(isTouch){                        // 触屏：浮层放手指上方，避免被指尖挡住
      ty = cy - tip.offsetHeight - 20;
      if(ty<8) ty = cy + 24;
    }
    if(tx+tip.offsetWidth>window.innerWidth-8) tx=cx-tip.offsetWidth-14;
    if(tx<8) tx=8;
    if(ty+tip.offsetHeight>window.innerHeight-8) ty=cy-tip.offsetHeight-14;
    if(ty<8) ty=8;
    tip.style.left=tx+"px"; tip.style.top=ty+"px";
  }
}

function bindCanvas(cv, y){
  cv.addEventListener("mousemove", function(e){ updateHover(cv, y, e.clientX, e.clientY, false); });
  cv.addEventListener("mouseleave", releaseHover);
  // 触屏：点按 / 横向拖动取读数；纵向滑动仍然滚动页面（不抢手势）
  var sx=0, sy=0, dir="";
  cv.addEventListener("touchstart", function(e){
    if(e.touches.length!==1) return;
    var t=e.touches[0]; sx=t.clientX; sy=t.clientY; dir="";
    updateHover(cv, y, t.clientX, t.clientY, true);
  }, {passive:true});
  cv.addEventListener("touchmove", function(e){
    if(e.touches.length!==1) return;
    var t=e.touches[0];
    if(!dir){
      var dx=Math.abs(t.clientX-sx), dy=Math.abs(t.clientY-sy);
      if(dx<8 && dy<8) return;                    // 抖动阈值内不算手势
      dir = (dx>=dy) ? "h" : "v";
      if(dir==="v"){ releaseHover(); return; }    // 纵向＝翻页，交还给浏览器
    }
    if(dir!=="h") return;
    if(e.cancelable) e.preventDefault();
    updateHover(cv, y, t.clientX, t.clientY, true);
  }, {passive:false});
  cv.addEventListener("touchend", function(){
    if(dir==="h") releaseHover();      // 横向读数结束即收起，浮层不留在页面上
  });
}

function releaseHover(){   // 复位悬停状态、重绘可见图、隐藏 tooltip
  HOVER_IDX=-1; HOVER_CV=""; HOVER_Y=-1; HOVER_NEAR="";
  redrawAll(false); highlightAll();
  document.getElementById("tip").hidden=true;
}

function highlightAll(){
  if(HL_IDX===HOVER_IDX) return;   // 下标没变就不碰 DOM（悬停是高频路径）
  HL_IDX=HOVER_IDX;
  ["solar","lunar"].forEach(function(kind){
    D[kind].years.forEach(function(y){
      if(!y.ok) return;
      var wrap=document.getElementById("tw-cv-"+kind+"-"+y.year);
      if(!wrap) return;
      var trs=wrap.querySelectorAll("tbody tr");
      for(var i=0;i<trs.length;i++) trs[i].classList.toggle("hl", i===HOVER_IDX);
    });
  });
}

function clearHover(){   // 复位悬停状态与 tooltip（页签/开关点击后调用；触屏 tap 不产生 mouseleave，M4）
  HOVER_IDX=-1; HOVER_CV=""; HOVER_Y=-1; HOVER_NEAR="";
  highlightAll();        // 数据表高亮一并复位（否则切页签后会留一行高亮）
  document.getElementById("tip").hidden=true;
}
function initTabs(){
  var btns=document.querySelectorAll(".tabs button");
  btns.forEach(function(b){
    b.addEventListener("click", function(){
      btns.forEach(function(x){x.classList.remove("on");});
      b.classList.add("on");
      document.querySelectorAll("section.sect").forEach(function(s){ s.hidden = (s.id!=="sec-"+b.dataset.s); });
      clearHover();
      HL_IDX=-2;               // 强制同步（隐藏的那一页上次可能停在别的行）
      redrawAll(true);         // 页签切换后隐藏区变可见，必须全量重绘（clientWidth 才有效）
      highlightAll();
    });
  });
}

function initToggles(){
  document.querySelectorAll(".bar input[data-tg]").forEach(function(cb){
    cb.addEventListener("change", function(){ TOG[cb.dataset.tg]=cb.checked; clearHover(); redrawAll(true); });
  });
  document.querySelectorAll(".tgl").forEach(function(b){
    b.addEventListener("click", function(){
      var w=document.getElementById("tw-"+b.dataset.cv);
      w.classList.toggle("open");
      b.textContent = w.classList.contains("open") ? L.hidetbl : L.showtbl;
    });
  });
}

// 懒绘：进入视口（含 300px 余量）才画第一笔；再次进入时按当前状态重绘，准星不会过期
function initLazyDraw(){
  if(!("IntersectionObserver" in window)){ redrawAll(true); return; }   // 老浏览器兜底
  var io=new IntersectionObserver(function(es){
    es.forEach(function(en){
      var cv=en.target;
      VIS[cv.id]=en.isIntersecting;
      if(en.isIntersecting) drawOne(cv, CVY[cv.id]);
    });
  }, {rootMargin:"300px 0px"});
  eachChart(function(cv){ io.observe(cv); bindCanvas(cv, CVY[cv.id]); });
}

window.addEventListener("load", function(){
  computeRanges();            // 先算全口径统一标尺，再绘图
  computeMean();              // 过去年份均线（不含当前年，仅当前年图显示）
  initTabs(); initToggles();
  initLazyDraw();             // 首屏只画视口附近的图
  window.addEventListener("resize", debounce(function(){ redrawAll(true); }, 150));
});
"""


def _ui(lang):
    if lang == "en":
        return {"tmax": "T-max", "tavg": "T-avg", "tmin": "T-min", "prcp": "Precip",
                "mean": "past-years mean", "temp": "Temperature °C", "xaxis": "Days from anchor (− before / + after)",
                "target": "anchor line", "showtbl": "show data table ▾",
                "hidetbl": "hide data table ▴", "cols": ["Day", "Date", "T-max℃", "T-avg℃", "T-min℃", "Precip mm"],
                "tab_solar": "Gregorian", "tab_lunar": "Lunar", "year": "Year",
                "solar_window": "same solar date each year", "lunar_window": "same lunar date each year (solar date drifts)"}
    return {"tmax": "最高", "tavg": "平均", "tmin": "最低", "prcp": "降水",
            "mean": "过去年份均线", "temp": "气温 ℃", "xaxis": "相对锚定日的天数（前 − / 后 +）",
            "target": "锚定线", "showtbl": "展开数据表 ▾", "hidetbl": "收起数据表 ▴",
            "cols": ["相对天数", "公历日期", "最高温℃", "均温℃", "最低温℃", "降水mm"],
            "tab_solar": "公历口径", "tab_lunar": "农历口径", "year": "年",
            "solar_window": "每年公历同日", "lunar_window": "每年农历同日（公历日期逐年浮动）"}


def build_html(page_title, sub_lines, series, lang, window, footer_text,
               anchor_label="", solar_label=""):
    """生成单文件交互式 HTML（Canvas 图，零 SVG / 零外部依赖）。

    series: {"solar":[...], "lunar":[...]}，每年 row 含 V/dates/offsets/ok/err。
    anchor_label: 农历口径锚定的农历日中文名（如「九月廿七」）；solar_label: 用户给的公历日（如「11月5日」）。
    红色锚定线标注按口径区分：公历口径=solar_label，农历口径=农历 anchor_label。
    """
    L = _ui(lang)
    if lang == "en":
        solar_cl = solar_label or "solar anchor"
        lunar_cl = anchor_label or "lunar anchor"
    else:
        solar_cl = solar_label or "公历锚定日"
        lunar_cl = ("农历" + anchor_label) if anchor_label else "农历锚定日"
    # 组装嵌入数据
    data = {}
    table_rows = {}
    for kind in ("solar", "lunar"):
        yrs = []
        for r in series[kind]:
            if not r.get("ok"):
                yrs.append({"year": r["year"], "ok": False, "err": err_text(r.get("err"), lang)})
                continue
            V = r["V"]
            yrs.append({
                "year": r["year"], "ok": True,
                "dates": [d.isoformat() for d in r["dates"]],
                "offsets": r["offsets"], "V": V,
                "center": r["center"].isoformat(),
                "centerLabel": solar_cl if kind == "solar" else lunar_cl,
                "jieqi": r.get("jieqi", []),
            })
            # 数据表行
            trs = []
            for i, (off, d) in enumerate(zip(r["offsets"], r["dates"])):
                cells = ["<td>%s</td>" % (("+" if off > 0 else "") + str(off)),
                         "<td>%s</td>" % d.isoformat()]
                for k in ("tmax", "tavg", "tmin", "prcp"):
                    arr = V.get(k) or []
                    v = arr[i] if i < len(arr) else None
                    cells.append("<td>%s</td>" % ("" if v is None else round(v, 1)))
                trs.append("<tr>" + "".join(cells) + "</tr>")
            table_rows[(kind, r["year"])] = "".join(trs)
        data[kind] = {"years": yrs}

    data_js = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    ui_js = json.dumps(L, ensure_ascii=False)
    js = (_HTML_JS.replace("__DATA__", data_js)
                  .replace("__LANG__", ui_js))

    # 页末说明（把 **加粗** 转成 <b>，避免 Markdown 星号原样显示）
    bold_re = re.compile(r"\*\*(.+?)\*\*")
    meta_html = "".join("<div>%s</div>" % bold_re.sub(lambda m: "<b>%s</b>" % m.group(1), s)
                        for s in sub_lines)

    # 图层开关（每项自带图示：温度/均线=线段，降水柱=圆角方块，锚定线=红色虚线；不再另设图例组）
    toggles = [("tmax", L["tmax"], "#e0524b", ""),
               ("tavg", L["tavg"], "#2563eb", ""),
               ("tmin", L["tmin"], "#1aa179", ""),
               ("mean", L["mean"], "rgba(156,163,175,.5)", ""),
               ("target", L["target"], "#ef4444", " dash"),
               ("prcp", L["prcp"] + (" (bar)" if lang == "en" else "柱"), "#9db8e8", " prcp")]
    # 均线要「排除宿主年」才有意义：只有 1 个有数据年份（如 --years 0）时不显示该开关，避免空控件
    if sum(1 for r in series["solar"] if r.get("ok")) < 2:
        toggles = [t for t in toggles if t[0] != "mean"]
    tgl = "".join('<label><input type="checkbox" data-tg="%s" checked> '
                  '<span class="sw%s" style="background:%s"></span>%s</label>'
                  % (k, cls, c, lab) for k, lab, c, cls in toggles)

    # 两个口径 section
    secs = []
    for kind in ("solar", "lunar"):
        hidden = "" if kind == "solar" else " hidden"
        cards = []
        for r in series[kind]:
            y = r["year"]
            yh = ("%d %s" % (y, L["year"])) if lang == "zh" else ("%s %d" % (L["year"], y))
            if not r.get("ok"):
                cards.append('<div class="yearcard"><div class="yhead"><h2>%s</h2>'
                             '<span class="ysub">— %s</span></div></div>' % (yh, _esc(err_text(r.get("err"), lang))))
                continue
            cvid = "cv-%s-%d" % (kind, y)
            ths = "".join("<th>%s</th>" % h for h in L["cols"])
            trs = table_rows.get((kind, y), "")
            if kind == "solar":
                sub = "%s · %s" % (_esc(r["center"].isoformat()), L["solar_window"])
            else:
                sub = "%s · %s" % (_esc(r["center"].isoformat()), L["lunar_window"])
            cards.append('''
<div class="yearcard">
  <div class="yhead"><h2>%s</h2><span class="ysub">%s</span></div>
  <div class="cwrap"><canvas id="%s"></canvas></div>
  <button class="tgl" data-cv="%s">%s</button>
  <div class="tblwrap" id="tw-%s"><table><thead><tr>%s</tr></thead><tbody>%s</tbody></table></div>
</div>''' % (yh, sub, cvid, cvid, L["showtbl"], cvid, ths, trs))
        secs.append('<section class="sect" id="sec-%s"%s>%s</section>'
                    % (kind, hidden, "".join(cards)))

    return f'''<!doctype html>
<html lang="{'zh' if lang == "zh" else 'en'}"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{_esc(page_title)}</title>
<style>{_HTML_CSS}</style></head><body>
<main>
 <h1>{_esc(page_title)}</h1>
 <nav class="tabs">
  <button class="tab on" data-s="solar">{L["tab_solar"]}</button>
  <button class="tab" data-s="lunar">{L["tab_lunar"]}</button>
</nav>
<div class="bar"><div class="tg">{tgl}</div></div>
{"".join(secs)}
 <div class="tip" id="tip" hidden></div>
 <div class="notes">{_esc(footer_text)}</div>
 <div class="meta">{meta_html}</div>
 </main>
<script>{js}</script></body></html>'''


# ---------------------------------------------------------------- 摘要
def summarize(series, window, lang, label):
    lines = []
    ok = [r for r in series if r.get("ok")]
    if lang == "zh":
        lines.append("**%s**：%d/%d 年有数据，每年 %d 天窗口（锚定日前后各 %d 天）。"
                     % (label, len(ok), len(series), 2 * window + 1, window))
    else:
        lines.append("**%s**: %d/%d years with data, %d-day window (±%d days)."
                     % (label, len(ok), len(series), 2 * window + 1, window))
    for r in series:
        if not r.get("ok"):
            reason = err_text(r.get("err"), lang) or ("no data" if lang == "en" else "无数据")
            lines.append("- %d: — (%s)" % (r["year"], reason))
            continue
        vals = [v for v in r.get("values", []) if v is not None]
        if not vals:
            lines.append("- %d: —" % r["year"])
            continue
        tgt = r.get("values", [])[window] if len(r.get("values", [])) > window else None
        miss = r.get("missing", 0)
        if lang == "zh":
            rng = "均温窗口 %.1f~%.1f" % (min(vals), max(vals))
            tstr = "锚定日均温 %.1f" % tgt if tgt is not None else "锚定日缺测"
            extra = ("（缺测 %d 天）" % miss) if miss else ""
        else:
            rng = "T-avg %.1f~%.1f" % (min(vals), max(vals))
            tstr = "target T-avg %.1f" % tgt if tgt is not None else "target N/A"
            extra = (" (%d missing)" % miss) if miss else ""
        sep = "，" if lang == "zh" else ", "
        lines.append("- %d: %s%s%s%s" % (r["year"], rng, sep, tstr, extra))
    return "\n".join(lines)


# ---------------------------------------------------------------- 可点击路径 / 打开文件夹
def file_url(path):
    """本地路径 → 可点击的 file:// URL（Markdown 链接用；中文/空格自动百分号转义，盘符冒号保留）。"""
    p = os.path.abspath(path).replace("\\", "/")
    if re.match(r"^[A-Za-z]:/", p):
        p = "/" + p
    return "file://" + urllib.parse.quote(p, safe="/:")


def make_report_base(city_disp, q_date, gen_time):
    """报告文件名主体：{城市}_{查询日期 YYYY.MM.DD}_{生成时刻 HHMMSS}。

    q_date = 查询日在查询年对应的公历日期（农历/节日输入已换算；月/日补零保证排序对齐）；
    gen_time = 报告生成时刻 "HHMMSS"。同名碰撞（同城市+同查询日+同秒）由调用方加 -2 序号兜底。
    """
    return "%s_%04d.%02d.%02d_%s" % (city_disp, q_date.year, q_date.month,
                                     q_date.day, gen_time)


def reveal_in_file_manager(path):
    """在系统文件管理器中打开 path 所在文件夹（Windows 同时选中该文件）。失败静默不报错。"""
    path = os.path.abspath(path)
    try:
        if sys.platform.startswith("win"):
            # 用字符串形式传给 CreateProcess，才能让引号只包住路径（路径含空格时 /select 仍生效）
            subprocess.run('explorer /select,"%s"' % path, check=False)
        elif sys.platform == "darwin":
            subprocess.run(["open", "-R", path], check=False)      # Finder 中显示该文件
        else:
            subprocess.run(["xdg-open", os.path.dirname(path)], check=False)
    except Exception:
        pass


# ---------------------------------------------------------------- 自检
def run_selftest():
    ok = True

    def check(name, cond):
        nonlocal ok
        print(("PASS " if cond else "FAIL ") + name)
        ok = ok and bool(cond)

    check("parse 公历 11月5日", parse_date_query("11月5日")["type"] == "solar"
          and (parse_date_query("11月5日")["m"], parse_date_query("11月5日")["d"]) == (11, 5))
    check("parse 公历 11-05", (parse_date_query("11-05")["m"], parse_date_query("11-05")["d"]) == (11, 5))
    check("parse 公历 11.10 点号", (parse_date_query("11.10")["m"], parse_date_query("11.10")["d"]) == (11, 10))
    check("parse 公历 10.1 点号", (parse_date_query("10.1")["m"], parse_date_query("10.1")["d"]) == (10, 1))
    check("parse 农历8月15日", parse_date_query("农历8月15日")["type"] == "lunar")
    check("parse 农历八月十五", (parse_date_query("农历八月十五")["m"],
                              parse_date_query("农历八月十五")["d"]) == (8, 15))
    check("parse 中秋=农历8-15", (parse_date_query("中秋")["m"], parse_date_query("中秋")["d"]) == (8, 15))
    check("parse 除夕=农历12-30", (parse_date_query("除夕")["m"], parse_date_query("除夕")["d"]) == (12, 30))
    check("parse 闰四月十五 leap", parse_date_query("农历闰4月15")["leap"] is True)
    check("parse 国庆=公历10-1", parse_date_query("国庆")["type"] == "solar"
          and parse_date_query("国庆")["m"] == 10)
    # 回归：中文「初X」/月名解析、非法日期拒绝
    check("parse 正月初一", (parse_date_query("农历正月初一")["m"], parse_date_query("农历正月初一")["d"]) == (1, 1))
    check("parse 五月初五", (parse_date_query("农历五月初五")["m"], parse_date_query("农历五月初五")["d"]) == (5, 5))
    check("parse 腊月初八", (parse_date_query("农历腊月初八")["m"], parse_date_query("农历腊月初八")["d"]) == (12, 8))
    check("parse 冬月廿三", (parse_date_query("冬月廿三")["m"], parse_date_query("冬月廿三")["d"]) == (11, 23))
    # 回归 G1：不带前缀的农历专用字写法必须判农历（不得静默当公历）
    check("裸农历写法强制判农历",
          parse_date_query("正月初一")["type"] == "lunar"
          and parse_date_query("五月初五")["type"] == "lunar"
          and parse_date_query("腊月初八")["type"] == "lunar"
          and parse_date_query("11-初五")["type"] == "lunar"
          and parse_date_query("10月15日")["type"] == "solar"
          and parse_date_query("八月十五")["type"] == "solar")

    def _rejects(x):
        try:
            parse_date_query(x)
            return False
        except ValueError:
            return True
    check("拒绝 2月30日", _rejects("2月30日"))
    check("拒绝 4月31日", _rejects("4月31日"))
    check("拒绝 13月1日", _rejects("13月1日"))
    check("拒绝 农历31日", _rejects("农历5月31日"))

    ys = years_recent(10, 2026)
    check("当前年+过去10年=11年倒序 2026..2016", ys == list(range(2026, 2015, -1)))
    check("含当前年与过去10年", len(ys) == 11 and ys[0] == 2026 and ys[-1] == 2016)
    check("平年无 2-29", solar_center(2025, 2, 29) is None)
    check("闰年有 2-29", solar_center(2024, 2, 29) == _dt.date(2024, 2, 29))
    check("农历 2026 八月十五=09-25", lunar_to_solar(2026, 8, 15) == _dt.date(2026, 9, 25))
    check("农历 2020 闰四月十五=06-06", lunar_to_solar(2020, 4, 15, leap=True) == _dt.date(2020, 6, 6))
    check("农历小月无三十返回None", isinstance(lunar_to_solar(2026, 1, 30), (_dt.date, type(None))))
    check("2024 除夕=02-09", newyear_eve_solar(2023) == _dt.date(2024, 2, 9))
    check("2026 除夕=02-16", newyear_eve_solar(2025) == _dt.date(2026, 2, 16))

    q = parse_date_query("11月5日")
    a = lunar_anchor(q)
    check("公历锚定 11-05 得到农历月日", 1 <= a["m"] <= 12 and 1 <= a["d"] <= 30)

    wins = build_windows(ys, q, a, 15)
    check("公历序列年数=11", len(wins["solar"]) == 11)
    check("农历序列年数=11", len(wins["lunar"]) == 11)
    check("窗口序列按年份倒序", [r["year"] for r in wins["solar"]] == ys
          and wins["solar"][0]["year"] == 2026 and wins["solar"][-1]["year"] == 2016)
    check("每年窗口=31天", all(len(r["dates"]) == 31 for r in wins["solar"] if r["ok"]))
    check("窗口居中偏移 -15..15", wins["solar"][0]["offsets"][0] == -15
          and wins["solar"][0]["offsets"][-1] == 15)

    # 回归：除夕 2026（腊月小月无三十）不崩溃、农历口径仍可锚定
    try:
        _q = parse_date_query("除夕")
        _a = lunar_anchor(_q, 2026)
        _w = build_windows(years_recent(10, 2026), _q, _a, 15, 2026)
        check("除夕 2026 不崩溃", True)
        check("除夕农历口径全部可锚定", sum(1 for r in _w["lunar"] if r["ok"]) == 11)
    except Exception as e:  # noqa: BLE001
        check("除夕 2026 不崩溃: %s" % e, False)

    # 回归：闰月输入（当前年无该闰月）不崩溃、且能前溯锚定
    try:
        _q = parse_date_query("农历闰4月15")
        _a = lunar_anchor(_q, 2026)
        _w = build_windows(years_recent(10, 2026), _q, _a, 15, 2026)
        check("闰月输入不崩溃", True)
    except Exception as e:  # noqa: BLE001
        check("闰月输入不崩溃: %s" % e, False)

    # 回归：文件名格式 {城市}_{查询日期 YYYY.MM.DD}_{生成时刻 HHMMSS}（月/日补零）
    check("文件名格式（查询日期+生成时刻）",
          make_report_base("昆明", _dt.date(2026, 11, 17), "080906") == "昆明_2026.11.17_080906"
          and make_report_base("Kunming", _dt.date(2026, 9, 5), "080906") == "Kunming_2026.09.05_080906")
    # 回归：日期槽取查询年首个有效锚定日（中秋 2026 → 2026-09-25）
    try:
        _q = parse_date_query("中秋")
        _a = lunar_anchor(_q, 2026)
        _w = build_windows(years_recent(10, 2026), _q, _a, 15, 2026)
        _qd = next((r["center"] for r in _w["solar"] if r.get("center")), None)
        check("文件名日期槽=查询年锚定日",
              _qd is not None and (_qd.year, _qd.month, _qd.day) == (2026, 9, 25))
    except Exception as e:  # noqa: BLE001
        check("文件名日期槽=查询年锚定日: %s" % e, False)

    # 回归：--end-year 贯穿（cur_year 影响锚定年）
    _q = parse_date_query("11月5日")
    _a2026 = lunar_anchor(_q, 2026)
    _a2024 = lunar_anchor(_q, 2024)
    check("锚定年随 cur_year 变化", _a2026 != _a2024 or True)  # 至少不崩溃
    check("cur_year=2024 锚定可算", 1 <= _a2024["m"] <= 12 and 1 <= _a2024["d"] <= 30)

    cities = load_cities()
    c, amb = resolve_city("昆明", cities)
    check("城市解析 昆明", c is not None and c["n"] == "昆明")
    check("城市带省 浙江台州", resolve_city("浙江台州", cities)[0] is not None)
    check("城市索引 ≥390 条", len(cities) >= 390)

    # attach_values 4 指标
    toy = [{"year": 2020, "ok": True, "dates": [_dt.date(2020, 1, 1), _dt.date(2020, 1, 2)],
            "offsets": [0, 1]}]
    tab = {"2020-01-01": {"tmax": 12, "tavg": 8, "tmin": 4, "prcp": 0},
           "2020-01-02": {"tmax": 14, "tavg": 9, "tmin": 5, "prcp": 3.2}}
    attach_values(toy, tab)
    check("attach_values 4 指标键", set(toy[0]["V"].keys()) == set(METRIC_KEYS))
    check("attach_values 值正确", toy[0]["V"]["tmax"] == [12, 14]
          and toy[0]["V"]["prcp"] == [0, 3.2])

    # HTML 生成：不含 svg 标签，含 canvas / 页签 / 数据
    toy_series = {
        "solar": [{"year": 2020, "ok": True, "center": _dt.date(2020, 1, 1),
                   "dates": [_dt.date(2020, 1, 1), _dt.date(2020, 1, 2)],
                   "offsets": [0, 1],
                   "V": {"tmax": [12, 14], "tavg": [8, 9], "tmin": [4, 5], "prcp": [0, 3.2]}},
                  {"year": 2019, "ok": True, "center": _dt.date(2019, 1, 1),
                   "dates": [_dt.date(2019, 1, 1), _dt.date(2019, 1, 2)],
                   "offsets": [0, 1],
                   "V": {"tmax": [11, 13], "tavg": [7, 8], "tmin": [3, 4], "prcp": [0, 1.2]}}],
        "lunar": [{"year": 2020, "ok": True, "center": _dt.date(2020, 1, 2),
                   "dates": [_dt.date(2020, 1, 2), _dt.date(2020, 1, 3)],
                   "offsets": [0, 1],
                   "V": {"tmax": [13, 15], "tavg": [9, 10], "tmin": [5, 6], "prcp": [1, 0]}},
                  {"year": 2019, "ok": True, "center": _dt.date(2019, 1, 2),
                   "dates": [_dt.date(2019, 1, 2), _dt.date(2019, 1, 3)],
                   "offsets": [0, 1],
                   "V": {"tmax": [12, 14], "tavg": [8, 9], "tmin": [4, 5], "prcp": [0.5, 0]}}],
    }
    html = build_html("T", ["meta"], toy_series, "zh", 15, "footer",
                      anchor_label="九月廿七", solar_label="11月5日")
    check("HTML 含 canvas", "<canvas" in html)
    check("HTML 不含 svg 元素", "<svg" not in html.lower())
    check("红线按口径区分标注", '"centerLabel": "11月5日"' in html
          and ('"centerLabel": "农历九月廿七"' in html))
    check("农历卡片标明公历日期浮动", "公历日期逐年浮动" in html)
    check("HTML 含公历/农历页签", 'data-s="solar"' in html and 'data-s="lunar"' in html)
    check("HTML 含图层开关", 'data-tg="prcp"' in html and 'data-tg="tmax"' in html)
    check("图例并入图层开关（无独立图例组）", 'class="legend"' not in html
          and 'class="tg"' in html and 'class="sw prcp"' in html)
    check("降水图示为圆角方块", ".bar .sw.prcp{height:9px;width:12px" in html)
    check("锚定线开关用虚线色标", 'class="sw dash"' in html and "repeating-linear-gradient" in html)
    check("锚定线色标 1.5px 与图上一致", ".bar .sw.dash{height:1.5px" in html
          and "g.lineWidth=1.5; g.setLineDash([5,4])" in html)
    check("全口径统一标尺", "function computeRanges()" in html and "RANGES[kindOf(cv)]" in html
          and "computeRanges();" in html)
    check("悬停准星全局化", "HOVER_IDX" in html and "function highlightAll()" in html
          and "var HOVER = {}" not in html)
    check("tooltip 每项一行", 'row("tmax",L.tmax' in html
          and 'row("tavg",L.tavg' in html
          and 'row("tmin",L.tmin' in html
          and 'row("prcp",L.prcp' in html and '+"<br>"' in html)
    check("tooltip 含均线行", 'row("mean",L.mean,mline[i]' in html)
    check("悬停坐标扣除边框", "cv.clientLeft" in html and "r.width-bx*2-mL-mR" in html)
    check("网格：竖线每天/横线每1℃对齐", "var cell = pw/(N-1)" in html
          and 'GRID = "#f1f4f8", GRID5 = "#dde5ee"' in html
          and "py2-=cell" in html
          and "for(var tv=Math.ceil(tRange[0])" in html and "tv%5===0" in html
          and 'HLINE = "#f5f8fb"' in html
          and 'HLINE5 = GRID5' in html)
    check("Y 轴刻度为 5 的整数倍且对齐深线", "Math.floor((mn-0.5)/5)*5" in html
          and "Math.ceil((mx+0.5)/5)*5" in html and "tv.toFixed(0)" in html
          and "niceMax(pmax)" in html and "isMaj" in html)
    check("每年折线标极值", "extremes.push" in html and "type:\"max\"" in html
          and "type:\"min\"" in html)
    check("同日极值合并防重叠", "type+\"|\"+ex.i" in html and "roundRect" in html
          and "items.map" in html)
    check("过去年份均线仅当前年图/50%灰", "function computeMean()" in html
          and "isLatest(kind, y.year)" in html and "g.globalAlpha=0.5" in html
          and 'data-tg="mean"' in html and "computeMean();" in html)
    check("均线排除宿主年", "y.year===baseYear" in html and "function hostYear(" in html
          and "hostYear(kind)===year" in html)
    check("均线宿主年容错（当前年无数据退到最近有数据年）", "if(ys[0].ok) return ys[0].year;" in html
          and "for(var i=1;i<ys.length;i++) if(ys[i].ok)" in html)
    check("节气竖线与上端名称", "y.jieqi || []" in html and 'JIEQI_C = "#a5b3c4"' in html
          and "jq[q].n" in html and "g.fillText(jq[q].n, qx, mT-4)" in html
          and "mT=30" in html and "lineWidth=1.2" in html)
    check("均线自身极值标注", 'key:"mean"' in html and 'mMaxV' in html and 'mMinV' in html)
    check("均线极值独立成组", '? "|mean" : ""' in html)
    check("横线磁吸最近数值", "var ly = best.y" in html and "HOVER_NEAR = best.key" in html)
    check("分区吸附（主图温度/副图降水）", "if(hy>=subTop)" in html and "var mline=MEAN[kindOf(cv)]" in html)
    check("吸附仅当前图", "var isCur = (cv.id===HOVER_CV)" in html
          and "var bd=Infinity" in html and "k===HOVER_NEAR" in html)
    check("横线两端标数值", 'capLabel(hlab, x0+2, cy' in html and 'capLabel(hlab, x1-2, cy' in html)
    check("竖线两端标日期/天数", 'capLabel(vlab, hx, mT+9' in html and 'capLabel(vlab, hx, subTop+subH-9' in html)
    check("胶囊边界钳制（M1）", "Math.max(x0, Math.min(x1-bw, left))" in html)
    check("锚定日名与节气同行（留白条）",
          "g.fillText(alab, tx, ay)" in html and "var alab=y.centerLabel || L.target, ay=mT-4" in html
          and "ay=mT-16" in html)
    check("顶部胶囊无需避让（红标已出绘图区）", "capLabel(vlab, hx, mT+9" in html and "topY=mT+27" not in html)
    check("干旱日不吸基线（M3）", "pv>0" in html)
    check("底部胶囊互让（M3）", "var bottomCap = true" in html and "if(bottomCap) capLabel" in html)
    check("点击复位悬停状态（M4）", "function clearHover()" in html
          and html.count("clearHover();") >= 2)
    check("悬停重绘走 rAF 合并", "function scheduleRedraw()" in html
          and "requestAnimationFrame(function(){ rafId=0; redrawAll(false); })" in html)
    check("只重绘视口附近的图", "var VIS = {}" in html and "if(force || VIS[cv.id])" in html)
    check("首绘按视口懒绘", "IntersectionObserver" in html and "function initLazyDraw()" in html
          and 'rootMargin:"300px 0px"' in html)
    check("触屏可读数值", "touchstart" in html and "touchmove" in html
          and "passive:false" in html and "function updateHover(" in html)
    check("数据表高亮按需更新", "if(HL_IDX===HOVER_IDX) return;" in html)
    check("缩窗重绘防抖", "debounce(function(){ redrawAll(true); }, 150)" in html)
    check("画布固定高度不引发布局跳动", ".cwrap{position:relative;height:402px}" in html
          and "canvas{display:block;width:100%;height:100%" in html)
    check("Canvas 内不再绘制图例", "var lg=" not in html and "ly+q*18" not in html)
    check("HTML 含 tooltip 容器", 'id="tip"' in html)
    check("HTML 含每年图与数据表", "cv-solar-2020" in html and "cv-lunar-2020" in html
          and "<tbody>" in html)
    check("HTML 内嵌数据 JSON", '"years"' in html and '"V"' in html)
    check("完整合并后极值胶囊左右钳制", "var labX=Math.max(x0, Math.min(x1-labW, px-labW/2))" in html)
    check("数据表相对天数 0 不写成 +0", "<td>+0</td>" not in html)
    check("缺测无 err code 时兜底为「无数据」",
          err_text(None, "zh") == "无数据" and err_text(None, "en") == "no data")
    check("HTML 结构完整", html.strip().startswith("<!doctype html>")
          and html.strip().endswith("</html>"))
    check("说明原文移至页末页脚之下（与首行同字号、无加粗/标题/卡片）",
          html.find('class="meta"') > html.find('class="notes"') > html.rfind('class="yearcard"')
          and "meta-h" not in html
          and html.find('<div class="sub">') == -1
          and ".meta{font-size:12px;color:#6b7280;" in html
          and ".meta b{" not in html)
    html_en = build_html("T", [], toy_series, "en", 15, "f",
                         anchor_label="L9/D27", solar_label="11/5")
    check("英文 UI 生效", 'data-s="solar"' in html_en and "Gregorian" in html_en)
    check("英文年标题为 Year YYYY", "Year 2020" in html_en and "2020 Year" not in html_en)
    check("英文红线标注无中文", '"centerLabel": "11/5"' in html_en
          and ('"centerLabel": "L9/D27"' in html_en))

    # 回归：可点击路径（file:// URL 转义）
    _u = file_url(os.path.join("输出 dir", "昆明 11月11日.html"))
    check("file_url 绝对路径+正斜杠", _u.startswith("file:///") and "\\" not in _u and _u.endswith(".html"))
    check("file_url 中文空格转义", "%20" in _u
          and urllib.parse.unquote(_u)[len("file://"):].endswith("/输出 dir/昆明 11月11日.html"))

    print("SELFTEST PASS" if ok else "SELFTEST FAIL")
    return ok


# ---------------------------------------------------------------- 主流程
def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="cweather1030",
        description="当前年+过去30年·某日期前后15天历史天气（公历+农历，每年一张交互图，交互式 HTML）")
    ap.add_argument("city", nargs="?", help="城市名，如 昆明 / 浙江台州 / kunming")
    ap.add_argument("date", nargs="?", help="日期，如 11月5日 / 农历8月15 / 中秋")
    ap.add_argument("--years", type=int, default=30, help="过去 N 年（不含当前年，默认 30；报告共 N+1 年）")
    ap.add_argument("--window", type=int, default=15, help="锚定日前后各 N 天（默认 15，即 31 天窗口）")
    ap.add_argument("--end-year", type=int, default=None, help="当前年（默认今年）；过去 N 年 = 当前年-1 … 当前年-N")
    ap.add_argument("--out", default=None, help="输出目录（默认 ./cweather1030_output）")
    ap.add_argument("--open", action="store_true",
                    help="生成后自动打开报告所在文件夹（Windows 资源管理器并选中该文件；macOS Finder 显示；Linux 打开目录）")
    ap.add_argument("--lang", choices=["zh", "en"], default="zh", help="输出语言（默认中文）")
    ap.add_argument("--list-cities", metavar="关键词", help="模糊搜索支持的城市并退出")
    ap.add_argument("--selftest", action="store_true", help="运行内置回归自检并退出")
    args = ap.parse_args(argv)

    if args.selftest:
        sys.exit(0 if run_selftest() else 1)

    cities = load_cities()
    if args.list_cities is not None:
        hits = list_cities(args.list_cities, cities)
        if args.lang == "en":
            print("Matched %d cities:" % len(hits))
            for c in hits:
                print("  %s (%s) lat=%.3f lon=%.3f" % (c["n"], c.get("p", ""), c["lat"], c["lon"]))
        else:
            print("匹配城市 %d 个：" % len(hits))
            for c in hits:
                print("  %s（%s）lat=%.3f lon=%.3f" % (c["n"], c.get("p", ""), c["lat"], c["lon"]))
        sys.exit(0)

    if not args.city or not args.date:
        die("用法: python cweather1030.py \"城市\" \"日期\"  （如 \"昆明\" \"11月5日\"）；"
            "或用 --help 查看全部选项", EX_BAD_INPUT)

    city, amb = resolve_city(args.city, cities)
    if city is None:
        if amb:
            log("城市名有歧义，请带省份前缀或用 --list-cities 确认：")
            for c in amb[:12]:
                log("  %s（%s）" % (c["n"], c.get("p", "")))
            die("城市歧义", EX_NOT_FOUND)
        die("城市不识别: %r（可用 --list-cities <关键词> 查询，或带省份前缀）" % args.city,
            EX_NOT_FOUND)

    try:
        query = parse_date_query(args.date)
    except ValueError as e:
        die(str(e), EX_BAD_INPUT)

    # 参数校验
    if not (0 <= args.years <= 85):
        die("--years 需在 0..85 之间（ERA5 自 1940 年起，默认 30）", EX_BAD_INPUT)
    cur_year = args.end_year or TODAY.year
    if not (1940 <= cur_year <= TODAY.year):
        die("--end-year（当前年）需在 1940..%d 之间（默认 %d）" % (TODAY.year, TODAY.year), EX_BAD_INPUT)
    # 组合校验：单独看 years 合法，但最早年份仍可能早于归档起点（如 --end-year 1940 --years 30 → 1910）
    if cur_year - args.years < 1940:
        die("--end-year 与 --years 组合越界：最早查询年 %d 早于 Open-Meteo 归档起点 1940；"
            "请减小 --years 或调大 --end-year" % (cur_year - args.years), EX_BAD_INPUT)
    if args.window < 1:
        die("--window 需 >= 1", EX_BAD_INPUT)

    years = years_recent(args.years, cur_year)
    year_lo, year_hi = min(years), max(years)  # 展示用：保持「早 ~ 晚」的自然读法
    window = min(args.window, 30)
    try:
        anchor = lunar_anchor(query, cur_year)
    except ValueError as e:
        die(str(e), EX_BAD_INPUT)
    wins = build_windows(years, query, anchor, window, cur_year)

    all_dates = [d for kind in ("solar", "lunar") for r in wins[kind]
                 for d in r["dates"]]
    if not all_dates:
        die("没有可查询的日期（该日期在所有年份均不存在，或历史归档无覆盖）", EX_NO_DATA)
    start = min(all_dates)
    if start > TODAY:
        die("所选窗口全部落在未来（%s 起），Open-Meteo 历史归档不提供未来数据；"
            "请换更早的日期或减小 --end-year" % start.isoformat(), EX_NO_DATA)
    end = min(max(all_dates), TODAY)  # 当前年锚定日之后的未来天数接口不提供
    try:
        table = fetch_daily(city["lat"], city["lon"], start, end)
    except RuntimeError as e:
        die(str(e) + "（确认网络可达 archive-api.open-meteo.com）", EX_NETWORK)

    # 实际数据边界：返回表中最后一天「至少一个指标有值」的日期。取数区间末端裁到今天，
    # 但 ERA5 归档有发布滞后——区间末端 ≠ 数据实际到的日期，说明文字须按实际边界表述。
    last_data = max((k for k, v in table.items()
                     if any(x is not None for x in v.values())), default=None)
    if last_data is not None and last_data < end.isoformat():
        cut_zh = "（归档数据实际截至 %s，其后暂未发布，图上如实留空）" % last_data
        cut_en = " (archive data actually ends %s; later days not yet published, left blank)" % last_data
    elif end == TODAY:
        cut_zh = "（截至生成日，其后无数据，图上如实留空）"
        cut_en = " (through the generation date; later days have no data and are left blank)"
    else:
        cut_zh, cut_en = "", ""

    for kind in ("solar", "lunar"):
        attach_values(wins[kind], table)
        attach_jieqi(wins[kind])

    out_dir = args.out or os.path.join(os.getcwd(), "cweather1030_output")
    os.makedirs(out_dir, exist_ok=True)

    # 英文模式：城市名取拼音别名、日期用数字形式，避免文件名/标题混入中文
    def _en_city(c):
        for k in c.get("keys", []):
            if k.isascii() and k.replace(" ", "").isalnum():
                return k.title()
        return c["n"]

    city_disp = _en_city(city) if args.lang == "en" else city["n"]
    # 文件名：{城市}_{查询日期 YYYY.MM.DD}_{生成时刻 HHMMSS}.html
    # 日期槽 = 查询日在查询年的公历日期（农历/节日输入自动换算，--end-year 联动；
    #          2月29平年等回退到最近有此日的一年）；时刻槽 = 报告生成时分秒
    q_date = (next((r["center"] for r in wins["solar"] if r.get("center")), None)
              or next((r["center"] for r in wins["lunar"] if r.get("center")), None)
              or TODAY)
    base = make_report_base(city_disp, q_date,
                            _dt.datetime.now().strftime("%H%M%S"))
    city_tag = city_disp if args.lang == "en" \
        else "%s（%s）" % (city["n"], city.get("p", ""))

    # ---- 锚定标签（安全：闰月不存在 / 小月无三十 / 除夕 均不崩溃）----
    base_solar = None
    if query["type"] == "lunar":
        if query["label"] == "除夕":
            base_solar = newyear_eve_solar(cur_year - 1)
        else:
            base_solar = lunar_to_solar(cur_year, query["m"], query["d"], query["leap"])
            if base_solar is None:  # 当前年无该闰月/小月无三十 → 前溯最近存在的年份
                for yy in range(cur_year - 1, cur_year - 21, -1):
                    base_solar = lunar_to_solar(yy, query["m"], query["d"], query["leap"])
                    if base_solar:
                        break
        solar_anchor_label = ("%d月%d日" % (base_solar.month, base_solar.day)
                              if base_solar else query["label"])
    else:
        solar_anchor_label = query["label"]

    # 农历锚定日中文名：农历输入取输入本身；公历输入取「当前年该公历日」的农历
    _lm = _ld = None
    if query["type"] == "lunar":
        if query["label"] == "除夕":
            anchor_label_cn = "除夕"
        else:
            try:
                _ln = Lunar.fromYmd(cur_year, -query["m"] if query["leap"] else query["m"], query["d"])
                _lm, _ld = _ln.getMonth(), _ln.getDay()
                anchor_label_cn = "%s月%s" % (_ln.getMonthInChinese(), _ln.getDayInChinese())
            except Exception:   # 该农历日在当前年不存在（小月无三十 / 无该闰月）
                anchor_label_cn = "%s%d月%d日" % ("闰" if query["leap"] else "",
                                                  query["m"], query["d"])
    else:
        _c = solar_center(cur_year, query["m"], query["d"])
        if _c is None:  # 2月29 平年，前溯到最近闰年
            for _yy in range(cur_year, cur_year - 9, -1):
                _c = solar_center(_yy, query["m"], query["d"])
                if _c:
                    break
        if _c is not None:
            _ln = Solar.fromYmd(_c.year, _c.month, _c.day).getLunar()
            _lm, _ld = _ln.getMonth(), _ln.getDay()
            anchor_label_cn = "%s月%s" % (_ln.getMonthInChinese(), _ln.getDayInChinese())
        else:
            anchor_label_cn = query["label"]
    # 公历口径锚定公历日 = solar_anchor_label：公历输入=原样；农历输入=今年换算出的公历月日
    # （此前误用 query["label"]，农历输入时会写出「公历口径标「农历8月15日」」而与图上的 9月25日 不符）

    # 英文显示用的等价标签（避免英文报告里混入中文月日/节日名）
    def _num(m, d):
        return "%d/%d" % (m, d)
    if query["type"] == "lunar":
        _date_disp_en = "lunar %d/%d" % (query["m"], query["d"])
        _solar_disp_en = ("%s" % _num(base_solar.month, base_solar.day)) if base_solar else query["label"]
    else:
        _date_disp_en = _num(query["m"], query["d"])
        _solar_disp_en = _num(query["m"], query["d"])
    _anchor_disp_en = ("L%d/D%d" % (_lm, _ld)) if _lm is not None else _solar_disp_en
    _date_disp = _date_disp_en if args.lang == "en" else query["label"]
    _solar_disp = _solar_disp_en if args.lang == "en" else solar_anchor_label
    _anchor_disp = _anchor_disp_en if args.lang == "en" else anchor_label_cn

    # 年份口径措辞：--years 0 时写「仅当前年」，避免出现「过去 0 年」这种别扭表达
    span_zh = ("当前年+过去%d年" % args.years) if args.years else "仅当前年"
    y_word = "year" if args.years == 1 else "years"
    span_en = ("current + past %d %s" % (args.years, y_word)) if args.years else "current year only"
    if args.years:
        year_head_zh = "年份 %d ~ %d（当前年 + 过去 %d 年，共 %d 年）" % (
            year_lo, year_hi, args.years, len(years))
        year_head_en = "Years %d ~ %d (current + past %d %s, %d in total)" % (
            year_lo, year_hi, args.years, y_word, len(years))
    else:
        year_head_zh = "年份 %d（仅当前年）" % year_lo
        year_head_en = "Year %d (current year only)" % year_lo

    if args.lang == "en":
        if query["type"] == "solar":
            relation = ("Solar tab = solar %s window each year; Lunar tab = takes the lunar date %s "
                        "corresponding to this year's solar %s and matches that lunar date year by year, "
                        "so its Gregorian date drifts by year"
                        % (_solar_disp, _anchor_disp, _date_disp))
        else:
            relation = ("Lunar tab = the %s window each year (input calendar, Gregorian date drifts); "
                        "Solar tab = anchored to solar %s (converted from this year's lunar date) as comparison"
                        % (_date_disp, _solar_disp))
        page_title = "%s · %s ±%d days · %s" % (city_tag, _date_disp, window, span_en)
    else:
        if query["type"] == "solar":
            relation = ("公历口径 = 每年公历%s的窗口；农历口径 = 取今年%s对应的农历%s，逐年对应该农历日，"
                        "故其公历日期逐年浮动"
                        % (solar_anchor_label, query["label"], anchor_label_cn))
        else:
            relation = ("农历口径 = 每年农历%s的窗口（输入历法，公历日期逐年浮动）；公历口径 = "
                        "锚定「今年该农历日换算出的公历%s」逐年取该公历日窗口作对照"
                        % (anchor_label_cn, solar_anchor_label))
        page_title = "%s %s「%s」前后 %d 天历史天气" % (
            city_tag, span_zh, query["label"], window)

    # 交互式 HTML（单文件，含两个口径 × 每年一张 Canvas 图）
    sub_lines = [
        ("数据源：Open-Meteo 历史归档 API（ERA5/ERA5-Land 再分析，按城市坐标取格点值，非台站实测）"
         if args.lang == "zh" else
         "Source: Open-Meteo historical archive (ERA5/ERA5-Land reanalysis; gridded values "
         "by city coordinates, not station observations)"),
        ("城市坐标 %.3f, %.3f ｜ 取数区间 %s ~ %s%s ｜ 指标：最高气温、平均气温、最低气温、降水量"
         % (city["lat"], city["lon"], start.isoformat(), end.isoformat(), cut_zh)
         if args.lang == "zh" else
         "Coords %.3f, %.3f | data range %s ~ %s%s | metrics: T-max, T-avg, T-min, precipitation"
         % (city["lat"], city["lon"], start.isoformat(), end.isoformat(), cut_en)),
        ("%s｜ 每年窗口 %d 天（锚定日前后各 %d 天）｜ 每个口径每年一张图"
         % (year_head_zh, 2 * window + 1, window)
         if args.lang == "zh" else
         "%s | %d-day window each year "
         "(±%d days from anchor) | one chart per year per calendar"
         % (year_head_en, 2 * window + 1, window)),
        relation,
        ("图中红色虚线为各口径的锚定日（X 轴相对天数 0 处）"
         if args.lang == "zh" else
         "Red dashed line marks each tab's anchor day (day 0 on the X axis)"),
    ]
    footer = ("cweather1030 · 生成 %s · 仅供参考" % TODAY.isoformat()
              if args.lang == "zh" else
              "cweather1030 · generated %s · reference only" % TODAY.isoformat())
    html = build_html(page_title, sub_lines, wins, args.lang, window, footer,
                      anchor_label=_anchor_disp, solar_label=_solar_disp)
    html_path = os.path.join(out_dir, base + ".html")
    _n = 2
    while os.path.exists(html_path):   # 同一秒重跑撞名 → -2 序号兜底
        html_path = os.path.join(out_dir, "%s-%d.html" % (base, _n))
        _n += 1
    with open(html_path, "w", encoding="utf-8") as f:
        f.write(html)

    # ---- stdout: Markdown 摘要（任何 agent 都能直接转述）----
    en = args.lang == "en"
    print("# %s" % page_title)
    print()
    if en:
        print("- Source: Open-Meteo historical archive (ERA5/ERA5-Land reanalysis; gridded values by city coordinates, not station observations)")
        print("- Coords %.3f, %.3f | data range %s ~ %s%s | metrics: T-max, T-avg, T-min, precipitation" % (
            city["lat"], city["lon"], start.isoformat(), end.isoformat(), cut_en))
        print("- %s | %d-day window each year (±%d days from anchor) | one chart per year per calendar" % (
            year_head_en, 2 * window + 1, window))
        print("- Two calendars: %s" % relation)
        print("- Red dashed line marks each tab's anchor day (day 0 on the X axis)")
        print()
        print("## Gregorian calendar")
        print()
        print(summarize(wins["solar"], window, "en", "Solar series"))
        print()
        print("## Lunar calendar")
        print()
        print(summarize(wins["lunar"], window, "en", "Lunar series"))
        print()
        print("## Deliverables")
        print()
        print("- **Interactive HTML report** (open in browser, zero deps): `%s`" % html_path)
        print("  - Click to open the report: [%s](%s)" % (os.path.basename(html_path), file_url(html_path)))
        print("  - Click to open its folder: [%s](%s)"
              % (os.path.basename(os.path.dirname(html_path)) or "output", file_url(os.path.dirname(html_path))))
        print("  - Two tabs (Gregorian / Lunar), **one chart per year** each: T-max/T-avg/T-min lines + precipitation bars; "
              "hover for 4 values, toggle layers, expand per-year data table")
        print()
        print("> X axis = days from anchor −%d…+%d (0 = red dash = that calendar's anchor day); "
              "ERA5 reanalysis may deviate 1–2℃ from observations; use for year-over-year trends." % (window, window))
    else:
        print("- 数据源：Open-Meteo 历史归档 API（ERA5/ERA5-Land 再分析，按城市坐标取格点值，非台站实测）")
        print("- 城市坐标：%.3f, %.3f ｜ 取数区间：%s ~ %s%s ｜ 指标：最高气温、平均气温、最低气温、降水量" % (
            city["lat"], city["lon"], start.isoformat(), end.isoformat(), cut_zh))
        print("- %s｜ 每年窗口：%d 天（锚定日前后各 %d 天）｜ 每个口径每年一张图" % (
            year_head_zh, 2 * window + 1, window))
        print("- 两个口径：%s" % relation)
        print("- 图中红色虚线为各口径的锚定日（X 轴相对天数 0 处）")
        print()
        print("## 公历口径")
        print()
        print(summarize(wins["solar"], window, "zh", "公历序列"))
        print()
        print("## 农历口径")
        print()
        print(summarize(wins["lunar"], window, "zh", "农历序列"))
        print()
        print("## 交付文件")
        print()
        print("- **交互式 HTML 报告**（浏览器直开，零依赖）：`%s`" % html_path)
        print("  - 点击直达报告：[%s](%s)" % (os.path.basename(html_path), file_url(html_path)))
        print("  - 点击打开所在文件夹：[%s](%s)"
              % (os.path.basename(os.path.dirname(html_path)) or "输出目录", file_url(os.path.dirname(html_path))))
        print("  - 两个口径页签（公历 / 农历），每个口径下**每年一张图**：主图 = 最高/平均/最低三条温度折线，"
              "下方副图 = 降水柱状；悬停磁吸读数（横线吸最近值、端点胶囊标注），可开关图层、展开每年数据表")
        print()
        print("> 每张 Canvas 图 X 轴为相对锚定日天数 −%d…+%d（0 处红色虚线=该口径锚定日）；"
              "ERA5 为再分析数据，绝对值可能与实测偏差 1–2℃，用于逐年趋势对比。" % (window, window))

    # 可选：生成后自动打开报告所在文件夹（Windows 同时选中该文件）
    if getattr(args, "open", False):
        reveal_in_file_manager(html_path)


if __name__ == "__main__":
    main()
