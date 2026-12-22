# BioA 批处理测试报告

- 生成时间: 2026-12-22T13:04:36
- 测试用例文件: `tests/cases_user_requests.json`
- 执行模式: 规则模式（`--no-llm`，不调用外部 LLM），本地预置 R 技能执行
- 隔离工作目录: `/root/r_agent/BioA/tests/batch_artifacts`
- 总耗时: 239.0 s

## 1. 总览

| 指标 | 数值 |
|---|---|
| 用例总数 | 30 |
| 通过 | 30 |
| 失败 | 0 |
| 成功率 | 100.0% |
| 基础分析用例通过 | 15/15 |
| 可视化/多轮用例通过 | 15/15 |
| 多轮对话用例通过 | 5/5 |
| 覆盖主题 | cell, classic, dark, minimal, nature |
| 覆盖配色 | custom_blue_red, heat, lancet, npg, pastel, set1, viridis |

验收标准对照：

- 稳定性（通过率 > 90%）: **通过**（100.0%）
- 弹性化（至少 10 种可视化风格指令）: **通过**（通过 15 个可视化/多轮定制用例，主题 5 套、配色 7 套）
- 标准化（分析逻辑均位于 skills/）: **通过**（所有执行均调用 `skills/<name>/lib/analysis.R`，无临时生成分析脚本）
- 可复现性（相同请求统计结果一致）: **通过**

## 2. 用例明细

| ID | 类别 | 期望技能 | 实际技能 | 结果 | 主题/配色/背景/字体 | 关键产物 | 耗时(s) |
|---|---|---|---|---|---|---|---|
| `basic_01_explore_qc` | basic | `explore_data` | `explore_data` | ✅ 通过 | classic / npg | pca.png | 6.56 |
| `basic_02_de_edger` | basic | `differential_expression` | `differential_expression` | ✅ 通过 | classic / npg | volcano.png | 5.9 |
| `basic_03_de_limma` | basic | `differential_expression` | `differential_expression` | ✅ 通过 | classic / npg | volcano.png | 5.81 |
| `basic_04_enrichment` | basic | `enrichment_analysis` | `enrichment_analysis` | ✅ 通过 | classic / npg | enrichment.png | 5.34 |
| `basic_05_gsea` | basic | `gsea_prerank` | `gsea_prerank` | ✅ 通过 | classic / npg | gsea_plot.png | 7.35 |
| `basic_06_deg_heatmap` | basic | `deg_heatmap` | `deg_heatmap` | ✅ 通过 | classic / npg | deg_heatmap.png | 4.35 |
| `basic_07_sample_clustering` | basic | `sample_clustering` | `sample_clustering` | ✅ 通过 | classic / npg | correlation_heatmap.png | 4.29 |
| `basic_08_normalize` | basic | `normalize_expression` | `normalize_expression` | ✅ 通过 | classic / npg | normalized_pca.png | 5.78 |
| `basic_09_batch_correction` | basic | `batch_correction` | `batch_correction` | ✅ 通过 | classic / npg | pca_before_after.png | 5.95 |
| `basic_10_survival` | basic | `survival_analysis` | `survival_analysis` | ✅ 通过 | classic / npg | km_plot.png, forest_plot.png | 7.1 |
| `basic_11_roc` | basic | `roc_analysis` | `roc_analysis` | ✅ 通过 | classic / npg | roc_plot.png, boxplot.png | 5.9 |
| `basic_12_ppi` | basic | `ppi_network_analysis` | `ppi_network_analysis` | ✅ 通过 | classic / npg | network_plot.png | 3.8 |
| `basic_13_maf` | basic | `maf_mutation_landscape` | `maf_mutation_landscape` | ✅ 通过 | classic / npg | oncoplot.png, top_genes.png | 6.09 |
| `basic_14_cnv` | basic | `cnv_segment_comparison` | `cnv_segment_comparison` | ✅ 通过 | classic / npg | overview_parental.png, overview_resistant.png | 5.77 |
| `basic_15_drug` | basic | `drug_response_correlation` | `drug_response_correlation` | ✅ 通过 | classic / npg | top_correlations.png | 5.63 |
| `viz_01_cell_transparent_rotate` | visual | `visualize_de` | `visualize_de` | ✅ 通过 | cell / npg / bg=transparent / rotate | top_genes.png | 5.14 |
| `viz_02_dark_font` | visual | `visualize_de` | `visualize_de` | ✅ 通过 | dark / npg / bg=dark / font=18 | top_genes.png | 4.98 |
| `viz_03_pastel_highlight` | visual | `visualize_de` | `visualize_de` | ✅ 通过 | classic / pastel / hl=g02,g18 | top_genes.png | 5.17 |
| `viz_04_nature_volcano_highlight` | visual | `differential_expression` | `differential_expression` | ✅ 通过 | nature / npg / font=12 / hl=g01 | volcano.png | 5.98 |
| `viz_05_heatmap_transparent_pastel` | visual | `deg_heatmap` | `deg_heatmap` | ✅ 通过 | classic / pastel / bg=transparent / font=14 | deg_heatmap.png | 4.23 |
| `viz_06_clustering_blue_red` | visual | `sample_clustering` | `sample_clustering` | ✅ 通过 | classic / custom_blue_red | correlation_heatmap.png | 3.93 |
| `viz_07_explore_minimal_viridis_grid` | visual | `explore_data` | `explore_data` | ✅ 通过 | minimal / viridis / grid / 8x5 | pca.png | 5.63 |
| `viz_08_batch_cell_set1` | visual | `batch_correction` | `batch_correction` | ✅ 通过 | cell / set1 | pca_before_after.png | 5.88 |
| `viz_09_survival_nature_heat` | visual | `survival_analysis` | `survival_analysis` | ✅ 通过 | nature / heat | km_plot.png, forest_plot.png | 7.57 |
| `viz_10_roc_minimal_blue_red` | visual | `roc_analysis` | `roc_analysis` | ✅ 通过 | minimal / custom_blue_red | roc_plot.png, boxplot.png | 6.08 |
| `mt_01_viz_nature_highlight_font` | multi_turn | `visualize_de` | `visualize_de` | ✅ 通过 | nature / npg / rotate / hl=g03 | top_genes_0b26461bc0d8.png | 16.45 |
| `mt_02_de_cell_viridis_highlight_grid` | multi_turn | `differential_expression` | `differential_expression` | ✅ 通过 | cell / viridis / bg=transparent / grid / hl=g01 | volcano_c6bcaeb12085.png | 17.92 |
| `mt_03_explore_minimal_pastel_size` | multi_turn | `explore_data` | `explore_data` | ✅ 通过 | minimal / pastel / 8x5 | pca_635f1f734b72.png | 14.68 |
| `mt_04_clustering_lancet_dark` | multi_turn | `sample_clustering` | `sample_clustering` | ✅ 通过 | dark / lancet / bg=dark / rotate | correlation_heatmap_1eb7a20b4cab.png | 12.26 |
| `mt_05_viz_clear_highlight_font` | multi_turn | `visualize_de` | `visualize_de` | ✅ 通过 | nature / npg / font=18 | top_genes_53f23f413453.png | 15.88 |

