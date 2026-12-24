# batch_correction :: core analysis library
#
# Entry point: run_batch_correction(inputs, params, output_dir)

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

.rda_find_col <- function(header, name) {
  if (is.null(name) || !nzchar(trimws(as.character(name)[1]))) return(NA_integer_)
  target <- trimws(as.character(name)[1])
  if (target %in% header) return(match(target, header))
  hits <- which(.rda_norm(header) == .rda_norm(target))
  if (length(hits) == 1L) hits[[1L]] else NA_integer_
}

.rda_alias_col <- function(header, aliases) {
  norm_header <- .rda_norm(header)
  hits <- which(norm_header %in% .rda_norm(aliases))
  if (length(hits)) hits[[1L]] else NA_integer_
}

.rda_extract_char_field <- function(values, field) {
  norm_field <- .rda_norm(field)
  out <- rep(NA_character_, length(values))
  for (i in seq_along(values)) {
    cell <- trimws(as.character(values[i]))
    if (!nzchar(cell) || !grepl(":", cell, fixed = TRUE)) next
    key <- trimws(sub(":.*$", "", cell))
    if (.rda_norm(key) == norm_field) {
      out[i] <- trimws(sub("^[^:]*:", "", cell))
    }
  }
  out
}

.rda_resolve_field <- function(df, field, param_name) {
  header <- colnames(df)
  if (!is.null(field) && length(field) && nzchar(trimws(as.character(field)[1]))) {
    target <- trimws(as.character(field)[1])
    idx <- .rda_find_col(header, target)
    if (!is.na(idx)) {
      return(list(values = trimws(as.character(df[[idx]])), used = header[[idx]]))
    }
    for (j in seq_len(ncol(df))) {
      extracted <- .rda_extract_char_field(df[[j]], target)
      if (any(!is.na(extracted) & nzchar(extracted))) {
        return(list(values = extracted, used = target))
      }
    }
    stop(sprintf("%s '%s' not found as a column or 'key: value' cell; columns: %s",
                 param_name, target, paste(header, collapse = ", ")))
  }
  list(values = NULL, used = NULL)
}

.rda_resolve_sample_column <- function(df, param, counts_cols) {
  header <- colnames(df)
  if (!is.null(param) && length(param) && nzchar(trimws(as.character(param)[1]))) {
    idx <- .rda_find_col(header, param)
    if (is.na(idx)) {
      stop(sprintf("sample_column '%s' not found; columns: %s",
                   param, paste(header, collapse = ", ")))
    }
    return(idx)
  }
  aliases <- c("sample", "samples", "sampleid", "samplename", "id", "name",
               "gsm", "geoaccession", "title", "样本", "样本id", "样本名",
               "barcode", "aliquot", "patient", "tcgasampleid", "entityid")
  alias_idx <- .rda_alias_col(header, aliases)
  if (!is.na(alias_idx)) return(alias_idx)
  best_idx <- 1L
  best_n <- -1L
  counts_norm <- .rda_norm(counts_cols)
  for (idx in seq_len(ncol(df))) {
    n_match <- sum(.rda_norm(df[[idx]]) %in% counts_norm)
    if (n_match > best_n) {
      best_n <- n_match
      best_idx <- idx
    }
  }
  best_idx
}

.rda_tcga_aliases <- function(sample) {
  s <- trimws(as.character(sample)[1])
  if (is.na(s) || !nzchar(s)) return(character(0))
  m <- regexec(
    "^(TCGA-[A-Za-z0-9]{2}-[A-Za-z0-9]{4})(?:-([A-Za-z0-9]{2})[A-Za-z0-9]?)?",
    s, ignore.case = TRUE, perl = TRUE
  )
  hit <- regmatches(s, m)[[1]]
  if (length(hit) < 2L || !nzchar(hit[2])) return(character(0))
  base <- tolower(hit[2])
  keys <- c(.rda_norm(base))
  if (length(hit) >= 3L && nzchar(hit[3])) {
    keys <- c(keys, .rda_norm(paste0(base, "-", hit[3])))
  }
  unique(keys)
}

