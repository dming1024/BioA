# deg_heatmap :: core analysis library
#
# Entry point: run_deg_heatmap(inputs, params, output_dir)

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

.rda_parse_group <- function(group_path) {
  df <- .rda_read_table(group_path)
  cn <- tolower(colnames(df))
  if (!all(c("sample", "group") %in% cn)) {
    stop(sprintf("group table must have columns sample/group; found: %s",
                 paste(colnames(df), collapse = ", ")))
  }
  data.frame(
    sample = as.character(df[[match("sample", cn)]]),
    group = as.character(df[[match("group", cn)]]),
    stringsAsFactors = FALSE
  )
}

.rda_parse_de <- function(de_path) {
  df <- .rda_read_table(de_path)
  cn <- tolower(colnames(df))
  need <- c("gene", "logfc", "pvalue", "padj")
  if (!all(need %in% cn)) {
    stop(sprintf("de_result must have columns gene, logFC, pvalue, padj; found: %s",
                 paste(colnames(df), collapse = ", ")))
  }
  data.frame(
    gene = as.character(df[[match("gene", cn)]]),
    logFC = suppressWarnings(as.numeric(df[[match("logfc", cn)]])),
    pvalue = suppressWarnings(as.numeric(df[[match("pvalue", cn)]])),
    padj = suppressWarnings(as.numeric(df[[match("padj", cn)]])),
    stringsAsFactors = FALSE
  )
}

.rda_row_zscore <- function(mat) {
  mu <- rowMeans(mat)
  sdev <- apply(mat, 1L, stats::sd)
  z <- sweep(mat, 1L, mu, "-")
  for (i in seq_len(nrow(z))) {
    if (is.finite(sdev[i]) && sdev[i] > 0) {
      z[i, ] <- z[i, ] / sdev[i]
    } else {
      z[i, ] <- 0
    }
  }
  z[!is.finite(z)] <- 0
  z
}

.rda_draw_deg_heatmap <- function(mat, meta, caption, path,
                                  cluster_rows = TRUE, cluster_cols = TRUE,
                                  palette = "npg", params = NULL) {
  style <- bioa_style_from_params(params)
  pal_name <- if (!is.null(params)) style$palette else palette
  ann <- data.frame(group = as.character(meta$group), row.names = meta$sample,
                    stringsAsFactors = FALSE)
  groups <- sort(unique(as.character(meta$group)))
  pal <- stats::setNames(bioa_palette(pal_name, length(groups)), groups)
  ann_colors <- list(group = pal)
  heat_cols <- grDevices::colorRampPalette(c("#2166ac", "white", "#b2182b"))(100)
  if (requireNamespace("pheatmap", quietly = TRUE)) {
    if (is.null(params)) bioa_open_device(path) else bioa_open_device_from_params(path, params)
    ok <- tryCatch({
      pheatmap::pheatmap(
        mat,
        color = heat_cols,
        annotation_col = ann,
        annotation_colors = ann_colors,
        cluster_rows = isTRUE(cluster_rows),
        cluster_cols = isTRUE(cluster_cols),
        show_rownames = nrow(mat) <= 80L,
        show_colnames = ncol(mat) <= 80L,
        fontsize = style$font_size,
        fontsize_row = max(6, style$label_size * 3),
        fontsize_col = max(7, style$font_size - 2),
        border_color = NA,
        angle_col = if (isTRUE(style$label_rotation)) 45 else 0,
        main = caption,
        silent = FALSE
      )
      TRUE
    }, error = function(e) FALSE)
    grDevices::dev.off()
    if (ok) return(invisible(TRUE))
  }
  if (is.null(params)) bioa_open_device(path) else bioa_open_device_from_params(path, params)
  on.exit(grDevices::dev.off(), add = TRUE)
  graphics::heatmap(
    mat,
    scale = "none",
    cluster_rows = isTRUE(cluster_rows),
    cluster_cols = isTRUE(cluster_cols),
    ColSideColors = pal[as.character(meta$group)][match(colnames(mat), meta$sample)],
    main = caption,
    margins = c(8, 8),
    cexRow = max(0.5, style$font_size / 20),
    cexCol = max(0.5, style$font_size / 18)
  )
  grDevices::dev.off()
  on.exit()
  invisible(TRUE)
}

