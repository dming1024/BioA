# crispr_screen_qc :: core analysis library
# Entry point: run_crispr_screen_qc(inputs, params, output_dir)
# Source script: rfiles/sgRNA_count_QC.R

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

.rda_gini <- function(x, zero_def = 0) {
  x <- as.numeric(x)
  x <- x[!is.na(x) & x > zero_def]
  if (!length(x)) return(NA_real_)
  x <- sort(x)
  n <- length(x)
  sum((2 * seq_len(n) - n - 1) * x) / (n * sum(x))
}

.rda_pick <- function(df, cands) {
  nm <- tolower(names(df))
  idx <- which(nm %in% tolower(cands))
  if (length(idx)) names(df)[idx[1]] else NA_character_
}

run_crispr_screen_qc <- function(inputs, params, output_dir) {
  dir.create(output_dir, recursive = TRUE, showWarnings = FALSE)
  if (!requireNamespace("ggplot2", quietly = TRUE) ||
      !requireNamespace("gridExtra", quietly = TRUE)) {
    stop("需要 R 包 ggplot2 和 gridExtra。")
  }
  zero_def <- as.numeric(params$zero_definition)[1]
  top_n_plot <- as.integer(params$top_n_plot)[1]
  warnings <- character(0)

  cs <- .rda_read_table(inputs$count_summary)
  cnt <- .rda_read_table(inputs$counts)

  label_col <- .rda_pick(cs, c("label", "sample", "name"))
  reads_col <- .rda_pick(cs, c("reads", "total_reads"))
  mapped_col <- .rda_pick(cs, c("mapped", "mapped_reads"))
  gini_col <- .rda_pick(cs, c("giniindex", "gini_index", "gini"))
  zero_col <- .rda_pick(cs, c("zerocounts", "zero_counts", "zeros"))
  if (is.na(label_col) || is.na(reads_col) || is.na(mapped_col)) {
    stop("countsummary 缺少必需列（Label/Reads/Mapped）。")
  }

  # identify numeric sample columns in counts (skip first sgRNA ID column)
  if (ncol(cnt) < 2) stop("counts 表至少需要 sgRNA ID 列和一个样本列。")
  numeric_cols <- names(cnt)[-1][vapply(cnt[, -1, drop = FALSE], is.numeric, logical(1))]
  non_numeric <- setdiff(names(cnt)[-1], numeric_cols)
  if (length(non_numeric)) {
    warnings <- c(warnings, sprintf("counts 表中以下非数值列被忽略: %s",
                                    paste(non_numeric, collapse = ", ")))
  }
  if (!length(numeric_cols)) stop("counts 表中没有数值型样本列。")
  cnt_mat <- as.matrix(cnt[, numeric_cols, drop = FALSE])
  storage.mode(cnt_mat) <- "double"
  cnt_mat[is.na(cnt_mat)] <- 0
  n_sgRNA <- nrow(cnt_mat)

  labels <- as.character(cs[[label_col]])
  reads <- suppressWarnings(as.numeric(cs[[reads_col]]))
  mapped <- suppressWarnings(as.numeric(cs[[mapped_col]]))
  gini <- if (!is.na(gini_col)) suppressWarnings(as.numeric(cs[[gini_col]])) else rep(NA_real_, nrow(cs))
  zc <- if (!is.na(zero_col)) suppressWarnings(as.numeric(cs[[zero_col]])) else rep(NA_real_, nrow(cs))

  # fill missing gini/zero from counts when possible
  for (i in seq_len(nrow(cs))) {
    lbl <- labels[i]
    if (!lbl %in% colnames(cnt_mat)) next
    if (is.na(gini[i])) gini[i] <- .rda_gini(cnt_mat[, lbl], zero_def)
    if (is.na(zc[i])) zc[i] <- sum(cnt_mat[, lbl] <= zero_def, na.rm = TRUE)
  }

  unmapped <- pmax(reads - mapped, 0)
  mapping_rate <- ifelse(!is.na(reads) & reads > 0, mapped / reads, NA_real_)
  med_reads <- apply(cnt_mat, 2, stats::median, na.rm = TRUE)
  mean_reads <- apply(cnt_mat, 2, mean, na.rm = TRUE)

  qc <- data.frame(
    label = labels,
    reads = reads,
    mapped = mapped,
    unmapped = unmapped,
    mapping_rate = mapping_rate,
    gini_index = gini,
    zero_counts = zc,
    median_reads = as.numeric(med_reads[match(labels, colnames(cnt_mat))]),
    mean_reads = as.numeric(mean_reads[match(labels, colnames(cnt_mat))]),
    stringsAsFactors = FALSE
  )
  .rda_write_csv(qc, file.path(output_dir, "qc_summary.csv"))

  summary_obj <- list(
    n_samples = nrow(qc),
    n_sgRNAs = n_sgRNA,
    count_samples = colnames(cnt_mat),
    mean_mapping_rate = if (all(is.na(qc$mapping_rate))) NA_real_ else mean(qc$mapping_rate, na.rm = TRUE),
    mean_gini_index = if (all(is.na(qc$gini_index))) NA_real_ else mean(qc$gini_index, na.rm = TRUE),
    mean_zero_counts = if (all(is.na(qc$zero_counts))) NA_real_ else mean(qc$zero_counts, na.rm = TRUE),
    warnings = warnings
  )
  .rda_write_json(summary_obj, file.path(output_dir, "crispr_qc_summary.json"))

  # ---- mapping plot ----
  long_map <- rbind(
    data.frame(label = qc$label, group = "Mapped", reads = qc$mapped, stringsAsFactors = FALSE),
    data.frame(label = qc$label, group = "Unmapped", reads = qc$unmapped, stringsAsFactors = FALSE)
  )
  long_map$label <- factor(long_map$label, levels = rev(qc$label))
  rate_df <- qc
  rate_df$label <- factor(rate_df$label, levels = rev(qc$label))
  p1 <- ggplot2::ggplot(long_map, ggplot2::aes(x = label, y = reads, fill = group)) +
    ggplot2::geom_col(width = 0.8, position = ggplot2::position_stack(reverse = TRUE)) +
    ggplot2::geom_text(data = rate_df,
                       ggplot2::aes(x = label, y = mapped / 2,
                                    label = sprintf("%.1f%%", 100 * mapping_rate)),
                       inherit.aes = FALSE,
                       size = bioa_style_from_params(params)$label_size) +
    ggplot2::scale_fill_manual(values = c(Mapped = "#4DBBD5", Unmapped = "#BDBDBD")) +
    ggplot2::labs(x = "", y = "Reads", title = "Read mapping rate") +
    bioa_theme_from_params(params) +
    ggplot2::theme(axis.text.x = ggplot2::element_text(angle = 90, hjust = 1,
                                                       vjust = 0.5, size = 9),
                   legend.title = ggplot2::element_blank())
  bioa_save_from_params(p1, file.path(output_dir, "mapping_rate.png"), params)

  # ---- uniformity plot ----
  qc_ord <- qc
  qc_ord$label <- factor(qc_ord$label, levels = rev(qc$label))
  p2 <- ggplot2::ggplot(qc_ord, ggplot2::aes(x = label, y = gini_index)) +
    ggplot2::geom_col(fill = "#E64B35", width = 0.7) +
    ggplot2::labs(x = "", y = "Gini index", title = "Library uniformity (Gini index)") +
    bioa_theme_from_params(params) +
    ggplot2::theme(axis.text.x = ggplot2::element_text(angle = 90, hjust = 1,
                                                       vjust = 0.5, size = 9))
  p3 <- ggplot2::ggplot(qc_ord, ggplot2::aes(x = label, y = zero_counts)) +
    ggplot2::geom_col(fill = "#4DBBD5", width = 0.7) +
    ggplot2::labs(x = "", y = "Zero-count sgRNAs", title = "sgRNAs with zero counts") +
    bioa_theme_from_params(params) +
    ggplot2::theme(axis.text.x = ggplot2::element_text(angle = 90, hjust = 1,
                                                       vjust = 0.5, size = 9))
  bioa_open_device_from_params(file.path(output_dir, "uniformity.png"), params)
  gridExtra::grid.arrange(p2, p3, ncol = 1)
  grDevices::dev.off()

  # ---- count distribution ----
  use_samples <- head(colnames(cnt_mat), max(1L, top_n_plot))
  sub_mat <- as.data.frame(cnt_mat[, use_samples, drop = FALSE])
  long_cnt <- do.call(rbind, lapply(use_samples, function(s) {
    data.frame(sample = s, value = log2(pmax(sub_mat[[s]], 0) + 1),
               stringsAsFactors = FALSE)
  }))
  long_cnt$sample <- factor(long_cnt$sample, levels = use_samples)
  sample_levels <- levels(long_cnt$sample)
  sample_pal <- stats::setNames(
    bioa_palette_from_params(params, length(sample_levels)), sample_levels)
  p4 <- ggplot2::ggplot(long_cnt, ggplot2::aes(x = sample, y = value, fill = sample)) +
    ggplot2::geom_boxplot(outlier.size = 0.3, width = 0.65) +
    ggplot2::scale_fill_manual(values = sample_pal, drop = FALSE) +
    ggplot2::labs(x = "", y = "log2(sgRNA count + 1)",
                  title = "sgRNA count distribution") +
    bioa_theme_from_params(params) +
    ggplot2::theme(legend.position = "none",
                   axis.text.x = ggplot2::element_text(angle = 90, hjust = 1,
                                                      vjust = 0.5, size = 9))
  bioa_save_from_params(p4, file.path(output_dir, "count_distribution.png"), params)

  cat(sprintf("[crispr_screen_qc] samples=%d sgRNAs=%d mean_mapping=%.3f\n",
              nrow(qc), n_sgRNA, summary_obj$mean_mapping_rate))
  invisible(summary_obj)
}