.rda_pca_coords <- function(expr, top_n) {
  gene_var <- apply(expr, 1L, stats::var)
  gene_var[!is.finite(gene_var)] <- 0
  top_n <- max(2L, min(as.integer(top_n)[1], nrow(expr)))
  keep <- order(gene_var, decreasing = TRUE)[seq_len(top_n)]
  keep <- keep[gene_var[keep] > 0]
  if (length(keep) < 2L) stop("fewer than 2 variable genes available for PCA")
  pca <- stats::prcomp(t(expr[keep, , drop = FALSE]), center = TRUE, scale. = FALSE)
  var_pct <- 100 * (pca$sdev^2) / sum(pca$sdev^2)
  list(pc1 = pca$x[, 1],
       pc2 = if (ncol(pca$x) >= 2L) pca$x[, 2] else rep(0, nrow(pca$x)),
       var1 = as.numeric(var_pct[1]),
       var2 = as.numeric(if (length(var_pct) >= 2) var_pct[2] else 0),
       n_genes = length(keep))
}

.rda_draw_pca_pair <- function(before, after, batch, group, path,
                               palette = "npg", params = NULL) {
  style <- bioa_style_from_params(params)
  pal_name <- if (!is.null(params)) style$palette else palette
  batches <- sort(unique(batch))
  pal <- stats::setNames(bioa_palette(pal_name, length(batches)), batches)
  sample_names <- names(before$pc1)
  if (is.null(sample_names)) sample_names <- names(after$pc1)
  if (is.null(sample_names)) sample_names <- as.character(seq_along(before$pc1))
  has_group <- !is.null(group) && any(!is.na(group) & nzchar(as.character(group)))
  if (has_group) {
    group_levels <- sort(unique(group))
    group_lab <- factor(as.character(group), levels = group_levels)
  } else {
    group_lab <- factor(rep("All", length(batch)))
  }
  make_df <- function(pc, panel_title, panel_label) {
    data.frame(
      PC1 = as.numeric(pc$pc1),
      PC2 = as.numeric(pc$pc2),
      sample = sample_names,
      Batch = factor(as.character(batch), levels = batches),
      Group = group_lab,
      panel = sprintf("%s (PC1 %.1f%%, PC2 %.1f%%)",
                      panel_title, pc$var1, pc$var2),
      stringsAsFactors = FALSE
    )
  }
  plot_df <- rbind(
    make_df(before, "Before batch correction", "before"),
    make_df(after, "After batch correction", "after")
  )
  plot_df$panel <- factor(plot_df$panel, levels = unique(plot_df$panel))
  p <- ggplot2::ggplot(plot_df,
                       ggplot2::aes(x = PC1, y = PC2, colour = Batch, shape = Group)) +
    ggplot2::geom_point(size = 2.8) +
    ggplot2::scale_colour_manual(values = pal, drop = FALSE) +
    ggplot2::labs(x = "PC1", y = "PC2", title = "Batch correction PCA") +
    ggplot2::facet_wrap(~panel, ncol = 1, scales = "free") +
    (if (is.null(params)) bioa_theme(15) else bioa_theme_from_params(params))
  if (nrow(plot_df) <= 120L) {
    p <- p + ggplot2::geom_text(ggplot2::aes(label = sample),
                                size = style$label_size,
                                vjust = -0.7, show.legend = FALSE)
  }
  if (is.null(params)) bioa_save(p, path) else bioa_save_from_params(p, path, params)
}