run_deg_heatmap <- function(inputs, params, output_dir) {
  counts_df <- .rda_read_table(inputs$counts)
  if (ncol(counts_df) < 2L) stop("counts matrix needs a gene-id column plus sample columns")
  genes_all <- as.character(counts_df[[1L]])
  mat <- as.matrix(counts_df[, -1L, drop = FALSE])
  storage.mode(mat) <- "double"
  rownames(mat) <- make.unique(genes_all)
  if (any(!is.finite(mat))) stop("counts matrix contains non-numeric or missing values")
  if (any(mat < 0)) stop("counts matrix contains negative values")

  warnings <- character(0)
  if (any(abs(mat - round(mat)) > 1e-8)) {
    warnings <- c(warnings,
      "counts matrix contains non-integer values; log2-CPM is applied as if counts were integer")
  }

  meta <- .rda_parse_group(inputs$group)
  if (anyDuplicated(meta$sample)) stop("duplicate sample ids in group table")
  missing_cols <- setdiff(meta$sample, colnames(mat))
  if (length(missing_cols)) {
    stop(sprintf("group samples missing from counts columns: %s",
                 paste(missing_cols, collapse = ", ")))
  }
  if (nrow(meta) < 2L) stop("at least 2 samples are required for a heatmap")
  mat <- mat[, meta$sample, drop = FALSE]

  de <- .rda_parse_de(inputs$de_result)
  de <- de[!duplicated(de$gene), , drop = FALSE]

  lfc_cut <- as.numeric(params$lfc_cutoff)[1]
  if (!is.finite(lfc_cut)) lfc_cut <- 1.0
  padj_cut <- as.numeric(params$padj_cutoff)[1]
  if (!is.finite(padj_cut)) padj_cut <- 0.05
  top_n <- as.integer(params$top_n)[1]
  if (!is.finite(top_n) || top_n < 1L) top_n <- 30L
  scale_mode <- as.character(params$scale)[1]
  if (!scale_mode %in% c("zscore", "none")) scale_mode <- "zscore"
  cluster_genes <- if (is.null(params$cluster_genes)) TRUE else isTRUE(params$cluster_genes)
  cluster_samples <- if (is.null(params$cluster_samples)) TRUE else isTRUE(params$cluster_samples)

  lib <- colSums(mat)
  if (any(lib <= 0)) stop("one or more samples have zero library size; cannot compute CPM")
  logcpm <- log2(sweep(mat, 2L, lib, "/") * 1e6 + 1)

  common <- intersect(de$gene, rownames(logcpm))
  if (!length(common)) stop("no gene ids shared between de_result and counts matrix")
  de <- de[de$gene %in% common, , drop = FALSE]
  sig <- !is.na(de$padj) & de$padj < padj_cut &
    !is.na(de$logFC) & abs(de$logFC) > lfc_cut
  n_sig <- sum(sig)
  n_up <- sum(sig & de$logFC > 0)
  n_down <- sum(sig & de$logFC < 0)
  if (n_sig == 0L) {
    warnings <- c(warnings,
      "no genes passed padj/lfc thresholds; showing top genes by significance as exploratory")
  }
  if (n_sig > 0L && n_sig < top_n) {
    warnings <- c(warnings, sprintf(
      "only %d significant genes passed thresholds; filled remaining slots by significance",
      n_sig))
  }
  ord <- order(!sig, de$padj, de$pvalue, -abs(de$logFC), na.last = TRUE)
  ord <- ord[seq_len(min(top_n, length(ord)))]
  selected <- de[ord, , drop = FALSE]
  selected$direction <- ifelse(sig[ord], ifelse(selected$logFC > 0, "up", "down"), "ns")
  .rda_write_csv(selected, file.path(output_dir, "deg_genes.csv"))

  sub <- logcpm[selected$gene, meta$sample, drop = FALSE]
  if (scale_mode == "zscore") {
    sub <- .rda_row_zscore(sub)
  }
  sub[!is.finite(sub)] <- 0

  caption <- sprintf("Top %d DEGs (%s, log2-CPM)", nrow(sub),
                     if (scale_mode == "zscore") "row z-score" else "unscaled")
  .rda_draw_deg_heatmap(sub, meta, caption, file.path(output_dir, "deg_heatmap.png"),
                        cluster_rows = cluster_genes, cluster_cols = cluster_samples,
                        palette = as.character(params$palette)[1],
                        params = params)

  summary_obj <- list(
    n_genes_input = nrow(counts_df),
    n_de_genes_matched = nrow(de),
    n_significant = as.integer(n_sig),
    n_up = as.integer(n_up),
    n_down = as.integer(n_down),
    n_plotted = nrow(selected),
    top_n = top_n,
    lfc_cutoff = lfc_cut,
    padj_cutoff = padj_cut,
    scale = scale_mode,
    cluster_genes = cluster_genes,
    cluster_samples = cluster_samples,
    warnings = as.list(warnings)
  )
  .rda_write_json(summary_obj, file.path(output_dir, "deg_heatmap_summary.json"))
  cat(sprintf("[deg_heatmap] plotted=%d significant=%d warnings=%d\n",
              nrow(selected), n_sig, length(warnings)))
  invisible(summary_obj)
}