## 3. 多轮对话追踪

### `mt_01_viz_nature_highlight_font` — 通过

- 请求: 可视化 top 3 差异基因 -> 换成 Nature 风格，把 g03 标出来，字体 12 -> 字体大一点，标签旋转
- 第 1 轮: `可视化 top 3 差异基因` -> state=awaiting_execution_approval, skill=visualize_de, confirmed_state=completed；note=LLM disabled; used rule-based planning; auto-discovered input de_result: DE_result.csv
- 第 2 轮: `换成 Nature 风格，把 g03 标出来，字体 12` -> state=awaiting_execution_approval, skill=visualize_de, confirmed_state=completed；note=LLM disabled; used rule-based planning; style refinement: theme=nature, palette=npg, font_size=12; highlight genes: g03; inherited input de_result from project context; merged style with previous style
- 第 3 轮: `字体大一点，标签旋转` -> state=awaiting_execution_approval, skill=visualize_de, confirmed_state=completed；note=LLM disabled; used rule-based planning; style refinement: font_size=15, label_rotation=True; inherited input de_result from project context; merged style with previous style
- 最终样式: `{"theme": "nature", "palette": "npg", "background": "white", "font_family": "sans", "font_size": 15, "label_size": 3, "label_rotation": true, "show_grid": false, "width": 6, "height": 6, "dpi": 300}`
- metadata.json: `/root/r_agent/BioA/tests/batch_artifacts/cases/mt_01_viz_nature_highlight_font/data/BioA_results/visualize_de/metadata.json`；figures=['top_genes_0b26461bc0d8.png']

### `mt_02_de_cell_viridis_highlight_grid` — 通过