run_batch_correction <- function(inputs, params, output_dir) {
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

  meta_df <- .rda_read_table(inputs$metadata)
  if (!nrow(meta_df) || ncol(meta_df) < 2L) {
    stop("metadata table needs at least a sample column and a batch column")
  }
  sample_idx <- .rda_resolve_sample_column(meta_df, params$sample_column, colnames(mat))
  sample_col <- colnames(meta_df)[[sample_idx]]
  raw_samples <- trimws(as.character(meta_df[[sample_idx]]))

  batch_res <- .rda_resolve_field(meta_df, params$batch_field, "batch_field")
  if (is.null(batch_res$values)) {
    batch_aliases <- c("batch", "batchid", "batchnumber", "plate", "run", "lane",
                       "center", "centre", "source", "library", "replicate",
                       "批次", "批次号", "测序批次", "板")
    idx <- .rda_alias_col(colnames(meta_df), batch_aliases)
    if (!is.na(idx)) {
      batch_vals <- trimws(as.character(meta_df[[idx]]))
      batch_field_used <- colnames(meta_df)[[idx]]
    } else {
      candidates <- setdiff(colnames(meta_df), sample_col)
      stop(sprintf(
        "no batch-like column found; specify batch_field. Available columns: %s",
        paste(candidates, collapse = ", ")))
    }
  } else {
    batch_vals <- trimws(as.character(batch_res$values))
    batch_field_used <- batch_res$used
  }

  group_res <- .rda_resolve_field(meta_df, params$group_field, "group_field")
  if (is.null(group_res$values)) {
    group_aliases <- c("group", "condition", "treatment", "class", "status",
                       "type", "subtype", "label", "phenotype", "分组", "组别",
                       "处理", "类别", "sampletype", "tissue", "cohort", "arm",
                       "category", "diseasetype", "stage", "grade", "grouping")
    idx <- .rda_alias_col(colnames(meta_df), group_aliases)
    if (!is.na(idx) && idx != sample_idx) {
      group_vals <- trimws(as.character(meta_df[[idx]]))
      group_field_used <- colnames(meta_df)[[idx]]
    } else {
      group_vals <- rep(NA_character_, nrow(meta_df))
      group_field_used <- ""
      warnings <- c(warnings,
        "no biological group field specified or detected; batch correction is performed without a biological covariate")
    }
  } else {
    group_vals <- trimws(as.character(group_res$values))
    group_field_used <- group_res$used
  }

  valid_meta <- !is.na(raw_samples) & nzchar(raw_samples) &
    !is.na(batch_vals) & nzchar(batch_vals)
  if (!all(valid_meta)) {
    warnings <- c(warnings, sprintf(
      "dropped %d metadata row(s) with empty sample or batch value", sum(!valid_meta)))
  }
  raw_samples <- raw_samples[valid_meta]
  batch_vals <- batch_vals[valid_meta]
  group_vals <- group_vals[valid_meta]

  counts_by_norm <- stats::setNames(colnames(mat), .rda_norm(colnames(mat)))
  meta_lookup <- stats::setNames(seq_along(raw_samples), .rda_norm(raw_samples))
  counts_keep <- character(0)
  idx_keep <- integer(0)
  for (j in seq_along(colnames(mat))) {
    key <- .rda_norm(colnames(mat)[j])
    hit <- meta_lookup[[key]]
    if (is.null(hit)) {
      for (k in .rda_tcga_aliases(colnames(mat)[j])) {
        if (!is.null(meta_lookup[[k]])) { hit <- meta_lookup[[k]]; break }
      }
    }
    if (!is.null(hit)) {
      counts_keep <- c(counts_keep, colnames(mat)[j])
      idx_keep <- c(idx_keep, hit)
    }
  }
  if (length(counts_keep) < 2L) {
    stop("fewer than 2 samples could be matched between counts and metadata")
  }
  if (length(counts_keep) < ncol(mat)) {
    warnings <- c(warnings, sprintf(
      "%d counts sample(s) had no metadata match and were omitted: %s",
      ncol(mat) - length(counts_keep),
      paste(setdiff(colnames(mat), counts_keep), collapse = ", ")))
  }
  mat <- mat[, counts_keep, drop = FALSE]
  batch <- batch_vals[idx_keep]
  group <- group_vals[idx_keep]

  min_count <- as.integer(params$min_count)[1]
  if (!is.finite(min_count) || min_count < 0L) min_count <- 10L
  min_samples <- as.integer(params$min_samples)[1]
  if (!is.finite(min_samples) || min_samples < 1L) min_samples <- 1L
  min_samples <- min(min_samples, ncol(mat))
  keep_genes <- rowSums(mat >= min_count) >= min_samples
  if (!any(keep_genes)) {
    stop(sprintf("no genes remain after filtering (count >= %d in >= %d samples)",
                 min_count, min_samples))
  }
  n_input <- nrow(mat)
  mat_f <- mat[keep_genes, , drop = FALSE]

  if (!requireNamespace("edgeR", quietly = TRUE)) stop("edgeR package is required")
  dge <- edgeR::DGEList(counts = mat_f)
  dge <- edgeR::calcNormFactors(dge, method = "TMM")
  eff_lib <- dge$samples$lib.size * dge$samples$norm.factors
  log_expr <- log2(sweep(mat_f, 2L, eff_lib, "/") * 1e6 + 1)
  log_expr[!is.finite(log_expr)] <- 0

  batch_factor <- factor(batch)
  batch_levels <- levels(batch_factor)
  group_factor <- NULL
  design <- NULL
  if (any(!is.na(group) & nzchar(group))) {
    group_factor <- factor(group)
    if (nlevels(group_factor) < 2L) {
      warnings <- c(warnings, "group field has fewer than 2 levels; ignored as covariate")
      group_factor <- NULL
    } else {
      cross <- table(batch = batch_factor, group = group_factor)
      confounded <- any(rowSums(cross > 0) == 1L) || any(colSums(cross > 0) == 1L)
      if (confounded) {
        warnings <- c(warnings,
          "biological group is completely confounded with batch; group effect cannot be preserved")
        group_factor <- NULL
      } else {
        design <- stats::model.matrix(~ group_factor)
      }
    }
  }

  before_coords <- .rda_pca_coords(log_expr, params$top_variable_genes)
  corrected <- log_expr
  if (nlevels(batch_factor) < 2L) {
    warnings <- c(warnings,
      "only one batch detected; no batch correction was applied (output is log2-CPM)")
  } else {
    if (!requireNamespace("limma", quietly = TRUE)) stop("limma package is required")
    if (is.null(design)) {
      corrected <- limma::removeBatchEffect(log_expr, batch = batch_factor)
    } else {
      corrected <- limma::removeBatchEffect(log_expr, batch = batch_factor, design = design)
    }
    corrected[!is.finite(corrected)] <- 0
  }
  after_coords <- .rda_pca_coords(corrected, params$top_variable_genes)
  before_coords$pc1 <- stats::setNames(before_coords$pc1, colnames(log_expr))
  before_coords$pc2 <- stats::setNames(before_coords$pc2, colnames(log_expr))
  after_coords$pc1 <- stats::setNames(after_coords$pc1, colnames(corrected))
  after_coords$pc2 <- stats::setNames(after_coords$pc2, colnames(corrected))

  out_df <- data.frame(gene = rownames(corrected), round(corrected, 6),
                       check.names = FALSE, stringsAsFactors = FALSE)
  .rda_write_csv(out_df, file.path(output_dir, "corrected_expression.csv"))

  .rda_draw_pca_pair(before_coords, after_coords, batch, group,
                     file.path(output_dir, "pca_before_after.png"),
                     palette = as.character(params$palette)[1],
                     params = params)

  batch_counts <- table(batch)
  summary_obj <- list(
    method = "limma_removeBatchEffect_log2cpm",
    batch_field = batch_field_used,
    group_field = group_field_used,
    sample_column = sample_col,
    n_samples = ncol(log_expr),
    n_batches = nlevels(batch_factor),
    batches = as.list(setNames(as.integer(batch_counts[names(batch_counts)]),
                               names(batch_counts))),
    batch_effect_removed = nlevels(batch_factor) >= 2L,
    group_preserved = !is.null(group_factor),
    n_genes_input = n_input,
    n_genes_kept = nrow(log_expr),
    min_count = min_count,
    min_samples = min_samples,
    pc1_variance_pct_before = before_coords$var1,
    pc1_variance_pct_after = after_coords$var1,
    pc2_variance_pct_before = before_coords$var2,
    pc2_variance_pct_after = after_coords$var2,
    matrix_semantics = "log_expression_batch_adjusted",
    count_based_de_allowed = FALSE,
    allowed_uses = as.list(c("exploratory_analysis", "visualization")),
    input_scale = "log2_cpm",
    output_scale = "log2_cpm_batch_adjusted",
    semantics_source = "artifact_metadata",
    provenance_note = "AUTHORITATIVE: Artifact Metadata + Provenance; numeric heuristics are auxiliary only",
    warnings = as.list(warnings)
  )
  matrix_meta <- list(
    semantics_version = "bioa.matrix_semantics/v1",
    matrix_semantics = "log_expression_batch_adjusted",
    count_based_de_allowed = FALSE,
    allowed_uses = as.list(c("exploratory_analysis", "visualization")),
    forbidden_uses = as.list(c("raw_counts", "deseq2", "edger", "limma_voom_de")),
    input_scale = "log2_cpm",
    output_scale = "log2_cpm_batch_adjusted",
    method = "limma::removeBatchEffect",
    batch_field = batch_field_used,
    group_field = group_field_used,
    n_samples = ncol(log_expr),
    n_genes = nrow(log_expr),
    semantics_source = "artifact_metadata"
  )
  .rda_write_json(matrix_meta, file.path(output_dir, "corrected_expression.metadata.json"))
  .rda_write_json(summary_obj, file.path(output_dir, "batch_summary.json"))
  cat(sprintf("[batch_correction] batches=%d samples=%d genes=%d warnings=%d\n",
              nlevels(batch_factor), ncol(log_expr), nrow(log_expr), length(warnings)))
  invisible(summary_obj)
}
