# methylation_dmr_analysis :: core analysis library
# Entry point: run_methylation_dmr_analysis(inputs, params, output_dir)
# Source scripts: rfiles/WGBS_volcano.R, WGBS_heatmap.R, WGBS_PCA.R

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

.rda_read_dmr <- function(path) {
  path <- .rda_resolve(path)
  if (!file.exists(path)) stop(sprintf("file not found: %s", path))
  probe <- readLines(path, n = 2L, warn = FALSE)
  if (!length(probe)) stop(sprintf("empty file: %s", path))
  sep <- if (grepl("\t", probe[1], fixed = TRUE)) "\t"
         else if (grepl(",", probe[1], fixed = TRUE)) ","
         else if (grepl(";", probe[1], fixed = TRUE)) ";"
         else ""
  first_fields <- strsplit(probe[1], sep, fixed = TRUE)[[1]]
  has_header <- length(first_fields) &&
    any(tolower(trimws(first_fields)) %in% c("chr", "chrom", "chromosome", "q_value", "start"))
  if (has_header) {
    df <- utils::read.table(path, header = TRUE, sep = sep, quote = "\"",
                            comment.char = "", check.names = FALSE,
                            stringsAsFactors = FALSE, fill = TRUE,
                            na.strings = c("NA", "NaN", "null", ""),
                            fileEncoding = "UTF-8")
  } else {
    df <- utils::read.table(path, header = FALSE, sep = sep, quote = "\"",
                            comment.char = "", check.names = FALSE,
                            stringsAsFactors = FALSE, fill = TRUE,
                            na.strings = c("NA", "NaN", "null", ""),
                            fileEncoding = "UTF-8")
    met_cols <- c("chr", "start", "end", "q_value", "mean_methylation_difference",
                  "CpG_count", "p_MWU", "p_2D_KS", "mean_g1", "mean_g2")
    if (ncol(df) >= length(met_cols)) {
      names(df)[seq_along(met_cols)] <- met_cols
    }
  }
  # normalize column name aliases
  nm <- tolower(names(df))
  pick <- function(cands) {
    idx <- which(nm %in% cands)
    if (length(idx)) idx[1] else NA_integer_
  }
  i_chr <- pick(c("chr", "chrom", "chromosome"))
  i_start <- pick(c("start", "pos"))
  i_end <- pick(c("end", "stop"))
  i_q <- pick(c("q_value", "qvalue", "q"))
  i_diff <- pick(c("mean_methylation_difference", "meth_diff", "difference", "mean_diff"))
  i_cpg <- pick(c("cpg_count", "cpgs", "n_cpg"))
  if (any(is.na(c(i_chr, i_start, i_end, i_q, i_diff, i_cpg)))) {
    stop("DMR 表缺少必需列（chr/start/end/q_value/mean_methylation_difference/CpG_count）。")
  }
  out <- data.frame(
    chr = as.character(df[[i_chr]]),
    start = suppressWarnings(as.numeric(df[[i_start]])),
    end = suppressWarnings(as.numeric(df[[i_end]])),
    q_value = suppressWarnings(as.numeric(df[[i_q]])),
    mean_methylation_difference = suppressWarnings(as.numeric(df[[i_diff]])),
    CpG_count = suppressWarnings(as.numeric(df[[i_cpg]])),
    stringsAsFactors = FALSE
  )
  out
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

run_methylation_dmr_analysis <- function(inputs, params, output_dir) {
  dir.create(output_dir, recursive = TRUE, showWarnings = FALSE)
  if (!requireNamespace("ggplot2", quietly = TRUE)) stop("缺少 R 包 ggplot2。")
  min_diff <- as.numeric(params$min_meth_diff)[1]
  q_cut <- as.numeric(params$qvalue_cutoff)[1]
  min_cpgs <- as.numeric(params$min_cpgs)[1]
  top_n <- as.integer(params$top_n_heatmap)[1]
  heat_scale <- as.character(params$heatmap_scale)[1]
  warnings <- character(0)

  dmr <- .rda_read_dmr(inputs$dmr_result)
  if (!nrow(dmr)) stop("DMR 表为空。")
  dmr$q_value <- pmin(pmax(dmr$q_value, 1e-300), 1)
  dmr$sig <- !is.na(dmr$q_value) & !is.na(dmr$mean_methylation_difference) &
    !is.na(dmr$CpG_count) &
    abs(dmr$mean_methylation_difference) >= min_diff &
    dmr$q_value < q_cut & dmr$CpG_count >= min_cpgs
  dmr$direction <- ifelse(!dmr$sig, "ns",
                          ifelse(dmr$mean_methylation_difference > 0, "hyper", "hypo"))
  dmr_out <- data.frame(
    chr = dmr$chr, start = dmr$start, end = dmr$end,
    q_value = dmr$q_value,
    mean_methylation_difference = dmr$mean_methylation_difference,
    CpG_count = dmr$CpG_count,
    significant = ifelse(dmr$sig, "TRUE", "FALSE"),
    direction = dmr$direction,
    stringsAsFactors = FALSE
  )
  .rda_write_csv(dmr_out, file.path(output_dir, "dmr_classified.csv"))

  # ---- volcano ----
  plot_df <- dmr
  plot_df$neglog10q <- -log10(pmin(pmax(plot_df$q_value, 1e-300), 1))
  plot_df$class <- factor(plot_df$direction, levels = c("hyper", "hypo", "ns"))
  style <- bioa_style_from_params(params)
  sem <- bioa_semantic_colors(style$palette)
  p <- ggplot2::ggplot(plot_df, ggplot2::aes(x = mean_methylation_difference,
                                             y = neglog10q)) +
    ggplot2::geom_point(data = plot_df[plot_df$class == "ns", , drop = FALSE],
                        color = sem[["ns"]], size = 1.6, alpha = 0.7) +
    ggplot2::geom_point(data = plot_df[plot_df$class == "hyper", , drop = FALSE],
                        color = sem[["up"]], size = 2.4) +
    ggplot2::geom_point(data = plot_df[plot_df$class == "hypo", , drop = FALSE],
                        color = sem[["down"]], size = 2.4) +
    ggplot2::geom_vline(xintercept = c(-min_diff, min_diff),
                        linetype = "dashed", color = "grey60") +
    ggplot2::geom_hline(yintercept = -log10(q_cut),
                        linetype = "dashed", color = "grey60") +
    ggplot2::labs(x = "Mean methylation difference",
                  y = "-log10(q value)",
                  title = "Differentially methylated regions (DMR)") +
    bioa_theme_from_params(params)

  up <- plot_df[plot_df$sig & plot_df$mean_methylation_difference > 0, , drop = FALSE]
  down <- plot_df[plot_df$sig & plot_df$mean_methylation_difference < 0, , drop = FALSE]
  if (nrow(up)) {
    up10 <- head(up[order(-up$mean_methylation_difference), , drop = FALSE], 10)
    up10$label <- as.character(match(rownames(up10), rownames(dmr)))
    p <- p + ggplot2::geom_text(data = up10,
      ggplot2::aes(label = label), size = style$label_size, vjust = -0.6,
      check_overlap = TRUE)
  }
  if (nrow(down)) {
    dn10 <- head(down[order(down$mean_methylation_difference), , drop = FALSE], 10)
    dn10$label <- as.character(match(rownames(dn10), rownames(dmr)))
    p <- p + ggplot2::geom_text(data = dn10,
      ggplot2::aes(label = label), size = style$label_size, vjust = -0.6,
      check_overlap = TRUE)
  }
  bioa_save_from_params(p, file.path(output_dir, "volcano.png"), params)

  # ---- heatmap (optional) ----
  heat_written <- FALSE
  if (!is.null(inputs$methylation_matrix) &&
      nzchar(as.character(inputs$methylation_matrix)[1])) {
    mat_df <- .rda_read_table(inputs$methylation_matrix)
    if (ncol(mat_df) >= 3) {
      ids <- as.character(mat_df[[1]])
      ids2 <- gsub(":", "_", ids)
      ids2 <- gsub("-", "_", ids2)
      dmr_key <- paste0(dmr$chr, "_", dmr$start, "_", dmr$end)
      dmr_key_dash <- paste0(dmr$chr, ":", dmr$start, "-", dmr$end)
      match_idx <- match(dmr_key, ids2)
      if (all(is.na(match_idx))) match_idx <- match(dmr_key_dash, ids)
      if (all(is.na(match_idx))) {
        # try comma/other separators: compare chr_start_end ignoring prefix differences
        alt_ids <- gsub("[^A-Za-z0-9]+", "_", ids2)
        alt_key <- gsub("[^A-Za-z0-9]+", "_", dmr_key)
        match_idx <- match(alt_key, alt_ids)
      }
      sig_idx <- which(dmr$sig & !is.na(match_idx))
      if (length(sig_idx) >= 2) {
        sig_idx <- sig_idx[order(dmr$q_value[sig_idx])]
        sig_idx <- head(sig_idx, max(2L, top_n))
        mat <- as.matrix(mat_df[match_idx[sig_idx], -1, drop = FALSE])
        storage.mode(mat) <- "double"
        rownames(mat) <- dmr_key[sig_idx]
        colnames(mat) <- colnames(mat_df)[-1]
        if (all(is.na(mat))) {
          warnings <- c(warnings, "甲基化矩阵中匹配到的区域全为缺失值，未绘制热图。")
        } else if (length(sig_idx) >= 2 && ncol(mat) >= 2) {
          ann_col <- NULL
          ann_colors <- NULL
          if (!is.null(inputs$group) && nzchar(as.character(inputs$group)[1])) {
            gdf <- .rda_read_table(inputs$group)
            if (all(c("sample", "group") %in% names(gdf))) {
              gdf <- gdf[gdf$sample %in% colnames(mat), , drop = FALSE]
              if (nrow(gdf)) {
                rownames(gdf) <- gdf$sample
                ann_col <- data.frame(group = factor(gdf$group),
                                      row.names = gdf$sample)
                groups <- levels(ann_col$group)
                ann_colors <- list(group = stats::setNames(
                  bioa_palette_from_params(params, length(groups)),
                  groups))
              }
            }
          }
          ok <- rowSums(!is.na(mat)) >= 2
          mat <- mat[ok, , drop = FALSE]
          if (nrow(mat) >= 2) {
            if (requireNamespace("pheatmap", quietly = TRUE)) {
              bioa_open_device_from_params(file.path(output_dir, "heatmap.png"), params)
              pheatmap::pheatmap(
                mat,
                scale = heat_scale,
                cluster_rows = TRUE, cluster_cols = TRUE,
                clustering_method = "average",
                show_rownames = nrow(mat) <= 50,
                show_colnames = TRUE,
                annotation_col = ann_col,
                annotation_colors = ann_colors,
                fontsize = style$font_size,
                fontsize_row = max(6, style$label_size * 2),
                fontsize_col = max(8, style$font_size - 2),
                color = c(grDevices::colorRampPalette(c("#0072B5FF", "white"))(100),
                          grDevices::colorRampPalette(c("white", "#BC3C29FF"))(100)),
                border_color = NA,
                main = "Top significant DMRs",
                silent = FALSE
              )
              grDevices::dev.off()
              heat_written <- TRUE
            } else {
              warnings <- c(warnings, "缺少 pheatmap，未绘制热图。")
            }
          }
        }
      } else {
        warnings <- c(warnings, "显著 DMR 与甲基化矩阵匹配少于 2 个，未绘制热图。")
      }
    }
  }

  n_sig <- sum(dmr$sig)
  summary_obj <- list(
    n_regions = nrow(dmr),
    n_significant = n_sig,
    n_hyper = sum(dmr$direction == "hyper"),
    n_hypo = sum(dmr$direction == "hypo"),
    min_meth_diff = min_diff,
    qvalue_cutoff = q_cut,
    min_cpgs = min_cpgs,
    heatmap_generated = heat_written,
    warnings = warnings
  )
  .rda_write_json(summary_obj, file.path(output_dir, "dmr_summary.json"))

  cat(sprintf("[methylation_dmr_analysis] regions=%d significant=%d hyper=%d hypo=%d\n",
              nrow(dmr), n_sig, sum(dmr$direction == "hyper"), sum(dmr$direction == "hypo")))
  invisible(summary_obj)
}
