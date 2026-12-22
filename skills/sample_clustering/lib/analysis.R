# sample_clustering :: core analysis library
#
# Entry point: run_sample_clustering(inputs, params, output_dir)
# Sample correlation, hierarchical clustering and annotated heatmap on log2 CPM.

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

.rda_draw_cluster_heatmap <- function(cor_mat, meta, linkage, path,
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
        cor_mat,
        color = heat_cols,
        annotation_col = ann,
        annotation_colors = ann_colors,
        clustering_distance_rows = "correlation",
        clustering_distance_cols = "correlation",
        clustering_method = linkage,
        display_numbers = TRUE,
        number_format = "%.2f",
        fontsize = style$font_size,
        angle_col = if (isTRUE(style$label_rotation)) 45 else 0,
        main = "Sample correlation (log2 CPM, top variable genes)",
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
    cor_mat,
    symm = TRUE,
    main = "Sample correlation (log2 CPM, top variable genes)",
    margins = c(8, 8),
    cexRow = max(0.5, style$font_size / 18),
    cexCol = max(0.5, style$font_size / 18),
    Colv = NA,
    Rowv = NA
  )
  grDevices::dev.off()
  on.exit()
  invisible(TRUE)
}

run_sample_clustering <- function(inputs, params, output_dir) {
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
  if (nrow(meta) < 2L) stop("at least 2 samples are required for clustering")
  mat <- mat[, meta$sample, drop = FALSE]

  warnings <- character(0)
  lib <- colSums(mat)
  if (any(lib <= 0)) {
    stop("one or more samples have zero library size; cannot compute CPM")
  }

  cpm <- sweep(mat, 2L, lib, "/") * 1e6
  logcpm <- log2(cpm + 1)
  gene_var <- apply(logcpm, 1L, stats::var)
  gene_var[!is.finite(gene_var)] <- 0

  top_n <- as.integer(params$top_variable_genes)[1]
  if (!is.finite(top_n) || top_n < 2L) top_n <- 500L
  top_n <- min(top_n, nrow(logcpm))
  ord <- order(gene_var, decreasing = TRUE)
  keep <- ord[seq_len(max(2L, top_n))]
  keep <- keep[gene_var[keep] > 0]
  if (length(keep) < 2L) {
    stop("fewer than 2 genes with non-zero variance; cannot cluster samples")
  }
  if (length(keep) < min(top_n, nrow(logcpm))) {
    warnings <- c(warnings, "fewer variable genes than requested were available")
  }

  sub <- logcpm[keep, , drop = FALSE]
  cor_mat <- stats::cor(sub, method = "pearson")
  cor_mat[!is.finite(cor_mat)] <- 0
  diag(cor_mat) <- 1
  dimnames(cor_mat) <- list(meta$sample, meta$sample)

  linkage <- as.character(params$linkage)[1]
  if (!linkage %in% c("average", "complete", "ward.D2")) {
    stop("linkage must be average, complete or ward.D2")
  }
  n_clusters_req <- as.integer(params$n_clusters)[1]
  if (!is.finite(n_clusters_req) || n_clusters_req < 1L) n_clusters_req <- 2L
  k <- max(1L, min(n_clusters_req, nrow(cor_mat)))

  dist_obj <- stats::as.dist(1 - cor_mat)
  hc <- stats::hclust(dist_obj, method = linkage)
  clusters <- stats::cutree(hc, k = k)
  clusters <- as.integer(clusters[meta$sample])

  cor_df <- data.frame(sample = meta$sample, cor_mat, check.names = FALSE,
                       stringsAsFactors = FALSE)
  .rda_write_csv(cor_df, file.path(output_dir, "sample_correlation.csv"))

  cluster_df <- data.frame(
    sample = meta$sample,
    group = meta$group,
    cluster = clusters,
    stringsAsFactors = FALSE
  )
  .rda_write_csv(cluster_df, file.path(output_dir, "sample_clusters.csv"))

  cluster_tab <- table(clusters)
  offdiag <- cor_mat[upper.tri(cor_mat)]
  summary_obj <- list(
    n_samples = nrow(meta),
    n_genes_used = length(keep),
    n_clusters = length(unique(clusters)),
    requested_n_clusters = n_clusters_req,
    linkage = linkage,
    top_variable_genes = top_n,
    cluster_sizes = as.list(setNames(as.integer(cluster_tab),
                                     paste0("cluster_", names(cluster_tab)))),
    mean_offdiag_correlation = if (length(offdiag)) mean(offdiag, na.rm = TRUE) else NA_real_,
    warnings = as.list(warnings),
    software = list(
      r_version = paste(R.version$major, R.version$minor, sep = "."),
      packages = list(
        pheatmap = tryCatch(as.character(utils::packageVersion("pheatmap")),
                            error = function(e) NA_character_)
      )
    )
  )
  .rda_write_json(summary_obj, file.path(output_dir, "clustering_summary.json"))

  .rda_draw_cluster_heatmap(cor_mat, meta, linkage,
                            file.path(output_dir, "correlation_heatmap.png"),
                            palette = as.character(params$palette)[1],
                            params = params)

  cat(sprintf("[sample_clustering] samples=%d genes_used=%d clusters=%d\n",
              nrow(meta), length(keep), length(unique(clusters))))
  invisible(summary_obj)
}
