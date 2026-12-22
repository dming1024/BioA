# differential_expression :: core analysis library
#
# Entry point: run_de(inputs, params, output_dir)
#   inputs     named list of workspace-relative paths (counts, group)
#   params     validated scalar parameters (see skill.yaml)
#   output_dir absolute path to the workspace outputs directory
#
# This file is the *only* place the differential-expression statistics live.
# The executor never re-implements or rewrites it; generated glue only calls it.
#
# Logic is ported from the validated project_v1 template
# (skills/differential_expression/templates/de_analysis.R.tmpl).

# --------------------------------------------------------------------------
# Internal helpers (deterministic I/O only)
# --------------------------------------------------------------------------

.rda_workspace <- function() Sys.getenv("BIOA_WORKSPACE")

.rda_resolve <- function(rel) {
  rel <- as.character(rel)[1]
  is_abs <- grepl("^(/|[A-Za-z]:[\\\\/])", rel)
  p <- if (is_abs) rel else file.path(.rda_workspace(), rel)
  normalizePath(p, winslash = "/", mustWork = FALSE)
}

.rda_ensure_dir <- function(path) {
  if (!dir.exists(path)) dir.create(path, recursive = TRUE, showWarnings = FALSE)
  invisible(path)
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

.rda_read_counts <- function(path) {
  df <- .rda_read_table(path)
  if (ncol(df) < 2L) stop("counts matrix needs a gene-id column plus sample columns")
  gene <- as.character(df[[1L]])
  mat <- as.matrix(df[, -1L, drop = FALSE])
  storage.mode(mat) <- "double"
  if (anyNA(mat)) {
    stop("counts matrix contains non-numeric or missing values (check sample columns)")
  }
  # Literal "NA" gene symbols are read as missing by read.table; they are not
  # valid feature IDs and would break data.frame row names downstream.
  bad <- is.na(gene) | !nzchar(trimws(gene))
  if (any(bad)) {
    message(sprintf("[DE] dropped %d row(s) with missing/NA gene IDs", sum(bad)))
    gene <- gene[!bad]
    mat <- mat[!bad, , drop = FALSE]
  }
  if (!length(gene)) stop("no valid gene IDs remain in counts matrix")
  # Duplicate gene symbols are aggregated by summing (same rule as the
  # pre-flight adapter) so downstream row names are unique.
  if (anyDuplicated(gene)) {
    dup_n <- sum(duplicated(gene))
    message(sprintf("[DE] aggregated %d duplicated gene ID row(s) by summing", dup_n))
    ord <- unique(gene)
    idx <- match(gene, ord)
    mat <- rowsum(mat, group = idx, reorder = FALSE)
    rownames(mat) <- ord
  } else {
    rownames(mat) <- gene
  }
  mat
}

.rda_resolve_group_level <- function(token, levels) {
  token <- trimws(as.character(token)[1])
  if (token %in% levels) return(token)
  norm <- function(x) gsub("[[:space:]_./-]+", "", tolower(trimws(x)))
  hits <- levels[norm(levels) == norm(token)]
  if (length(hits) == 1L) return(hits)
  NULL
}

.rda_atomic_write <- function(writer, path) {
  .rda_ensure_dir(dirname(path))
  tmp <- tempfile(pattern = paste0(".", basename(path), "."), tmpdir = dirname(path))
  on.exit(unlink(tmp), add = TRUE)
  writer(tmp)
  if (!file.rename(tmp, path) && !file.copy(tmp, path, overwrite = TRUE)) {
    stop(sprintf("failed to write: %s", path))
  }
  invisible(path)
}

.rda_write_csv <- function(df, path) {
  .rda_atomic_write(function(tmp) {
    utils::write.csv(df, tmp, row.names = FALSE, na = "", fileEncoding = "UTF-8")
  }, path)
}

.rda_write_json <- function(obj, path) {
  js <- jsonlite::toJSON(obj, auto_unbox = TRUE, null = "null", na = "null",
                         digits = NA, pretty = TRUE)
  .rda_atomic_write(function(tmp) {
    writeLines(as.character(js), tmp, useBytes = TRUE)
  }, path)
}

.rda_pkg_version <- function(pkg) {
  tryCatch(as.character(utils::packageVersion(pkg)), error = function(e) NA_character_)
}

# --------------------------------------------------------------------------
# Core entry point
# --------------------------------------------------------------------------

run_de <- function(inputs, params, output_dir) {
  counts <- .rda_read_counts(inputs$counts)
  group_df <- .rda_read_table(inputs$group)

  if (!is.matrix(counts) || !is.numeric(counts)) {
    stop("counts matrix must be numeric (check the first column is a gene id)")
  }
  cn <- tolower(colnames(group_df))
  need <- c("sample", "group")
  if (!all(need %in% cn)) {
    stop(sprintf("group table must have columns sample/group; found: %s",
                 paste(colnames(group_df), collapse = ", ")))
  }
  g_sample <- as.character(group_df[[match("sample", cn)]])
  g_group <- as.character(group_df[[match("group", cn)]])

  if (anyDuplicated(g_sample)) stop("duplicate sample ids in group table")
  if (!all(g_sample %in% colnames(counts))) {
    stop(sprintf("group samples missing from counts columns: %s",
                 paste(setdiff(g_sample, colnames(counts)), collapse = ", ")))
  }
  counts <- counts[, g_sample, drop = FALSE]
  groups <- factor(g_group)
  if (nlevels(groups) < 2L) stop("group must have at least two levels")

  contrast <- as.character(params$contrast)[1]
  parts <- strsplit(contrast, "_vs_", fixed = TRUE)[[1]]
  if (length(parts) != 2L) stop(sprintf("bad contrast %s (expected A_vs_B)", contrast))
  treatment <- .rda_resolve_group_level(parts[1], levels(groups))
  control <- .rda_resolve_group_level(parts[2], levels(groups))
  if (is.null(treatment) || is.null(control)) {
    stop(sprintf(
      "contrast %s does not match group levels: %s (spaces/underscores/hyphens and case are normalized)",
      contrast, paste(levels(groups), collapse = ", ")
    ))
  }
  groups <- stats::relevel(groups, ref = control)

  expression_type <- tolower(as.character(params$expression_type)[1])
  is_counts <- expression_type %in% c("counts", "")
  requested_inference <- as.character(params$inference_type)[1]
  # Science-honesty guard: non-counts inputs can never be confirmatory here.
  inference_type <- if (is_counts) requested_inference else "exploratory"

  min_count <- as.numeric(params$min_count)[1]
  min_n <- min(table(groups))
  is_log_scale <- expression_type %in% c("logcpm", "log2cpm", "log2-cpm")
  if (is_counts) {
    keep <- rowSums(counts >= min_count, na.rm = TRUE) >= max(1L, min_n)
  } else if (is_log_scale) {
    storage.mode(counts) <- "double"
    keep <- rowSums(is.finite(counts), na.rm = TRUE) == ncol(counts)
  } else {
    storage.mode(counts) <- "double"
    keep <- rowSums(counts > 0, na.rm = TRUE) >= max(1L, min_n)
  }
  counts_f <- counts[keep, , drop = FALSE]
  if (nrow(counts_f) < 10L) {
    stop("fewer than 10 genes remain after filtering; check the expression matrix")
  }

  requested_method <- tolower(as.character(params$method)[1])
  method <- requested_method
  if (method %in% c("auto", "", "recommend")) {
    if (is_counts) {
      method <- if (requireNamespace("DESeq2", quietly = TRUE)) "deseq2" else "edger"
    } else {
      # Default for non-counts data is limma-trend; an explicitly requested
      # edgeR/DESeq2 method is respected below instead of being overridden.
      method <- "limma"
    }
  }

  warnings <- character(0)
  if (!is_counts && method %in% c("edger", "deseq2")) {
    warnings <- c(warnings, sprintf(
      paste0(
        "输入表达矩阵被判定为非 counts（expression_type=%s），但已按你的指定保留 ",
        "method=%s 执行；该方法基于 counts 假设，将对非整数表达值取整后运行，",
        "结果仅作 exploratory 参考，请谨慎解读。"
      ),
      expression_type, method
    ))
    if (any(counts < 0, na.rm = TRUE)) {
      stop(sprintf(
        paste0(
          "用户指定的 method=%s 需要非负 counts，但输入矩阵包含负值",
          "（expression_type=%s，疑似 log 尺度）；BioA 未自动改用 limma。",
          "请改用 method=limma，或提供非负的表达矩阵。"
        ),
        method, expression_type
      ))
    }
  }

  if (!is_counts && method == "limma") {
    if (!requireNamespace("limma", quietly = TRUE)) stop("package 'limma' is not installed")
    x <- if (is_log_scale) counts_f else log2(counts_f + 1)
    design <- stats::model.matrix(~ 0 + groups)
    colnames(design) <- make.names(levels(groups))
    fit <- limma::lmFit(x, design)
    con <- limma::makeContrasts(
      contrasts = paste0(make.names(treatment), " - ", make.names(control)),
      levels = design)
    fit2 <- limma::contrasts.fit(fit, con)
    fit2 <- limma::eBayes(fit2, trend = TRUE)
    tt <- limma::topTable(fit2, number = Inf, sort.by = "none")
    res_df <- data.frame(gene = rownames(tt), logFC = tt$logFC,
                         pvalue = tt$P.Value, padj = tt$adj.P.Val,
                         stringsAsFactors = FALSE)
  } else if (method == "deseq2") {
    if (!requireNamespace("DESeq2", quietly = TRUE)) stop("package 'DESeq2' is not installed")
    col_data <- data.frame(group = groups, row.names = colnames(counts_f))
    dds <- DESeq2::DESeqDataSetFromMatrix(countData = round(counts_f),
                                          colData = col_data, design = ~ group)
    dispersion_fallback <- FALSE
    dds <- tryCatch(
      DESeq2::DESeq(dds, quiet = TRUE),
      error = function(e) {
        msg <- conditionMessage(e)
        if (grepl("dispersion", msg, ignore.case = TRUE) ||
            grepl("fitType", msg, ignore.case = TRUE)) {
          # DESeq2 自身建议的退化处理：使用 gene-wise dispersion 估计继续
          dds <<- DESeq2::estimateSizeFactors(dds)
          dds <<- DESeq2::estimateDispersionsGeneEst(dds)
          DESeq2::dispersions(dds) <<- S4Vectors::mcols(dds)$dispGeneEst
          dds <<- DESeq2::nbinomWaldTest(dds, quiet = TRUE)
          dispersion_fallback <<- TRUE
          return(dds)
        }
        stop(e)
      }
    )
    if (isTRUE(dispersion_fallback)) {
      warnings <- c(warnings, paste0(
        "DESeq2 离散度拟合退化（所有 gene-wise dispersion 估计过于接近），",
        "已按 DESeq2 官方建议改用 gene-wise dispersion 估计（dispGeneEst）继续 Wald 检验；",
        "结果可用，但离散度模型不确定性较高，请谨慎解读。"
      ))
    }
    res <- DESeq2::results(dds, contrast = c("group", treatment, control))
    res_df <- data.frame(gene = rownames(res), logFC = res$log2FoldChange,
                         pvalue = res$pvalue, padj = res$padj,
                         stringsAsFactors = FALSE)
  } else if (method == "edger") {
    if (!requireNamespace("edgeR", quietly = TRUE)) stop("package 'edgeR' is not installed")
    y <- edgeR::DGEList(counts = round(counts_f), group = groups)
    y <- edgeR::calcNormFactors(y)
    design <- stats::model.matrix(~ groups)
    # Sanitize coefficient names consistently (group labels may contain spaces).
    colnames(design) <- make.names(colnames(design))
    y <- edgeR::estimateDisp(y, design)
    fit <- edgeR::glmQLFit(y, design)
    coef_name <- paste0("groups", make.names(treatment))
    coef_idx <- which(colnames(design) == coef_name)
    if (!length(coef_idx)) {
      stop(sprintf("cannot locate contrast coefficient %s; design: %s",
                   coef_name, paste(colnames(design), collapse = ", ")))
    }
    qlf <- edgeR::glmQLFTest(fit, coef = coef_idx)
    tt <- edgeR::topTags(qlf, n = Inf, sort.by = "none")$table
    res_df <- data.frame(gene = rownames(tt), logFC = tt$logFC,
                         pvalue = tt$PValue, padj = tt$FDR,
                         stringsAsFactors = FALSE)
  } else if (method %in% c("limma", "limma-voom", "voom")) {
    if (!requireNamespace("limma", quietly = TRUE)) stop("package 'limma' is not installed")
    if (!requireNamespace("edgeR", quietly = TRUE)) stop("package 'edgeR' is not installed")
    y <- edgeR::DGEList(counts = round(counts_f), group = groups)
    y <- edgeR::calcNormFactors(y)
    design <- stats::model.matrix(~ 0 + groups)
    colnames(design) <- make.names(levels(groups))
    v <- limma::voom(y, design, plot = FALSE)
    fit <- limma::lmFit(v, design)
    con <- limma::makeContrasts(
      contrasts = paste0(make.names(treatment), " - ", make.names(control)),
      levels = design)
    fit2 <- limma::contrasts.fit(fit, con)
    fit2 <- limma::eBayes(fit2)
    tt <- limma::topTable(fit2, number = Inf, sort.by = "none")
    res_df <- data.frame(gene = rownames(tt), logFC = tt$logFC,
                         pvalue = tt$P.Value, padj = tt$adj.P.Val,
                         stringsAsFactors = FALSE)
  } else {
    stop(sprintf("unsupported method %s (use deseq2 / edger / limma)", method))
  }

  res_df$padj[!is.finite(res_df$padj)] <- NA
  res_df$pvalue[!is.finite(res_df$pvalue)] <- NA
  res_df <- res_df[order(res_df$padj, res_df$pvalue, na.last = TRUE), , drop = FALSE]
  rownames(res_df) <- NULL

  padj_cut <- as.numeric(params$padj_cutoff)[1]
  lfc_cut <- as.numeric(params$lfc_cutoff)[1]
  sig <- !is.na(res_df$padj) & res_df$padj < padj_cut & abs(res_df$logFC) > lfc_cut
  n_up <- sum(sig & res_df$logFC > 0, na.rm = TRUE)
  n_down <- sum(sig & res_df$logFC < 0, na.rm = TRUE)

  .rda_write_csv(res_df[, c("gene", "logFC", "pvalue", "padj")],
                 file.path(output_dir, "DE_result.csv"))

  highlight_genes <- bioa_parse_highlight_genes(params)
  highlight_matched <- intersect(highlight_genes, res_df$gene)
  summary_obj <- list(
    method = method,
    requested_method = requested_method,
    contrast = contrast,
    expression_type = expression_type,
    inference_type = inference_type,
    requested_inference_type = requested_inference,
    treatment = treatment,
    control = control,
    padj_cutoff = padj_cut,
    lfc_cutoff = lfc_cut,
    n_tested = nrow(res_df),
    n_significant = as.integer(n_up + n_down),
    n_up = as.integer(n_up),
    n_down = as.integer(n_down),
    n_filtered = as.integer(nrow(counts) - nrow(counts_f)),
    top_genes = as.list(head(res_df$gene, 10L)),
    top_significant_genes = as.list(head(res_df$gene[sig], 10L)),
    logfc_range = if (any(is.finite(res_df$logFC))) {
      as.list(range(res_df$logFC, na.rm = TRUE))
    } else NULL,
    padj_min = if (any(is.finite(res_df$padj))) min(res_df$padj, na.rm = TRUE) else NULL,
    highlight_genes_requested = as.list(highlight_genes),
    highlight_genes_matched = as.list(highlight_matched),
    highlight_genes_missing = as.list(setdiff(highlight_genes, res_df$gene)),
    warnings = as.list(warnings),
    software = list(
      r_version = paste(R.version$major, R.version$minor, sep = "."),
      packages = list(
        edgeR = .rda_pkg_version("edgeR"),
        limma = .rda_pkg_version("limma"),
        DESeq2 = .rda_pkg_version("DESeq2")
      )
    )
  )
  .rda_write_json(summary_obj, file.path(output_dir, "de_summary.json"))

  p <- res_df$pvalue
  pos <- p[is.finite(p) & p > 0]
  floor_p <- if (length(pos)) min(pos) else .Machine$double.eps
  p[!is.finite(p) | p <= 0] <- floor_p
  y <- -log10(p)
  style <- bioa_style_from_params(params)
  plot_df <- data.frame(
    gene = res_df$gene,
    logFC = res_df$logFC,
    neglog10p = y,
    direction = ifelse(sig, ifelse(res_df$logFC > 0, "Up", "Down"), "NS"),
    stringsAsFactors = FALSE
  )
  plot_df <- plot_df[is.finite(plot_df$logFC) & is.finite(plot_df$neglog10p), , drop = FALSE]
  plot_df$direction <- factor(plot_df$direction, levels = c("Up", "Down", "NS"))
  sem <- bioa_semantic_colors(style$palette)
  p <- ggplot2::ggplot(plot_df,
                       ggplot2::aes(x = logFC, y = neglog10p, colour = direction)) +
    ggplot2::geom_point(size = 1.5, alpha = 0.8) +
    ggplot2::scale_colour_manual(
      values = c(Up = sem[["up"]], Down = sem[["down"]], NS = sem[["ns"]]),
      labels = c(Up = sprintf("Up (%d)", n_up),
                 Down = sprintf("Down (%d)", n_down), NS = "NS"),
      drop = FALSE) +
    ggplot2::geom_vline(xintercept = c(-lfc_cut, lfc_cut),
                        linetype = 2, colour = "grey40") +
    ggplot2::geom_hline(yintercept = -log10(padj_cut),
                        linetype = 2, colour = "grey40") +
    ggplot2::labs(x = sprintf("log2 fold change (%s / %s)", treatment, control),
                  y = "-log10(p-value)", colour = NULL,
                  title = sprintf("Volcano: %s (%s)", contrast, method)) +
    bioa_theme_from_params(params)
  hl <- plot_df[plot_df$gene %in% highlight_matched, , drop = FALSE]
  if (nrow(hl)) {
    if (requireNamespace("ggrepel", quietly = TRUE)) {
      p <- p + ggrepel::geom_text_repel(
        data = hl, ggplot2::aes(label = gene), size = style$label_size,
        show.legend = FALSE, max.overlaps = Inf)
    } else {
      p <- p + ggplot2::geom_text(
        data = hl, ggplot2::aes(label = gene), size = style$label_size,
        vjust = -0.8, check_overlap = TRUE, show.legend = FALSE)
    }
  }
  bioa_save_from_params(p, file.path(output_dir, "volcano.png"), params)

  cat(sprintf(
    "[DE] expression_type=%s inference_type=%s method=%s contrast=%s tested=%d significant=%d (up %d / down %d)\n",
    expression_type, inference_type, method, contrast,
    nrow(res_df), n_up + n_down, n_up, n_down))

  invisible(summary_obj)
}
