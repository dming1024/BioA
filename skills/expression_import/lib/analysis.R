# expression_import :: core analysis library (v0.1)
#
# Entry point: run_expression_import(inputs, params, output_dir)
#
# Deterministic import of heterogeneous expression data:
#   - wide gene x sample matrix (standard/transposed, annotation columns)
#   - directory of per-sample expression files (CSV/TSV/TXT/GZ)
#   - optional metadata/clinical table or TCGA barcode/directory/filename
#     derived sample/group table

.rda_resolve <- function(rel) {
  rel <- as.character(rel)[1]
  is_abs <- grepl("^(/|[A-Za-z]:[\\\\/])", rel)
  p <- if (is_abs) rel else file.path(Sys.getenv("BIOA_WORKSPACE"), rel)
  normalizePath(p, winslash = "/", mustWork = FALSE)
}

.rda_open_text <- function(path) {
  magic <- readBin(path, what = "raw", n = 2L)
  if (length(magic) == 2L && magic[1] == as.raw(0x1f) && magic[2] == as.raw(0x8b)) {
    gzfile(path, open = "rt", encoding = "UTF-8")
  } else {
    file(path, open = "rt", encoding = "UTF-8")
  }
}

.rda_first <- function(x, default) {
  if (is.null(x) || !length(x) || is.na(x[1])) return(default)
  as.character(x[1])
}

.rda_norm <- function(x) {
  x <- tolower(trimws(gsub("^﻿", "", as.character(x))))
  gsub("[^0-9a-z]+", "", x)
}

.rda_trim <- function(x) {
  trimws(gsub("^﻿", "", as.character(x)))
}

.rda_na_tokens <- c("", "na", "nan", "null", "none", "n/a", "nat")

.rda_detect_sep <- function(path) {
  con <- .rda_open_text(path)
  on.exit(close(con), add = TRUE)
  probe <- ""
  repeat {
    line <- readLines(con, n = 1L, warn = FALSE)
    if (!length(line)) break
    line <- sub("^﻿", "", line)
    if (!nzchar(trimws(line))) next
    if (startsWith(trimws(line), "#")) next
    probe <- line
    break
  }
  if (!nzchar(probe)) return("\t")
  if (grepl("\t", probe, fixed = TRUE)) "\t"
  else if (grepl(",", probe, fixed = TRUE)) ","
  else if (grepl(";", probe, fixed = TRUE)) ";"
  else ""
}

.rda_first_row_parts <- function(path, sep) {
  con <- .rda_open_text(path)
  on.exit(close(con), add = TRUE)
  probe <- ""
  repeat {
    line <- readLines(con, n = 1L, warn = FALSE)
    if (!length(line)) break
    line <- sub("^﻿", "", line)
    if (!nzchar(trimws(line))) next
    if (startsWith(trimws(line), "#")) next
    probe <- line
    break
  }
  if (!nzchar(probe)) return(character(0))
  if (sep == "") {
    parts <- strsplit(trimws(probe), "[[:space:]]+", perl = TRUE)[[1]]
  } else {
    tc <- textConnection(probe)
    on.exit(close(tc), add = TRUE)
    tmp <- tryCatch(
      utils::read.table(tc, header = FALSE, sep = sep, quote = "\"",
                        comment.char = "", stringsAsFactors = FALSE,
                        fill = TRUE, blank.lines.skip = FALSE),
      error = function(e) NULL
    )
    parts <- if (is.null(tmp)) strsplit(probe, sep, fixed = TRUE)[[1]]
             else as.character(unlist(tmp[1, ], use.names = FALSE))
  }
  trimws(gsub("^﻿|\"", "", parts))
}

.rda_is_numeric_text <- function(x) {
  x <- trimws(as.character(x))
  out <- rep(FALSE, length(x))
  keep <- !is.na(x) & !(tolower(x) %in% .rda_na_tokens)
  if (any(keep)) {
    vals <- suppressWarnings(as.numeric(x[keep]))
    out[keep] <- is.finite(vals)
  }
  out
}

.rda_looks_like_header <- function(parts) {
  if (!length(parts)) return(TRUE)
  norm_parts <- .rda_norm(parts)
  header_words <- c(
    "gene", "genes", "geneid", "genename", "genetype", "symbol", "id",
    "feature", "featureid", "transcript", "transcriptid", "ensembl",
    "ensemblgeneid", "probe", "probeid", "unstranded", "count", "counts",
    "value", "expression", "expr", "tpm", "fpkm", "rpkm", "expectedcount",
    "readcount", "readcounts", "geneid"
  )
  if (any(norm_parts %in% header_words)) return(TRUE)
  if (length(parts) >= 2L) {
    value_like <- parts[length(parts)]
    if (.rda_is_numeric_text(value_like)) return(FALSE)
    if (any(.rda_is_numeric_text(parts[-1L]))) return(FALSE)
  }
  # All-text first row is a header; a headerless data row normally has numeric
  # fields in at least one non-gene column.
  TRUE
}

.rda_read_table <- function(path, header_flag = TRUE, nrows = -1L) {
  sep <- .rda_detect_sep(path)
  sep_arg <- if (sep == "") "" else sep
  con <- .rda_open_text(path)
  on.exit(close(con), add = TRUE)
  df <- utils::read.table(
    con, header = header_flag, sep = sep_arg, quote = "\"",
    comment.char = "#", check.names = FALSE, stringsAsFactors = FALSE,
    fill = TRUE, na.strings = c("NA", "NaN", "null", ""),
    strip.white = TRUE, blank.lines.skip = TRUE, nrows = nrows
  )
  if (ncol(df) >= 1L && header_flag) {
    colnames(df)[1L] <- sub("^﻿", "", colnames(df)[1L])
    colnames(df) <- trimws(gsub("^\"|\"$", "", colnames(df)))
  }
  if (!header_flag) {
    colnames(df) <- paste0("V", seq_len(ncol(df)))
  }
  df
}

.rda_strip_extensions <- function(name) {
  x <- basename(as.character(name)[1])
  repeat {
    y <- sub("(?i)\\.(gz|csv|tsv|txt|tab|dat|star_counts|htseq|counts)$", "", x, perl = TRUE)
    if (identical(x, y)) break
    x <- y
  }
  x
}

