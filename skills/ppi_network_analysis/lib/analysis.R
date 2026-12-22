# ppi_network_analysis :: core analysis library
# Entry point: run_ppi_network_analysis(inputs, params, output_dir)
# Source scripts: rfiles/PPI.R, advanced_ppi.R, network_constrained_ranking.R,
#                 rfiles/03_build_networks.R, 04_compute_network_features.R

.rda_resolve <- function(rel) {
  rel <- as.character(rel)[1]
  is_abs <- grepl("^(/|[A-Za-z]:[\\\\/])", rel)
  p <- if (is_abs) rel else file.path(Sys.getenv("BIOA_WORKSPACE"), rel)
  normalizePath(p, winslash = "/", mustWork = FALSE)
}

.rda_read_table <- function(path) {
  path <- .rda_resolve(path)
  if (!file.exists(path)) stop(sprintf("file not found: %s", path))
  probe <- readLines(path, n = 1L, warn = FALSE)
  if (!length(probe)) stop(sprintf("empty file: %s", path))
  sep <- if (grepl("\t", probe[1], fixed = TRUE)) "\t"
         else if (grepl(",", probe[1], fixed = TRUE)) ","
         else if (grepl(";", probe[1], fixed = TRUE)) ";"
         else ""
  utils::read.table(path, header = TRUE, sep = sep, quote = "\"",
                    comment.char = "", check.names = FALSE,
                    stringsAsFactors = FALSE, fill = TRUE,
                    na.strings = c("NA", "NaN", "null", ""),
                    fileEncoding = "UTF-8")
}

.rda_write_csv <- function(df, path) {
  dir.create(dirname(path), recursive = TRUE, showWarnings = FALSE)
  utils::write.csv(df, path, row.names = FALSE, na = "", fileEncoding = "UTF-8")
}

.rda_write_json <- function(obj, path) {
  js <- jsonlite::toJSON(obj, auto_unbox = TRUE, null = "null", na = "null",
                         digits = NA, pretty = TRUE)
  dir.create(dirname(path), recursive = TRUE, showWarnings = FALSE)
  writeLines(as.character(js), path, useBytes = TRUE)
}

.rda_find_col <- function(df, candidates, label) {
  hit <- candidates[candidates %in% names(df)]
  if (!length(hit)) {
    stop(sprintf("边表缺少 %s 列；可用列: %s", label, paste(names(df), collapse = ", ")))
  }
  hit[1]
}

