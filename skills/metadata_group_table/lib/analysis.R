# metadata_group_table :: core analysis library
#
# Entry point: run_metadata_group_table(inputs, params, output_dir)
# Deterministic conversion of an arbitrary sample metadata table into a
# canonical sample/group table, optionally aligned to expression-matrix columns.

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

.rda_norm <- function(x) {
  x <- trimws(gsub("^﻿", "", as.character(x)))
  tolower(gsub("[[:space:]_./-]+", "", x))
}

.rda_trim <- function(x) {
  trimws(gsub("^﻿", "", as.character(x)))
}

.rda_tcga_aliases <- function(sample) {
  s <- .rda_trim(sample)
  s <- if (is.na(s) || !length(s) || !nzchar(s[1])) "" else s[1]
  if (!nzchar(s)) return(character(0))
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

.rda_read_table <- function(path) {
  sep <- .rda_detect_sep(path)
  con <- .rda_open_text(path)
  on.exit(close(con), add = TRUE)
  df <- utils::read.table(con, header = TRUE, sep = sep, quote = "\"",
                          comment.char = "", check.names = FALSE,
                          stringsAsFactors = FALSE, fill = TRUE,
                          na.strings = c("NA", "NaN", "null", ""))
  if (ncol(df) >= 1L) colnames(df)[1L] <- sub("^﻿", "", colnames(df)[1L])
  df
}

.rda_read_header <- function(path) {
  sep <- .rda_detect_sep(path)
  con <- .rda_open_text(path)
  on.exit(close(con), add = TRUE)
  repeat {
    line <- readLines(con, n = 1L, warn = FALSE)
    if (!length(line)) return(character(0))
    if (nzchar(trimws(line))) break
  }
  line <- sub("^﻿", "", line)
  if (!nzchar(sep)) {
    parts <- strsplit(line, "[[:space:]]+", perl = TRUE)[[1]]
  } else {
    tmp <- utils::read.table(text = line, header = FALSE, sep = sep,
                             quote = "\"", comment.char = "",
                             stringsAsFactors = FALSE, fill = TRUE)
    parts <- as.character(unlist(tmp[1, ], use.names = FALSE))
  }
  trimws(parts)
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

.rda_find_col <- function(header, name) {
  if (is.null(name) || !nzchar(trimws(as.character(name)[1]))) return(NA_integer_)
  target <- trimws(as.character(name)[1])
  if (target %in% header) return(match(target, header))
  norm <- .rda_norm(header)
  hits <- which(norm == .rda_norm(target))
  if (length(hits) == 1L) hits[[1L]] else NA_integer_
}

.rda_extract_char_field <- function(values, field) {
  norm_field <- .rda_norm(field)
  out <- rep(NA_character_, length(values))
  for (i in seq_along(values)) {
    cell <- .rda_trim(values[i])
    if (!nzchar(cell) || !grepl(":", cell, fixed = TRUE)) next
    key <- trimws(sub(":.*$", "", cell))
    if (.rda_norm(key) == norm_field) {
      out[i] <- trimws(sub("^[^:]*:", "", cell))
    }
  }
  out
}

run_metadata_group_table <- function(inputs, params, output_dir) {
  dir.create(output_dir, recursive = TRUE, showWarnings = FALSE)
  warnings <- character(0)

  meta_path <- .rda_resolve(inputs$metadata)
  if (!file.exists(meta_path)) stop(sprintf("file not found: %s", meta_path))
  df <- .rda_read_table(meta_path)
  if (!nrow(df) || ncol(df) < 2L) {
    stop("metadata table needs at least one sample column and one attribute column")
  }
  header <- colnames(df)

  counts_input <- inputs$counts
  if (is.null(counts_input) || !length(counts_input) ||
      !nzchar(as.character(counts_input)[1])) {
    counts_input <- NULL
  }
  counts_cols <- character(0)
  if (!is.null(counts_input)) {
    counts_path <- .rda_resolve(counts_input)
    if (!file.exists(counts_path)) stop(sprintf("counts file not found: %s", counts_path))
    hdr <- .rda_read_header(counts_path)
    if (length(hdr) >= 2L) counts_cols <- hdr[-1L]
  }
  counts_norm <- .rda_norm(counts_cols)

  # Choose sample column.
  sample_col_param <- params$sample_column
  sample_idx <- NA_integer_
  if (!is.null(sample_col_param) && nzchar(trimws(as.character(sample_col_param)[1]))) {
    sample_idx <- .rda_find_col(header, sample_col_param)
    if (is.na(sample_idx)) {
      stop(sprintf("sample_column '%s' not found; columns: %s",
                   sample_col_param, paste(header, collapse = ", ")))
    }
  }
  sample_aliases <- c("sample", "samples", "sampleid", "samplename", "id",
                      "name", "gsm", "geoaccession", "title", "样本", "样本id", "样本名",
                      "samplebarcode", "bcrpatientbarcode", "bcrpatbarcode",
                      "submitterid", "caseid", "patient", "patientid", "barcode",
                      "aliquot", "tcgasampleid", "tcgasamplebarcode", "entityid")
  if (is.na(sample_idx)) {
    norm_header <- .rda_norm(header)
    alias_hits <- which(norm_header %in% .rda_norm(sample_aliases))
    if (length(counts_cols)) {
      # Prefer the alias column that matches the most counts columns.
      best_idx <- NA_integer_
      best_n <- -1L
      for (idx in seq_len(ncol(df))) {
        vals <- .rda_norm(df[[idx]])
        n_match <- sum(vals %in% counts_norm)
        if (n_match > best_n || (n_match == best_n && idx %in% alias_hits)) {
          best_n <- n_match
          best_idx <- idx
        }
      }
      if (length(alias_hits)) {
        for (idx in alias_hits) {
          n_match <- sum(.rda_norm(df[[idx]]) %in% counts_norm)
          if (n_match >= 2L && n_match == best_n) { best_idx <- idx; break }
        }
      }
      if (best_n <= 0L && length(alias_hits)) best_idx <- alias_hits[[1L]]
      sample_idx <- if (is.na(best_idx)) 1L else best_idx
    } else if (length(alias_hits)) {
      sample_idx <- alias_hits[[1L]]
    } else {
      sample_idx <- 1L
    }
  }
  sample_column <- header[[sample_idx]]
  raw_sample <- .rda_trim(df[[sample_idx]])
  valid_sample <- !is.na(raw_sample) & nzchar(raw_sample)
  if (!all(valid_sample)) {
    warnings <- c(warnings, sprintf("dropped %d row(s) with empty sample id", sum(!valid_sample)))
  }

  # Choose group field / column.
  group_field_param <- params$group_field
  group_values <- NULL
  group_field_used <- NULL
  if (!is.null(group_field_param) && nzchar(trimws(as.character(group_field_param)[1]))) {
    target <- trimws(as.character(group_field_param)[1])
    idx <- .rda_find_col(header, target)
    if (!is.na(idx)) {
      group_values <- .rda_trim(df[[idx]])
      group_field_used <- header[[idx]]
    } else {
      norm_target <- .rda_norm(target)
      for (j in seq_len(ncol(df))) {
        if (j == sample_idx) next
        extracted <- .rda_extract_char_field(df[[j]], target)
        if (any(!is.na(extracted) & nzchar(extracted))) {
          group_values <- extracted
          group_field_used <- target
          break
        }
      }
      if (is.null(group_field_used)) {
        stop(sprintf("group_field '%s' not found as a column or 'key: value' cell; columns: %s",
                     target, paste(header, collapse = ", ")))
      }
    }
  } else {
    group_aliases <- c("group", "condition", "treatment", "class", "status",
                       "type", "subtype", "label", "phenotype", "分组", "组别", "处理", "类别",
                       "sampletype", "tissue", "cohort", "arm", "category",
                       "diseasetype", "stage", "grade", "grouping")
    norm_header <- .rda_norm(header)
    hits <- which(norm_header %in% .rda_norm(group_aliases) &
                  seq_along(header) != sample_idx)
    if (!length(hits)) {
      stop(sprintf("no group-like column found; specify group_field. columns: %s",
                   paste(header, collapse = ", ")))
    }
    group_values <- .rda_trim(df[[hits[[1L]]]])
    group_field_used <- header[[hits[[1L]]]]
  }

  group_values <- .rda_trim(group_values)
  keep <- valid_sample & !is.na(group_values) & nzchar(group_values)
  if (!all(keep)) {
    if (length(counts_cols)) {
      bad_idx <- which(!keep)
      examples <- paste(utils::head(raw_sample[bad_idx], 5L), collapse = ", ")
      stop(sprintf(
        paste0("metadata contains %d row(s) with an empty sample id or empty group value ",
               "(e.g. %s); repair the metadata before aligning with the expression matrix"),
        sum(!keep), examples
      ))
    }
    warnings <- c(warnings, sprintf("dropped %d row(s) with empty sample or group value", sum(!keep)))
  }
  samples <- raw_sample[keep]
  groups <- group_values[keep]
  if (!length(samples)) stop("no rows with both sample id and group value")
  if (length(counts_cols)) {
    dup_raw <- unique(.rda_norm(samples)[duplicated(.rda_norm(samples))])
    if (length(dup_raw)) {
      dup_examples <- unique(samples[.rda_norm(samples) %in% dup_raw])
      stop(sprintf(
        "metadata contains duplicate sample id(s): %s; each sample must have exactly one group",
        paste(utils::head(dup_examples, 5L), collapse = ", ")
      ))
    }
  }

  alignment <- list(
    counts_provided = length(counts_cols) > 0L,
    source_column = sample_column,
    n_counts_samples = length(counts_cols),
    n_matched = length(samples),
    unmatched = list()
  )
  if (length(counts_cols)) {
    counts_by_norm <- stats::setNames(counts_cols, counts_norm)
    sam_norm <- .rda_norm(samples)
    canonical <- unname(counts_by_norm[sam_norm])
    # Fall back to unambiguous TCGA barcode abbreviations (patient/sample
    # prefix) so patient-level or 15-char sample IDs can match 16-char barcodes.
    alias_map <- list()
    ambiguous <- character(0)
    for (i in seq_along(counts_cols)) {
      for (k in .rda_tcga_aliases(counts_cols[i])) {
        if (identical(k, counts_norm[i])) next
        prev <- alias_map[[k]]
        if (!is.null(prev) && !identical(prev, counts_cols[i])) {
          ambiguous <- c(ambiguous, k)
        } else {
          alias_map[[k]] <- counts_cols[i]
        }
      }
    }
    for (k in unique(ambiguous)) alias_map[[k]] <- NULL
    for (i in which(is.na(canonical))) {
      for (k in .rda_tcga_aliases(samples[i])) {
        hit <- alias_map[[k]]
        if (!is.null(hit)) {
          canonical[i] <- hit
          break
        }
      }
    }
    matched <- !is.na(canonical)
    if (!any(matched)) {
      stop(sprintf(
        "no metadata samples match expression columns (%s) using column '%s'",
        paste(head(counts_cols, 5L), collapse = ", "), sample_column
      ))
    }
    unmatched <- samples[!matched]
    matched_counts <- unique(canonical[matched])
    missing_in_meta <- counts_cols[!(counts_cols %in% matched_counts)]
    if (length(unmatched)) {
      stop(sprintf(
        paste0("metadata contains %d sample(s) not present in the expression matrix: %s; ",
               "repair the sample IDs before running analysis"),
        length(unmatched), paste(utils::head(unmatched, 5L), collapse = ", ")
      ))
    }
    if (length(missing_in_meta)) {
      stop(sprintf(
        paste0("expression matrix contains %d sample(s) missing from the metadata: %s; ",
               "repair the metadata before running analysis"),
        length(missing_in_meta), paste(utils::head(missing_in_meta, 5L), collapse = ", ")
      ))
    }
    samples <- canonical[matched]
    groups <- groups[matched]
    if (anyDuplicated(samples)) stop("multiple metadata rows map to the same expression sample")
    alignment$n_matched <- length(samples)
    alignment$unmatched <- as.list(head(unmatched, 20L))
  } else {
    if (anyDuplicated(samples)) {
      warnings <- c(warnings, "duplicate sample ids remain (set duplicate samples aside before downstream analysis)")
    }
  }

  tab <- table(groups)
  cnt <- as.integer(tab)
  ord <- order(-cnt, names(tab))
  tab <- tab[ord]
  if (length(tab) < 2L) warnings <- c(warnings, "group has fewer than 2 distinct values")

  group_df <- data.frame(sample = samples, group = groups, stringsAsFactors = FALSE)
  .rda_write_csv(group_df, file.path(output_dir, "group_table.csv"))
  summary_obj <- list(
    source_file = basename(meta_path),
    sample_column = sample_column,
    group_field = group_field_used,
    n_samples = length(samples),
    n_groups = length(tab),
    groups = as.list(stats::setNames(as.integer(tab), names(tab))),
    alignment = alignment,
    warnings = as.list(warnings)
  )
  .rda_write_json(summary_obj, file.path(output_dir, "group_summary.json"))
  invisible(TRUE)
}