.rda_tcga_info <- function(samples) {
  n <- length(samples)
  patient <- rep(NA_character_, n)
  code <- rep(NA_character_, n)
  type_label <- rep(NA_character_, n)
  broad <- rep(NA_character_, n)
  type_map <- c(
    "01" = "Primary Solid Tumor", "02" = "Recurrent Solid Tumor",
    "03" = "Primary Blood Derived Cancer", "04" = "Recurrent Blood Derived Cancer",
    "05" = "Additional New Primary", "06" = "Metastatic",
    "07" = "Additional Metastatic", "08" = "Human Tumor Original Cells",
    "09" = "Primary Blood Derived Cancer - BM",
    "10" = "Blood Derived Normal", "11" = "Solid Tissue Normal",
    "12" = "Buccal Cell Normal", "13" = "EBV Immortalized Normal",
    "14" = "Bone Marrow Normal", "20" = "Control Analyte",
    "30" = "Recurrent Blood Derived Cancer - BM", "40" = "Cell Line",
    "50" = "Primary Xenograft", "60" = "Xenograft"
  )
  for (i in seq_len(n)) {
    s <- .rda_trim(samples[i])
    m <- regexec(
      "^(TCGA-[A-Za-z0-9]{2}-[A-Za-z0-9]{4})(?:-([A-Za-z0-9]{2})([A-Za-z0-9]?))?",
      s, ignore.case = TRUE, perl = TRUE
    )
    hit <- regmatches(s, m)[[1]]
    if (length(hit) < 2L || !nzchar(hit[2])) next
    patient[i] <- tolower(hit[2])
    if (length(hit) < 3L || !nzchar(hit[3])) next
    cd <- hit[3]
    code[i] <- cd
    lab <- type_map[[cd]]
    if (is.null(lab) || is.na(lab)) lab <- paste0("Sample type ", cd)
    type_label[i] <- lab
    first_digit <- substr(cd, 1L, 1L)
    broad[i] <- if (first_digit == "0") "Tumor"
      else if (first_digit == "1") "Normal"
      else if (first_digit == "2") "Control"
      else if (first_digit == "3" || first_digit == "4") "Cell Line"
      else "Other"
  }
  list(patient = patient, code = code, sample_type = type_label, group = broad)
}

.rda_is_sample_id_like <- function(x) {
  vapply(as.character(x), function(s) {
    s <- trimws(s)
    if (!nzchar(s)) return(FALSE)
    if (grepl("^TCGA-[A-Za-z0-9]{2}-[A-Za-z0-9]{4}(-[A-Za-z0-9]{2,4}){0,2}$", s, ignore.case = TRUE)) return(TRUE)
    if (grepl("^(GSM[0-9]+|(SR|ER|DR)[RXS]?[0-9]+|SAM[A-Z]?[0-9]+|sample[_-]?[0-9]+|S[0-9]+)$", s, ignore.case = TRUE)) return(TRUE)
    FALSE
  }, logical(1))
}

.rda_detect_transposed <- function(df) {
  header <- colnames(df)
  if (ncol(df) < 2L) return(FALSE)
  header_ids <- trimws(as.character(header[-1L]))
  row_ids <- trimws(as.character(df[[1L]]))
  hs <- sum(.rda_is_sample_id_like(header_ids))
  rs <- sum(.rda_is_sample_id_like(row_ids))
  if (hs >= 2L && hs >= rs) return(FALSE)
  if (rs >= 2L && rs > hs) return(TRUE)
  first <- .rda_norm(header[1L])
  if (first %in% c("", "sample", "samples", "sampleid", "samplename")) return(TRUE)
  gene_headers <- c("gene", "genes", "geneid", "genename", "genesymbol", "symbol",
                    "feature", "featureid", "id", "ensembl", "ensemblid", "probe", "idref")
  if (first %in% gene_headers) return(FALSE)
  if ((ncol(df) - 1L) > 50L && nrow(df) <= 50L) return(TRUE)
  FALSE
}

.rda_gene_id_type <- function(genes) {
  g <- trimws(as.character(genes))
  if (!length(g)) return("unknown")
  ens <- mean(grepl("^ENS[A-Z]*G[0-9]{6,}(\\.[0-9]+)?$", g, ignore.case = TRUE))
  entrez <- mean(grepl("^[0-9]+$", g))
  symbol <- mean(grepl("^[A-Za-z][A-Za-z0-9_.-]*$", g) &
                   !grepl("^ENS[A-Z]*G[0-9]", g, ignore.case = TRUE))
  if (ens >= 0.6) return("ensembl")
  if (entrez >= 0.6) return("entrez")
  if (symbol >= 0.6) return("symbol")
  "mixed"
}

.rda_aggregate <- function(genes, mat, policy) {
  genes <- as.character(genes)
  bad <- is.na(genes) | !nzchar(trimws(genes)) |
    tolower(trimws(genes)) %in% .rda_na_tokens |
    grepl("^(N_|__)", trimws(genes))
  n_dropped <- sum(bad)
  if (any(bad)) {
    genes <- genes[!bad]
    mat <- mat[!bad, , drop = FALSE]
  }
  if (!length(genes)) stop("no valid gene IDs remain after cleaning")
  dup <- duplicated(genes)
  n_deduped <- sum(dup)
  if (any(dup)) {
    if (tolower(policy) == "error") {
      stop("duplicate gene IDs detected; default duplicate_gene_policy=error blocks automatic aggregation. Set an explicit policy (sum/mean/max/first) after confirming these rows are the same gene; same gene_symbol with different gene_id must remain separate.")
    }
    ord <- unique(genes)
    groups <- match(genes, ord)
    if (tolower(policy) == "first") {
      idx <- match(ord, genes)
      mat <- mat[idx, , drop = FALSE]
    } else if (tolower(policy) %in% c("max", "mean")) {
      fn <- if (tolower(policy) == "max") max else mean
      rows <- lapply(split(seq_len(nrow(mat)), groups), function(idx) {
        if (length(idx) == 1L) return(mat[idx, , drop = FALSE])
        vals <- apply(mat[idx, , drop = FALSE], 2L, fn, na.rm = TRUE)
        matrix(vals, nrow = 1L, dimnames = list(NULL, colnames(mat)))
      })
      mat <- do.call(rbind, unname(rows))
    } else {
      mat <- rowsum(mat, group = groups, reorder = FALSE)
    }
    rownames(mat) <- ord
    genes <- ord
  } else {
    rownames(mat) <- genes
  }
  list(matrix = mat, genes = genes, n_input = length(genes) + n_dropped,
       n_dropped = n_dropped, n_deduped = n_deduped)
}

