<p align="center"><img src="assets/logo.svg" width="224" height="189" alt="LiDAR-GRiTS，橙色轨道环绕三类激光观测轨迹"></p>
<p align="center">
  <em>可供智能体直接访问的 LiDAR 时空数据立方体。</em><br>
  <em>原生足迹、分段和激光观测点记录，按年分区存储为 GeoParquet，由 SQLite 建立索引。</em>
</p>
<p align="center"><a href="README.md">English</a> | <strong>简体中文</strong> · <a href="https://github.com/ottoKae/GRiTS_Data_Cubes_Agent/blob/main/README.zh-CN.md">GRiTS Agent</a></p>
<p align="center">
  <a href="pyproject.toml"><img src="https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&amp;logoColor=white" alt="Python 3.10 或更高版本"></a>
  <a href="pyproject.toml"><img src="https://img.shields.io/badge/source-0.1.1-orange" alt="源码版本 0.1.1"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-GRiTS%20NC%201.0-226476" alt="GRiTS 非商业软件许可 1.0"></a>
</p>
<p align="center">
  <a href=".github/workflows/test.yml"><img src="https://img.shields.io/badge/Windows-Python%203.12-0078D4" alt="Windows 测试使用 Python 3.12"></a>
  <a href=".github/workflows/test.yml"><img src="https://img.shields.io/badge/Ubuntu-Python%203.10-E95420?logo=ubuntu&amp;logoColor=white" alt="Ubuntu 测试使用 Python 3.10"></a>
  <a href="https://github.com/ottoKae/LiDAR-GRiTS/actions/workflows/test.yml"><img src="https://github.com/ottoKae/LiDAR-GRiTS/actions/workflows/test.yml/badge.svg?branch=main" alt="main 分支测试状态"></a>
</p>
<p align="center"><a href="#用自然语言调用">用自然语言调用</a> · <a href="#快速开始">快速开始</a> · <a href="#下载续跑与查询">下载与查询</a> · <a href="#已验收的瓦片与年份">49QHE 验收结果</a></p>

---

## 用自然语言调用

安装好 LiDAR-GRiTS，并在运行助手的机器上配置 Earthdata Login 后，可以直接说：

> 用 49QHE 网格，把 2021 年的 GEDI、ICESat-2 和 2006 年的 ICESat 下载到仓库旁的 `lidar-grits-data`。已有数据直接复用，最后按产品和年份报告覆盖状态、唯一观测数和本次新增的归档字节数。

在 Codex 等具备终端权限的助手中打开本仓库，即可使用[下载与存储技能](.agents/skills/lidar-grits-download/SKILL.md)。在 Codex 中也可输入 `$lidar-grits-download` 显式调用。说“只做计划”可以先看 NASA 候选文件数。说“只查询现有归档”可以离线查看覆盖。存储路径以运行助手的那台机器为准。

## 三源观测图例

标志中的三条轨迹对应下表的三种观测单元。每个产品按年存入 GeoParquet，保留原生观测标识和质量字段，并由 SQLite 建立索引。用 `query-region` 可以一次查看三源的覆盖状态和观测数，再用 `query` 导出某一产品的观测记录。

