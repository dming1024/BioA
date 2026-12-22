# msi_score_calculation :: core analysis library
# Entry point: run_msi_score_calculation(inputs, params, output_dir)
# Source scripts: rfiles/msi.R, rfiles/getMSI.R, ipynb_notebook/MSIcalculate.ipynb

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

.rda_is_gzip <- function(path) {
  con <- file(path, "rb")
  on.exit(close(con), add = TRUE)
  magic <- readBin(con, what = "raw", n = 2)
  length(magic) == 2 && magic[1] == as.raw(0x1f) && magic[2] == as.raw(0x8b)
}

.rda_read_lines_auto <- function(path) {
  path <- .rda_resolve(path)
  if (!file.exists(path)) stop(sprintf("file not found: %s", path))
  if (.rda_is_gzip(path)) {
    con <- gzfile(path, "rt")
  } else {
    con <- file(path, "rt")
  }
  on.exit(close(con), add = TRUE)
  readLines(con, warn = FALSE)
}

.rda_read_mutations <- function(path, input_type) {
  path <- .rda_resolve(path)
  lines <- .rda_read_lines_auto(path)
  lines <- lines[nzchar(trimws(lines))]
  if (!length(lines)) stop("突变文件为空。")
  detected <- if (any(grepl("^##fileformat|^#CHROM", lines, ignore.case = TRUE))) "vcf" else "tsv"
  if (identical(input_type, "auto")) input_type <- detected
  if (identical(input_type, "vcf")) {
    body <- lines[!grepl("^#", lines)]
    if (!length(body)) stop("VCF 中没有变异记录。")
    recs <- strsplit(body, "\t", fixed = TRUE)
    getf <- function(r, i) if (length(r) >= i) r[i] else NA_character_
    df <- data.frame(
      chr = vapply(recs, getf, character(1), i = 1),
      pos = vapply(recs, getf, character(1), i = 2),
      ref = vapply(recs, getf, character(1), i = 4),
      alt = vapply(recs, getf, character(1), i = 5),
      stringsAsFactors = FALSE
    )
  } else {
    sep <- if (grepl("\t", lines[1], fixed = TRUE)) "\t"
           else if (grepl(",", lines[1], fixed = TRUE)) ","
           else if (grepl(";", lines[1], fixed = TRUE)) ";"
           else ""
    if (!nzchar(sep)) stop("无法识别 TSV 分隔符。")
    df <- utils::read.table(text = paste(lines, collapse = "\n"), header = TRUE,
                            sep = sep, quote = "\"", comment.char = "",
                            check.names = FALSE, stringsAsFactors = FALSE,
                            fill = TRUE, na.strings = c("NA", "NaN", "null", ""))
    nm <- tolower(names(df))
    pick <- function(cands) {
      idx <- which(nm %in% tolower(cands))
      if (length(idx)) names(df)[idx[1]] else NA_character_
    }
    chr_col <- pick(c("chroM", "chr", "CHROM", "Chromosome", "chrom"))
    pos_col <- pick(c("Start", "start", "POS", "Pos"))
    alt_col <- pick(c("Alt", "ALT", "Alt_Allele", "Tumor_Seq_Allele2", "Allele"))
    ref_col <- pick(c("Ref", "REF", "Reference", "Reference_Allele"))
    if (is.na(chr_col) || is.na(pos_col) || is.na(alt_col)) {
      stop(sprintf("TSV 缺少必需列（chroM/chr、Start/POS、Alt）；可用列: %s",
                   paste(names(df), collapse = ", ")))
    }
    df <- data.frame(
      chr = as.character(df[[chr_col]]),
      pos = as.character(df[[pos_col]]),
      ref = if (!is.na(ref_col)) as.character(df[[ref_col]]) else NA_character_,
      alt = as.character(df[[alt_col]]),
      stringsAsFactors = FALSE
    )
  }
  df$id <- paste0(df$chr, "_", df$pos)
  df <- df[!is.na(df$id) & !is.na(df$alt) & nzchar(df$alt), , drop = FALSE]
  list(df = df, input_type = input_type)
}