.rda_expression_stats <- function(mat) {
  vals <- as.numeric(mat)
  all_int <- all(abs(vals - round(vals)) < 1e-9)
  all_nonneg <- all(vals >= 0)
  hint <- if (all_int && all_nonneg) {
    "non-negative integers: looks like counts (expression_type=counts)"
  } else {
    "non-integer or negative values: not raw counts; use expression_type=other (limma-trend, exploratory) or the appropriate tpm/fpkm/logcpm"
  }
  list(
    all_integer = all_int,
    all_nonnegative = all_nonneg,
    min = if (length(vals)) min(vals) else NA_real_,
    max = if (length(vals)) max(vals) else NA_real_,
    median = if (length(vals)) stats::median(vals) else NA_real_,
    hint = hint
  )
}

.rda_find_col_param <- function(header, param, what) {
  if (is.null(param) || !nzchar(trimws(as.character(param)[1]))) return(NA_integer_)
  target <- trimws(as.character(param)[1])
  if (grepl("^[0-9]+$", target)) {
    idx <- as.integer(target)
    if (idx >= 1L && idx <= length(header)) return(idx)
  }
  if (target %in% header) return(match(target, header))
  hits <- which(.rda_norm(header) == .rda_norm(target))
  if (length(hits) == 1L) return(hits[[1L]])
  stop(sprintf("%s '%s' not found; columns: %s", what, target,
               paste(header, collapse = ", ")))
}

.rda_norm_header_set <- function() {
  c(
    "genename", "genetype", "genebiotype", "geneannotation", "description",
    "entrezgeneid", "entrezid", "entrez", "symbol", "genesymbol",
    "hgncsymbol", "ensemblgeneid", "ensemblid", "chromosome", "chr",
    "start", "end", "strand", "length", "genelength", "effectivelength",
    "exonlength", "cdslength", "genomiclength", "refseq", "transcriptid",
    "proteinid", "uniprotswissprot", "uniprot", "cytoband", "biotype"
  )
}

.rda_is_metadata_header <- function(header) {
  norm_h <- .rda_norm(header)
  sample_aliases <- c("sample", "samples", "sampleid", "samplename", "id",
                      "name", "gsm", "title", "barcode", "samplebarcode",
                      "bcrpatientbarcode", "bcrpatbarcode", "submitterid",
                      "caseid", "patient", "patientid", "tcgasampleid",
                      "tcgasamplebarcode", "entityid")
  group_aliases <- c("group", "condition", "treatment", "class", "status",
                     "type", "subtype", "label", "phenotype", "sampletype",
                     "tissue", "cohort", "arm", "category", "stage", "grade")
  has_sample <- any(norm_h %in% sample_aliases)
  has_group <- any(norm_h %in% group_aliases)
  gene_words <- c("gene", "genes", "geneid", "genename", "symbol", "feature",
                  "featureid", "ensembl", "ensemblgeneid", "probe", "idref")
  has_gene <- any(norm_h %in% gene_words)
  has_sample && has_group && !has_gene
}

.rda_pick_value_col <- function(df, gene_idx, value_column, header_flag) {
  header <- colnames(df)
  if (!is.null(value_column) && nzchar(trimws(as.character(value_column)[1]))) {
    target <- trimws(as.character(value_column)[1])
    if (grepl("^[0-9]+$", target)) {
      idx <- as.integer(target)
      if (idx >= 1L && idx <= ncol(df)) return(idx)
      stop(sprintf("value_column index %s out of range", target))
    }
    if (header_flag) {
      idx <- .rda_find_col_param(header, target, "value_column")
      if (!is.na(idx)) return(idx)
    }
    stop(sprintf("value_column '%s' not found in columns: %s",
                 target, paste(header, collapse = ", ")))
  }
  others <- setdiff(seq_len(ncol(df)), gene_idx)
  if (!length(others)) stop("expression file has no value column")
  if (length(others) == 1L) return(others[[1L]])
  preferred <- c("unstranded", "expectedcount", "expectedcounts", "readcount",
                 "readcounts", "count", "counts", "value", "expression", "expr",
                 "tpm", "fpkm", "rpkm", "logcpm", "normalizedcount")
  if (header_flag) {
    norm_h <- .rda_norm(header)
    for (pref in preferred) {
      hits <- which(norm_h == pref & seq_along(norm_h) != gene_idx)
      if (length(hits) >= 1L) return(hits[[1L]])
    }
  }
  numeric_cols <- integer(0)
  for (j in others) {
    vals <- df[[j]]
    keep <- !is.na(vals) & !(tolower(trimws(as.character(vals))) %in% .rda_na_tokens)
    if (!any(keep)) next
    parsed <- suppressWarnings(as.numeric(as.character(vals[keep])))
    if (mean(is.finite(parsed)) >= 0.8) numeric_cols <- c(numeric_cols, j)
  }
  if (!length(numeric_cols)) {
    stop(sprintf("cannot identify a numeric value column in columns: %s",
                 paste(header, collapse = ", ")))
  }
  numeric_cols[[length(numeric_cols)]]
}

.rda_clean_expression_column <- function(x, colname) {
  raw <- .rda_trim(x)
  vals <- suppressWarnings(as.numeric(raw))
  bad <- is.na(vals) & !(tolower(raw) %in% .rda_na_tokens)
  if (any(bad)) {
    stop(sprintf("expression column '%s' contains %d non-numeric value(s) (e.g. %s)",
                 colname, sum(bad), paste(head(raw[bad], 3L), collapse = ", ")))
  }
  if (any(is.na(vals))) {
    stop(sprintf("expression column '%s' contains %d missing value(s)",
                 colname, sum(is.na(vals))))
  }
  vals
}

