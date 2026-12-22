# normalize_expression :: core analysis library
#
# Entry point: run_normalize_expression(inputs, params, output_dir)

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

.rda_norm <- function(x) {
  tolower(gsub("[[:space:]_./-]+", "", trimws(as.character(x))))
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

.rda_pca_plot <- function(expr, group_labels, top_n, path, title,
                          palette = "npg", params = NULL) {
  style <- bioa_style_from_params(params)
  if (nrow(expr) < 2L) stop("fewer than 2 genes available for PCA")
  gene_var <- apply(expr, 1L, stats::var)
  gene_var[!is.finite(gene_var)] <- 0
  top_n <- max(2L, min(as.integer(top_n)[1], nrow(expr)))
  keep <- order(gene_var, decreasing = TRUE)[seq_len(top_n)]
  keep <- keep[gene_var[keep] > 0]
  if (length(keep) < 2L) stop("fewer than 2 variable genes available for PCA")
  pca <- stats::prcomp(t(expr[keep, , drop = FALSE]), center = TRUE, scale. = FALSE)
  var_pct <- 100 * (pca$sdev^2) / sum(pca$sdev^2)
  pc1 <- pca$x[, 1]
  pc2 <- if (ncol(pca$x) >= 2L) pca$x[, 2] else rep(0, length(pc1))
  labs <- if (is.null(group_labels)) rep("all", ncol(expr)) else group_labels
  labs[is.na(labs) | !nzchar(labs)] <- "NA"
  groups <- sort(unique(labs))
  pca_df <- data.frame(
    PC1 = pc1, PC2 = pc2, sample = colnames(expr),
    group = factor(labs, levels = groups), stringsAsFactors = FALSE
  )
  pal_name <- if (!is.null(params)) style$palette else palette
  pal <- stats::setNames(bioa_palette(pal_name, length(groups)), groups)
  p <- ggplot2::ggplot(pca_df,
                       ggplot2::aes(x = PC1, y = PC2, colour = group)) +
    ggplot2::geom_point(size = 3) +
    ggplot2::geom_text(ggplot2::aes(label = sample), size = style$label_size,
                       vjust = -0.7, show.legend = FALSE) +
    ggplot2::scale_colour_manual(values = pal, drop = FALSE) +
    ggplot2::labs(
      x = sprintf("PC1 (%.1f%%)", var_pct[1]),
      y = sprintf("PC2 (%.1f%%)", if (length(var_pct) >= 2) var_pct[2] else 0),
      colour = "Group", title = title) +
    (if (is.null(params)) bioa_theme(15) else bioa_theme_from_params(params))
  if (is.null(params)) bioa_save(p, path) else bioa_save_from_params(p, path, params)
  list(pc1_var = as.numeric(var_pct[1]),
       pc2_var = as.numeric(if (length(var_pct) >= 2) var_pct[2] else 0),
       n_genes_used = length(keep))
}

run_normalize_expression <- function(inputs, params, output_dir) {
  counts_df <- .rda_read_table(inputs$counts)
  if (ncol(counts_df) < 2L) stop("counts matrix needs a gene-id column plus sample columns")
  genes <- as.character(counts_df[[1L]])
  mat <- as.matrix(counts_df[, -1L, drop = FALSE])
  storage.mode(mat) <- "double"
  rownames(mat) <- make.unique(genes)
  if (any(!is.finite(mat))) stop("counts matrix contains non-numeric or missing values")
  if (any(mat < 0)) stop("counts matrix contains negative values")

  warnings <- character(0)
  if (any(abs(mat - round(mat)) > 1e-8)) {
    warnings <- c(warnings,
      "counts matrix contains non-integer values; log2-CPM normalization is designed for counts")
  }
  lib <- colSums(mat)
  if (any(lib <= 0)) stop("one or more samples have zero library size")

  method <- as.character(params$method)[1]
  if (!method %in% c("tmm_log2cpm", "log2cpm", "tpm")) method <- "tmm_log2cpm"
  min_count <- as.integer(params$min_count)[1]
  if (!is.finite(min_count) || min_count < 0L) min_count <- 10L
  min_samples <- as.integer(params$min_samples)[1]
  if (!is.finite(min_samples) || min_samples < 1L) min_samples <- 1L
  min_samples <- min(min_samples, ncol(mat))

  keep <- rowSums(mat >= min_count) >= min_samples
  if (!any(keep)) {
    stop(sprintf("no genes remain after filtering (count >= %d in >= %d samples)",
                 min_count, min_samples))
  }
  n_input <- nrow(mat)
  mat_f <- mat[keep, , drop = FALSE]
  if (!any(keep)) stop("no genes remain after filtering")

  norm_factors <- rep(1, ncol(mat_f))
  names(norm_factors) <- colnames(mat_f)
  length_info <- NULL
  if (method == "tpm") {
    if (is.null(inputs$gene_lengths) || !length(inputs$gene_lengths) ||
        !nzchar(as.character(inputs$gene_lengths)[1])) {
      stop("method=tpm requires a gene_lengths input table with gene id and length (bp) columns")
    }
    len_df <- .rda_read_table(inputs$gene_lengths)
    if (!nrow(len_df) || ncol(len_df) < 2L) {
      stop("gene_lengths table needs a gene-id column and a length (bp) column")
    }
    len_header <- colnames(len_df)
    gene_aliases <- c("gene", "geneid", "gene_id", "id", "ensembl", "symbol",
                      "基因", "基因id")
    len_aliases <- c("length", "genelength", "gene_length", "effectivelength",
                     "effective_length", "exonlength", "len", "bp")
    g_idx <- which(.rda_norm(len_header) %in% .rda_norm(gene_aliases))
    g_idx <- if (length(g_idx)) g_idx[[1L]] else 1L
    l_idx <- which(.rda_norm(len_header) %in% .rda_norm(len_aliases))
    l_idx <- if (length(l_idx)) l_idx[[1L]] else if (ncol(len_df) >= 2L) 2L else 1L
    len_ids <- sub("\\.[0-9]+$", "", trimws(as.character(len_df[[g_idx]])))
    len_vals <- suppressWarnings(as.numeric(len_df[[l_idx]]))
    valid_len <- !is.na(len_vals) & is.finite(len_vals) & len_vals > 0
    len_map <- stats::setNames(len_vals[valid_len], len_ids[valid_len])
    gene_keys <- sub("\\.[0-9]+$", "", rownames(mat_f))
    matched_len <- unname(len_map[gene_keys])
    if (all(is.na(matched_len))) {
      stop("no gene ids in gene_lengths matched counts matrix gene ids")
    }
    if (any(is.na(matched_len))) {
      warnings <- c(warnings, sprintf(
        "%d gene(s) had no usable length and were omitted from TPM calculation",
        sum(is.na(matched_len))))
      mat_f <- mat_f[!is.na(matched_len), , drop = FALSE]
      matched_len <- matched_len[!is.na(matched_len)]
    }
    if (!nrow(mat_f)) stop("no genes remain after matching gene lengths")
    rate <- sweep(mat_f, 1L, matched_len / 1000, "/")
    tpm_mat <- sweep(rate, 2L, colSums(rate), "/") * 1e6
    tpm_mat[!is.finite(tpm_mat)] <- 0
    log_expr <- log2(tpm_mat + 1)
    value_df <- data.frame(gene = rownames(mat_f), round(tpm_mat, 4),
                           check.names = FALSE, stringsAsFactors = FALSE)
    length_info <- list(
      n_lengths_matched = length(matched_len),
      n_genes_dropped_no_length = sum(is.na(len_map[gene_keys]))
    )
    .rda_write_csv(value_df, file.path(output_dir, "normalized_expression.csv"))
  } else {
    if (method == "tmm_log2cpm") {
      if (!requireNamespace("edgeR", quietly = TRUE)) {
        stop("edgeR package is required for method=tmm_log2cpm")
      }
      dge <- edgeR::DGEList(counts = mat_f)
      dge <- edgeR::calcNormFactors(dge, method = "TMM")
      norm_factors <- as.numeric(dge$samples$norm.factors)
      names(norm_factors) <- colnames(mat_f)
      eff_lib <- dge$samples$lib.size * dge$samples$norm.factors
      cpm_mat <- sweep(mat_f, 2L, eff_lib, "/") * 1e6
    } else {
      cpm_mat <- sweep(mat_f, 2L, colSums(mat_f), "/") * 1e6
    }
    log_expr <- log2(cpm_mat + 1)
    log_expr[!is.finite(log_expr)] <- 0
    out_df <- data.frame(gene = rownames(log_expr), round(log_expr, 4),
                         check.names = FALSE, stringsAsFactors = FALSE)
    .rda_write_csv(out_df, file.path(output_dir, "normalized_expression.csv"))
  }

  group_labels <- NULL
  if (!is.null(inputs$group) && length(inputs$group) && nzchar(as.character(inputs$group)[1])) {
    meta <- .rda_parse_group(inputs$group)
    meta <- meta[!duplicated(meta$sample), , drop = FALSE]
    group_labels <- meta$group[match(colnames(log_expr), meta$sample)]
    if (all(is.na(group_labels))) {
      warnings <- c(warnings, "group table samples do not match counts columns; PCA is uncolored")
      group_labels <- NULL
    }
  }
  top_var <- as.integer(params$top_variable_genes)[1]
  if (!is.finite(top_var) || top_var < 2L) top_var <- 500L
  pca_res <- .rda_pca_plot(log_expr, group_labels, top_var,
                           file.path(output_dir, "normalized_pca.png"),
                           sprintf("Normalized expression PCA (%s)", method),
                           palette = as.character(params$palette)[1],
                           params = params)

  normalization_text <- switch(method,
    tmm_log2cpm = "TMM-normalized log2(CPM + 1)",
    log2cpm = "log2(CPM + 1)",
    tpm = "TPM (transcripts per million, gene-length normalized)"
  )
  summary_obj <- list(
    method = method,
    normalization = normalization_text,
    output_scale = if (method == "tpm") "TPM" else "log2(CPM + 1)",
    n_input_genes = n_input,
    n_genes_kept = nrow(log_expr),
    n_samples = ncol(log_expr),
    min_count = min_count,
    min_samples = min_samples,
    pc1_variance_pct = as.numeric(pca_res$pc1_var),
    pc2_variance_pct = as.numeric(pca_res$pc2_var),
    pca_genes_used = as.integer(pca_res$n_genes_used),
    warnings = as.list(warnings)
  )
  if (method != "tpm") {
    summary_obj$norm_factors <- as.list(round(norm_factors, 4))
  }
  if (!is.null(length_info)) {
    summary_obj$gene_lengths <- length_info
  }
  .rda_write_json(summary_obj, file.path(output_dir, "normalize_summary.json"))
  cat(sprintf("[normalize_expression] method=%s kept=%d/%d samples=%d\n",
              method, nrow(log_expr), n_input, ncol(log_expr)))
  invisible(summary_obj)
}
