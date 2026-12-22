# roc_analysis :: core analysis library
# Entry point: run_roc_analysis(inputs, params, output_dir)
# Source scripts: rfiles/ROC.R, ROC_1.R, ROC_2.R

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

.rda_split_cols <- function(x) {
  x <- trimws(as.character(x)[1])
  if (is.na(x) || !nzchar(x)) return(character(0))
  parts <- trimws(strsplit(x, ",", fixed = TRUE)[[1]])
  parts[nzchar(parts)]
}

run_roc_analysis <- function(inputs, params, output_dir) {
  dir.create(output_dir, recursive = TRUE, showWarnings = FALSE)
  if (!requireNamespace("pROC", quietly = TRUE)) {
    stop("缺少 R 包 pROC，请先安装（install.packages('pROC')）。")
  }

  df <- .rda_read_table(inputs$data)
  outcome_col <- as.character(params$outcome_col)[1]
  positive_value <- as.character(params$positive_value)[1]
  direction <- as.character(params$direction)[1]
  alpha <- as.numeric(params$alpha)[1]
  warnings <- character(0)

  if (!outcome_col %in% names(df)) {
    stop(sprintf("数据中找不到结局列 '%s'。", outcome_col))
  }
  raw_outcome <- as.character(df[[outcome_col]])
  uniq <- unique(raw_outcome[!is.na(raw_outcome)])
  if (!positive_value %in% uniq) {
    stop(sprintf("positive_value='%s' 不在结局列的取值中: %s",
                 positive_value, paste(uniq, collapse = ", ")))
  }
  if (length(uniq) != 2) {
    stop(sprintf("结局列必须为二分类，但检测到 %d 个类别: %s",
                 length(uniq), paste(uniq, collapse = ", ")))
  }
  negative_value <- setdiff(uniq, positive_value)[1]
  y_bin <- ifelse(raw_outcome == positive_value, 1L,
                  ifelse(raw_outcome == negative_value, 0L, NA_integer_))

  score_cols <- .rda_split_cols(params$score_cols)
  if (!length(score_cols)) {
    num_cols <- names(df)[vapply(df, is.numeric, logical(1))]
    score_cols <- setdiff(num_cols, outcome_col)
  }
  score_cols <- intersect(score_cols, names(df))
  if (!length(score_cols)) stop("没有可评估的数值型标志物列。")

  dir_map <- c(auto = "auto", less = "<", greater = ">")
  pROC_dir <- dir_map[[direction]]
  if (is.null(pROC_dir)) pROC_dir <- "auto"

  rows <- list()
  roc_objs <- list()
  for (m in score_cols) {
    x <- suppressWarnings(as.numeric(df[[m]]))
    keep <- !is.na(x) & !is.na(y_bin)
    xi <- x[keep]
    yi <- y_bin[keep]
    if (length(xi) < 5 || sum(yi == 1) < 2 || sum(yi == 0) < 2) {
      warnings <- c(warnings, sprintf("标志物 %s 有效样本或阳性/阴性数不足，已跳过。", m))
      next
    }
    if (length(unique(xi)) < 2) {
      warnings <- c(warnings, sprintf("标志物 %s 在样本中无变异，已跳过。", m))
      next
    }
    res <- tryCatch({
      r <- pROC::roc(response = yi, predictor = xi, levels = c(0, 1),
                     direction = pROC_dir, quiet = TRUE)
      auc_v <- as.numeric(pROC::auc(r))
      ci_v <- as.numeric(pROC::ci.auc(r, method = "delong"))
      best <- pROC::coords(r, x = "best", best.method = "youden",
                           ret = c("threshold", "sensitivity", "specificity"),
                           transpose = FALSE)
      if (is.data.frame(best)) best <- best[1, , drop = FALSE]
      best_th <- as.numeric(best[[1]][1])
      sens <- as.numeric(best[[2]][1])
      spec <- as.numeric(best[[3]][1])
      wt <- tryCatch(stats::wilcox.test(xi[yi == 1], xi[yi == 0])$p.value,
                     error = function(e) NA_real_)
      list(r = r, row = data.frame(
        marker = m, n = length(xi), n_positive = sum(yi == 1),
        n_negative = sum(yi == 0), auc = auc_v,
        ci_lower = ci_v[1], ci_upper = ci_v[3],
        best_threshold = best_th, sensitivity = sens, specificity = spec,
        youden = sens + spec - 1, pvalue = as.numeric(wt),
        stringsAsFactors = FALSE))
    }, error = function(e) {
      warnings <<- c(warnings, sprintf("标志物 %s ROC 计算失败: %s", m, conditionMessage(e)))
      NULL
    })
    if (!is.null(res)) {
      rows[[length(rows) + 1L]] <- res$row
      roc_objs[[m]] <- res$r
    }
  }
  if (!length(rows)) stop("所有标志物均无法完成 ROC 分析，请检查数据。")
  metrics <- do.call(rbind, rows)
  metrics <- metrics[order(-metrics$auc), , drop = FALSE]
  rownames(metrics) <- NULL
  .rda_write_csv(metrics, file.path(output_dir, "roc_metrics.csv"))

  best_idx <- which.max(metrics$auc)
  summary_obj <- list(
    outcome_col = outcome_col,
    positive_value = positive_value,
    negative_value = negative_value,
    direction = direction,
    n_samples = nrow(df),
    markers = metrics$marker,
    auc_by_marker = as.list(stats::setNames(metrics$auc, metrics$marker)),
    best_marker = metrics$marker[best_idx],
    best_auc = as.numeric(metrics$auc[best_idx]),
    significant_markers = metrics$marker[!is.na(metrics$pvalue) & metrics$pvalue < alpha],
    warnings = warnings
  )
  .rda_write_json(summary_obj, file.path(output_dir, "roc_summary.json"))

  # ---- ROC plot ----
  marker_names <- names(roc_objs)
  roc_df <- do.call(rbind, lapply(marker_names, function(m) {
    r <- roc_objs[[m]]
    data.frame(marker = m,
               fpr = 1 - as.numeric(r$specificities),
               tpr = as.numeric(r$sensitivities),
               stringsAsFactors = FALSE)
  }))
  roc_df <- roc_df[is.finite(roc_df$fpr) & is.finite(roc_df$tpr), , drop = FALSE]
  roc_df$marker <- factor(roc_df$marker, levels = marker_names)
  auc_map <- stats::setNames(metrics$auc, metrics$marker)
  legend_labels <- sprintf("%s (AUC=%.3f)", marker_names, auc_map[marker_names])
  marker_pal <- stats::setNames(
    bioa_palette_from_params(params, length(marker_names)), marker_names)
  p_roc <- ggplot2::ggplot(roc_df,
                           ggplot2::aes(x = fpr, y = tpr, colour = marker)) +
    ggplot2::geom_abline(intercept = 0, slope = 1, linetype = 2,
                         colour = "grey60") +
    ggplot2::geom_path(linewidth = 0.9) +
    ggplot2::scale_colour_manual(values = marker_pal,
                                 labels = legend_labels,
                                 breaks = marker_names, drop = FALSE) +
    ggplot2::scale_x_continuous(limits = c(0, 1), expand = c(0.01, 0.01)) +
    ggplot2::scale_y_continuous(limits = c(0, 1), expand = c(0.01, 0.01)) +
    ggplot2::labs(x = "1 - Specificity", y = "Sensitivity",
                  colour = NULL, title = "ROC curves") +
    bioa_theme_from_params(params) +
    ggplot2::theme(legend.position = c(0.98, 0.02),
                   legend.justification = c(1, 0),
                   legend.background = ggplot2::element_rect(fill = NA, colour = NA),
                   legend.key = ggplot2::element_rect(fill = NA, colour = NA),
                   legend.text = ggplot2::element_text(size = 10))
  bioa_save_from_params(p_roc, file.path(output_dir, "roc_plot.png"), params)

  # ---- boxplots ----
  n_panel <- min(length(score_cols), 6)
  plot_cols <- score_cols[seq_len(n_panel)]
  box_list <- list()
  for (m in plot_cols) {
    x <- suppressWarnings(as.numeric(df[[m]]))
    keep <- !is.na(x) & !is.na(y_bin)
    if (sum(keep) < 2) next
    grp <- factor(ifelse(y_bin[keep] == 1, "Positive", "Negative"),
                  levels = c("Negative", "Positive"))
    box_list[[m]] <- data.frame(marker = m, score = x[keep], group = grp,
                                stringsAsFactors = FALSE)
  }
  if (length(box_list)) {
    box_df <- do.call(rbind, box_list)
    box_df$marker <- factor(box_df$marker,
                            levels = plot_cols[plot_cols %in% names(box_list)])
    style <- bioa_style_from_params(params)
    sem <- bioa_semantic_colors(style$palette)
    p_box <- ggplot2::ggplot(box_df,
                             ggplot2::aes(x = group, y = score, fill = group)) +
      ggplot2::geom_boxplot(outlier.shape = NA, width = 0.6) +
      ggplot2::geom_jitter(width = 0.15, size = 1, alpha = 0.45) +
      ggplot2::scale_fill_manual(values = c(Negative = sem[["negative"]],
                                            Positive = sem[["positive"]])) +
      ggplot2::facet_wrap(~marker, scales = "free_y",
                          ncol = min(3L, length(unique(box_df$marker)))) +
      ggplot2::labs(x = "", y = "Score",
                    title = "Marker score by outcome group") +
      bioa_theme_from_params(params) +
      ggplot2::theme(legend.position = "none",
                     axis.text.x = ggplot2::element_text(size = 9),
                     strip.text = ggplot2::element_text(size = 10))
  } else {
    p_box <- bioa_empty_plot("Marker score by outcome group", "insufficient data",
                             params = params)
  }
  bioa_save_from_params(p_box, file.path(output_dir, "boxplot.png"), params)

  cat(sprintf("[roc_analysis] markers=%d best=%s AUC=%.3f\n",
              nrow(metrics), metrics$marker[best_idx], metrics$auc[best_idx]))
  invisible(summary_obj)
}