.rda_matrix_from_df <- function(df, transposed, params, warnings) {
  policy <- .rda_first(params$duplicate_gene_policy, "error")
  dropped_annotations <- character(0)
  if (transposed) {
    samples <- .rda_trim(df[[1L]])
    if (any(!nzchar(samples))) stop("transposed matrix has empty sample IDs")
    if (anyDuplicated(samples)) stop("transposed matrix has duplicate sample IDs")
    genes <- .rda_trim(colnames(df)[-1L])
    raw_vals <- df[, -1L, drop = FALSE]
    mat <- matrix(NA_real_, nrow = length(genes), ncol = length(samples))
    for (j in seq_along(genes)) {
      mat[j, ] <- .rda_clean_expression_column(raw_vals[[j]], genes[j])
    }
    colnames(mat) <- samples
    cleaned <- .rda_aggregate(genes, mat, policy)
    warnings <- c(warnings, "transposed matrix detected and converted to gene x sample")
    return(list(
      matrix = cleaned$matrix, genes = cleaned$genes,
      cleaning = list(
        n_rows_input = cleaned$n_input, n_rows_output = length(cleaned$genes),
        dropped_missing_ids = as.integer(cleaned$n_dropped),
        deduped_ids = as.integer(cleaned$n_deduped),
        duplicate_gene_policy = tolower(policy),
        gene_id_type = .rda_gene_id_type(cleaned$genes)
      ),
      dropped_annotation_columns = dropped_annotations,
      warnings = warnings
    ))
  }

  header <- colnames(df)
  gene_idx <- .rda_find_col_param(header, params$gene_column, "gene_column")
  if (is.na(gene_idx)) gene_idx <- 1L
  genes <- .rda_trim(df[[gene_idx]])
  annotation_names <- .rda_norm_header_set()
  sample_indices <- integer(0)
  sample_names <- character(0)
  for (j in seq_len(ncol(df))) {
    if (j == gene_idx) next
    col_name <- header[j]
    if (.rda_norm(col_name) %in% annotation_names) {
      dropped_annotations <- c(dropped_annotations, col_name)
      next
    }
    vals <- df[[j]]
    nonblank <- !is.na(vals) & !(tolower(trimws(as.character(vals))) %in% .rda_na_tokens)
    if (!any(nonblank)) {
      dropped_annotations <- c(dropped_annotations, col_name)
      next
    }
    parsed <- suppressWarnings(as.numeric(as.character(vals[nonblank])))
    numeric_frac <- mean(is.finite(parsed))
    if (numeric_frac < 0.5 && !.rda_is_sample_id_like(col_name)) {
      dropped_annotations <- c(dropped_annotations, col_name)
      next
    }
    sample_indices <- c(sample_indices, j)
    sample_names <- c(sample_names, col_name)
  }
  if (!length(sample_indices)) stop("no numeric expression sample columns found")
  if (any(!nzchar(sample_names))) stop("expression matrix has empty sample column name")
  if (anyDuplicated(sample_names)) stop("expression matrix has duplicate sample column names")
  mat <- matrix(NA_real_, nrow = nrow(df), ncol = length(sample_indices))
  for (k in seq_along(sample_indices)) {
    mat[, k] <- .rda_clean_expression_column(df[[sample_indices[k]]], sample_names[k])
  }
  colnames(mat) <- sample_names
  if (length(dropped_annotations)) {
    warnings <- c(warnings, sprintf(
      "dropped non-expression annotation column(s): %s",
      paste(dropped_annotations, collapse = ", ")
    ))
  }
  cleaned <- .rda_aggregate(genes, mat, policy)
  list(
    matrix = cleaned$matrix, genes = cleaned$genes,
    cleaning = list(
      n_rows_input = cleaned$n_input, n_rows_output = length(cleaned$genes),
      dropped_missing_ids = as.integer(cleaned$n_dropped),
      deduped_ids = as.integer(cleaned$n_deduped),
      duplicate_gene_policy = tolower(policy),
      gene_id_type = .rda_gene_id_type(cleaned$genes)
    ),
    dropped_annotation_columns = dropped_annotations,
    warnings = warnings
  )
}

.rda_list_expression_files <- function(root) {
  files <- list.files(root, recursive = TRUE, full.names = TRUE, all.files = FALSE)
  if (!length(files)) return(character(0))
  rel <- substring(files, nchar(root) + 2L)
  keep <- grepl("(?i)\\.(csv|tsv|txt|tab|dat|counts|star_counts|htseq)(\\.gz)?$", basename(files), perl = TRUE) &
    !grepl("(^|/)\\.", rel)
  files <- files[keep]
  files[order(files)]
}

.rda_extract_by_regex <- function(x, pattern) {
  if (is.null(pattern) || !nzchar(trimws(as.character(pattern)[1]))) {
    return(rep(NA_character_, length(x)))
  }
  out <- rep(NA_character_, length(x))
  for (i in seq_along(x)) {
    m <- regexec(pattern, x[i], perl = TRUE)
    hit <- regmatches(x[i], m)[[1]]
    if (length(hit) >= 2L && nzchar(hit[2])) out[i] <- hit[2]
    else if (length(hit) >= 1L && nzchar(hit[1])) out[i] <- hit[1]
  }
  out
}

