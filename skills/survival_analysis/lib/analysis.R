# survival_analysis :: core analysis library
# Entry point: run_survival_analysis(inputs, params, output_dir)
# Source scripts: rfiles/fig2.R, fig4.R, fig5.R, fig8.R,
#                 preprogressOfTCGAdata.R (KM / log-rank / Cox workflow)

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

.rda_as_01 <- function(x) {
  xc <- as.character(x)
  lx <- tolower(trimws(xc))
  out <- rep(NA_real_, length(xc))
  out[lx %in% c("1", "1.0", "true", "yes", "y", "dead", "deceased", "event",
                "recurrence", "progressed", "positive", "case")] <- 1
  out[lx %in% c("0", "0.0", "false", "no", "n", "alive", "censored", "censor",
                "disease_free", "negative", "control")] <- 0
  num <- suppressWarnings(as.numeric(xc))
  out[is.na(out) & !is.na(num)] <- ifelse(num[is.na(out) & !is.na(num)] == 0, 0, 1)
  out
}

run_survival_analysis <- function(inputs, params, output_dir) {
  dir.create(output_dir, recursive = TRUE, showWarnings = FALSE)
  if (!requireNamespace("survival", quietly = TRUE)) {
    stop("缺少 R 包 survival，请先安装。")
  }
  suppressPackageStartupMessages(library(survival))

  cl <- .rda_read_table(inputs$clinical)
  time_col <- as.character(params$time_col)[1]
  status_col <- as.character(params$status_col)[1]
  group_col <- as.character(params$group_col)[1]
  covars <- .rda_split_cols(params$covariates)
  features <- .rda_split_cols(params$feature_cols)
  time_unit <- as.character(params$time_unit)[1]
  split_method <- as.character(params$split_method)[1]
  alpha <- as.numeric(params$alpha)[1]
  warnings <- character(0)

  req <- c(time_col, status_col, group_col)
  missing_cols <- setdiff(req, names(cl))
  if (length(missing_cols)) {
    stop(sprintf("临床表缺少必需列: %s", paste(missing_cols, collapse = ", ")))
  }

  df <- data.frame(
    sample = if ("sample" %in% names(cl)) as.character(cl[["sample"]]) else as.character(seq_len(nrow(cl))),
    time = suppressWarnings(as.numeric(cl[[time_col]])),
    status = .rda_as_01(cl[[status_col]]),
    group = as.character(cl[[group_col]]),
    stringsAsFactors = FALSE
  )
  if (any(is.na(df$time))) warnings <- c(warnings, "部分 time 无法转换为数值，已剔除。")
  if (any(is.na(df$status))) warnings <- c(warnings, "部分 status 无法识别为 0/1，已剔除。")
  keep <- !is.na(df$time) & df$time >= 0 & !is.na(df$status) & !is.na(df$group) &
    nzchar(df$group)
  if (sum(!keep) > 0) {
    warnings <- c(warnings, sprintf("剔除了 %d 行缺失/无效的生存数据。", sum(!keep)))
  }
  df <- df[keep, , drop = FALSE]
  if (nrow(df) < 4) stop("有效生存记录少于 4 条，无法进行生存分析。")
  if (sum(df$status) == 0) stop("没有观察到任何事件（status 全为 0），无法估计生存曲线。")

  df$group <- factor(df$group)
  if (nlevels(df$group) < 2) {
    stop("分组变量至少在两个水平之间才能进行 KM/log-rank 比较。")
  }
  if (nlevels(df$group) > 6) {
    warnings <- c(warnings, sprintf("分组水平数=%d，KM 图仅展示前 6 组。", nlevels(df$group)))
  }

  # ---- Kaplan-Meier + log-rank ----
  fit <- survival::survfit(survival::Surv(time, status) ~ group, data = df)
  sd <- survival::survdiff(survival::Surv(time, status) ~ group, data = df)
  logrank_p <- stats::pchisq(sd$chisq, df = length(sd$n) - 1, lower.tail = FALSE)
  if (is.na(logrank_p)) logrank_p <- NA_real_

  st <- summary(fit)$table
  if (is.null(dim(st))) st <- t(as.matrix(st))
  st <- as.data.frame(st)
  strata_names <- rownames(st)
  grp_labels <- sub("^group=", "", strata_names)
  km_summary <- data.frame(
    group = grp_labels,
    n = as.numeric(st$records),
    events = as.numeric(st$events),
    median_survival = as.numeric(st$median),
    ci_lower = as.numeric(st[["0.95LCL"]]),
    ci_upper = as.numeric(st[["0.95UCL"]]),
    logrank_pvalue = rep(as.numeric(logrank_p), nrow(st)),
    stringsAsFactors = FALSE
  )
  .rda_write_csv(km_summary, file.path(output_dir, "km_summary.csv"))

  # ---- Cox models ----
  cox_rows <- list()
  add_cox <- function(model_name, fit_obj, n_used) {
    if (is.null(fit_obj) || inherits(fit_obj, "try-error")) return(invisible(NULL))
    sm <- tryCatch(summary(fit_obj), error = function(e) NULL)
    if (is.null(sm)) return(invisible(NULL))
    co <- sm$coefficients
    ci <- sm$conf.int
    if (is.null(dim(co))) co <- t(as.matrix(co))
    if (is.null(dim(ci))) ci <- t(as.matrix(ci))
    terms <- rownames(co)
    for (i in seq_along(terms)) {
      cox_rows[[length(cox_rows) + 1L]] <<- data.frame(
        model = model_name,
        term = terms[i],
        hr = as.numeric(ci[i, "exp(coef)"]),
        ci_lower = as.numeric(ci[i, "lower .95"]),
        ci_upper = as.numeric(ci[i, "upper .95"]),
        pvalue = as.numeric(co[i, "Pr(>|z|)"]),
        n = as.integer(n_used),
        stringsAsFactors = FALSE
      )
    }
  }

  use_covars <- intersect(covars, names(cl))
  if (length(setdiff(covars, names(cl)))) {
    warnings <- c(warnings, sprintf("以下协变量列不存在，已忽略: %s",
                                    paste(setdiff(covars, names(cl)), collapse = ", ")))
  }
  model_df <- df
  if (length(use_covars)) {
    for (cv in use_covars) {
      v <- cl[[cv]][keep]
      if (is.numeric(v)) {
        model_df[[cv]] <- as.numeric(v)
      } else {
        model_df[[cv]] <- factor(as.character(v))
      }
    }
  }
  rhs_main <- c("group", use_covars)
  f_main <- stats::as.formula(paste("survival::Surv(time, status) ~",
                                    paste(rhs_main, collapse = " + ")))
  fit_main <- tryCatch(survival::coxph(f_main, data = model_df),
                       error = function(e) { warnings <<- c(warnings, paste("主 Cox 模型失败:", conditionMessage(e))); NULL })
  if (!is.null(fit_main)) add_cox("multivariable", fit_main, fit_main$n)

  # additional continuous features: univariate Cox + optional median split KM
  feature_km <- list()
  for (fc in features) {
    if (!fc %in% names(cl)) {
      warnings <- c(warnings, sprintf("feature 列不存在，已跳过: %s", fc))
      next
    }
    v <- suppressWarnings(as.numeric(cl[[fc]][keep]))
    tmp <- data.frame(time = df$time, status = df$status, feature = v)
    tmp <- tmp[!is.na(tmp$feature), , drop = FALSE]
    if (nrow(tmp) < 4 || length(unique(tmp$feature)) < 2) {
      warnings <- c(warnings, sprintf("feature 列 %s 有效值不足，已跳过。", fc))
      next
    }
    f_uni <- stats::as.formula("survival::Surv(time, status) ~ feature")
    fit_uni <- tryCatch(survival::coxph(f_uni, data = tmp), error = function(e) NULL)
    if (!is.null(fit_uni)) add_cox(paste0("univariate:", fc), fit_uni, fit_uni$n)

    if (split_method == "median") {
      med <- stats::median(tmp$feature, na.rm = TRUE)
      tmp$bin <- factor(ifelse(tmp$feature >= med, "High", "Low"),
                        levels = c("Low", "High"))
      if (nlevels(droplevels(tmp$bin)) == 2) {
        fk <- survival::survdiff(survival::Surv(time, status) ~ bin, data = tmp)
        fp <- stats::pchisq(fk$chisq, df = 1, lower.tail = FALSE)
        feature_km[[fc]] <- list(
          cutoff = med,
          logrank_pvalue = as.numeric(fp),
          n_low = sum(tmp$bin == "Low"),
          n_high = sum(tmp$bin == "High")
        )
      }
    }
  }
  if (length(cox_rows)) {
    cox_df <- do.call(rbind, cox_rows)
  } else {
    cox_df <- data.frame(model = character(0), term = character(0),
                         hr = numeric(0), ci_lower = numeric(0),
                         ci_upper = numeric(0), pvalue = numeric(0),
                         n = integer(0), stringsAsFactors = FALSE)
  }
  .rda_write_csv(cox_df, file.path(output_dir, "cox_results.csv"))

  # ---- summary json ----
  summary_obj <- list(
    time_col = time_col,
    status_col = status_col,
    group_col = group_col,
    time_unit = time_unit,
    n_samples = nrow(df),
    n_events = as.integer(sum(df$status)),
    group_levels = levels(df$group),
    logrank_pvalue = as.numeric(logrank_p),
    significant = !is.na(logrank_p) && logrank_p < alpha,
    covariates = use_covars,
    feature_cols = features,
    feature_km = feature_km,
    warnings = warnings
  )
  .rda_write_json(summary_obj, file.path(output_dir, "survival_summary.json"))

  # ---- KM plot ----
  strata_names <- names(fit$strata)
  if (is.null(strata_names)) strata_names <- "All"
  idx_list <- split(seq_along(fit$time),
                    rep(seq_along(fit$strata), fit$strata))
  if (!length(idx_list)) idx_list <- list(seq_along(fit$time))
  km_list <- lapply(seq_along(idx_list), function(i) {
    idx <- idx_list[[i]]
    grp <- sub("^group=", "", strata_names[i])
    data.frame(
      time = c(0, fit$time[idx]),
      surv = c(1, fit$surv[idx]),
      event_censor = c(FALSE, ifelse(fit$n.censor[idx] > 0, TRUE, FALSE)),
      group = grp,
      stringsAsFactors = FALSE
    )
  })
  km_df <- do.call(rbind, km_list)
  km_levels <- unique(km_df$group)
  km_df$group <- factor(km_df$group, levels = km_levels)
  censor_df <- km_df[km_df$event_censor, , drop = FALSE]
  km_pal <- stats::setNames(
    bioa_palette_from_params(params, length(km_levels)), km_levels)
  p_km <- ggplot2::ggplot(km_df, ggplot2::aes(x = time, y = surv,
                                              colour = group)) +
    ggplot2::geom_step(linewidth = 0.9) +
    ggplot2::geom_point(data = censor_df, shape = 3, size = 2,
                        show.legend = FALSE) +
    ggplot2::scale_colour_manual(values = km_pal, drop = FALSE) +
    ggplot2::scale_y_continuous(limits = c(0, 1)) +
    ggplot2::labs(x = paste0("Time (", time_unit, ")"),
                  y = "Survival probability", colour = "Group",
                  title = "Kaplan-Meier survival curves",
                  subtitle = sprintf("log-rank p = %s",
                                     format(logrank_p, digits = 3,
                                            scientific = TRUE))) +
    bioa_theme_from_params(params)
  bioa_save_from_params(p_km, file.path(output_dir, "km_plot.png"), params)

  # ---- forest plot ----
  plot_df <- cox_df[!is.na(cox_df$hr) & !is.na(cox_df$ci_lower) &
                      !is.na(cox_df$ci_upper), , drop = FALSE]
  if (nrow(plot_df) == 0) {
    p_forest <- bioa_empty_plot("Cox forest plot (no valid model)",
                                "No valid Cox model available", params = params)
  } else {
    plot_df <- plot_df[order(plot_df$hr), , drop = FALSE]
    plot_df$label <- paste0(plot_df$model, " | ", plot_df$term)
    plot_df$label <- factor(plot_df$label, levels = unique(plot_df$label))
    p_forest <- ggplot2::ggplot(plot_df,
                                ggplot2::aes(x = hr, y = label)) +
      ggplot2::geom_vline(xintercept = 1, linetype = 2, colour = "grey50") +
      ggplot2::geom_segment(ggplot2::aes(x = ci_lower, xend = ci_upper,
                                         y = label, yend = label),
                            linewidth = 0.9, colour = "#BC3C29") +
      ggplot2::geom_point(size = 2.6, colour = "#BC3C29") +
      ggplot2::geom_text(ggplot2::aes(x = ci_upper,
                                      label = sprintf("HR %.2f (p=%s)",
                                                      hr, format(pvalue, digits = 2))),
                         hjust = -0.15, size = bioa_style_from_params(params)$label_size,
                         show.legend = FALSE) +
      ggplot2::scale_x_log10(expand = ggplot2::expansion(mult = c(0.1, 0.55))) +
      ggplot2::labs(x = "Hazard ratio (log scale)", y = "",
                    title = "Cox proportional hazards (HR and 95% CI)") +
      bioa_theme_from_params(params) +
      ggplot2::theme(axis.text.y = ggplot2::element_text(size = 8))
  }
  bioa_save_from_params(p_forest, file.path(output_dir, "forest_plot.png"), params)

  cat(sprintf("[survival_analysis] samples=%d events=%d logrank_p=%.3g\n",
              nrow(df), sum(df$status), logrank_p))
  invisible(summary_obj)
}