| 符号 | 任务与默认 NASA 产品 | 一条记录代表什么 | 高度参考 |
|:---:|---|---|---|
| ● | GEDI · [GEDI02_A V003](https://data.nasa.gov/dataset/gedi-l2a-elevation-and-height-metrics-data-global-footprint-level-v003) | 一个直径约 25 m 的激光足迹 | `rh98` 为累积波形能量达到 98% 时相对检测地面的高度，单位为米。也支持 V002。 |
| ▬ | ICESat-2 · [ATL08 V007](https://nsidc.org/data/atl08/versions/7) | 一个沿轨标称 100 m 的陆地分段 | `h_canopy` 估计相对当地地面的冠层高度，`h_te_best_fit` 为相对 WGS84 椭球的地面高程。 |
| ◆ | ICESat / GLAS · [GLAH14 V034](https://nsidc.org/data/glah14/versions/34) | 一个 40 Hz 陆地激光观测点 | `d_elev` 为相对 TOPEX/Poseidon 椭球的地表高程。估计冠层高度还需独立的地面高程参考。 |

## 快速开始

使用 Python 3.10 或更高版本。以下 PowerShell 命令通过仓库自带的 [49QHE 示例网格](examples/49QHE.parquet) 创建并列出本地 GEDI 集合。安装后，这一步可离线运行。

```powershell
git clone https://github.com/ottoKae/LiDAR-GRiTS.git
cd LiDAR-GRiTS
python -m pip install .
$grid = './examples/49QHE.parquet'
$store = '../lidar-grits-data'
$gedi = lidar-grits collection create --name 49qhe-gedi --mgrs-grid $grid --tiles 49QHE --store $store | ConvertFrom-Json
lidar-grits collection list --tiles 49QHE --store $store
```

返回结果中包含 `collection_id`。管理其他区域时，提供含 `mgrs_tile_id` 列及瓦片多边形的 GeoParquet 网格，用 `--tiles` 指定一个或多个瓦片，所选多边形的并集即为集合边界。原 GEDI-GRiTS 用户可继续使用 `gedi-grits` 命令和既有数据目录。如同一 Python 环境已安装旧发行包，请先运行 `python -m pip uninstall gedi-grits` 再安装本仓库。两个发行包共用 Python 导入包名。

## 下载、续跑与查询

NASA 公共元数据目录（CMR）可匿名检索。下载前，请通过环境凭据或 netrc 配置 `earthaccess` 的 Earthdata Login，凭据保存在仓库外。[Earthdata Login](https://urs.earthdata.nasa.gov/) · [earthaccess 身份验证说明](https://earthaccess.readthedocs.io/en/stable/user/explanation/authenticate/)

```powershell
$plan = Join-Path $store 'gedi-2021.json'
lidar-grits plan --collection $gedi.collection_id --years 2021 --output $plan --store $store
lidar-grits sync --plan $plan --store $store
lidar-grits status --collection $gedi.collection_id --store $store
lidar-grits validate --collection $gedi.collection_id --years 2021 --deep --duplicates --store $store
lidar-grits query --collection $gedi.collection_id --start 2021-01-01 --end 2022-01-01 --unique-observation --store $store
```

用 `--years 2021 2024` 选择多个年份，用 `--all-years` 获取该任务全历史。对已保存的计划再次运行 `sync` 即可续跑，已完成且修订号相同的源文件会被复用。要发现新增文件或修订版本，重新运行 `plan`。NASA 下载默认一次处理一个源文件，加入 `--workers 4` 可并行处理。

在同一网格上创建另两个产品的集合。下例选择 2021 年的 ATL08，以及 2006 年的 GLAH14。GLAH14 的任务时段为 2003 至 2009 年。

```powershell
$atl = lidar-grits collection create --name 49qhe-atl08 --mgrs-grid $grid --tiles 49QHE --product ATL08 --store $store | ConvertFrom-Json
$glas = lidar-grits collection create --name 49qhe-glah14 --mgrs-grid $grid --tiles 49QHE --product GLAH14 --store $store | ConvertFrom-Json
$atlPlan = Join-Path $store 'atl08-2021.json'
$glasPlan = Join-Path $store 'glah14-2006.json'
lidar-grits plan --collection $atl.collection_id --years 2021 --output $atlPlan --store $store
lidar-grits plan --collection $glas.collection_id --years 2006 --output $glasPlan --store $store
lidar-grits sync --plan $atlPlan --store $store
lidar-grits sync --plan $glasPlan --store $store
lidar-grits query-region --tiles 49QHE --years 2006 2021 --store $store
```

## 归档与本地调用

- **覆盖状态。** `query-region` 读取三种 NASA 产品默认版本的本地目录，按 UTC 观测年报告覆盖状态、源文件、有效文件、区域内唯一观测数和可用质量统计。目录能区分尚未扫描、下载不完整、完整但零观测和超出任务时段。
- **文件组织。** 数据目录中，GeoParquet 按 `data/<产品>/<版本>/<集合 ID>/year=YYYY/` 分区。请通过 CLI 或 `catalog.sqlite` 定位有效分区，以免重复统计旧修订。归档保留区域内全部观测的所选字段，包括低质量记录。需要整轨原件时可向 NASA 取回。
- **查询与导出。** `query` 使用左闭右开的 UTC 时间区间。用 `--output result.parquet` 导出，用 `--tiles` 或 `--aoi polygon.geojson` 缩小范围。数据覆盖尚不完整时，导出需显式传入 `--allow-partial`。GEDI 的 `samples` 命令可导出去重并通过质量筛选的 RH98 样本点。使用 ATL08 时按分析目标核查原生冠层和地形质量分数。

## 已验收的瓦片与年份

以下为 49QHE 管理区的完整年度验收结果。候选源文件数包括外包框与瓦片相交、实际没有区内观测的文件。[NASA 检索记录](docs/evidence/49QHE-three-mission-cmr.json) · [本地归档计数](docs/evidence/49QHE-three-mission-archive.json)

| 产品 | UTC 年份 | 已处理源文件数（区内为空） | 区内唯一观测数 | 质量或高度统计 |
|---|---:|---:|---:|---|
| GEDI02_A V003 | 2021 | 66（3） | 673,090 个足迹 | 244,036 个满足 `quality_flag=1` 且 `degrade_flag=0` |
| ATL08 V007 | 2021 | 35（9） | 56,003 个沿轨分段 | 13,488 个具有有限的 `h_canopy` |
| GLAH14 V034 | 2006 | 9（3） | 1,676 个观测点 | 1,676 个满足 `elev_use_flg=0` |

重复执行已保存的计划时，全部 110 个分区均得到复用，新增观测数据为 0 字节。使用 NASA 原始 HDF5 独立抽查，比对通过的记录包含 17,288 个 GEDI 足迹的标识与质量字段、270 个 ATL08 分段及 58 个 GLAH14 观测点。

## 哪些资料可以公开

公开文档包括中英文 README、49QHE 网格说明和助手使用的下载技能。`docs/evidence/` 下的两份 JSON 汇总可作为公开验收报告的字段示例。请将数据目录放在仓库外。集合元数据、下载计划、日志和导出清单可能包含本机路径、研究区边界或任务标识。凭据和内部研究笔记请存放在私有目录。

首次提交前，请将本仓库的 Git `user.email` 设为 GitHub 邮箱设置中提供的 noreply 地址，推送前检查已暂存的差异。新增公开文档和示例时，需在 `.gitignore` 中逐项放行。构建公开发行包时，请从发行标签的干净检出目录开始。[GitHub 邮箱设置](https://github.com/settings/emails)

## 软件许可

**[GRiTS 非商业软件许可 1.0](LICENSE)**　自有代码从本版（`0.1.1`）起免费用于非商业科研、教学和个人项目。**禁止商用及有偿交付**，包括高校承接的有偿委托项目、企业内部商业运营和收费 API。旧版及第三方材料保留原有条款。
