# geo_series_matrix_extract :: core analysis library (v0.2)
#
# Entry point: run_geo_series_matrix_extract(inputs, params, output_dir)
#
# Deterministic GEO dataset preparation:
#   - parse !Sample_* metadata and !Sample_characteristics_ch1 fields
#   - extract series_matrix expression table when present, OR ingest an
#     optional supplementary counts input when the series matrix is metadata-only
#   - align metadata samples to expression columns (GSM or !Sample_title)
#   - clean gene IDs (drop empty/NA, aggregate duplicates) and infer value type
#   - optionally build a sample/group table from group_field / annotation

`%||%` <- function(a, b) if (is.null(a)) b else a

.rda_resolve <- function(rel) {
  rel <- as.character(rel)[1]
  is_abs <- grepl("^(/|[A-Za-z]:[\\\\/])", rel)
  p <- if (is_abs) rel else file.path(Sys.getenv("BIOA_WORKSPACE"), rel)
  normalizePath(p, winslash = "/", mustWork = FALSE)
}

.rda_open_text <- function(path) {
  magic <- readBin(path, what = "raw", n = 2L)
  if (length(magic) == 2L && magic[1] == as.raw(0x1f) && magic[2] == as.raw(0x8b)) {
    gzfile(path, open = "rt")
  } else {
    file(path, open = "rt")
  }
}

.rda_strip_quotes <- function(x) {
  x <- trimws(x)
  x <- sub("^﻿", "", x)
  x <- sub('^"', "", x)
  x <- sub('"$', "", x)
  trimws(x)
}

.rda_norm_id <- function(x) {
  x <- .rda_strip_quotes(as.character(x))
  tolower(gsub("[[:space:]_./-]+", "", x))
}

.rda_parse_meta_line <- function(line) {
  parts <- strsplit(line, "\t", fixed = TRUE)[[1]]
  if (length(parts) < 2L) return(character(0))
  .rda_strip_quotes(parts[-1L])
}

.rda_parse_characteristics <- function(lines, n_samples) {
  fields <- list()
  order_keys <- character(0)
  for (li in seq_along(lines)) {
    vals <- .rda_parse_meta_line(lines[[li]])
    if (length(vals) < n_samples) {
      vals <- c(vals, rep("", n_samples - length(vals)))
    }
    vals <- vals[seq_len(n_samples)]
    has_colon <- grepl(":", vals, fixed = TRUE)
    cell_keys <- ifelse(has_colon, trimws(sub(":.*$", "", vals)), "")
    keys_in_line <- unique(cell_keys[nzchar(cell_keys)])

    if (length(keys_in_line) == 0L) {
      key <- paste0("characteristics_ch1_", li)
      values <- ifelse(has_colon, trimws(sub("^[^:]*:", "", vals)), vals)
      values[!nzchar(values)] <- NA_character_
      fields[[key]] <- values
      order_keys <- c(order_keys, key)
    } else if (length(keys_in_line) == 1L) {
      key <- keys_in_line[[1L]]
      values <- ifelse(has_colon, trimws(sub("^[^:]*:", "", vals)), "")
      values[!nzchar(values)] <- NA_character_
      if (is.null(fields[[key]])) {
        fields[[key]] <- values
        order_keys <- c(order_keys, key)
      } else {
        fill <- is.na(fields[[key]]) & !is.na(values)
        fields[[key]][fill] <- values[fill]
      }
    } else {
      for (key in keys_in_line) {
        if (is.null(fields[[key]])) {
          fields[[key]] <- rep(NA_character_, n_samples)
          order_keys <- c(order_keys, key)
        }
        idx <- which(cell_keys == key)
        values <- trimws(sub("^[^:]*:", "", vals[idx]))
        values[!nzchar(values)] <- NA_character_
        fields[[key]][idx] <- values
      }
    }
  }
  list(fields = fields, order = order_keys)
}

.rda_detect_sep <- function(path) {
  con <- .rda_open_text(path)
  on.exit(close(con), add = TRUE)
  probe <- readLines(con, n = 1L, warn = FALSE)
  if (!length(probe)) stop(sprintf("empty file: %s", path))
  probe <- sub("^﻿", "", probe)
  if (grepl("\t", probe, fixed = TRUE)) "\t"
  else if (grepl(",", probe, fixed = TRUE)) ","
  else if (grepl(";", probe, fixed = TRUE)) ";"
  else ""
}