- 请求: 做差异分析 -> 换成 Cell 风格，用 viridis 配色，把 g01 标出来 -> 背景透明，加网格
- 第 1 轮: `比较 treated 和 control 做差异分析，用 edger` -> state=awaiting_execution_approval, skill=differential_expression, confirmed_state=completed；note=LLM disabled; used rule-based planning; auto-discovered input counts: counts.csv; auto-discovered input group: group.csv
- 第 2 轮: `换成 Cell 风格，用 viridis 配色，把 g01 标出来` -> state=awaiting_execution_approval, skill=differential_expression, confirmed_state=completed；note=LLM disabled; used rule-based planning; style refinement: theme=cell, palette=viridis; highlight genes: g01; inherited input counts from project context; inherited input group from project context; merged style with previous style
- 第 3 轮: `背景透明，加网格` -> state=awaiting_execution_approval, skill=differential_expression, confirmed_state=completed；note=LLM disabled; used rule-based planning; style refinement: background=transparent, show_grid=True; inherited input counts from project context; inherited input group from project context; merged style with previous style
- 最终样式: `{"theme": "cell", "palette": "viridis", "background": "transparent", "font_family": "sans", "font_size": 15, "label_size": 3, "label_rotation": false, "show_grid": true, "width": 6, "height": 6, "dpi": 300}`
- metadata.json: `/root/r_agent/BioA/tests/batch_artifacts/cases/mt_02_de_cell_viridis_highlight_grid/data/BioA_results/differential_expression/metadata.json`；figures=['volcano_c6bcaeb12085.png']

### `mt_03_explore_minimal_pastel_size` — 通过

- 请求: 数据质控探索 -> 换成 minimal 主题，用 pastel 配色 -> 宽 8 高 5，dpi 200
- 第 1 轮: `先做数据质控探索` -> state=awaiting_execution_approval, skill=explore_data, confirmed_state=completed；note=LLM disabled; used rule-based planning; auto-discovered input counts: counts.csv; auto-discovered input group: group.csv
- 第 2 轮: `换成 minimal 主题，用 pastel 配色` -> state=awaiting_execution_approval, skill=explore_data, confirmed_state=completed；note=LLM disabled; used rule-based planning; style refinement: theme=minimal, palette=pastel; inherited input counts from project context; inherited input group from project context; merged style with previous style
- 第 3 轮: `宽 8 高 5，dpi 200` -> state=awaiting_execution_approval, skill=explore_data, confirmed_state=completed；note=LLM disabled; used rule-based planning; style refinement: width=8.0, height=5.0, dpi=200; inherited input counts from project context; inherited input group from project context; merged style with previous style
- 最终样式: `{"theme": "minimal", "palette": "pastel", "background": "white", "font_family": "sans", "font_size": 15, "label_size": 3, "label_rotation": false, "show_grid": false, "width": 8, "height": 5, "dpi": 200}`
- metadata.json: `/root/r_agent/BioA/tests/batch_artifacts/cases/mt_03_explore_minimal_pastel_size/data/BioA_results/explore_data/metadata.json`；figures=['pca_635f1f734b72.png']

### `mt_04_clustering_lancet_dark` — 通过

- 请求: 样本聚类热图 -> 用 lancet 配色，标签旋转 -> 换成 dark 主题
- 第 1 轮: `做样本聚类并画热图` -> state=awaiting_execution_approval, skill=sample_clustering, confirmed_state=completed；note=LLM disabled; used rule-based planning; auto-discovered input counts: counts.csv; auto-discovered input group: group.csv
- 第 2 轮: `用 lancet 配色，标签旋转` -> state=awaiting_execution_approval, skill=sample_clustering, confirmed_state=completed；note=LLM disabled; used rule-based planning; style refinement: palette=lancet, label_rotation=True; inherited input counts from project context; inherited input group from project context; merged style with previous style
- 第 3 轮: `换成 dark 主题` -> state=awaiting_execution_approval, skill=sample_clustering, confirmed_state=completed；note=LLM disabled; used rule-based planning; style refinement: theme=dark, background=dark; inherited input counts from project context; inherited input group from project context; merged style with previous style
- 最终样式: `{"theme": "dark", "palette": "lancet", "background": "dark", "font_family": "sans", "font_size": 15, "label_size": 3, "label_rotation": true, "show_grid": false, "width": 6, "height": 6, "dpi": 300}`
- metadata.json: `/root/r_agent/BioA/tests/batch_artifacts/cases/mt_04_clustering_lancet_dark/data/BioA_results/sample_clustering/metadata.json`；figures=['correlation_heatmap_1eb7a20b4cab.png']

### `mt_05_viz_clear_highlight_font` — 通过