run_ppi_network_analysis <- function(inputs, params, output_dir) {
  dir.create(output_dir, recursive = TRUE, showWarnings = FALSE)
  if (!requireNamespace("igraph", quietly = TRUE)) {
    stop("缺少 R 包 igraph，请先安装。")
  }
  score_cutoff <- as.numeric(params$score_cutoff)[1]
  hub_top_n <- as.integer(params$hub_top_n)[1]
  min_comp <- as.integer(params$min_component_size)[1]
  max_plot_nodes <- as.integer(params$max_plot_nodes)[1]
  warnings <- character(0)

  ed <- .rda_read_table(inputs$edges)
  a_col <- .rda_find_col(ed, c("geneA", "from", "from_gene", "source", "p1_name",
                               "protein1", "GeneA"), "基因A(geneA/from)")
  b_col <- .rda_find_col(ed, c("geneB", "to", "to_gene", "target", "p2_name",
                               "protein2", "GeneB"), "基因B(geneB/to)")
  s_col <- .rda_find_col(ed, c("combined_score", "score", "weight", "confidence"),
                         "边权重(combined_score/score)")

  ed <- data.frame(
    geneA = tolower(trimws(as.character(ed[[a_col]]))),
    geneB = tolower(trimws(as.character(ed[[b_col]]))),
    score = suppressWarnings(as.numeric(ed[[s_col]])),
    stringsAsFactors = FALSE
  )
  ed <- ed[nzchar(ed$geneA) & nzchar(ed$geneB) & !is.na(ed$score), , drop = FALSE]
  ed <- ed[ed$geneA != ed$geneB, , drop = FALSE]
  if (nrow(ed)) {
    g1 <- pmin(ed$geneA, ed$geneB)
    g2 <- pmax(ed$geneA, ed$geneB)
    key <- paste(g1, g2, sep = "||")
    o <- order(key)
    ed <- ed[o, , drop = FALSE]
    key <- key[o]
    agg <- do.call(rbind, lapply(split(seq_len(nrow(ed)), key), function(idx) {
      data.frame(geneA = ed$geneA[idx[1]], geneB = ed$geneB[idx[1]],
                 score = max(ed$score[idx], na.rm = TRUE), stringsAsFactors = FALSE)
    }))
    rownames(agg) <- NULL
    ed <- agg
  }
  n_input_edges <- nrow(ed)
  if (score_cutoff > 0) ed <- ed[ed$score >= score_cutoff, , drop = FALSE]
  if (!nrow(ed)) stop("按 score_cutoff 过滤后没有剩余边，请降低 score_cutoff 或检查边表。")

  # optional gene list / induced subgraph
  n_input_genes <- 0L
  n_genes_matched <- 0L
  gene_info <- NULL
  genes_not_in_network <- character(0)
  if (!is.null(inputs$genes) && !is.null(inputs$genes[[1]]) &&
      nzchar(as.character(inputs$genes)[1])) {
    gdf <- .rda_read_table(inputs$genes)
    gcol <- if ("gene" %in% names(gdf)) "gene" else if ("Gene" %in% names(gdf)) "Gene" else names(gdf)[1]
    gdf$gene <- tolower(trimws(as.character(gdf[[gcol]])))
    gdf <- gdf[nzchar(gdf$gene) & !is.na(gdf$gene), , drop = FALSE]
    gdf <- gdf[!duplicated(gdf$gene), , drop = FALSE]
    n_input_genes <- nrow(gdf)
    all_nodes <- unique(c(ed$geneA, ed$geneB))
    matched <- intersect(gdf$gene, all_nodes)
    n_genes_matched <- length(matched)
    genes_not_in_network <- setdiff(gdf$gene, all_nodes)
    if (length(matched) < 2) {
      stop("基因列表与 PPI 网络匹配的节点少于 2 个，无法构建诱导子图。")
    }
    # restrict edges to matched genes
    ed <- ed[ed$geneA %in% matched & ed$geneB %in% matched, , drop = FALSE]
    if (!nrow(ed)) stop("匹配的基因之间没有边，无法构建诱导子图。")
    gene_info <- gdf[gdf$gene %in% matched, , drop = FALSE]
  }

  ed$edge_confidence <- pmin(pmax(ed$score / 1000, 1e-6), 1)
  ed$distance_weight <- 1 / ed$edge_confidence
  graph <- igraph::graph_from_data_frame(
    ed[, c("geneA", "geneB", "score", "edge_confidence", "distance_weight")],
    directed = FALSE
  )
  # remove isolates if any
  graph <- igraph::delete_vertices(graph, igraph::V(graph)[igraph::degree(graph) == 0])

  n_nodes <- igraph::vcount(graph)
  n_edges <- igraph::ecount(graph)
  if (n_nodes < 2) stop("过滤后的网络节点少于 2 个。")

  deg <- igraph::degree(graph)
  bet <- igraph::betweenness(graph, directed = FALSE, weights = NA)
  clo <- igraph::closeness(graph, weights = NA)
  pr <- igraph::page_rank(graph, directed = FALSE)$vector
  comp <- igraph::components(graph)
  comp_id <- as.integer(comp$membership)

  node_df <- data.frame(
    gene = igraph::V(graph)$name,
    degree = as.numeric(deg),
    betweenness = as.numeric(bet),
    closeness = as.numeric(clo),
    pagerank = as.numeric(pr),
    component = comp_id,
    stringsAsFactors = FALSE
  )
  if (!is.null(gene_info)) {
    if ("log2FC" %in% names(gene_info)) {
      node_df$log2FC <- suppressWarnings(as.numeric(gene_info$log2FC[match(node_df$gene, gene_info$gene)]))
    } else if ("log2fc" %in% names(gene_info)) {
      node_df$log2FC <- suppressWarnings(as.numeric(gene_info$log2fc[match(node_df$gene, gene_info$gene)]))
    }
    if ("group" %in% names(gene_info)) {
      node_df$group <- as.character(gene_info$group[match(node_df$gene, gene_info$gene)])
    }
  }
  node_df <- node_df[order(-node_df$degree, -node_df$betweenness), , drop = FALSE]
  rownames(node_df) <- NULL
  .rda_write_csv(node_df, file.path(output_dir, "node_metrics.csv"))

  hubs <- head(node_df, max(1L, hub_top_n))
  hub_out <- data.frame(rank = seq_len(nrow(hubs)), gene = hubs$gene,
                        degree = hubs$degree, betweenness = hubs$betweenness,
                        closeness = hubs$closeness, pagerank = hubs$pagerank,
                        stringsAsFactors = FALSE)
  .rda_write_csv(hub_out, file.path(output_dir, "hub_genes.csv"))

  comp_list <- list()
  for (cid in seq_len(comp$no)) {
    sz <- sum(comp$membership == cid)
    if (sz < min_comp) next
    members <- names(comp$membership)[comp$membership == cid]
    comp_list[[length(comp_list) + 1L]] <- data.frame(
      module_id = paste0("module_", cid),
      module_size = sz,
      genes = paste(sort(members), collapse = ","),
      stringsAsFactors = FALSE
    )
  }
  if (length(comp_list)) {
    mod_df <- do.call(rbind, comp_list)
    mod_df <- mod_df[order(-mod_df$module_size), , drop = FALSE]
  } else {
    mod_df <- data.frame(module_id = character(0), module_size = integer(0),
                         genes = character(0), stringsAsFactors = FALSE)
  }
  .rda_write_csv(mod_df, file.path(output_dir, "module_genes.csv"))

  summary_obj <- list(
    n_input_edges = n_input_edges,
    n_edges = n_edges,
    n_nodes = n_nodes,
    n_components = comp$no,
    largest_component = max(comp$csize),
    score_cutoff = score_cutoff,
    n_input_genes = n_input_genes,
    n_genes_matched = n_genes_matched,
    genes_not_in_network = head(genes_not_in_network, 100),
    top_hub_genes = head(hub_out$gene, 10),
    warnings = warnings
  )
  .rda_write_json(summary_obj, file.path(output_dir, "ppi_summary.json"))

  # ---- network plot ----
  plot_graph <- graph
  if (n_nodes > max_plot_nodes) {
    top_nodes <- head(node_df$gene, max_plot_nodes)
    plot_graph <- igraph::induced_subgraph(graph, vids = top_nodes)
    warnings <- c(warnings, sprintf("节点数 %d 超过 max_plot_nodes=%d，网络图仅绘制 top %d 节点。",
                                    n_nodes, max_plot_nodes, max_plot_nodes))
  }
  set.seed(1024)
  lay <- igraph::layout_with_fr(plot_graph)
  vdeg <- igraph::degree(plot_graph)
  vcomp <- igraph::components(plot_graph)$membership
  cols <- if (!is.null(node_df$log2FC) && any(!is.na(node_df$log2FC))) {
    lf <- node_df$log2FC[match(igraph::V(plot_graph)$name, node_df$gene)]
    lf[is.na(lf)] <- 0
    lim <- max(abs(lf), 1)
    # map to blue-white-red
    ramp <- grDevices::colorRampPalette(c("#3B4CC0", "#F7F7F7", "#B40426"))(101)
    idx <- round((pmin(pmax(lf / lim, -1), 1) + 1) / 2 * 100) + 1
    ramp[idx]
  } else {
    pal <- bioa_palette_from_params(params, max(vcomp))
    pal[vcomp]
  }
  style <- bioa_style_from_params(params)
  bioa_open_device_from_params(file.path(output_dir, "network_plot.png"), params)
  on.exit(grDevices::dev.off(), add = TRUE)
  oldpar <- graphics::par(mar = c(1, 1, 3, 1))
  on.exit(graphics::par(oldpar), add = TRUE)
  igraph::plot.igraph(
    plot_graph, layout = lay,
    vertex.color = cols,
    vertex.size = pmin(4 + sqrt(vdeg) * 2.5, 16),
    vertex.label = ifelse(igraph::V(plot_graph)$name %in% head(hub_out$gene, 20),
                          igraph::V(plot_graph)$name, NA),
    vertex.label.cex = max(0.4, style$label_size / 5),
    vertex.label.color = "black",
    vertex.frame.color = "white",
    edge.color = grDevices::adjustcolor("grey60", 0.5),
    edge.width = 0.7,
    main = "PPI network (node size = degree)"
  )
  grDevices::dev.off()
  on.exit()

  cat(sprintf("[ppi_network_analysis] nodes=%d edges=%d components=%d\n",
              n_nodes, n_edges, comp$no))
  invisible(summary_obj)
}