.rda_read_table <- function(path) {
  sep <- .rda_detect_sep(path)
  con <- .rda_open_text(path)
  on.exit(close(con), add = TRUE)
  df <- utils::read.table(con, header = TRUE, sep = sep, quote = "\"",
                          comment.char = "", check.names = FALSE,
                          stringsAsFactors = FALSE, fill = TRUE,
                          na.strings = c("NA", "NaN", "null", ""))
  if (ncol(df) >= 1L) {
    colnames(df)[1L] <- sub("^﻿", "", colnames(df)[1L])
  }
  df
}

.rda_maybe_transpose_counts <- function(df, meta) {
  if (ncol(df) < 2L || nrow(df) < 2L) return(list(df = df, transposed = FALSE))
  ids <- unique(.rda_norm_id(c(
    meta$titles %||% character(0),
    meta$geo_acc %||% character(0)
  )))
  ids <- ids[nzchar(ids)]
  if (!length(ids)) return(list(df = df, transposed = FALSE))
  col_ids <- .rda_norm_id(colnames(df)[-1L])
  row_ids <- .rda_norm_id(as.character(df[[1L]]))
  col_hits <- sum(col_ids %in% ids)
  row_hits <- sum(row_ids %in% ids)
  if (row_hits >= 2L && row_hits > col_hits) {
    sample_ids <- as.character(df[[1L]])
    gene_ids <- colnames(df)[-1L]
    mat_t <- t(as.matrix(df[, -1L, drop = FALSE]))
    out <- data.frame(gene = gene_ids, stringsAsFactors = FALSE)
    for (j in seq_along(sample_ids)) out[[sample_ids[[j]]]] <- mat_t[, j]
    return(list(df = out, transposed = TRUE))
  }
  list(df = df, transposed = FALSE)
}