run_msi_score_calculation <- function(inputs, params, output_dir) {
  dir.create(output_dir, recursive = TRUE, showWarnings = FALSE)
  input_type <- as.character(params$input_type)[1]
  sample_id <- as.character(params$sample_id)[1]
  warnings <- character(0)

  ref <- .rda_read_table(inputs$reference_markers)
  nm <- tolower(names(ref))
  pick <- function(cands) {
    idx <- which(nm %in% tolower(cands))
    if (length(idx)) names(ref)[idx[1]] else NA_character_
  }
  id_col <- pick(c("ref_id", "id", "marker_id", "locus"))
  sym_col <- pick(c("ref_symbol", "symbol", "gene", "gene_name"))
  seq_col <- pick(c("ref_most", "ref", "sequence", "allele", "motif"))
  if (is.na(id_col) || is.na(seq_col)) {
    stop(sprintf("reference_markers 缺少必需列（ref_id、ref_most）；可用列: %s",
                 paste(names(ref), collapse = ", ")))
  }
  ref_df <- data.frame(
    ref_id = as.character(ref[[id_col]]),
    ref_symbol = if (!is.na(sym_col)) as.character(ref[[sym_col]]) else NA_character_,
    ref_most = as.character(ref[[seq_col]]),
    stringsAsFactors = FALSE
  )
  ref_df <- ref_df[!is.na(ref_df$ref_id) & nzchar(ref_df$ref_id), , drop = FALSE]
  if (!nrow(ref_df)) stop("reference_markers 为空。")
  if (anyDuplicated(ref_df$ref_id)) {
    warnings <- c(warnings, sprintf("reference_markers 有 %d 个重复 ref_id，保留第一条。",
                                    sum(duplicated(ref_df$ref_id))))
    ref_df <- ref_df[!duplicated(ref_df$ref_id), , drop = FALSE]
  }

  mut <- .rda_read_mutations(inputs$mutations, input_type)
  input_type <- mut$input_type
  mut_df <- mut$df
  if (!nrow(mut_df)) stop("没有可用的突变记录。")

  # Merge exactly like msi.R: ref table left-joined with mutation id/Alt
  tsv <- data.frame(id = mut_df$id, Alt = mut_df$alt, stringsAsFactors = FALSE)
  merged <- merge(ref_df, tsv, all.x = TRUE, by.x = "ref_id", by.y = "id")
  # keep order of reference markers (order, not match: a marker can have several rows)
  merged <- merged[order(match(merged$ref_id, ref_df$ref_id)), , drop = FALSE]
  merged$observed <- !is.na(merged$Alt) & as.character(merged$Alt) != ""

  # number of variant rows per marker locus
  n_var_all <- stats::ave(as.integer(merged$observed), merged$ref_id, FUN = sum)
  n_var <- as.integer(n_var_all[match(ref_df$ref_id, merged$ref_id)])
  n_var[is.na(n_var)] <- 0L

  ref_ids_all <- ref_df$ref_id
  merged$n_variants_locus <- n_var_all
  merged$len_diff <- merged$observed & !is.na(merged$ref_most) & !is.na(merged$Alt) &
    nchar(merged$Alt) != nchar(merged$ref_most)

  # score1: marker loci with >1 variant rows
  multi_loci <- unique(merged$ref_id[merged$n_variants_locus > 1])
  # score2: marker loci with exactly 1 variant and length != ref_most
  unique_loci <- ref_ids_all[n_var == 1L]
  len_altered <- unique(merged$ref_id[merged$ref_id %in% unique_loci & merged$len_diff])
  score1 <- length(multi_loci)
  score2 <- length(len_altered)
  msi_score <- score1 + score2

  # per-marker status
  m_rows <- lapply(ref_ids_all, function(rid) {
    d <- merged[merged$ref_id == rid, , drop = FALSE]
    obs <- any(d$observed)
    alts <- unique(d$Alt[d$observed])
    mut_flag <- rid %in% c(multi_loci, len_altered)
    data.frame(
      ref_id = rid,
      ref_symbol = ref_df$ref_symbol[match(rid, ref_df$ref_id)],
      ref_most = ref_df$ref_most[match(rid, ref_df$ref_id)],
      n_variants = n_var[match(rid, ref_ids_all)],
      alt_alleles = if (length(alts)) paste(alts, collapse = ",") else "",
      observed = if (obs) "TRUE" else "FALSE",
      mutated = if (mut_flag) "TRUE" else "FALSE",
      stringsAsFactors = FALSE
    )
  })
  marker_status <- do.call(rbind, m_rows)
  rownames(marker_status) <- NULL
  .rda_write_csv(marker_status, file.path(output_dir, "marker_status.csv"))

  result <- data.frame(
    sample = sample_id,
    msi_score = as.numeric(msi_score),
    n_markers = nrow(ref_df),
    n_observed_markers = sum(n_var > 0),
    n_multivariant_loci = as.numeric(score1),
    n_length_altered_loci = as.numeric(score2),
    input_type = input_type,
    stringsAsFactors = FALSE
  )
  .rda_write_csv(result, file.path(output_dir, "msi_result.csv"))

  summary_obj <- list(
    sample = sample_id,
    input_type = input_type,
    msi_score = as.numeric(msi_score),
    msi_score_fraction = if (nrow(ref_df) > 0) msi_score / nrow(ref_df) else NA_real_,
    n_markers = nrow(ref_df),
    n_observed_markers = sum(n_var > 0),
    n_multivariant_loci = score1,
    n_length_altered_loci = score2,
    n_mutation_records = nrow(mut_df),
    n_mutations_in_panel = sum(mut_df$id %in% ref_ids_all),
    warnings = warnings
  )
  .rda_write_json(summary_obj, file.path(output_dir, "msi_summary.json"))

  # plot
  vals <- c(Observed_markers = sum(n_var > 0), Multivariant_loci = score1,
            Length_altered_loci = score2)
  plot_df <- data.frame(
    category = factor(names(vals), levels = names(vals)),
    count = as.numeric(vals),
    stringsAsFactors = FALSE
  )
  style <- bioa_style_from_params(params)
  p <- ggplot2::ggplot(plot_df, ggplot2::aes(x = category, y = count, fill = category)) +
    ggplot2::geom_col(width = 0.7, show.legend = FALSE) +
    ggplot2::scale_fill_manual(values = bioa_palette_from_params(params, nrow(plot_df))) +
    ggplot2::geom_text(ggplot2::aes(label = count), vjust = -0.4,
                       size = style$label_size + 1) +
    ggplot2::scale_y_continuous(expand = ggplot2::expansion(mult = c(0, 0.12))) +
    ggplot2::labs(x = "", y = "Count",
                  title = sprintf("MSI score = %d (panel n = %d)",
                                  msi_score, nrow(ref_df))) +
    bioa_theme_from_params(params) +
    ggplot2::theme(axis.text.x = ggplot2::element_text(angle = 30, hjust = 1))
  bioa_save_from_params(p, file.path(output_dir, "msi_score_plot.png"), params)

  cat(sprintf("[msi_score_calculation] sample=%s score=%d markers=%d observed=%d\n",
              sample_id, msi_score, nrow(ref_df), sum(n_var > 0)))
  invisible(summary_obj)
}
