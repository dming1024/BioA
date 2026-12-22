# drug_response_correlation :: core analysis library
# Entry point: run_drug_response_correlation(inputs, params, output_dir)
# Source scripts: ipynb_notebook/gsva_ic50.ipynb, rfiles/drug_response_rnaseq.R,
#                 ipynb_notebook/cell_panel_screening.ipynb, projectIbrutinib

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

.rda_find_col <- function(df, cands, label, required = TRUE) {
  nm <- tolower(names(df))
  idx <- which(nm %in% tolower(cands))
  if (length(idx)) return(names(df)[idx[1]])
  if (required) {
    stop(sprintf("drug_response 缺少 %s 列；可用列: %s", label, paste(names(df), collapse = ", ")))
  }
  NA_character_
}

.rda_norm_id <- function(x) {
  gsub("[^A-Za-z0-9]+", "", toupper(as.character(x)))
}

.rda_read_gmt <- function(path) {
  path <- .rda_resolve(path)
  if (!file.exists(path)) stop(sprintf("GMT 文件不存在: %s", path))
  lines <- readLines(path, warn = FALSE)
  lines <- lines[nzchar(trimws(lines))]
  sets <- list()
  for (ln in lines) {
    parts <- strsplit(ln, "\t", fixed = TRUE)[[1]]
    if (length(parts) < 3) next
    genes <- trimws(parts[-(1:2)])
    genes <- genes[nzchar(genes)]
    if (length(genes)) sets[[parts[1]]] <- unique(genes)
  }
  sets
}