.rda_sanitize_col <- function(name, used) {
  x <- gsub("[^A-Za-z0-9_.-]+", "_", name)
  x <- gsub("^_+|_+$", "", x)
  if (!nzchar(x)) x <- "field"
  if (grepl("^[0-9]", x)) x <- paste0("f_", x)
  base <- x
  k <- 1L
  while (tolower(x) %in% tolower(used)) {
    k <- k + 1L
    x <- paste0(base, "_", k)
  }
  x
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

.rda_first <- function(x, default) {
  if (is.null(x) || !length(x) || is.na(x[1])) return(default)
  as.character(x[1])
}

# Clean a gene-by-sample data.frame into a numeric matrix with unique IDs.
.rda_clean_gene_matrix <- function(df, duplicate_policy = "sum") {
  duplicate_policy <- tolower(as.character(duplicate_policy)[1])
  if (!(duplicate_policy %in% c("sum", "first"))) duplicate_policy <- "sum"
  if (ncol(df) < 2L) stop("expression matrix needs a gene-id column plus sample columns")
  genes <- as.character(df[[1L]])
  sample_ids <- colnames(df)[-1L]
  if (anyDuplicated(sample_ids)) stop("duplicate sample column names in expression matrix")
  if (any(!nzchar(trimws(sample_ids)))) stop("empty sample column name in expression matrix")

  mat <- suppressWarnings(matrix(
    as.numeric(as.matrix(df[, -1L, drop = FALSE])),
    nrow = nrow(df), ncol = ncol(df) - 1L
  ))
  colnames(mat) <- sample_ids
  if (any(!is.finite(mat))) {
    n_bad <- sum(!is.finite(mat))
    stop(sprintf("expression matrix contains %d missing/non-numeric value(s)", n_bad))
  }

  bad_gene <- is.na(genes) | !nzchar(trimws(genes))
  n_dropped <- sum(bad_gene)
  if (n_dropped > 0L) {
    genes <- genes[!bad_gene]
    mat <- mat[!bad_gene, , drop = FALSE]
  }
  if (!length(genes)) stop("no valid gene IDs remain in expression matrix")

  n_deduped <- sum(duplicated(genes))
  if (n_deduped > 0L) {
    ord <- unique(genes)
    if (duplicate_policy == "sum") {
      idx <- match(genes, ord)
      mat <- rowsum(mat, group = idx, reorder = FALSE)
    } else {
      idx <- match(ord, genes)
      mat <- mat[idx, , drop = FALSE]
    }
    rownames(mat) <- ord
    genes <- ord
  } else {
    rownames(mat) <- genes
  }
  list(
    matrix = mat,
    genes = genes,
    cleaned = list(
      n_rows_input = nrow(df),
      n_rows_output = length(genes),
      dropped_missing_ids = as.integer(n_dropped),
      deduped_ids = as.integer(n_deduped),
      duplicate_gene_policy = duplicate_policy
    )
  )
}

.rda_scan_series_matrix <- function(sm_path) {
  con <- .rda_open_text(sm_path)
  meta_lines <- character(0)
  begin_line <- NA_integer_
  line_no <- 0L
  repeat {
    line <- readLines(con, n = 1L, warn = FALSE)
    if (!length(line)) break
    line_no <- line_no + 1L
    if (startsWith(line, "!series_matrix_table_begin")) {
      begin_line <- line_no
      break
    }
    if (startsWith(line, "!Sample_")) meta_lines <- c(meta_lines, line)
  }
  close(con)
  if (is.na(begin_line)) {
    stop("series matrix marker '!series_matrix_table_begin' not found")
  }
  if (!length(meta_lines)) {
    stop("no '!Sample_*' metadata lines found before the expression table")
  }

  # Inspect the block between begin/end markers to see if data rows exist.
  con <- .rda_open_text(sm_path)
  invisible(readLines(con, n = begin_line, warn = FALSE))
  table_header_line <- ""
  repeat {
    line <- readLines(con, n = 1L, warn = FALSE)
    if (!length(line)) break
    if (!nzchar(trimws(line))) next
    table_header_line <- line
    break
  }
  expr_rows_present <- FALSE
  if (nzchar(table_header_line)) {
    repeat {
      line <- readLines(con, n = 1L, warn = FALSE)
      if (!length(line)) break
      if (!nzchar(trimws(line))) next
      if (startsWith(line, "!series_matrix_table_end")) break
      expr_rows_present <- TRUE
      break
    }
  }
  close(con)

  header_parts <- if (nzchar(table_header_line)) {
    .rda_strip_quotes(strsplit(table_header_line, "\t", fixed = TRUE)[[1]])
  } else character(0)
  header_samples <- if (length(header_parts) >= 2L) header_parts[-1L] else character(0)
  header_samples <- header_samples[nzchar(header_samples)]

  list(
    meta_lines = meta_lines,
    begin_line = begin_line,
    header_samples = header_samples,
    expr_rows_present = expr_rows_present
  )
}

.rda_parse_meta <- function(meta_lines) {
  keys <- sub("\t.*$", "", meta_lines)
  get_vals <- function(key) {
    idx <- which(keys == key)
    if (!length(idx)) return(NULL)
    .rda_parse_meta_line(meta_lines[[idx[[1L]]]])
  }
  geo_acc <- get_vals("!Sample_geo_accession")
  titles <- get_vals("!Sample_title")
  source_name <- get_vals("!Sample_source_name_ch1")
  n_samples <- length(geo_acc)
  if (n_samples == 0L) n_samples <- length(titles)
  if (n_samples == 0L) n_samples <- length(source_name)
  if (n_samples == 0L) stop("series matrix has no sample metadata")
  if (!is.null(titles) && length(titles) != n_samples) {
    stop(sprintf("!Sample_title has %d values but sample metadata has %d samples",
                 length(titles), n_samples))
  }
  if (!is.null(geo_acc) && length(geo_acc) != n_samples) {
    stop(sprintf("!Sample_geo_accession has %d values but sample metadata has %d samples",
                 length(geo_acc), n_samples))
  }
  char_lines <- meta_lines[keys == "!Sample_characteristics_ch1"]
  parsed <- if (length(char_lines)) {
    .rda_parse_characteristics(char_lines, n_samples)
  } else {
    list(fields = list(), order = character(0))
  }
  list(
    n_samples = n_samples,
    geo_acc = geo_acc,
    titles = titles,
    source_name = source_name,
    fields = parsed$fields,
    field_order = parsed$order
  )
}

.rda_resolve_group_field <- function(meta, group_field, contrast) {
  available <- meta$field_order
  usable <- available[vapply(available, function(f) {
    vals <- meta$fields[[f]]
    length(unique(vals[!is.na(vals) & nzchar(vals)])) >= 2L
  }, logical(1))]
  if (!is.null(group_field) && nzchar(trimws(as.character(group_field)))) {
    target <- trimws(as.character(group_field))
    if (target %in% available) return(target)
    norm_target <- .rda_norm_id(target)
    hits <- available[vapply(available, function(f) .rda_norm_id(f) == norm_target, logical(1))]
    if (length(hits) == 1L) return(hits[[1L]])
    stop(sprintf("group_field '%s' not found in characteristics fields; available: %s",
                 target,
                 if (length(available)) paste(available, collapse = ", ") else "(none)"))
  }
  if (!is.null(contrast) && nzchar(trimws(as.character(contrast))) &&
      grepl("_vs_", as.character(contrast), fixed = TRUE)) {
    parts <- strsplit(as.character(contrast), "_vs_", fixed = TRUE)[[1]]
    if (length(parts) == 2L) {
      tokens <- .rda_norm_id(parts)
      matches <- usable[vapply(usable, function(f) {
        vals <- unique(.rda_norm_id(meta$fields[[f]]))
        all(tokens %in% vals)
      }, logical(1))]
      if (length(matches) == 1L) return(matches[[1L]])
      if (length(matches) > 1L) {
        stop(sprintf(
          "multiple characteristics fields match contrast groups (%s); specify group_field explicitly",
          paste(matches, collapse = ", ")
        ))
      }
    }
  }
  NULL
}

.rda_align_samples <- function(meta, expr_samples, sample_id_source) {
  source <- tolower(.rda_first(sample_id_source, "auto"))
  candidates <- list()
  if (!is.null(meta$titles)) candidates$title <- meta$titles
  if (!is.null(meta$geo_acc)) candidates$gsm <- meta$geo_acc
  if (!length(candidates)) stop("no sample identifiers found in series matrix metadata")

  if (is.null(expr_samples)) {
    pick <- switch(source,
      title = if (!is.null(candidates$title)) "title" else "gsm",
      gsm = if (!is.null(candidates$gsm)) "gsm" else "title",
      if (!is.null(candidates$title)) "title" else "gsm"
    )
    ids <- candidates[[pick]]
    return(list(
      source = pick,
      sample_ids = ids,
      aligned_meta_idx = seq_along(ids),
      matched = length(ids),
      unmatched_expression = character(0),
      unmatched_metadata = character(0)
    ))
  }

  norm_expr <- .rda_norm_id(expr_samples)
  if (anyDuplicated(norm_expr)) {
    stop("expression sample columns collide after normalization; cannot align uniquely")
  }

  pick <- NULL
  if (source %in% c("title", "gsm")) {
    if (is.null(candidates[[source]])) {
      stop(sprintf("requested sample_id_source '%s' not available in series matrix metadata", source))
    }
    pick <- source
  } else {
    scores <- vapply(names(candidates), function(nm) {
      sum(.rda_norm_id(candidates[[nm]]) %in% norm_expr)
    }, numeric(1))
    pick <- names(scores)[which.max(scores)]
  }
  ids <- candidates[[pick]]

  # Map metadata rows -> expression columns.
  meta_to_expr <- rep(NA_integer_, length(ids))
  for (i in seq_along(ids)) {
    hit <- which(norm_expr == .rda_norm_id(ids[i]))
    if (length(hit) == 1L) meta_to_expr[i] <- hit[[1L]]
  }
  matched_meta <- which(!is.na(meta_to_expr))
  if (!length(matched_meta)) {
    stop(sprintf(
      "cannot align series matrix metadata (%s) to expression sample columns (%s)",
      paste(head(ids, 5L), collapse = ", "),
      paste(head(expr_samples, 5L), collapse = ", ")
    ))
  }
  # Order aligned metadata by expression column order where possible.
  expr_to_meta <- rep(NA_integer_, length(expr_samples))
  for (i in matched_meta) expr_to_meta[meta_to_expr[i]] <- i
  expr_order <- which(!is.na(expr_to_meta))
  list(
    source = pick,
    sample_ids = expr_samples[expr_order],
    aligned_meta_idx = expr_to_meta[expr_order],
    matched = length(expr_order),
    unmatched_expression = expr_samples[is.na(expr_to_meta)],
    unmatched_metadata = ids[is.na(meta_to_expr)]
  )
}

run_geo_series_matrix_extract <- function(inputs, params, output_dir) {
  dir.create(output_dir, recursive = TRUE, showWarnings = FALSE)
  warnings <- character(0)

  sm_path <- .rda_resolve(inputs$series_matrix)
  if (!file.exists(sm_path)) stop(sprintf("file not found: %s", sm_path))
  counts_input <- inputs$counts
  if (is.null(counts_input) || !length(counts_input) ||
      !nzchar(as.character(counts_input)[1])) {
    counts_input <- NULL
  }
  counts_path <- if (!is.null(counts_input)) .rda_resolve(counts_input) else NULL
  if (!is.null(counts_path) && !file.exists(counts_path)) {
    stop(sprintf("counts file not found: %s", counts_path))
  }

  scanned <- .rda_scan_series_matrix(sm_path)
  meta <- .rda_parse_meta(scanned$meta_lines)
  if (!length(meta$field_order)) {
    warnings <- c(warnings, "no !Sample_characteristics_ch1 fields found")
  }

  duplicate_policy <- .rda_first(params$duplicate_gene_policy, "sum")
  expression_source_param <- tolower(.rda_first(params$expression_source, "auto"))
  if (!(expression_source_param %in% c("auto", "series_matrix", "counts"))) {
    stop("expression_source must be one of auto / series_matrix / counts")
  }

  use_series_matrix <- FALSE
  use_counts <- FALSE
  if (expression_source_param == "series_matrix") {
    if (!scanned$expr_rows_present) {
      stop("expression_source=series_matrix requested but the series matrix table has no data rows")
    }
    use_series_matrix <- TRUE
  } else if (expression_source_param == "counts") {
    if (is.null(counts_path)) {
      stop("expression_source=counts requested but no 'counts' input was provided")
    }
    use_counts <- TRUE
  } else {
    if (scanned$expr_rows_present) {
      use_series_matrix <- TRUE
    } else if (!is.null(counts_path)) {
      use_counts <- TRUE
    }
  }

  cleaned <- NULL
  expression_source <- "none"
  if (use_series_matrix) {
    if (!requireNamespace("data.table", quietly = TRUE)) {
      stop("R package 'data.table' is required for geo_series_matrix_extract")
    }
    fread_warnings <- character(0)
    mat_dt <- withCallingHandlers(
      data.table::fread(sm_path, skip = scanned$begin_line, header = TRUE,
                        sep = "\t", quote = "\"", data.table = FALSE,
                        check.names = FALSE, showProgress = FALSE, fill = TRUE),
      warning = function(w) {
        msg <- conditionMessage(w)
        if (!grepl("Discarded single-line footer", msg, fixed = TRUE)) {
          fread_warnings <<- c(fread_warnings, msg)
        }
        invokeRestart("muffleWarning")
      }
    )
    warnings <- c(warnings, fread_warnings)
    if (nrow(mat_dt)) {
      marker <- grepl("^!", as.character(mat_dt[[1L]]))
      if (any(marker)) mat_dt <- mat_dt[!marker, , drop = FALSE]
    }
    if (!nrow(mat_dt) || ncol(mat_dt) < 2L) {
      stop("series matrix expression table has no usable data rows")
    }
    cleaned <- .rda_clean_gene_matrix(mat_dt, duplicate_policy)
    expression_source <- "series_matrix"
  } else if (use_counts) {
    counts_df <- .rda_read_table(counts_path)
    healed <- .rda_maybe_transpose_counts(counts_df, meta)
    counts_df <- healed$df
    if (isTRUE(healed$transposed)) {
      warnings <- c(warnings, paste0(
        "counts matrix appeared transposed (sample IDs in first column, gene IDs ",
        "across header); auto-transposed to gene x sample"
      ))
    }
    cleaned <- .rda_clean_gene_matrix(counts_df, duplicate_policy)
    expression_source <- "supplementary_counts"
  } else {
    warnings <- c(warnings, paste0(
      "series matrix contains no expression table rows (header-only); ",
      "metadata extracted only; use the GEO supplementary counts file for downstream analysis"
    ))
  }

  expr_present <- !is.null(cleaned)
  mat <- if (expr_present) cleaned$matrix else NULL
  expr_samples <- if (expr_present) colnames(mat) else NULL
  if (expr_present) {
    warnings <- c(warnings, sprintf(
      "expression values loaded from %s",
      if (expression_source == "series_matrix") {
        "series matrix table"
      } else {
        paste0("supplementary counts: ", basename(counts_path))
      }
    ))
  }

  aligned <- .rda_align_samples(meta, expr_samples, params$sample_id_source)
  if (expr_present) {
    if (aligned$matched < 1L) {
      stop("no series matrix metadata samples could be aligned to expression columns")
    }
    if (length(aligned$unmatched_expression)) {
      warnings <- c(warnings, sprintf(
        "%d expression sample(s) had no metadata match and were excluded from sample metadata/group table: %s",
        length(aligned$unmatched_expression),
        paste(head(aligned$unmatched_expression, 5L), collapse = ", ")
      ))
    }
    if (length(aligned$unmatched_metadata)) {
      warnings <- c(warnings, sprintf(
        "%d metadata sample(s) had no expression column match: %s",
        length(aligned$unmatched_metadata),
        paste(head(aligned$unmatched_metadata, 5L), collapse = ", ")
      ))
    }
    if (aligned$source != "gsm" && !is.null(meta$geo_acc)) {
      warnings <- c(warnings, sprintf(
        "sample alignment used %s identifiers (not GSM accession)",
        if (aligned$source == "title") "!Sample_title" else aligned$source
      ))
    }
  }
  n_samples <- if (expr_present) ncol(mat) else length(aligned$sample_ids)
  n_features <- if (expr_present) nrow(mat) else 0L
  meta_idx <- aligned$aligned_meta_idx
  sample_ids <- aligned$sample_ids
  sample_title <- if (!is.null(meta$titles)) meta$titles[meta_idx] else NULL
  source_name <- if (!is.null(meta$source_name)) meta$source_name[meta_idx] else NULL
  geo_acc <- if (!is.null(meta$geo_acc)) meta$geo_acc[meta_idx] else NULL

  # Write sample metadata.
  meta_df <- data.frame(sample = sample_ids, stringsAsFactors = FALSE)
  if (!is.null(geo_acc) && aligned$source != "gsm") meta_df$gsm <- geo_acc
  if (!is.null(sample_title)) meta_df$title <- sample_title
  if (!is.null(source_name)) meta_df$source_name <- source_name
  used_cols <- colnames(meta_df)
  col_map <- character(0)
  field_order <- character(0)
  for (key in meta$field_order) {
    field_order <- c(field_order, key)
    cname <- .rda_sanitize_col(key, used_cols)
    used_cols <- c(used_cols, cname)
    col_map[[key]] <- cname
    meta_df[[cname]] <- meta$fields[[key]][meta_idx]
  }
  .rda_write_csv(meta_df, file.path(output_dir, "sample_metadata.csv"))

  # Characteristics field summary over aligned samples.
  field_rows <- vector("list", length(field_order))
  json_fields <- vector("list", length(field_order))
  for (i in seq_along(field_order)) {
    key <- field_order[[i]]
    vals <- meta$fields[[key]][meta_idx]
    n_na <- sum(is.na(vals) | !nzchar(vals))
    tab <- table(vals[!is.na(vals) & nzchar(vals)], useNA = "no")
    if (length(tab)) {
      cnt <- as.integer(tab)
      ord <- order(-cnt, names(tab))
      tab <- tab[ord]
    }
    top <- head(tab, 10L)
    text <- if (length(top)) {
      paste(sprintf("%s (%d)", names(top), as.integer(top)), collapse = "; ")
    } else ""
    if (length(tab) > 10L) {
      text <- paste0(text, sprintf(" (+%d more)", length(tab) - 10L))
    }
    field_rows[[i]] <- data.frame(
      field = key, column = col_map[[key]],
      n_samples = length(vals), n_distinct = length(tab),
      n_missing = n_na, values = text,
      stringsAsFactors = FALSE
    )
    top_json <- head(tab, 20L)
    json_fields[[i]] <- list(
      field = key, column = col_map[[key]],
      n_samples = length(vals), n_distinct = length(tab),
      n_missing = n_na,
      top_values = if (length(top_json)) {
        as.list(stats::setNames(as.integer(top_json), names(top_json)))
      } else list()
    )
  }
  fields_df <- if (length(field_rows)) {
    do.call(rbind, field_rows)
  } else {
    data.frame(field = character(0), column = character(0),
               n_samples = integer(0), n_distinct = integer(0),
               n_missing = integer(0), values = character(0),
               stringsAsFactors = FALSE)
  }
  .rda_write_csv(fields_df, file.path(output_dir, "characteristics_fields.csv"))

  # Optional group table: annotation takes priority over group_field/contrast.
  annotation <- inputs$annotation
  if (is.null(annotation) || !length(annotation) ||
      !nzchar(as.character(annotation)[1])) {
    annotation <- NULL
  }
  group_field <- params$group_field
  if (is.null(group_field) || !length(group_field) || is.na(group_field[1]) ||
      !nzchar(trimws(as.character(group_field)[1]))) {
    group_field <- NULL
  } else {
    group_field <- trimws(as.character(group_field)[1])
  }
  contrast <- params$contrast
  if (is.null(contrast) || !length(contrast) || is.na(contrast[1]) ||
      !nzchar(trimws(as.character(contrast)[1]))) {
    contrast <- NULL
  }

  group_present <- FALSE
  group_source <- NULL
  group_field_used <- NULL
  group_values <- NULL
  if (!is.null(annotation)) {
    if (!is.null(group_field)) {
      warnings <- c(warnings, "both annotation and group_field provided; annotation used")
    }
    ann_path <- .rda_resolve(annotation)
    if (!file.exists(ann_path)) stop(sprintf("file not found: %s", ann_path))
    ann <- .rda_read_table(ann_path)
    low <- tolower(trimws(colnames(ann)))
    if (all(c("sample", "group") %in% low)) {
      si <- match("sample", low)
      gi <- match("group", low)
    } else if (ncol(ann) == 2L) {
      si <- 1L
      gi <- 2L
    } else {
      stop("annotation must have 'sample'/'group' columns or exactly two columns")
    }
    ann_sample <- .rda_strip_quotes(as.character(ann[[si]]))
    ann_group <- .rda_strip_quotes(as.character(ann[[gi]]))
    if (anyDuplicated(ann_sample)) stop("annotation contains duplicate sample ids")
    ann_norm <- .rda_norm_id(ann_sample)
    ann_idx <- rep(NA_integer_, meta$n_samples)
    if (!is.null(meta$geo_acc)) {
      ann_idx <- match(.rda_norm_id(meta$geo_acc), ann_norm)
    }
    if (!is.null(meta$titles)) {
      title_idx <- match(.rda_norm_id(meta$titles), ann_norm)
      use_title <- is.na(ann_idx) & !is.na(title_idx)
      if (any(use_title)) {
        ann_idx[use_title] <- title_idx[use_title]
        if (!is.null(meta$geo_acc)) {
          warnings <- c(warnings, "annotation samples matched via !Sample_title (not GSM accession)")
        }
      }
    }
    if (anyNA(ann_idx[meta_idx])) {
      miss <- sample_ids[is.na(ann_idx[meta_idx])]
      stop(sprintf("annotation is missing group for %d sample(s): %s",
                   length(miss), paste(head(miss, 5L), collapse = ", ")))
    }
    group_values <- ann_group[ann_idx[meta_idx]]
    if (any(is.na(group_values) | !nzchar(group_values))) {
      stop("annotation contains empty group values for matched samples")
    }
    known_norm <- unique(c(
      .rda_norm_id(meta$geo_acc %||% character(0)),
      .rda_norm_id(meta$titles %||% character(0))
    ))
    extra <- sum(!(.rda_norm_id(ann_sample) %in% known_norm))
    if (extra > 0L) {
      warnings <- c(warnings, sprintf(
        "annotation has %d sample(s) not present in series matrix metadata (ignored)", extra
      ))
    }
    group_present <- TRUE
    group_source <- "annotation"
  } else {
    field <- .rda_resolve_group_field(meta, group_field, contrast)
    if (!is.null(field)) {
      vals <- meta$fields[[field]][meta_idx]
      if (any(is.na(vals) | !nzchar(vals))) {
        bad <- sample_ids[is.na(vals) | !nzchar(vals)]
        stop(sprintf("group field '%s' has missing values for %d sample(s): %s",
                     field, length(bad), paste(head(bad, 5L), collapse = ", ")))
      }
      group_values <- vals
      group_present <- TRUE
      group_source <- "characteristics"
      group_field_used <- field
    }
  }

  group_tab <- NULL
  if (group_present) {
    group_df <- data.frame(sample = sample_ids, group = group_values,
                           stringsAsFactors = FALSE)
    .rda_write_csv(group_df, file.path(output_dir, "group_table.csv"))
    tab <- table(group_values)
    cnt <- as.integer(tab)
    ord <- order(-cnt, names(tab))
    group_tab <- tab[ord]
    if (length(group_tab) < 2L) {
      warnings <- c(warnings, "group has fewer than 2 distinct values; contrast may be impossible")
    }
  }

  # Write expression matrix (first column ID_REF, then sample columns) only
  # when expression values are available.
  if (expr_present) {
    out_df <- data.frame(ID_REF = cleaned$genes, stringsAsFactors = FALSE)
    out_df <- cbind(out_df, as.data.frame(mat, check.names = FALSE, stringsAsFactors = FALSE))
    mat_path <- file.path(output_dir, "expression_matrix.csv")
    if (requireNamespace("data.table", quietly = TRUE)) {
      data.table::fwrite(out_df, mat_path, quote = "auto")
    } else {
      .rda_write_csv(out_df, mat_path)
    }
    if (!file.exists(mat_path) || file.info(mat_path)$size <= 0) {
      stop("failed to write expression_matrix.csv")
    }
  }

  if (expr_present) {
    n_non_integer <- sum(mat != floor(mat))
    n_negative <- sum(mat < 0)
    all_integer <- n_non_integer == 0L
    all_nonneg <- n_negative == 0L
    expr_hint <- if (all_integer && all_nonneg) {
      "counts-like (non-negative integers)"
    } else {
      "not raw counts (contains non-integer/negative values); set expression_type != counts downstream"
    }
    expression_obj <- list(
      present = TRUE,
      source = expression_source,
      min = min(mat), max = max(mat), median = stats::median(mat),
      n_missing = 0L,
      n_negative = n_negative,
      n_non_integer = n_non_integer,
      all_nonnegative = all_nonneg,
      all_integer = all_integer,
      hint = expr_hint
    )
  } else {
    expression_obj <- list(
      present = FALSE,
      source = "none",
      min = NULL, max = NULL, median = NULL,
      n_missing = 0L,
      n_negative = NULL, n_non_integer = NULL,
      all_nonnegative = NULL, all_integer = NULL,
      hint = "no expression table in series matrix; use the GEO supplementary counts file for downstream analysis"
    )
  }

  if (expr_present && !is.null(cleaned$cleaned) &&
      isTRUE((cleaned$cleaned$deduped_ids %||% 0L) > 0L)) {
    warnings <- c(warnings, sprintf(
      paste0("duplicate gene IDs aggregated under explicit auditable config ",
             "duplicate_gene_policy=%s (deduped_ids=%d); this is a skill-level configuration, not a global default"),
      cleaned$cleaned$duplicate_gene_policy, cleaned$cleaned$deduped_ids
    ))
  }
  summary_obj <- list(
    source_file = basename(sm_path),
    n_features = n_features,
    n_samples = n_samples,
    id_column = "ID_REF",
    n_fields = length(field_order),
    fields = json_fields,
    expression = expression_obj,
    expression_source = expression_source,
    expression_present = expr_present,
    expression_input = if (expression_source == "supplementary_counts") basename(counts_path) else NULL,
    gene_cleaning = if (expr_present) cleaned$cleaned else NULL,
    sample_alignment = list(
      requested_source = tolower(.rda_first(params$sample_id_source, "auto")),
      source = aligned$source,
      n_metadata_samples = meta$n_samples,
      n_expression_samples = if (expr_present) length(expr_samples) else 0L,
      n_matched = aligned$matched,
      unmatched_expression = as.list(head(aligned$unmatched_expression, 20L)),
      unmatched_metadata = as.list(head(aligned$unmatched_metadata, 20L))
    ),
    group = list(
      present = group_present,
      source = group_source,
      field = group_field_used,
      sample_id_source = aligned$source,
      n_groups = if (group_present) length(group_tab) else 0L,
      groups = if (group_present) {
        as.list(stats::setNames(as.integer(group_tab), names(group_tab)))
      } else list()
    ),
    warnings = as.list(warnings)
  )
  .rda_write_json(summary_obj, file.path(output_dir, "extract_summary.json"))
  invisible(TRUE)
}
