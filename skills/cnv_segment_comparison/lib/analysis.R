# cnv_segment_comparison :: core analysis library
# Entry point: run_cnv_segment_comparison(inputs, params, output_dir)
# Source script: rfiles/01_run_CNV_comparison.R
# (plot_cns_overview + compare_cns from the validated CNV workflow)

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

.rda_prepare_cns <- function(cns) {
  needed <- c("chromosome", "start", "end", "gene", "log2", "cn", "depth", "probes", "weight")
  miss <- setdiff(needed, names(cns))
  if (length(miss)) {
    stop(sprintf("CNS 文件缺少列: %s", paste(miss, collapse = ", ")))
  }
  cns <- as.data.frame(cns)
  cns$chromosome <- gsub("^chr", "", as.character(cns$chromosome))
  cns$start <- suppressWarnings(as.numeric(cns$start))
  cns$end <- suppressWarnings(as.numeric(cns$end))
  cns$gene <- as.character(cns$gene)
  cns$log2 <- suppressWarnings(as.numeric(cns$log2))
  cns$cn <- suppressWarnings(as.numeric(cns$cn))
  cns$depth <- suppressWarnings(as.numeric(cns$depth))
  cns$probes <- suppressWarnings(as.numeric(cns$probes))
  cns$weight <- suppressWarnings(as.numeric(cns$weight))
  cns$mid <- (cns$start + cns$end) / 2
  cns$segment_width <- cns$end - cns$start
  cns
}

.rda_plot_cns_overview <- function(cns_file, metrics, params = NULL) {
  cns <- .rda_prepare_cns(.rda_read_table(cns_file))
  cns$log2 <- ifelse(cns$log2 < -10, -5, ifelse(cns$log2 > 10, 5, cns$log2))
  cns$cn <- ifelse(cns$cn > 5, 5, cns$cn)
  chr_levels <- c(as.character(1:22), "X", "Y")
  chr_info <- cns[!is.na(cns$chromosome) & cns$chromosome %in% chr_levels, , drop = FALSE]
  if (!nrow(chr_info)) stop("CNS 文件中没有 1-22/X/Y 染色体片段，无法绘制总览图。")
  chr_info$chromosome <- factor(chr_info$chromosome, levels = chr_levels)
  chr_info <- chr_info[order(chr_info$chromosome, chr_info$start), , drop = FALSE]
  chr_summary <- do.call(rbind, lapply(split(chr_info, chr_info$chromosome, drop = TRUE),
    function(d) data.frame(chromosome = as.character(d$chromosome[1]),
                           chr_len = max(d$end, na.rm = TRUE), stringsAsFactors = FALSE)))
  chr_summary <- chr_summary[order(match(chr_summary$chromosome, chr_levels)), , drop = FALSE]
  chr_summary$offset <- c(0, cumsum(chr_summary$chr_len)[-nrow(chr_summary)])
  chr_summary$chr_mid <- chr_summary$offset + chr_summary$chr_len / 2
  chr_num <- suppressWarnings(as.numeric(chr_summary$chromosome))
  chr_summary$bg_group <- ifelse(!is.na(chr_num) & chr_num %% 2 == 0, "even", "odd")

  plot_df <- merge(chr_info, chr_summary[, c("chromosome", "offset")], by = "chromosome")
  plot_df$genome_start <- plot_df$start + plot_df$offset
  plot_df$genome_end <- plot_df$end + plot_df$offset
  plot_df$plot_y <- plot_df[[metrics]]
  ok <- !is.na(plot_df$plot_y) & !is.na(plot_df$weight)
  ref_line <- if (any(ok)) stats::weighted.mean(plot_df$plot_y[ok], plot_df$weight[ok]) else
    mean(plot_df$plot_y, na.rm = TRUE)

  p <- ggplot2::ggplot() +
    ggplot2::geom_rect(
      data = chr_summary,
      ggplot2::aes(xmin = offset, xmax = offset + chr_len,
                   ymin = -Inf, ymax = Inf, fill = bg_group),
      alpha = 0.15, inherit.aes = FALSE) +
    ggplot2::geom_segment(
      data = plot_df,
      ggplot2::aes(x = genome_start, xend = genome_end,
                   y = plot_y, yend = plot_y),
      linewidth = 0.9, color = "#2C3E50") +
    ggplot2::geom_hline(yintercept = ref_line, linetype = "dashed", color = "grey30") +
    ggplot2::geom_hline(yintercept = c(ref_line - 0.5, ref_line + 0.5),
                        linetype = "dotted", color = "grey60") +
    ggplot2::scale_fill_manual(values = c(odd = "white", even = "grey80")) +
    ggplot2::scale_x_continuous(breaks = chr_summary$chr_mid,
                                labels = chr_summary$chromosome,
                                expand = c(0.005, 0.005)) +
    ggplot2::labs(
      title = "Genome-wide copy number segment profile",
      x = "Chromosome",
      y = if (metrics == "log2") "Segment Log2 copy ratio" else "Copy number") +
    (if (is.null(params)) bioa_theme(15) else bioa_theme_from_params(params)) +
    ggplot2::theme(legend.position = "none",
                   axis.text.x = ggplot2::element_text(size = 9))
  p
}

