# gene_id_convert :: core analysis library
#
# Entry point: run_gene_id_convert(inputs, params, output_dir)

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

.rda_find_gene_col <- function(df, param) {
  header <- colnames(df)
  if (!is.null(param) && length(param) && nzchar(trimws(as.character(param)[1]))) {
    target <- trimws(as.character(param)[1])
    idx <- match(target, header)
    if (is.na(idx)) {
      hits <- which(.rda_norm(header) == .rda_norm(target))
      if (length(hits) == 1L) idx <- hits[[1L]]
    }
    if (is.na(idx)) {
      stop(sprintf("gene_column '%s' not found; columns: %s",
                   target, paste(header, collapse = ", ")))
    }
    return(idx)
  }
  aliases <- c("gene", "genes", "geneid", "genesymbol", "gene_name", "symbol",
               "ensembl", "ensemblid", "ensemblgeneid", "id", "feature",
               "featureid", "probe", "probeid", "基因", "基因名", "基因id")
  idx <- which(.rda_norm(header) %in% .rda_norm(aliases))
  if (length(idx)) idx[[1L]] else 1L
}

.rda_map_types <- function(x) {
  switch(x,
    ensembl = "ENSEMBL",
    symbol = "SYMBOL",
    entrez = "ENTREZID",
    refseq = "REFSEQ",
    uniprot = "UNIPROT",
    "SYMBOL"
  )
}

run_gene_id_convert <- function(inputs, params, output_dir) {
  df <- .rda_read_table(inputs$gene_table)
  if (!nrow(df)) stop("gene table contains no data rows")
  warnings <- character(0)

  gene_idx <- .rda_find_gene_col(df, params$gene_column)
  gene_col <- colnames(df)[[gene_idx]]
  raw_ids <- trimws(as.character(df[[gene_idx]]))
  raw_ids[is.na(raw_ids)] <- ""
  ids <- raw_ids

  strip_version <- if (is.null(params$strip_version)) TRUE else isTRUE(params$strip_version)
  from_type <- as.character(params$from_type)[1]
  if (!from_type %in% c("auto", "ensembl", "symbol", "entrez", "refseq", "uniprot")) {
    from_type <- "auto"
  }
  to_type <- as.character(params$to_type)[1]
  if (!to_type %in% c("symbol", "entrez", "ensembl", "refseq", "uniprot")) {
    to_type <- "symbol"
  }
  keep_unmapped <- if (is.null(params$keep_unmapped)) TRUE else isTRUE(params$keep_unmapped)

  nonempty <- ids[nzchar(ids)]
  if (!length(nonempty)) stop("gene column contains no non-empty identifiers")

  if (from_type == "auto") {
    ens_hits <- grepl("^ENS[A-Z]*G[0-9]+(\\.[0-9]+)?$", nonempty)
    if (mean(ens_hits) >= 0.5) {
      from_type <- "ensembl"
    } else if (all(grepl("^[0-9]+$", nonempty))) {
      from_type <- "entrez"
    } else {
      from_type <- "symbol"
    }
  }
  if (strip_version && from_type == "ensembl") {
    ids <- sub("^([Ee][Nn][Ss][A-Za-z]*[Gg][0-9]+)\\.[0-9]+$", "\\1", ids)
  }

  if (!requireNamespace("org.Hs.eg.db", quietly = TRUE) ||
      !requireNamespace("AnnotationDbi", quietly = TRUE)) {
    stop("org.Hs.eg.db and AnnotationDbi packages are required for gene ID conversion")
  }
  suppressPackageStartupMessages(library(org.Hs.eg.db))
  from_keytype <- .rda_map_types(from_type)
  to_keytype <- .rda_map_types(to_type)
  unique_ids <- unique(ids[nzchar(ids)])
  mapped_unique <- stats::setNames(rep(NA_character_, length(unique_ids)), unique_ids)
  if (length(unique_ids)) {
    mapped_vec <- tryCatch(
      suppressMessages(AnnotationDbi::mapIds(
        org.Hs.eg.db::org.Hs.eg.db,
        keys = unique_ids,
        column = to_keytype,
        keytype = from_keytype,
        multiVals = "first"
      )),
      error = function(e) {
        warnings <<- c(warnings, sprintf("mapping error: %s", conditionMessage(e)))
        stats::setNames(rep(NA_character_, length(unique_ids)), unique_ids)
      }
    )
    mapped_unique[names(mapped_vec)] <- as.character(mapped_vec)
  }
  converted <- rep(NA_character_, length(ids))
  has_id <- nzchar(ids)
  if (any(has_id)) {
    converted[has_id] <- unname(mapped_unique[ids[has_id]])
  }
  converted[!is.na(converted) & !nzchar(converted)] <- NA_character_
  mapping_status <- ifelse(!has_id, "missing_id",
                           ifelse(is.na(converted), "unmapped", "mapped"))

  n_rows <- nrow(df)
  n_nonempty_rows <- sum(has_id)
  n_mapped <- sum(mapping_status == "mapped")
  n_unmapped <- sum(mapping_status == "unmapped")
  unmapped_examples <- unique(ids[mapping_status == "unmapped"])
  unmapped_examples <- utils::head(unmapped_examples, 10L)
  mapped_fraction <- if (n_nonempty_rows > 0L) n_mapped / n_nonempty_rows else 0
  if (mapped_fraction < 0.5 && n_nonempty_rows > 0L) {
    warnings <- c(warnings, sprintf(
      "low mapping fraction (%.1f%%); check species (human only), source ID type or identifier format",
      100 * mapped_fraction))
  }
  if (any(mapping_status == "missing_id")) {
    warnings <- c(warnings, sprintf("%d row(s) had an empty gene id", sum(!has_id)))
  }

  out_df <- df
  out_df$converted_id <- ifelse(is.na(converted), "", converted)
  out_df$mapping_status <- mapping_status
  if (!keep_unmapped) {
    keep_rows <- mapping_status == "mapped"
    dropped <- sum(!keep_rows)
    if (dropped > 0L) {
      warnings <- c(warnings, sprintf(
        "dropped %d row(s) with unmapped or missing gene ids", dropped))
    }
    out_df <- out_df[keep_rows, , drop = FALSE]
  }
  .rda_write_csv(out_df, file.path(output_dir, "converted_table.csv"))

  summary_obj <- list(
    gene_column = gene_col,
    from_type = from_type,
    to_type = to_type,
    from_keytype = from_keytype,
    to_keytype = to_keytype,
    strip_version = strip_version,
    keep_unmapped = keep_unmapped,
    n_rows = n_rows,
    n_unique_ids = length(unique_ids),
    n_mapped = n_mapped,
    n_unmapped = n_unmapped,
    n_missing_ids = sum(!has_id),
    n_unique_mapped = sum(!is.na(mapped_unique)),
    mapped_fraction = round(as.numeric(mapped_fraction), 4),
    unmapped_examples = as.list(unmapped_examples),
    warnings = as.list(warnings)
  )
  .rda_write_json(summary_obj, file.path(output_dir, "conversion_summary.json"))
  cat(sprintf("[gene_id_convert] %s->%s mapped=%d/%d (%.1f%%)\n",
              from_type, to_type, n_mapped, n_nonempty_rows, 100 * mapped_fraction))
  invisible(summary_obj)
}