.rda_import_sample_file <- function(path, params, header_mode) {
  if (header_mode == "auto") {
    sep <- .rda_detect_sep(path)
    parts <- .rda_first_row_parts(path, sep)
    header_flag <- .rda_looks_like_header(parts)
  } else {
    header_flag <- header_mode == "yes"
  }
  df <- .rda_read_table(path, header_flag = header_flag)
  header <- colnames(df)
  if (header_flag && .rda_is_metadata_header(header)) {
    stop("looks like a sample metadata table, not a per-sample expression file")
  }
  gene_idx <- .rda_find_col_param(header, params$gene_column, "gene_column")
  if (is.na(gene_idx)) gene_idx <- 1L
  value_idx <- .rda_pick_value_col(df, gene_idx, params$value_column, header_flag)
  genes <- .rda_trim(df[[gene_idx]])
  drop_summary <- tolower(genes) %in% .rda_na_tokens |
    grepl("^(N_|__)", genes)
  genes <- genes[!drop_summary]
  raw_values <- df[[value_idx]][!drop_summary]
  values <- suppressWarnings(as.numeric(.rda_trim(raw_values)))
  bad <- is.na(values) & !(tolower(.rda_trim(raw_values)) %in% .rda_na_tokens)
  if (any(bad)) {
    stop(sprintf("value column '%s' contains non-numeric values (e.g. %s)",
                 header[value_idx], paste(head(raw_values[bad], 3L), collapse = ", ")))
  }
  if (any(is.na(values))) {
    stop(sprintf("value column '%s' contains missing values", header[value_idx]))
  }
  keep <- nzchar(genes)
  genes <- genes[keep]
  values <- values[keep]
  if (!length(genes)) stop("no valid gene rows found")
  policy <- .rda_first(params$duplicate_gene_policy, "error")
  if (anyDuplicated(genes)) {
    ord <- unique(genes)
    if (tolower(policy) == "first") {
      idx <- match(ord, genes)
      values <- values[idx]
    } else if (tolower(policy) %in% c("max", "mean")) {
      fn <- if (tolower(policy) == "max") max else mean
      values <- as.numeric(tapply(values, match(genes, ord), fn, na.rm = TRUE))
    } else {
      values <- as.numeric(rowsum(matrix(values, ncol = 1L),
                                  group = match(genes, ord), reorder = FALSE))
    }
    genes <- ord
  }
  names(values) <- genes
  list(genes = genes, values = values, n_dropped_summary = sum(drop_summary))
}

