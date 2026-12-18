# explore_data :: core analysis library
#
# Entry point: run_explore(inputs, params, output_dir)
# Deterministic QC + PCA over a gene-by-sample matrix and sample metadata.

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

.rda_parse_meta <- function(group_path) {
  group_df <- .rda_read_table(group_path)
  cn <- tolower(colnames(group_df))
  if (!all(c("sample", "group") %in% cn)) {
    stop(sprintf("group table must have columns sample/group; found: %s",
                 paste(colnames(group_df), collapse = ", ")))
  }
  data.frame(
    sample = as.character(group_df[[match("sample", cn)]]),
    group = as.character(group_df[[match("group", cn)]]),
    stringsAsFactors = FALSE
  )
}

run_explore <- function(inputs, params, output_dir) {
  counts_df <- .rda_read_table(inputs$counts)
  if (ncol(counts_df) < 2L) stop("counts matrix needs a gene-id column plus sample columns")
  genes <- as.character(counts_df[[1L]])
  mat <- as.matrix(counts_df[, -1L, drop = FALSE])
  storage.mode(mat) <- "double"
  rownames(mat) <- genes
  if (any(!is.finite(mat))) stop("counts matrix contains non-numeric or missing values")

  meta <- .rda_parse_meta(inputs$group)
  if (anyDuplicated(meta$sample)) stop("duplicate sample ids in group table")
  missing_cols <- setdiff(meta$sample, colnames(mat))
  if (length(missing_cols)) {
    stop(sprintf("group samples missing from counts columns: %s",
                 paste(missing_cols, collapse = ", ")))
  }
  mat <- mat[, meta$sample, drop = FALSE]

  lib <- colSums(mat)
  detected <- colSums(mat > 0)
  warnings <- character(0)
  if (any(lib <= 0)) warnings <- c(warnings, "one or more samples have zero library size")
  bad_det <- meta$sample[detected < 1]
  if (length(bad_det)) {
    warnings <- c(warnings, sprintf("samples with no detected genes: %s",
                                    paste(bad_det, collapse = ", ")))
  }
  grp_tab <- table(meta$group)
  if (any(grp_tab < 2)) {
    warnings <- c(warnings, "a group has fewer than 2 samples")
  }
  if (nrow(meta) < 3) warnings <- c(warnings, "fewer than 3 samples")

  sample_qc <- data.frame(
    sample = meta$sample,
    group = meta$group,
    library_size = as.numeric(lib),
    detected_genes = as.integer(detected),
    stringsAsFactors = FALSE
  )
  .rda_write_csv(sample_qc, file.path(output_dir, "sample_qc.csv"))

  # PCA on log2-CPM of the most variable genes (guard against zero libraries).
  cpm <- sweep(mat, 2L, pmax(lib, 1), "/") * 1e6
  logcpm <- log2(cpm + 1)
  gene_var <- apply(logcpm, 1L, stats::var)
  gene_var[!is.finite(gene_var)] <- 0
  top_n <- as.integer(params$top_variable_genes)[1]
  if (!is.finite(top_n) || top_n < 2L) top_n <- 500L
  top_n <- min(top_n, nrow(logcpm))
  keep <- order(gene_var, decreasing = TRUE)[seq_len(max(2L, top_n))]
  keep <- keep[gene_var[keep] > 0]
  pc1_var <- NA_real_
  pc2_var <- NA_real_
  if (length(keep) >= 2L && ncol(logcpm) >= 2L) {
    pca <- stats::prcomp(t(logcpm[keep, , drop = FALSE]), center = TRUE, scale. = FALSE)
    scores <- pca$x
    pct <- round(100 * (pca$sdev^2) / sum(pca$sdev^2), 2)
    pc1_var <- pct[1]
    pc2_var <- pct[2]
    png(file.path(output_dir, "pca.png"), width = 1200, height = 900, res = 150)
    on.exit(grDevices::dev.off(), add = TRUE)
    groups <- factor(meta$group)
    cols <- grDevices::rainbow(nlevels(groups))[as.integer(groups)]
    graphics::plot(scores[, 1], scores[, 2], pch = 20, cex = 1.4, col = cols,
                   xlab = sprintf("PC1 (%.2f%%)", pct[1]),
                   ylab = sprintf("PC2 (%.2f%%)", pct[2]),
                   main = "PCA (log2 CPM, most variable genes)")
    graphics::legend("topright", legend = levels(groups),
                     col = grDevices::rainbow(nlevels(groups)), pch = 20, bty = "n")
    grDevices::dev.off()
    on.exit()
  } else {
    png(file.path(output_dir, "pca.png"), width = 1200, height = 900, res = 150)
    graphics::plot.new()
    graphics::title(main = "PCA unavailable")
    graphics::text(0.5, 0.5, "Insufficient variable genes/samples for PCA")
    grDevices::dev.off()
  }

  summary_obj <- list(
    n_genes = nrow(mat),
    n_samples = ncol(mat),
    n_groups = length(grp_tab),
    groups = as.list(setNames(as.integer(grp_tab), names(grp_tab))),
    median_library_size = stats::median(lib),
    min_library_size = min(lib),
    max_library_size = max(lib),
    min_detected_genes = min(as.integer(detected)),
    pc1_variance_pct = pc1_var,
    pc2_variance_pct = pc2_var,
    warnings = as.list(warnings),
    software = list(
      r_version = paste(R.version$major, R.version$minor, sep = "."),
      packages = list(jsonlite = tryCatch(as.character(utils::packageVersion("jsonlite")),
                                          error = function(e) NA_character_))
    )
  )
  .rda_write_json(summary_obj, file.path(output_dir, "qc_summary.json"))
  cat(sprintf("[explore] genes=%d samples=%d groups=%d warnings=%d\n",
              nrow(mat), ncol(mat), length(grp_tab), length(warnings)))
  invisible(summary_obj)
}