- 请求: 可视化 top 5 差异基因 -> 把 g01 标出来，换成 Nature 风格 -> 取消标注，字体 18
- 第 1 轮: `可视化 top 5 差异基因` -> state=awaiting_execution_approval, skill=visualize_de, confirmed_state=completed；note=LLM disabled; used rule-based planning; auto-discovered input de_result: DE_result.csv
- 第 2 轮: `把 g01 标出来，换成 Nature 风格` -> state=awaiting_execution_approval, skill=visualize_de, confirmed_state=completed；note=LLM disabled; used rule-based planning; style refinement: theme=nature, palette=npg; highlight genes: g01; inherited input de_result from project context; merged style with previous style
- 第 3 轮: `取消标注，字体 18` -> state=awaiting_execution_approval, skill=visualize_de, confirmed_state=completed；note=LLM disabled; used rule-based planning; style refinement: font_size=18; highlight genes: (cleared); inherited input de_result from project context; merged style with previous style
- 最终样式: `{"theme": "nature", "palette": "npg", "background": "white", "font_family": "sans", "font_size": 18, "label_size": 3, "label_rotation": false, "show_grid": false, "width": 6, "height": 6, "dpi": 300}`
- metadata.json: `/root/r_agent/BioA/tests/batch_artifacts/cases/mt_05_viz_clear_highlight_font/data/BioA_results/visualize_de/metadata.json`；figures=['top_genes_53f23f413453.png']

## 4. 典型产出示例

### `basic_02_de_edger`

- 自然语言请求: 比较 treated 和 control 做差异分析，用 edger
- 产物: de_result, de_summary, volcano
- 图片: volcano.png
- metadata.json: `/root/r_agent/BioA/tests/batch_artifacts/cases/basic_02_de_edger/data/BioA_results/differential_expression/metadata.json`
- style: `{"theme": "classic", "palette": "npg", "background": "white", "font_family": "sans", "font_size": 15, "label_size": 3, "label_rotation": false, "show_grid": false, "width": 6, "height": 6, "dpi": 300}`
- highlight_genes: `[]`

### `viz_04_nature_volcano_highlight`

- 自然语言请求: 比较 treated 和 control 做差异分析，用 edger，画一个适合发表在 Nature 上的火山图，把 g01 标出来，字体 12
- 产物: de_result, de_summary, volcano
- 图片: volcano.png
- metadata.json: `/root/r_agent/BioA/tests/batch_artifacts/cases/viz_04_nature_volcano_highlight/data/BioA_results/differential_expression/metadata.json`
- style: `{"theme": "nature", "palette": "npg", "background": "white", "font_family": "sans", "font_size": 12, "label_size": 3, "label_rotation": false, "show_grid": false, "width": 6, "height": 6, "dpi": 300}`
- highlight_genes: `["g01"]`

### `viz_05_heatmap_transparent_pastel`

- 自然语言请求: 画差异基因热图，背景透明，用 pastel 配色，字体 14
- 产物: deg_genes, deg_heatmap, deg_heatmap_summary
- 图片: deg_heatmap.png
- metadata.json: `/root/r_agent/BioA/tests/batch_artifacts/cases/viz_05_heatmap_transparent_pastel/data/BioA_results/deg_heatmap/metadata.json`
- style: `{"theme": "classic", "palette": "pastel", "background": "transparent", "font_family": "sans", "font_size": 14, "label_size": 3, "label_rotation": false, "show_grid": false, "width": 6, "height": 6, "dpi": 300}`
- highlight_genes: `[]`

### `mt_01_viz_nature_highlight_font`

- 自然语言请求: 可视化 top 3 差异基因 -> 换成 Nature 风格，把 g03 标出来，字体 12 -> 字体大一点，标签旋转
- 产物: top_genes, top_genes_bar, viz_summary
- 图片: top_genes_0b26461bc0d8.png
- metadata.json: `/root/r_agent/BioA/tests/batch_artifacts/cases/mt_01_viz_nature_highlight_font/data/BioA_results/visualize_de/metadata.json`
- style: `{"theme": "nature", "palette": "npg", "background": "white", "font_family": "sans", "font_size": 15, "label_size": 3, "label_rotation": true, "show_grid": false, "width": 6, "height": 6, "dpi": 300}`
- highlight_genes: `["g03"]`

### `mt_02_de_cell_viridis_highlight_grid`

- 自然语言请求: 做差异分析 -> 换成 Cell 风格，用 viridis 配色，把 g01 标出来 -> 背景透明，加网格
- 产物: de_result, de_summary, volcano
- 图片: volcano_c6bcaeb12085.png
- metadata.json: `/root/r_agent/BioA/tests/batch_artifacts/cases/mt_02_de_cell_viridis_highlight_grid/data/BioA_results/differential_expression/metadata.json`
- style: `{"theme": "cell", "palette": "viridis", "background": "transparent", "font_family": "sans", "font_size": 15, "label_size": 3, "label_rotation": false, "show_grid": true, "width": 6, "height": 6, "dpi": 300}`
- highlight_genes: `["g01"]`

## 5. 可复现性验证

| 用例 | 统计表哈希一致 | 样式一致 | 结果 |
|---|---|---|---|
| `basic_02_de_edger` | True | True | ✅ 通过 |
| `viz_03_pastel_highlight` | True | True | ✅ 通过 |

## 6. 失败日志

本轮无失败用例。
