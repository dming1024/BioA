---
name: ppi_network_analysis
version: 0.1.0
language: r
description: >-
  Protein-protein interaction (PPI) network construction and topology analysis
  from an edge list (STRING-style geneA/geneB/combined_score or generic
  from/to/score): filters edges by confidence, optionally induces a subgraph on
  a user gene list, computes node centrality metrics, hub genes and connected
  modules, and draws a network plot.
triggers:
  - ppi
  - 蛋白互作
  - 蛋白质相互作用
  - ppi网络
  - 互作网络
  - network
  - 网络分析
  - hub基因
  - hub gene
  - 核心基因
  - 连通模块
  - module
  - string
  - igraph
  - 网络拓扑
entrypoint:
  file: lib/analysis.R
  call: run_ppi_network_analysis
inputs:
  required: [edges]
  properties:
    edges:
      type: file
      format: generic_table
      description: >-
        PPI edge table with gene pair and score columns. Accepts
        geneA/geneB/combined_score (STRING) or from/to/score aliases.
    genes:
      type: file
      format: generic_table
      description: >-
        Optional gene list (column `gene`, optional `log2FC` or `group`). When
        provided, topology is computed on the subgraph induced by these genes
        (genes absent from the network are reported).
params:
  required: []
  properties:
    score_cutoff:
      type: number
      default: 400
      description: "Minimum edge score (STRING combined_score 0-1000; use 0 to keep all)."
    hub_top_n:
      type: integer
      default: 20
      description: "Number of top hub genes to report by degree (ties broken by betweenness)."
    min_component_size:
      type: integer
      default: 2
      description: "Minimum connected-component size to keep when writing module_genes.csv."
    max_plot_nodes:
      type: integer
      default: 300
      description: "Maximum number of nodes to draw in network_plot.png (top by degree)."
    palette:
      type: string
      enum: [npg, lancet, nejm, jama, aaas, jco, okabe_ito, viridis, heat, set1, pastel, custom_blue_red]
      default: npg
      description: "SCI-grade discrete palette for connected-component colors when no log2FC is available (default npg)."
    style:
      type: object
      default: {}
      description: >-
        Visualization style overrides (all sub-fields optional; omitted fields
        keep defaults or the previous run's style). Supports multi-turn
        refinement such as "use Nature style", "larger font", "rotate labels".
      properties:
        theme:
          type: string
          enum: [classic, minimal, nature, lancet, cell, dark, nejm, jama, aaas, jco]
          default: classic
          description: "Theme preset: classic (default), minimal, nature, lancet, cell, dark, nejm, jama, aaas, jco."
        palette:
          type: string
          enum: [npg, lancet, nejm, jama, aaas, jco, okabe_ito, viridis, heat, set1, pastel, custom_blue_red]
          description: "Discrete color palette (omit to use the legacy palette param or npg)."
        font_size:
          type: integer
          default: 15
          description: "Base font size for the theme (default 15)."
        label_size:
          type: number
          default: 3
          description: "Data-label / gene-annotation text size (default 3)."
        label_rotation:
          type: boolean
          default: false
          description: "Rotate x-axis labels by 45 degrees (or heatmap column labels)."
        show_grid:
          type: boolean
          default: false
          description: "Show major background grid lines."
        background:
          type: string
          enum: [white, transparent, dark]
          default: white
          description: "Figure background: white (default), transparent, or dark."
        font_family:
          type: string
          enum: [sans, serif]
          default: sans
          description: "Font family: sans (default) or serif."
        width:
          type: number
          default: 6
          description: "Figure width in inches (default 6)."
        height:
          type: number
          default: 6
          description: "Figure height in inches (default 6)."
        dpi:
          type: integer
          default: 300
          description: "Figure resolution in DPI (default 300)."
outputs:
  - artifact: node_metrics
    kind: table
    path: outputs/node_metrics.csv
    schema:
      columns: [gene, degree, betweenness, closeness, pagerank, component]
      types:
        gene: string
        degree: number
        betweenness: number
        closeness: number
        pagerank: number
        component: number
  - artifact: hub_genes
    kind: table
    path: outputs/hub_genes.csv
    schema:
      columns: [rank, gene, degree, betweenness, closeness, pagerank]
      types:
        rank: number
        gene: string
        degree: number
        betweenness: number
        closeness: number
        pagerank: number
  - artifact: module_genes
    kind: table
    path: outputs/module_genes.csv
    schema:
      columns: [module_id, module_size, genes]
      types:
        module_id: string
        module_size: number
  - artifact: ppi_summary
    kind: report
    path: outputs/ppi_summary.json
    schema:
      required_keys:
        - n_input_edges
        - n_edges
        - n_nodes
        - n_components
        - largest_component
        - score_cutoff
        - n_input_genes
        - n_genes_matched
        - warnings
  - artifact: network_plot
    kind: figure
    path: outputs/network_plot.png
environment:
  profile: bioa-omics
  r_version: ">=4.3"
  auto_create: true

dependencies:
  r_packages: [igraph, jsonlite]

---

# ppi_network_analysis

基于蛋白互作边表构建 PPI 网络，计算拓扑指标、hub 基因与连通模块并可视化。

## 何时使用

- 用户有 STRING 下载的 `9606.protein.links.detailed.v12.0.txt`（需先映射为基因符号，或使用 `9606.protein.info` 映射后的 geneA/geneB/combined_score 表），或任意 from/to/score 边表，要求构建 PPI 网络、找 hub 基因、模块或画网络图。
- 用户有一组候选基因/差异基因，希望映射到 PPI 网络中观察其在网络中的位置和连通模块（提供 `genes` 输入）。
- 不适用于：需要在线访问 STRING API 的实时查询（本技能离线运行，输入需为本地边表）；没有互作数据时不能凭空构建网络。

## 必须澄清的问题

- `palette`：分组配色方案（npg/lancet/nejm/jama/aaas/jco/okabe_ito），默认 `npg`；用户有偏好时按其选择。
- `edges`：列名需能被识别为基因对和分数；STRING 原始 `protein1/protein2/combined_score` 需要先用 STRING protein.info 映射为基因符号（可参考 `rfiles/PPI.R`）。
- `genes`：可选；若提供，仅对基因列表诱导子图分析，且表内 `log2FC` 列会用于网络图着色。
- `score_cutoff`：STRING combined_score 0–1000，默认 400（中等置信度）；设为 0 保留全部边。
- `hub_top_n`：默认输出前 20 个 hub 基因（按 degree 排序）。

## 产出

- `node_metrics`：`outputs/node_metrics.csv`，每个节点的 degree、betweenness、closeness、PageRank 和连通分量编号（可选附带 log2FC/group）。
- `hub_genes`：`outputs/hub_genes.csv`，按 degree 降序的 hub 基因列表。
- `module_genes`：`outputs/module_genes.csv`，每个连通分量的模块 ID、大小和基因列表（过滤掉小于 `min_component_size` 的分量）。
- `ppi_summary`：`outputs/ppi_summary.json`，输入/过滤后边数、节点数、连通分量数、最大分量大小、匹配基因数及警告。
- `network_plot`：`outputs/network_plot.png`，Fruchterman-Reingold 布局网络图，节点大小表示 degree，标签显示 top hub 基因。

## 结果解读

- degree/betweenness/closeness/PageRank 越高，节点越居于网络核心；hub 基因常见于模块枢纽，但 hub 不等于因果驱动基因。
- 连通分量（模块）可提示功能复合体/通路；结合模块内基因的功能富集（可用 `enrichment_analysis`）进一步解释。
- 若诱导子图中匹配基因很少或没有边，说明候选基因在所用置信度阈值下缺乏互作证据。

## 注意事项

- 基因符号统一去除首尾空白并转为大写，自环被移除；重复基因对保留最高 score。
- 边分数若不在 0–1000（如 0–1），`score_cutoff` 应相应调整；也可设为 0。
- igraph 的 betweenness/closeness 在大网络（>5000 节点）上较慢；本技能默认最多绘制 `max_plot_nodes` 个节点，但拓扑指标仍基于全部节点计算。
- 孤立节点在诱导子图前已存在于边表中；若某基因只出现在 `genes` 而不在边表中，会记录在 summary 的 `genes_not_in_network` 中。

## 可视化样式与多轮调整

- 所有图表支持 `style` 对象（可只传要修改的字段）：`theme` / `palette` / `font_size` / `label_size` / `label_rotation` / `show_grid` / `width` / `height` / `dpi`。
- 主题预设：`classic`（默认）、`minimal`、`nature`、`lancet`、`nejm`、`jama`、`aaas`、`jco`。
- 用户提出“换成 Nature 风格”“字体大一点”“旋转标签”“加网格”“换 Lancet 配色”“图调宽一点”等要求时，只修改对应的 `style` 字段，并沿用上次的输入与分析参数；统计分析结果保持不变。
- 执行后的 summary JSON 会记录实际生效的 `style` 与 `figures` 元数据，下一轮可直接在此基础上继续微调。

