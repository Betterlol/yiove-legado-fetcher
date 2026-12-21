# Yiove Legado 书源自动化检索工具

根据本地 `config.json` 中的关键词和筛选策略，自动查询 Yiove 书源仓库（`shuyuan-api.yiove.com`），筛出有效书源并导出导入直链、报告以及可选的合并单文件书源。

## 快速开始

1. 复制示例配置为本地配置并编辑关键词：

```powershell
Copy-Item config.sample.json config.json
```

2. 运行脚本：

```powershell
# 运行（按 config.json 配置检索并生成所有输出文件）
python fetch_yiove_sources.py

# 只生成 URL 列表与报告，跳过合并 merged_legado.json
python fetch_yiove_sources.py --no-merge

# 指定其他配置文件
python fetch_yiove_sources.py -c my_config.json
```

## 配置文件说明（参考 [config.sample.json](config.sample.json)）

- `defaults`：全局默认规则
  - `search_type`：`book-sources`（单源）或 `book-source-collections`（合集）
  - `strategy`：筛选策略（默认 **`latest_valid`**，因为小说站经常换域名或改版，历史高浏览老源更容易失效）
    - `latest_valid`：按更新时间倒序取最新且有效的前 `top_n` 条（推荐默认）
    - `hybrid_valid`：混合模式，同时取最新 `latest_n` 条 + 最高浏览 `views_n` 条并去重（未显式指定时按 `top_n` 自动平分，优先多给最新）
    - `max_views_valid`：按浏览量倒序取最高且有效的前 `top_n` 条
    - `first_valid`：保留搜索接口原始顺序取前 `top_n` 条有效源
  - `top_n`：每个关键词保留前 N 条（`hybrid_valid` 模式下可用 `latest_n`、`views_n` 精细控制）
  - `min_views`：最低浏览量过滤阈值（默认 `0` 不过滤）
  - `unique_by_url`：默认 `true`，筛选 `top_n` 时自动按原站 `url` 去重，确保选出的多条源来自不同镜像域名、导入 Legado 后不会互相覆盖
  - `scan_limit`：每个关键词最多扫描多少条候选再排序
  - `only_valid`：是否仅保留标为有效（`is_valid=true`）的书源
  - `exclude_keywords`：排除标题/描述包含这些词的条目（如视频、套图、漫画等）
- `keywords`：关键词列表，支持简写字符串 `"爱丽丝书屋"` 或对象 `{"keyword": "禁忌书屋", "strategy": "hybrid_valid", "latest_n": 2, "views_n": 1}` 单独覆盖默认规则。
- `output`：
  - `export_merged_json`：`true` 时额外生成 `output/merged_legado.json`，把所有选中的直链拉下来去重合并成单个文件，可直接传手机「本地导入」Legado。
  - `merged_group_name`：合并时统一设置的 Legado 书源分组名。
  - `replace_group`：默认 `true`，直接**覆盖**原书源自带的杂乱分组，只保留 `merged_group_name` 这一个干净分组；设为 `false` 则保留原分组并在前面追加。

## 输出文件（`output/`）

- `output/urls.txt`：去重后的纯导入直链列表（每行一个）
- `output/sources_report.md`：按关键词分类的详细报告（名称、原站、浏览量、更新时间、导入直链）
- `output/sources_result.json`：结构化 JSON 元数据
- `output/merged_legado.json`：合并去重后的单文件 Legado 书源（开启 `export_merged_json` 时生成）
