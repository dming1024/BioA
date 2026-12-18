# geo_series_matrix_extract :: core analysis library
#
# Entry point: run_geo_series_matrix_extract(inputs, params, output_dir)
# Deterministic extraction of a GEO series matrix (.txt / .txt.gz):
#   - expression table between !series_matrix_table_begin / _end
#   - !Sample_* metadata and !Sample_characteristics_ch1 field summary
#   - optional sample/group table from a characteristics field or annotation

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
  x <- sub('^"', "", x)
  x <- sub('"$', "", x)
  trimws(x)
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
  if (grepl("\t", probe, fixed = TRUE)) "\t"
  else if (grepl(",", probe, fixed = TRUE)) ","
  else if (grepl(";", probe, fixed = TRUE)) ";"
  else ""
}

.rda_read_table <- function(path) {
  sep <- .rda_detect_sep(path)
  con <- .rda_open_text(path)
  on.exit(close(con), add = TRUE)
  utils::read.table(con, header = TRUE, sep = sep, quote = "\"",
                    comment.char = "", check.names = FALSE,
                    stringsAsFactors = FALSE, fill = TRUE,
                    na.strings = c("NA", "NaN", "null", ""))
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

run_geo_series_matrix_extract <- function(inputs, params, output_dir) {
  dir.create(output_dir, recursive = TRUE, showWarnings = FALSE)
  warnings <- character(0)

  sm_path <- .rda_resolve(inputs$series_matrix)
  if (!file.exists(sm_path)) stop(sprintf("file not found: %s", sm_path))

  # 1) Read metadata lines until the table marker.
  con <- .rda_open_text(sm_path)
  meta_lines <- character(0)
  skip <- NA_integer_
  line_no <- 0L
  repeat {
    line <- readLines(con, n = 1L, warn = FALSE)
    if (!length(line)) break
    line_no <- line_no + 1L
    if (startsWith(line, "!series_matrix_table_begin")) {
      skip <- line_no
      break
    }
    if (startsWith(line, "!Sample_")) meta_lines <- c(meta_lines, line)
  }
  close(con)
  if (is.na(skip)) {
    stop("series matrix marker '!series_matrix_table_begin' not found")
  }
  if (!length(meta_lines)) {
    stop("no '!Sample_*' metadata lines found before the expression table")
  }

  # 2) Read the expression table.
  if (!requireNamespace("data.table", quietly = TRUE)) {
    stop("R package 'data.table' is required for geo_series_matrix_extract")
  }
  fread_warnings <- character(0)
  mat_dt <- withCallingHandlers(
    data.table::fread(sm_path, skip = skip, header = TRUE, sep = "\t",
                      quote = "\"", data.table = FALSE, check.names = FALSE,
                      showProgress = FALSE, fill = TRUE),
    warning = function(w) {
      msg <- conditionMessage(w)
      if (!grepl("Discarded single-line footer", msg, fixed = TRUE)) {
        fread_warnings <<- c(fread_warnings, msg)
      }
      invokeRestart("muffleWarning")
    }
  )
  warnings <- c(warnings, fread_warnings)
  if (!nrow(mat_dt) || ncol(mat_dt) < 2L) {
    stop("expression table is empty or has fewer than one sample column")
  }
  # Defensively drop a trailing marker row if it was read as data.
  marker <- grepl("^!", as.character(mat_dt[[1L]]))
  if (any(marker)) mat_dt <- mat_dt[!marker, , drop = FALSE]
  names(mat_dt)[1L] <- "ID_REF"

  sample_ids <- colnames(mat_dt)[-1L]
  if (anyDuplicated(sample_ids)) {
    stop("duplicate sample column names in expression table")
  }
  if (anyDuplicated(as.character(mat_dt[[1L]]))) {
    stop("duplicate feature IDs in first column of expression table")
  }

  expr_cols <- colnames(mat_dt)[-1L]
  non_numeric <- expr_cols[!vapply(mat_dt[expr_cols], is.numeric, logical(1))]
  if (length(non_numeric)) {
    stop(sprintf(
      "expression table has non-numeric column(s): %s",
      paste(head(non_numeric, 5L), collapse = ", ")
    ))
  }
  mat <- as.matrix(mat_dt[, -1L, drop = FALSE])
  storage.mode(mat) <- "double"
  n_missing <- sum(!is.finite(mat))
  if (n_missing > 0L) {
    stop(sprintf(
      "expression table contains %d missing/non-finite value(s)", n_missing
    ))
  }
  n_samples <- ncol(mat)
  n_features <- nrow(mat)

  # 3) Parse !Sample_* metadata and align to matrix column order.
  meta_keys <- sub("\t.*$", "", meta_lines)
  get_first_meta <- function(key) {
    idx <- which(meta_keys == key)
    if (!length(idx)) return(NULL)
    vals <- .rda_parse_meta_line(meta_lines[[idx[[1L]]]])
    if (length(vals) != n_samples) {
      stop(sprintf(
        "'%s' has %d values but expression table has %d samples",
        key, length(vals), n_samples
      ))
    }
    vals
  }
  geo_acc <- get_first_meta("!Sample_geo_accession")
  sample_title <- get_first_meta("!Sample_title")
  source_name <- get_first_meta("!Sample_source_name_ch1")

  if (is.null(geo_acc)) {
    warnings <- c(warnings, "!Sample_geo_accession not found; sample ids taken from matrix header")
    align_idx <- seq_len(n_samples)
  } else if (setequal(geo_acc, sample_ids)) {
    align_idx <- match(sample_ids, geo_acc)
    if (!identical(as.integer(align_idx), seq_len(n_samples))) {
      warnings <- c(warnings, "metadata order differed from matrix columns; reordered by GSM accession")
    }
  } else {
    missing_from_meta <- setdiff(sample_ids, geo_acc)
    missing_from_mat <- setdiff(geo_acc, sample_ids)
    stop(sprintf(
      "expression table sample columns do not match !Sample_geo_accession (missing in metadata: %s; missing in matrix: %s)",
      paste(head(missing_from_meta, 5L), collapse = ", "),
      paste(head(missing_from_mat, 5L), collapse = ", ")
    ))
  }

  char_lines <- meta_lines[meta_keys == "!Sample_characteristics_ch1"]
  parsed <- if (length(char_lines)) {
    .rda_parse_characteristics(char_lines, n_samples)
  } else {
    list(fields = list(), order = character(0))
  }
  if (!length(parsed$order)) {
    warnings <- c(warnings, "no !Sample_characteristics_ch1 fields found")
  }

  # 4) Write sample metadata.
  meta_df <- data.frame(sample = sample_ids, stringsAsFactors = FALSE)
  if (!is.null(sample_title)) meta_df$title <- sample_title[align_idx]
  if (!is.null(source_name)) meta_df$source_name <- source_name[align_idx]
  used_cols <- colnames(meta_df)
  col_map <- character(0)
  field_order <- character(0)
  for (key in parsed$order) {
    field_order <- c(field_order, key)
    cname <- .rda_sanitize_col(key, used_cols)
    used_cols <- c(used_cols, cname)
    col_map[[key]] <- cname
    meta_df[[cname]] <- parsed$fields[[key]][align_idx]
  }
  .rda_write_csv(meta_df, file.path(output_dir, "sample_metadata.csv"))

  # 5) Write characteristics field summary.
  field_rows <- vector("list", length(field_order))
  json_fields <- vector("list", length(field_order))
  for (i in seq_along(field_order)) {
    key <- field_order[[i]]
    vals <- parsed$fields[[key]][align_idx]
    n_na <- sum(is.na(vals))
    tab <- table(vals, useNA = "no")
    if (length(tab)) {
      cnt <- as.integer(tab)
      ord <- order(-cnt, names(tab))
      tab <- tab[ord]
    }
    top <- head(tab, 10L)
    text <- if (length(top)) {
      paste(sprintf("%s (%d)", names(top), as.integer(top)), collapse = "; ")
    } else {
      ""
    }
    if (length(tab) > 10L) {
      text <- paste0(text, sprintf(" (+%d more)", length(tab) - 10L))
    }
    field_rows[[i]] <- data.frame(
      field = key,
      column = col_map[[key]],
      n_samples = length(vals),
      n_distinct = length(tab),
      n_missing = n_na,
      values = text,
      stringsAsFactors = FALSE
    )
    top_json <- head(tab, 20L)
    json_fields[[i]] <- list(
      field = key,
      column = col_map[[key]],
      n_samples = length(vals),
      n_distinct = length(tab),
      n_missing = n_na,
      top_values = if (length(top_json)) {
        as.list(stats::setNames(as.integer(top_json), names(top_json)))
      } else {
        list()
      }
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

  # 6) Optional group table: annotation input takes priority over group_field.
  annotation <- inputs$annotation
  if (is.null(annotation) || !nzchar(as.character(annotation)[1])) annotation <- NULL
  group_field <- params$group_field
  if (is.null(group_field) || is.na(group_field) || !nzchar(trimws(as.character(group_field)))) {
    group_field <- NULL
  } else {
    group_field <- trimws(as.character(group_field))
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
    ann_sample <- trimws(as.character(ann[[si]]))
    ann_group <- trimws(as.character(ann[[gi]]))
    if (anyDuplicated(ann_sample)) {
      stop("annotation contains duplicate sample ids")
    }
    map_idx <- match(sample_ids, ann_sample)
    if (anyNA(map_idx) && !is.null(sample_title)) {
      alt <- match(sample_title[align_idx], ann_sample)
      if (!anyNA(alt)) {
        map_idx <- alt
        warnings <- c(warnings, "annotation samples matched via !Sample_title (not GSM accession)")
      }
    }
    if (anyNA(map_idx)) {
      miss <- sample_ids[is.na(map_idx)]
      stop(sprintf(
        "annotation is missing group for %d sample(s): %s",
        length(miss), paste(head(miss, 5L), collapse = ", ")
      ))
    }
    extra <- setdiff(ann_sample, c(sample_ids, sample_title[align_idx]))
    if (length(extra)) {
      warnings <- c(warnings, sprintf(
        "annotation has %d sample(s) not present in expression table (ignored)",
        length(extra)
      ))
    }
    group_values <- ann_group[map_idx]
    if (any(is.na(group_values) | !nzchar(group_values))) {
      stop("annotation contains empty group values for matrix samples")
    }
    group_present <- TRUE
    group_source <- "annotation"
  } else if (!is.null(group_field)) {
    if (!(group_field %in% field_order)) {
      stop(sprintf(
        "group_field '%s' not found in characteristics fields; available: %s",
        group_field,
        if (length(field_order)) paste(field_order, collapse = ", ") else "(none)"
      ))
    }
    group_values <- parsed$fields[[group_field]][align_idx]
    if (any(is.na(group_values) | !nzchar(group_values))) {
      bad <- sample_ids[is.na(group_values) | !nzchar(group_values)]
      stop(sprintf(
        "group_field '%s' has missing values for %d sample(s): %s",
        group_field, length(bad), paste(head(bad, 5L), collapse = ", ")
      ))
    }
    group_present <- TRUE
    group_source <- "characteristics"
    group_field_used <- group_field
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

  # 7) Write expression matrix (first column ID_REF, then sample columns).
  mat_path <- file.path(output_dir, "expression_matrix.csv")
  data.table::fwrite(mat_dt, mat_path, quote = "auto")
  if (!file.exists(mat_path) || file.info(mat_path)$size <= 0) {
    stop("failed to write expression_matrix.csv")
  }

  # 8) Summary report.
  n_non_integer <- sum(mat != floor(mat))
  n_negative <- sum(mat < 0)
  all_integer <- n_non_integer == 0L
  all_nonneg <- n_negative == 0L
  expr_hint <- if (all_integer && all_nonneg) {
    "counts-like (non-negative integers)"
  } else {
    "not raw counts (contains non-integer/negative values); set expression_type != counts downstream"
  }

  summary_obj <- list(
    source_file = basename(sm_path),
    n_features = n_features,
    n_samples = n_samples,
    id_column = "ID_REF",
    n_fields = length(field_order),
    fields = json_fields,
    expression = list(
      min = min(mat),
      max = max(mat),
      median = stats::median(mat),
      n_missing = n_missing,
      n_negative = n_negative,
      n_non_integer = n_non_integer,
      all_nonnegative = all_nonneg,
      all_integer = all_integer,
      hint = expr_hint
    ),
    group = list(
      present = group_present,
      source = group_source,
      field = group_field_used,
      n_groups = if (group_present) length(group_tab) else 0L,
      groups = if (group_present) {
        as.list(stats::setNames(as.integer(group_tab), names(group_tab)))
      } else {
        list()
      }
    ),
    warnings = as.list(warnings)
  )
  .rda_write_json(summary_obj, file.path(output_dir, "extract_summary.json"))
  invisible(TRUE)
}