run_drug_response_correlation <- function(inputs, params, output_dir) {
  dir.create(output_dir, recursive = TRUE, showWarnings = FALSE)
  method <- as.character(params$method)[1]
  min_cells <- as.integer(params$min_cell_lines)[1]
  min_set_size <- as.integer(params$min_set_size)[1]
  padj_cut <- as.numeric(params$padj_cutoff)[1]
  top_n <- as.integer(params$top_n)[1]
  warnings <- character(0)

  expr_df <- .rda_read_table(inputs$expression)
  if (ncol(expr_df) < 3) stop("表达矩阵至少需要基因列和两个细胞系列。")
  genes <- as.character(expr_df[[1]])
  expr_mat <- as.matrix(expr_df[, -1, drop = FALSE])
  storage.mode(expr_mat) <- "double"
  rownames(expr_mat) <- genes
  expr_mat <- expr_mat[rowSums(is.na(expr_mat)) < ncol(expr_mat), , drop = FALSE]
  if (!nrow(expr_mat)) stop("表达矩阵没有有效基因行。")

  dr <- .rda_read_table(inputs$drug_response)
  cl_col <- as.character(params$cell_line_col)[1]
  dr_col <- as.character(params$drug_col)[1]
  resp_col <- as.character(params$response_col)[1]
  if (!nzchar(cl_col)) cl_col <- .rda_find_col(dr, c("cell_line", "cell_line_name",
    "cellline", "cclnames", "cell", "sample", "depmap_id"), "细胞系")
  if (!nzchar(dr_col)) dr_col <- .rda_find_col(dr, c("drug", "drug_name", "compound",
    "drugname"), "药物")
  if (!nzchar(resp_col)) resp_col <- .rda_find_col(dr, c("ln_ic50", "ic50", "auc",
    "response", "value", "sensitivity"), "药物反应值")
  if (!cl_col %in% names(dr)) stop(sprintf("drug_response 中不存在细胞系列 '%s'。", cl_col))
  if (!dr_col %in% names(dr)) stop(sprintf("drug_response 中不存在药物列 '%s'。", dr_col))
  if (!resp_col %in% names(dr)) stop(sprintf("drug_response 中不存在反应值列 '%s'。", resp_col))

  dr$cell_line <- as.character(dr[[cl_col]])
  dr$drug <- as.character(dr[[dr_col]])
  dr$response <- suppressWarnings(as.numeric(dr[[resp_col]]))
  dr <- dr[!is.na(dr$response) & !is.na(dr$cell_line) & !is.na(dr$drug) &
             nzchar(dr$cell_line) & nzchar(dr$drug), , drop = FALSE]
  drug_filter <- as.character(params$drug_name)[1]
  if (nzchar(drug_filter)) {
    dr <- dr[tolower(dr$drug) == tolower(drug_filter), , drop = FALSE]
    if (!nrow(dr)) stop(sprintf("drug_response 中没有药物 '%s' 的记录。", drug_filter))
  }
  if (!nrow(dr)) stop("drug_response 表没有有效记录。")

  # match expression columns to cell lines (exact then normalized)
  expr_cells <- colnames(expr_mat)
  all_drug_cells <- unique(dr$cell_line)
  exact <- intersect(all_drug_cells, expr_cells)
  expr_norm <- .rda_norm_id(expr_cells)
  drug_norm <- .rda_norm_id(all_drug_cells)
  map_df <- data.frame(drug_cell = all_drug_cells,
                       expr_cell = NA_character_, stringsAsFactors = FALSE)
  match_exact <- match(all_drug_cells, expr_cells)
  map_df$expr_cell <- ifelse(!is.na(match_exact), expr_cells[match_exact], NA_character_)
  need <- is.na(map_df$expr_cell)
  if (any(need)) {
    # unique normalized matching only
    norm_map <- tapply(expr_cells, expr_norm, function(z) if (length(z) == 1) z else NA_character_)
    nm <- norm_map[drug_norm[need]]
    vals <- as.character(nm)
    vals[is.na(vals)] <- NA_character_
    map_df$expr_cell[need] <- vals
  }
  map_df <- map_df[!is.na(map_df$expr_cell), , drop = FALSE]
  if (!nrow(map_df)) {
    stop("药物反应表与表达矩阵没有匹配的细胞系名称（精确或标准化匹配均失败）。")
  }
  matched_expr_cells <- unique(map_df$expr_cell)
  if (length(matched_expr_cells) < min_cells) {
    stop(sprintf("匹配到的细胞系数=%d 小于 min_cell_lines=%d。",
                 length(matched_expr_cells), min_cells))
  }

  # build cell-line keyed response list
  dr_mapped <- merge(dr, map_df, by.x = "cell_line", by.y = "drug_cell", all = FALSE)
  dr_mapped <- dr_mapped[!duplicated(dr_mapped[, c("drug", "expr_cell")]), , drop = FALSE]

  # precompute gene z-scores across matched cell lines
  sub_expr <- expr_mat[, matched_expr_cells, drop = FALSE]
  gene_means <- rowMeans(sub_expr, na.rm = TRUE)
  gene_sds <- apply(sub_expr, 1, stats::sd, na.rm = TRUE)
  z_mat <- (sub_expr - gene_means) / ifelse(is.na(gene_sds) | gene_sds == 0, NA_real_, gene_sds)
  z_mat <- z_mat[!is.na(gene_sds) & gene_sds > 0, , drop = FALSE]

  # optional gene sets
  gsets <- list()
  if (!is.null(inputs$gene_sets) && nzchar(as.character(inputs$gene_sets)[1])) {
    gsets <- .rda_read_gmt(inputs$gene_sets)
    if (!length(gsets)) warnings <- c(warnings, "GMT 文件为空，未进行 gene set 评分。")
  }
  gs_scores <- list()
  if (length(gsets)) {
    for (gs in names(gsets)) {
      g <- intersect(toupper(trimws(gsets[[gs]])), toupper(rownames(z_mat)))
      if (length(g) < min_set_size) next
      rows <- match(g, toupper(rownames(z_mat)))
      gs_scores[[gs]] <- colMeans(z_mat[rows, , drop = FALSE], na.rm = TRUE)
    }
    if (!length(gs_scores)) warnings <- c(warnings, "没有 gene set 满足 min_set_size，未生成 geneset 相关结果。")
  }

  drugs <- unique(dr_mapped$drug)
  res_list <- list()
  n_tested_features <- 0L
  for (dg in drugs) {
    sub <- dr_mapped[dr_mapped$drug == dg, , drop = FALSE]
    cells <- sub$expr_cell
    cells <- cells[cells %in% colnames(z_mat)]
    sub <- sub[sub$expr_cell %in% cells, , drop = FALSE]
    sub <- sub[!duplicated(sub$expr_cell), , drop = FALSE]
    if (nrow(sub) < min_cells) {
      warnings <- c(warnings, sprintf("药物 %s 匹配细胞系不足 (%d < %d)，跳过。",
                                      dg, nrow(sub), min_cells))
      next
    }
    cells_use <- colnames(z_mat)[colnames(z_mat) %in% sub$expr_cell]
    y <- sub$response[match(cells_use, sub$expr_cell)]
    ok_y <- !is.na(y)
    cells_use <- cells_use[ok_y]; y <- y[ok_y]
    if (length(cells_use) < min_cells) next

    # gene-level correlations
    gene_rows <- list()
    for (gi in seq_len(nrow(z_mat))) {
      x <- z_mat[gi, cells_use]
      ok <- !is.na(x) & !is.na(y)
      if (sum(ok) < min_cells) next
      xv <- x[ok]; yv <- y[ok]
      if (stats::sd(xv) == 0 || stats::sd(yv) == 0) next
      ct <- tryCatch(suppressWarnings(stats::cor.test(xv, yv, method = method)),
                     error = function(e) NULL)
      if (is.null(ct)) next
      gene_rows[[length(gene_rows) + 1L]] <- data.frame(
        drug = dg, feature = rownames(z_mat)[gi], feature_type = "gene",
        n_cell_lines = sum(ok), correlation = as.numeric(ct$estimate),
        pvalue = as.numeric(ct$p.value), stringsAsFactors = FALSE)
    }
    # geneset-level correlations
    gs_rows <- list()
    for (gs in names(gs_scores)) {
      x <- gs_scores[[gs]][cells_use]
      ok <- !is.na(x) & !is.na(y)
      if (sum(ok) < min_cells) next
      xv <- x[ok]; yv <- y[ok]
      if (stats::sd(xv) == 0 || stats::sd(yv) == 0) next
      ct <- tryCatch(suppressWarnings(stats::cor.test(xv, yv, method = method)),
                     error = function(e) NULL)
      if (is.null(ct)) next
      gs_rows[[length(gs_rows) + 1L]] <- data.frame(
        drug = dg, feature = gs, feature_type = "geneset",
        n_cell_lines = sum(ok), correlation = as.numeric(ct$estimate),
        pvalue = as.numeric(ct$p.value), stringsAsFactors = FALSE)
    }
    comb <- do.call(rbind, c(gene_rows, gs_rows))
    if (!is.null(comb) && nrow(comb)) {
      comb$padj <- stats::p.adjust(comb$pvalue, method = "BH")
      res_list[[length(res_list) + 1L]] <- comb
      n_tested_features <- n_tested_features + nrow(comb)
    }
  }
  if (!length(res_list)) stop("没有任何药物完成相关性检验，请检查数据与 min_cell_lines。")
  res <- do.call(rbind, res_list)
  rownames(res) <- NULL
  res <- res[order(res$padj, -abs(res$correlation)), c(
    "drug", "feature", "feature_type", "n_cell_lines", "correlation",
    "pvalue", "padj"), drop = FALSE]
  .rda_write_csv(res, file.path(output_dir, "correlation_results.csv"))

  n_sig <- sum(!is.na(res$padj) & res$padj < padj_cut)
  summary_obj <- list(
    method = method,
    response_col = resp_col,
    cell_line_col = cl_col,
    drug_col = dr_col,
    n_drugs = length(unique(res$drug)),
    n_cell_lines_matched = length(matched_expr_cells),
    n_genes_tested = length(unique(res$feature[res$feature_type == "gene"])),
    n_genesets_tested = length(unique(res$feature[res$feature_type == "geneset"])),
    n_features_tested = nrow(res),
    n_significant = n_sig,
    padj_cutoff = padj_cut,
    top_significant = head(res[res$padj < padj_cut, c("drug", "feature", "correlation", "padj"), drop = FALSE], 10),
    warnings = warnings
  )
  .rda_write_json(summary_obj, file.path(output_dir, "drug_response_summary.json"))

  # ---- plot ----
  res_plot <- res[!is.na(res$correlation), , drop = FALSE]
  res_plot <- res_plot[order(-abs(res_plot$correlation)), , drop = FALSE]
  res_plot <- head(res_plot, max(1L, top_n))
  res_plot$direction <- ifelse(res_plot$correlation >= 0, "Positive", "Negative")
  res_plot$label <- paste0(res_plot$drug, " | ", res_plot$feature)
  res_plot$label <- factor(res_plot$label, levels = rev(unique(res_plot$label)))
  style <- bioa_style_from_params(params)
  sem <- bioa_semantic_colors(style$palette)
  p <- ggplot2::ggplot(res_plot, ggplot2::aes(x = correlation, y = label, fill = direction)) +
    ggplot2::geom_col(width = 0.7) +
    ggplot2::scale_fill_manual(values = c(Positive = sem[["positive"]],
                                          Negative = sem[["negative"]])) +
    ggplot2::geom_vline(xintercept = 0, color = "grey40") +
    ggplot2::labs(x = paste0("Correlation (", method, ")"), y = "",
                  title = "Top drug-response correlations") +
    bioa_theme_from_params(params) +
    ggplot2::theme(axis.text.y = ggplot2::element_text(size = 8),
                   legend.title = ggplot2::element_blank())
  bioa_save_from_params(p, file.path(output_dir, "top_correlations.png"), params)

  cat(sprintf("[drug_response_correlation] drugs=%d cells=%d features=%d significant=%d\n",
              summary_obj$n_drugs, summary_obj$n_cell_lines_matched,
              nrow(res), n_sig))
  invisible(summary_obj)
}
