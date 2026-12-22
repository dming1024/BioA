# sgrna_cut_efficiency :: core analysis library
# Entry point: run_sgrna_cut_efficiency(inputs, params, output_dir)
# Source script: rfiles/sgRNA_on_target_v02.R

.rda_resolve <- function(rel) {
  rel <- as.character(rel)[1]
  is_abs <- grepl("^(/|[A-Za-z]:[\\\\/])", rel)
  p <- if (is_abs) rel else file.path(Sys.getenv("BIOA_WORKSPACE"), rel)
  normalizePath(p, winslash = "/", mustWork = FALSE)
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

.rda_revcomp <- function(s) {
  s <- toupper(gsub("U", "T", s))
  comp <- chartr("ACGTNacgtn", "TGCANtgcan", s)
  paste(rev(strsplit(comp, "", fixed = TRUE)[[1]]), collapse = "")
}

run_sgrna_cut_efficiency <- function(inputs, params, output_dir) {
  dir.create(output_dir, recursive = TRUE, showWarnings = FALSE)
  sgRNA <- toupper(gsub("U", "T", as.character(params$sgRNA)[1]))
  reference <- toupper(gsub("U", "T", as.character(params$reference)[1]))
  band <- as.integer(params$band)[1]
  project_id <- as.character(params$project_id)[1]
  warnings <- character(0)

  if (nchar(sgRNA) < 5) stop("sgRNA 序列过短，至少需要 5 nt（末 3 nt 视为 PAM）。")
  if (nchar(reference) < 2 * band + 5) stop("reference 序列过短，无法提取 cut site span。")
  motif <- substr(sgRNA, 1, nchar(sgRNA) - 3)
  motif_len <- nchar(motif)
  pos <- regexpr(motif, reference, fixed = TRUE)[1]
  if (pos < 0) {
    stop(sprintf("在 reference 中找不到 sgRNA motif（%s）。", motif))
  }
  cut_site <- pos + motif_len - 1L
  if (cut_site - band < 1 || cut_site + band > nchar(reference)) {
    stop("cut site 两侧 band 超出 reference 序列边界，请减小 band。")
  }
  ref_span <- substr(reference, cut_site - band, cut_site + band)
  ref_span_rc <- .rda_revcomp(ref_span)

  fq <- .rda_resolve(inputs$fastq)
  if (!file.exists(fq)) stop(sprintf("file not found: %s", fq))
  con <- if (.rda_is_gzip(fq)) gzfile(fq, "rt") else file(fq, "rt")
  on.exit(close(con), add = TRUE)
  lines <- readLines(con, warn = FALSE)
  n_records <- length(lines) %/% 4L
  if (n_records < 1) stop("FASTQ 文件为空或格式不正确。")
  seq_idx <- seq.int(2L, by = 4L, length.out = n_records)
  seqs <- toupper(gsub("U", "T", lines[seq_idx]))
  seqs <- seqs[!is.na(seqs) & nzchar(seqs)]
  total_reads <- length(seqs)
  if (!total_reads) stop("FASTQ 中没有可解析的序列。")

  is_wt <- grepl(ref_span, seqs, fixed = TRUE) |
    grepl(ref_span_rc, seqs, fixed = TRUE)
  wt_reads <- sum(is_wt)
  modified_reads <- total_reads - wt_reads
  modified_rate <- modified_reads / total_reads

  ce <- data.frame(
    classification = c("WT", "modified"),
    n = c(wt_reads, modified_reads),
    fraction = c(wt_reads, modified_reads) / total_reads,
    stringsAsFactors = FALSE
  )
  .rda_write_csv(ce, file.path(output_dir, "cut_efficiency.csv"))

  summary_obj <- list(
    project_id = project_id,
    total_reads = total_reads,
    wt_reads = wt_reads,
    modified_reads = modified_reads,
    modified_rate = modified_rate,
    sgRNA_motif = motif,
    reference_span = ref_span,
    cut_site = cut_site,
    band = band,
    warnings = warnings
  )
  .rda_write_json(summary_obj, file.path(output_dir, "cut_efficiency_summary.json"))

  style <- bioa_style_from_params(params)
  sem <- bioa_semantic_colors(style$palette)
  plot_df <- data.frame(
    classification = factor(ce$classification, levels = ce$classification),
    n = as.numeric(ce$n),
    fraction = as.numeric(ce$fraction),
    stringsAsFactors = FALSE
  )
  p <- ggplot2::ggplot(plot_df, ggplot2::aes(x = classification, y = n,
                                             fill = classification)) +
    ggplot2::geom_col(width = 0.7, show.legend = FALSE) +
    ggplot2::scale_fill_manual(values = c(WT = sem[["down"]],
                                          modified = sem[["up"]])) +
    ggplot2::geom_text(ggplot2::aes(label = sprintf("%d (%.1f%%)",
                                                    n, 100 * fraction)),
                       vjust = -0.4, size = style$label_size + 1) +
    ggplot2::scale_y_continuous(expand = ggplot2::expansion(mult = c(0, 0.12))) +
    ggplot2::labs(x = "", y = "Reads",
                  title = sprintf("%s: modified rate = %.1f%%",
                                  project_id, 100 * modified_rate)) +
    bioa_theme_from_params(params)
  bioa_save_from_params(p, file.path(output_dir, "cut_efficiency.png"), params)

  cat(sprintf("[sgrna_cut_efficiency] %s total=%d modified=%d rate=%.3f\n",
              project_id, total_reads, modified_reads, modified_rate))
  invisible(summary_obj)
}