run_cnv_segment_comparison <- function(inputs, params, output_dir) {
  dir.create(output_dir, recursive = TRUE, showWarnings = FALSE)
  if (!requireNamespace("ggplot2", quietly = TRUE) ||
      !requireNamespace("data.table", quietly = TRUE)) {
    stop("需要 R 包 ggplot2 和 data.table。")
  }
  group1 <- as.character(params$group_case1)[1]
  group2 <- as.character(params$group_case2)[1]
  min_delta <- as.numeric(params$min_abs_delta_cn)[1]
  metrics <- as.character(params$metrics)[1]
  warnings <- character(0)

  cns1 <- .rda_prepare_cns(.rda_read_table(inputs$cns_parental))
  cns2 <- .rda_prepare_cns(.rda_read_table(inputs$cns_resistant))

  # overview plots
  p1 <- tryCatch(.rda_plot_cns_overview(inputs$cns_parental, metrics, params = params),
                 error = function(e) stop(paste("绘制 case1 总览图失败:", conditionMessage(e))))
  p2 <- tryCatch(.rda_plot_cns_overview(inputs$cns_resistant, metrics, params = params),
                 error = function(e) stop(paste("绘制 case2 总览图失败:", conditionMessage(e))))
  bioa_save_from_params(p1, file.path(output_dir, "overview_parental.png"), params)
  bioa_save_from_params(p2, file.path(output_dir, "overview_resistant.png"), params)

  # gene-level comparison (mirrors compare_cns in source script)
  explode <- function(cns) {
    if (!nrow(cns)) {
      return(data.frame(chromosome = character(0), start = numeric(0), end = numeric(0),
                        gene = character(0), log2 = numeric(0), cn = numeric(0),
                        depth = numeric(0), probes = numeric(0), weight = numeric(0),
                        stringsAsFactors = FALSE))
    }
    out <- do.call(rbind, lapply(seq_len(nrow(cns)), function(i) {
      genes <- trimws(strsplit(as.character(cns$gene[i]), ",", fixed = TRUE)[[1]])
      genes <- genes[!is.na(genes) & nzchar(genes) & genes != "."]
      if (!length(genes)) return(NULL)
      data.frame(chromosome = cns$chromosome[i], start = cns$start[i], end = cns$end[i],
                 gene = genes, log2 = cns$log2[i], cn = cns$cn[i],
                 depth = cns$depth[i], probes = cns$probes[i], weight = cns$weight[i],
                 stringsAsFactors = FALSE)
    }))
    if (is.null(out)) return(data.frame(chromosome = character(0), start = numeric(0),
                                        end = numeric(0), gene = character(0),
                                        log2 = numeric(0), cn = numeric(0),
                                        depth = numeric(0), probes = numeric(0),
                                        weight = numeric(0), stringsAsFactors = FALSE))
    out[!duplicated(out$gene), , drop = FALSE]
  }
  e1 <- explode(cns1)
  e2 <- explode(cns2)
  names(e1)[names(e1) %in% c("log2", "cn", "depth", "probes", "weight")] <-
    paste0(names(e1)[names(e1) %in% c("log2", "cn", "depth", "probes", "weight")], "_", group1)
  names(e2)[names(e2) %in% c("log2", "cn", "depth", "probes", "weight")] <-
    paste0(names(e2)[names(e2) %in% c("log2", "cn", "depth", "probes", "weight")], "_", group2)
  e2 <- e2[, c("gene", paste0(c("log2", "cn", "depth", "probes", "weight"), "_", group2)), drop = FALSE]
  comp <- merge(e1, e2, by = "gene", all.x = FALSE, all.y = FALSE)
  if (nrow(comp)) {
    c1 <- paste0("cn_", group1)
    c2 <- paste0("cn_", group2)
    comp$delta_cn <- comp[[c1]] - comp[[c2]]
    comp <- comp[!is.na(comp$delta_cn) & abs(comp$delta_cn) > min_delta, , drop = FALSE]
    comp <- comp[order(-comp$delta_cn), , drop = FALSE]
    comp <- comp[, c("chromosome", "start", "end", "gene",
                     paste0("log2_", group1), paste0("log2_", group2),
                     paste0("cn_", group1), paste0("cn_", group2), "delta_cn"),
                 drop = FALSE]
  } else {
    warnings <- c(warnings, "两个样本没有共同基因，无法进行基因水平比较。")
    comp <- data.frame(chromosome = character(0), start = numeric(0), end = numeric(0),
                       gene = character(0),
                       log2 = numeric(0), log2 = numeric(0),
                       cn = numeric(0), cn = numeric(0), delta_cn = numeric(0))
    # fixed unique names for empty table
    comp <- data.frame(chromosome = character(0), start = numeric(0), end = numeric(0),
                       gene = character(0),
                       log2_case1 = numeric(0), log2_case2 = numeric(0),
                       cn_case1 = numeric(0), cn_case2 = numeric(0),
                       delta_cn = numeric(0), check.names = FALSE)
  }
  .rda_write_csv(comp, file.path(output_dir, "compared_cnv.csv"))

  summary_obj <- list(
    group_case1 = group1,
    group_case2 = group2,
    metrics = metrics,
    n_segments_case1 = nrow(cns1),
    n_segments_case2 = nrow(cns2),
    n_genes_case1 = nrow(e1),
    n_genes_case2 = nrow(e2),
    n_genes_compared = nrow(comp),
    n_gained_in_case1 = sum(comp$delta_cn > 0, na.rm = TRUE),
    n_lost_in_case1 = sum(comp$delta_cn < 0, na.rm = TRUE),
    min_abs_delta_cn = min_delta,
    warnings = warnings
  )
  .rda_write_json(summary_obj, file.path(output_dir, "cnv_summary.json"))

  cat(sprintf("[cnv_segment_comparison] case1_segments=%d case2_segments=%d genes=%d\n",
              nrow(cns1), nrow(cns2), nrow(comp)))
  invisible(summary_obj)
}
