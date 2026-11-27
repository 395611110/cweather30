# cweather1030

给出「城市 + 日期」，生成该城市**当前年 + 过去 30 年**、每年「该日期前后各 15 天」的逐日历史天气，并输出一个**单文件交互式 HTML 报告**。

这是供 AI Agent（ZCode / Kimi 等）使用的技能，同时也可直接在命令行运行。

## 特性

- **公历 / 农历双口径**：两个页签分别按固定公历日、逐年对应的农历日锚定，红色锚定线随口径区分。
- **每年一张图**：主图为最高 / 平均 / 最低三条温度折线，副图为降水柱状图；同口径所有年份共用统一标尺，跨年可直接比较。
- **交互读数**：悬停准星全局同步，水平线磁吸最近数值并在两端标注；图层开关、节气标注、极值标注、数据表联动。
- **零依赖**：仅用 Python 3.8+ 标准库；农历换算使用随附的纯 Python 库，无需 `pip install`、无需联网装包、无需 API 密钥。
- **自包含交付物**：单文件 HTML（内嵌 CSS/JS/数据，Canvas 绘图，无外部依赖），浏览器直开即可交互。

数据来自 **Open-Meteo 历史归档 API（ERA5/ERA5-Land 再分析格点值）**，非台站实测、非预报。

## 安装

整个目录即一个技能。将本仓库放到你的技能目录之一：

```
~/.agents/skills/cweather1030/      # 用户级，所有项目可用
<project>/.agents/skills/cweather1030/   # 项目级，仅该项目可用
```

ZCode 会自动发现 `SKILL.md` 并在匹配到城市历史天气类请求时触发。

## 用法

```bash
python scripts/cweather1030.py "昆明" "11月5日"
python scripts/cweather1030.py "北京" "中秋"
python scripts/cweather1030.py "浙江台州" "6月1日" --years 5 --window 7 --lang en
```

常用参数：

| 参数 | 说明 |
|---|---|
| `--years N` | 过去 N 年（不含当前年，默认 30） |
| `--window N` | 锚定日前后各 N 天（默认 15，上限 30） |
| `--end-year Y` | 当前年，默认今年 |
| `--lang zh/en` | 输出语言，默认中文 |
| `--out DIR` | 输出目录，默认 `./cweather1030_output/` |
| `--open` | 生成后自动打开报告所在文件夹 |
| `--list-cities 关键词` | 模糊搜索支持的城市 |
| `--selftest` | 运行内置 103 项回归自检 |

完整用法见 [`SKILL.md`](SKILL.md)，数据口径与算法见 [`references/data_notes.md`](references/data_notes.md)。

## 自检

```bash
python scripts/cweather1030.py --selftest
```

## 文件结构

```
cweather1030/
├── SKILL.md                 # 技能说明与触发条件
├── scripts/
│   ├── cweather1030.py      # 主脚本（含自检套件）
│   └── vendor/_lunar_python/ # 内置农历库
├── assets/city_index.json   # 392 个城市坐标索引
├── references/data_notes.md # 数据口径与算法说明
└── CODE_AUDIT_REPORT.md     # 代码审核报告
```