.rda_tcga_aliases <- function(sample) {
  s <- .rda_trim(sample)[1]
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

.rda_group_from_metadata <- function(meta_path, sample_ids, params, warnings) {
  df <- .rda_read_table(meta_path, header_flag = TRUE)
  header <- colnames(df)
  if (!nrow(df) || ncol(df) < 2L) {
    stop("metadata table needs at least one sample column and one attribute column")
  }
  sample_aliases <- c("sample", "samples", "sampleid", "samplename", "id",
                      "name", "gsm", "title", "barcode", "samplebarcode",
                      "bcrpatientbarcode", "bcrpatbarcode", "submitterid",
                      "caseid", "patient", "patientid", "tcgasampleid",
                      "tcgasamplebarcode", "entityid")
  group_aliases <- c("group", "condition", "treatment", "class", "status",
                     "type", "subtype", "label", "phenotype", "sampletype",
                     "tissue", "cohort", "arm", "category", "stage", "grade",
                     "grouping")
  sample_idx <- .rda_find_col_param(header, params$sample_column, "sample_column")
  if (is.na(sample_idx)) {
    hits <- which(.rda_norm(header) %in% .rda_norm(sample_aliases))
    sample_idx <- if (length(hits)) hits[[1L]] else 1L
  }
  group_idx <- .rda_find_col_param(header, params$group_field, "group_field")
  if (is.na(group_idx)) {
    hits <- which(.rda_norm(header) %in% .rda_norm(group_aliases) &
                  seq_along(header) != sample_idx)
    if (!length(hits)) {
      stop(sprintf("no group-like column found in metadata; specify group_field. columns: %s",
                   paste(header, collapse = ", ")))
    }
    group_idx <- hits[[1L]]
  }
  meta_samples <- .rda_trim(df[[sample_idx]])
  meta_groups <- .rda_trim(df[[group_idx]])
  keep <- !is.na(meta_samples) & nzchar(meta_samples) &
    !is.na(meta_groups) & nzchar(meta_groups)
  meta_samples <- meta_samples[keep]
  meta_groups <- meta_groups[keep]
  if (!length(meta_samples)) stop("no rows with both sample ID and group value in metadata")

  expr_norm <- .rda_norm(sample_ids)
  by_norm <- stats::setNames(sample_ids, expr_norm)
  alias_map <- list()
  ambiguous <- character(0)
  for (i in seq_along(sample_ids)) {
    for (k in .rda_tcga_aliases(sample_ids[i])) {
      if (identical(k, expr_norm[i])) next
      prev <- alias_map[[k]]
      if (!is.null(prev) && !identical(prev, sample_ids[i])) {
        ambiguous <- c(ambiguous, k)
      } else {
        alias_map[[k]] <- sample_ids[i]
      }
    }
  }
  for (k in unique(ambiguous)) alias_map[[k]] <- NULL

  mapped <- rep(NA_character_, length(meta_samples))
  m_norm <- .rda_norm(meta_samples)
  direct <- unname(by_norm[m_norm])
  mapped <- direct
  for (i in which(is.na(mapped))) {
    for (k in .rda_tcga_aliases(meta_samples[i])) {
      hit <- alias_map[[k]]
      if (!is.null(hit)) { mapped[i] <- hit; break }
    }
  }
  matched <- !is.na(mapped)
  if (!any(matched)) {
    stop(sprintf("no metadata samples match expression columns (%s)",
                 paste(head(sample_ids, 5L), collapse = ", ")))
  }
  unmatched <- meta_samples[!matched]
  if (length(unmatched)) {
    warnings <- c(warnings, sprintf(
      "%d metadata sample(s) had no match in expression columns and were ignored: %s",
      length(unmatched), paste(head(unmatched, 5L), collapse = ", ")
    ))
  }
  out_sample <- mapped[matched]
  out_group <- meta_groups[matched]
  if (anyDuplicated(out_sample)) {
    dup <- unique(out_sample[duplicated(out_sample)])
    stop(sprintf("multiple metadata rows map to the same expression sample: %s",
                 paste(head(dup, 5L), collapse = ", ")))
  }
  list(sample = out_sample, group = out_group,
       group_field = header[group_idx], sample_column = header[sample_idx],
       warnings = warnings)
}

.rda_group_candidates_from_names <- function(rel_paths, sample_ids, group_from) {
  # 1) nested directory layout: immediate parent directory name
  if (group_from %in% c("directory", "auto")) {
    if (any(grepl("/", rel_paths, fixed = TRUE))) {
      dirs <- sub("/[^/]*$", "", rel_paths)
      labels <- basename(dirs)
      labels[!nzchar(labels)] <- NA_character_
      if (length(unique(labels[!is.na(labels)])) >= 2L) {
        return(list(labels = labels, source = "directory"))
      }
    }
  }
  if (group_from == "directory") return(list(labels = NULL, source = "directory"))
  stems <- vapply(rel_paths, .rda_strip_extensions, character(1))
  candidates <- list(
    stripped = sub("[ _.-]*[0-9]+$", "", stems),
    prefix = ifelse(grepl("[-_.]", stems), sub("[-_.].*$", "", stems), stems),
    suffix = ifelse(grepl("[-_.]", stems), sub("^.*[-_.]", "", stems), stems)
  )
  best <- NULL
  best_n <- Inf
  for (cand_name in names(candidates)) {
    labels <- candidates[[cand_name]]
    labels[!nzchar(labels)] <- NA_character_
    n_distinct <- length(unique(labels[!is.na(labels)]))
    if (n_distinct >= 2L && n_distinct < best_n) {
      # avoid candidates that are just the sample IDs themselves
      if (identical(labels, sample_ids)) next
      best <- labels
      best_n <- n_distinct
    }
  }
  list(labels = best, source = "filename")
}

.rda_find_matrix_in_directory <- function(root) {
  files <- .rda_list_expression_files(root)
  candidates <- character(0)
  per_sample_value_names <- c(
    "unstranded", "strandedfirst", "strandedsecond", "tpmunstranded",
    "fpkmunstranded", "fpkmuqunstranded", "expectedcount", "expectedcounts",
    "readcount", "readcounts", "count", "counts", "value", "expression"
  )
  for (path in files) {
    df <- tryCatch(
      .rda_read_table(path, header_flag = TRUE, nrows = 100L),
      error = function(e) NULL
    )
    if (is.null(df) || nrow(df) < 1L || ncol(df) < 3L) next
    header <- colnames(df)
    if (.rda_is_metadata_header(header)) next
    # A table whose first column is sample IDs (TCGA/GSM/S1...) is a sample
    # sheet/clinical table, not a gene x sample expression matrix.
    first_values <- .rda_trim(df[[1L]])
    if (mean(.rda_is_sample_id_like(first_values[!is.na(first_values) & nzchar(first_values)])) >= 0.5) next
    first_norm <- .rda_norm(header[1L])
    if (first_norm %in% c("bcrpatientbarcode", "bcrpatbarcode", "submitterid",
                          "caseid", "patient", "patientid", "samplebarcode",
                          "sampleid", "tcgasamplebarcode", "tcgasampleid",
                          "entityid", "barcode", "aliquot")) next
    annotation_names <- .rda_norm_header_set()
    numeric_sample_cols <- 0L
    for (j in 2:ncol(df)) {
      h_norm <- .rda_norm(header[j])
      if (h_norm %in% annotation_names || h_norm %in% per_sample_value_names) next
      vals <- df[[j]]
      keep <- !is.na(vals) & !(tolower(trimws(as.character(vals))) %in% .rda_na_tokens)
      if (!any(keep)) next
      parsed <- suppressWarnings(as.numeric(as.character(vals[keep])))
      if (mean(is.finite(parsed)) >= 0.8) numeric_sample_cols <- numeric_sample_cols + 1L
    }
    if (numeric_sample_cols >= 2L) candidates <- c(candidates, path)
  }
  if (length(candidates) == 1L) candidates[[1L]]
  else if (length(candidates) > 1L) {
    # If multiple wide matrices exist, prefer the one with the most sample
    # columns? Ambiguous -> do not guess silently.
    NULL
  } else NULL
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

run_expression_import <- function(inputs, params, output_dir) {
  dir.create(output_dir, recursive = TRUE, showWarnings = FALSE)
  warnings <- character(0)

  source_path <- .rda_resolve(inputs$source)
  if (!file.exists(source_path)) stop(sprintf("source not found: %s", source_path))
  source_type_param <- .rda_first(params$source_type, "auto")
  source_type <- if (source_type_param == "auto") {
    if (dir.exists(source_path)) "directory" else "matrix"
  } else source_type_param
  if (source_type == "directory" && !dir.exists(source_path)) {
    stop("source_type=directory but source is not a directory")
  }
  if (source_type == "matrix" && !file.exists(source_path)) {
    stop("source_type=matrix but source file not found")
  }
  # A directory may contain a single wide matrix plus a clinical/metadata
  # sheet.  Prefer that matrix over treating each row file as a sample.
  if (dir.exists(source_path) &&
      (source_type == "directory" || source_type == "matrix") &&
      source_type_param %in% c("auto", "matrix")) {
    matrix_candidate <- .rda_find_matrix_in_directory(source_path)
    if (!is.null(matrix_candidate)) {
      warnings <- c(warnings, sprintf(
        "directory contains a wide expression matrix; importing %s as matrix",
        basename(matrix_candidate)
      ))
      source_path <- matrix_candidate
      source_type <- "matrix"
    } else if (source_type_param == "matrix") {
      stop("source_type=matrix but no wide expression matrix file was found in directory")
    }
  }

  metadata_path <- NULL
  if (!is.null(inputs$metadata) && length(inputs$metadata) &&
      nzchar(as.character(inputs$metadata)[1])) {
    metadata_path <- .rda_resolve(inputs$metadata)
    if (!file.exists(metadata_path)) stop(sprintf("metadata file not found: %s", metadata_path))
  }

  drop_annotations <- character(0)
  gene_cleaning <- list()
  sample_metadata_source <- character(0)
  n_files <- 1L
  fill_stats <- list(fill_missing = .rda_first(params$fill_missing, "zero"),
                     n_missing_filled = 0L,
                     n_genes_dropped_intersection = 0L)
  expression_source_desc <- basename(source_path)

  if (source_type == "matrix") {
    df <- .rda_read_table(source_path, header_flag = TRUE)
    if (nrow(df) < 1L || ncol(df) < 2L) stop("matrix file has no data rows/columns")
    transposed <- .rda_detect_transposed(df)
    imported <- .rda_matrix_from_df(df, transposed, params, warnings)
    mat <- imported$matrix
    warnings <- imported$warnings
    drop_annotations <- imported$dropped_annotation_columns
    gene_cleaning <- imported$cleaning
    sample_metadata_source <- rep(basename(source_path), ncol(mat))
  } else {
    files <- .rda_list_expression_files(source_path)
    if (!length(files)) stop("no CSV/TSV/TXT/GZ expression files found in directory")
    n_files <- length(files)
    expression_source_desc <- basename(source_path)
    header_mode <- .rda_first(params$header, "auto")
    policy <- .rda_first(params$duplicate_gene_policy, "error")
    sampled <- list()
    sample_ids <- character(0)
    rel_paths <- character(0)
    cat(sprintf("[expression_import] 读取 %d 个逐样本表达文件：%s\n",
                length(files), basename(source_path)), file = stderr())
    try(flush(stderr()), silent = TRUE)
    progress_every <- max(1L, min(10L, as.integer(ceiling(length(files) / 20))))
    for (fi in seq_along(files)) {
      path <- files[[fi]]
      rel <- substring(path, nchar(source_path) + 2L)
      if (fi == 1L || fi %% progress_every == 0L || fi == length(files)) {
        cat(sprintf("[expression_import] 进度 %d/%d: %s\n", fi, length(files), rel),
            file = stderr())
        try(flush(stderr()), silent = TRUE)
      }
      parsed <- tryCatch(
        .rda_import_sample_file(path, params, header_mode),
        error = function(e) e
      )
      if (inherits(parsed, "error")) {
        warnings <- c(warnings, sprintf("skipped %s: %s", rel, conditionMessage(parsed)))
        next
      }
      pattern <- params$sample_id_pattern
      sid <- NA_character_
      if (!is.null(pattern) && nzchar(trimws(as.character(pattern)[1]))) {
        sid <- .rda_extract_by_regex(rel, pattern)
      } else {
        m <- regexpr(
          "TCGA-[A-Za-z0-9]{2}-[A-Za-z0-9]{4}(?:-[A-Za-z0-9]{2,4}){0,2}",
          basename(path), ignore.case = TRUE, perl = TRUE
        )
        if (length(m) && m[1] > 0L) {
          sid <- regmatches(basename(path), m)
        } else {
          sid <- .rda_strip_extensions(basename(path))
        }
      }
      if (is.na(sid) || !nzchar(sid)) {
        warnings <- c(warnings, sprintf("skipped %s: could not derive sample id", rel))
        next
      }
      if (sid %in% sample_ids) {
        stop(sprintf("duplicate sample id '%s' derived from %s", sid, rel))
      }
      sample_ids <- c(sample_ids, sid)
      rel_paths <- c(rel_paths, rel)
      sampled[[length(sampled) + 1L]] <- parsed
    }
    if (!length(sampled)) {
      stop(sprintf("no valid per-sample expression files could be imported; warnings: %s",
                   paste(warnings, collapse = "; ")))
    }
    fill_mode <- .rda_first(params$fill_missing, "zero")
    all_genes <- unique(unlist(lapply(sampled, `[[`, "genes")))
    if (fill_mode == "intersection") {
      common <- Reduce(intersect, lapply(sampled, `[[`, "genes"))
      genes_keep <- all_genes[all_genes %in% common]
      fill_stats$n_genes_dropped_intersection <- length(all_genes) - length(genes_keep)
    } else {
      genes_keep <- all_genes
    }
    mat <- matrix(NA_real_, nrow = length(genes_keep), ncol = length(sampled),
                  dimnames = list(genes_keep, sample_ids))
    for (i in seq_along(sampled)) {
      vals <- sampled[[i]]$values
      hit <- match(genes_keep, names(vals))
      found <- !is.na(hit)
      mat[found, i] <- vals[hit[found]]
    }
    n_missing <- sum(is.na(mat))
    fill_stats$fill_missing <- fill_mode
    fill_stats$n_missing_filled <- as.integer(n_missing)
    if (n_missing > 0L) {
      if (fill_mode == "error") {
        stop(sprintf("%d gene(s) are missing in some per-sample files (fill_missing=error)", n_missing))
      } else if (fill_mode == "intersection") {
        stop("internal error: intersection mode left missing values")
      } else if (fill_mode %in% c("mean", "median")) {
        fn <- if (fill_mode == "mean") mean else stats::median
        for (r in seq_len(nrow(mat))) {
          miss <- is.na(mat[r, ])
          if (!any(miss)) next
          observed <- mat[r, !miss]
          fill_val <- if (length(observed)) fn(observed, na.rm = TRUE) else 0
          if (!is.finite(fill_val)) fill_val <- 0
          mat[r, miss] <- fill_val
        }
        warnings <- c(warnings, sprintf(
          "%d missing per-sample gene value(s) filled with row %s",
          n_missing, fill_mode
        ))
      } else {
        mat[is.na(mat)] <- 0
        warnings <- c(warnings, sprintf(
          "%d missing per-sample gene value(s) filled with 0", n_missing
        ))
      }
    }
    gene_cleaning <- list(
      n_rows_input = length(all_genes), n_rows_output = nrow(mat),
      dropped_missing_ids = 0L, deduped_ids = 0L,
      duplicate_gene_policy = tolower(policy),
      gene_id_type = .rda_gene_id_type(genes_keep)
    )
    sample_metadata_source <- rel_paths
    if (n_files > length(sampled)) {
      warnings <- c(warnings, sprintf(
        "skipped %d non-importable file(s) in directory", n_files - length(sampled)
      ))
    }
  }

  if (identical(gene_cleaning$gene_id_type, "ensembl")) {
    warnings <- c(warnings,
      "gene IDs look like Ensembl IDs; consider gene_id_convert to map to symbols")
  }
  samples <- colnames(mat)
  if (is.null(samples) || !length(samples)) stop("imported matrix has no samples")
  if (is.null(rownames(mat))) rownames(mat) <- paste0("gene_", seq_len(nrow(mat)))
  genes <- rownames(mat)
  expr_stats <- .rda_expression_stats(mat)

  # --- group derivation ----------------------------------------------------
  group_from <- .rda_first(params$group_from, "auto")
  group_sample <- NULL
  group_values <- NULL
  group_source <- "none"
  group_field <- NULL
  tcga <- .rda_tcga_info(samples)
  has_tcga <- any(!is.na(tcga$group))

  if (group_from %in% c("metadata", "auto") && !is.null(metadata_path)) {
    gm <- .rda_group_from_metadata(metadata_path, samples, params, warnings)
    warnings <- gm$warnings
    group_sample <- gm$sample
    group_values <- gm$group
    group_source <- "metadata"
    group_field <- gm$group_field
  } else if (group_from == "metadata") {
    stop("group_from=metadata requires a metadata input file")
  } else if (group_from == "barcode" ||
             (group_from == "auto" && has_tcga &&
              length(unique(tcga$group[!is.na(tcga$group)])) >= 2L)) {
    if (!has_tcga) stop("group_from=barcode but no TCGA sample barcodes were found")
    keep <- !is.na(tcga$group)
    group_sample <- samples[keep]
    group_values <- tcga$group[keep]
    group_source <- "tcga_barcode"
    group_field <- "sample_type_group"
  } else if (source_type == "directory" &&
             group_from %in% c("auto", "filename", "directory")) {
    derived <- .rda_group_candidates_from_names(
      sample_metadata_source, samples, group_from
    )
    if (!is.null(derived$labels) && any(!is.na(derived$labels))) {
      keep <- !is.na(derived$labels)
      group_sample <- samples[keep]
      group_values <- derived$labels[keep]
      group_source <- derived$source
      group_field <- if (derived$source == "directory") "parent_directory" else "filename"
    } else if (group_from %in% c("filename", "directory")) {
      warnings <- c(warnings, "could not derive >=2 groups from filenames/directories; specify group_regex or metadata")
    }
  } else if (group_from %in% c("filename", "directory")) {
    warnings <- c(warnings, "group_from=filename/directory is only meaningful for directory sources")
  }

  # Explicit group_regex works for both matrix and directory sources.
  if (!is.null(params$group_regex) && nzchar(trimws(as.character(params$group_regex)[1]))) {
    labels <- .rda_extract_by_regex(sample_metadata_source, params$group_regex)
    if (any(!is.na(labels) & nzchar(labels))) {
      keep <- !is.na(labels) & nzchar(labels)
      group_sample <- samples[keep]
      group_values <- labels[keep]
      group_source <- "group_regex"
      group_field <- "group_regex"
    } else {
      warnings <- c(warnings, "group_regex did not match any sample/file name")
    }
  }

  if (group_from == "none") {
    group_sample <- NULL
    group_values <- NULL
    group_source <- "none"
  }

  group_present <- !is.null(group_values) && length(group_values) > 0L
  group_counts <- list()
  group_df <- NULL
  if (group_present) {
    # Preserve expression column order for group rows.
    ord <- match(group_sample, samples)
    valid_ord <- !is.na(ord)
    group_sample <- group_sample[valid_ord]
    group_values <- group_values[valid_ord]
    ord <- ord[valid_ord]
    ordering <- order(ord)
    group_sample <- group_sample[ordering]
    group_values <- group_values[ordering]
    if (anyDuplicated(group_sample)) {
      stop("duplicate sample rows after group derivation")
    }
    tab <- table(group_values)
    cnt <- as.integer(tab)
    ord_tab <- order(-cnt, names(tab))
    tab <- tab[ord_tab]
    group_counts <- as.list(stats::setNames(as.integer(tab), names(tab)))
    if (length(tab) < 2L) {
      warnings <- c(warnings, "derived group has fewer than 2 distinct values")
    }
    group_df <- data.frame(sample = group_sample, group = group_values,
                           stringsAsFactors = FALSE)
  } else {
    warnings <- c(warnings, "no group table generated; provide metadata or specify a grouping source")
  }

  # --- write outputs -------------------------------------------------------
  mat_df <- data.frame(gene = genes, stringsAsFactors = FALSE,
                       check.names = FALSE)
  for (j in seq_len(ncol(mat))) mat_df[[samples[j]]] <- mat[, j]
  .rda_write_csv(mat_df, file.path(output_dir, "expression_matrix.csv"))

  if (!is.null(group_df)) {
    .rda_write_csv(group_df, file.path(output_dir, "group_table.csv"))
  }

  sm_df <- data.frame(sample = samples, source = sample_metadata_source,
                      stringsAsFactors = FALSE, check.names = FALSE)
  if (has_tcga) {
    sm_df$patient <- tcga$patient
    sm_df$sample_type_code <- tcga$code
    sm_df$sample_type <- tcga$sample_type
    sm_df$sample_type_group <- tcga$group
  }
  if (!is.null(group_df)) {
    sm_df$group <- group_df$group[match(samples, group_df$sample)]
  }
  .rda_write_csv(sm_df, file.path(output_dir, "sample_metadata.csv"))

  summary_obj <- list(
    source_type = source_type,
    source_file = expression_source_desc,
    n_files = n_files,
    n_features = nrow(mat),
    n_samples = ncol(mat),
    samples = as.list(samples),
    expression = expr_stats,
    gene_cleaning = gene_cleaning,
    dropped_annotation_columns = as.list(drop_annotations),
    fill_missing = fill_stats,
    group = list(
      present = group_present,
      source = group_source,
      field = group_field,
      n_samples = if (group_present) length(group_sample) else 0L,
      n_groups = length(group_counts),
      groups = group_counts
    ),
    warnings = as.list(warnings)
  )
  .rda_write_json(summary_obj, file.path(output_dir, "import_summary.json"))

  for (w in warnings) message(sprintf("[expression_import] warning: %s", w))
  invisible(TRUE)
}
