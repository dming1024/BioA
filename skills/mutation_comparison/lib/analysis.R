# mutation_comparison :: core analysis library
# Entry point: run_mutation_comparison(inputs, params, output_dir)
# Source script: rfiles/01_run_mutation_comparison.R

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

.rda_find_col <- function(df, candidates, label, required = TRUE) {
  hit <- candidates[candidates %in% names(df)]
  if (length(hit)) return(hit[1])
  if (required) {
    stop(sprintf("输入表缺少 %s 列；可用列: %s", label, paste(names(df), collapse = ", ")))
  }
  NA_character_
}

.rda_standardize_mut <- function(df) {
  chr <- .rda_find_col(df, c("chroM", "chr", "CHROM", "Chromosome", "chrom"), "染色体(chroM)")
  start <- .rda_find_col(df, c("Start", "start", "POS", "Pos"), "起始位置(Start)")
  end <- .rda_find_col(df, c("End", "end"), "终止位置(End)")
  gene <- .rda_find_col(df, c("Gene", "gene", "SYMBOL", "Hugo_Symbol"), "基因(Gene)")
  loc <- .rda_find_col(df, c("GeneLocation", "Function", "Variant_Class",
                             "Effect", "ExonicFunc.refGene"), "变异类型(GeneLocation)")
  af <- .rda_find_col(df, c("AF", "AF_Tumor", "VAF", "af", "Allele_Frequency"), "AF")
  dp <- .rda_find_col(df, c("DP", "Depth", "depth", "total_depth"), "DP")
  exon <- .rda_find_col(df, c("Exon", "exon"), "Exon", required = FALSE)
  dbsnp <- .rda_find_col(df, c("dbSNP", "dbsnp", "rsID"), "dbSNP", required = FALSE)
  g1000 <- .rda_find_col(df, c("1000G", "X1000G", "gnomAD", "gnomAD_AF"), "1000G", required = FALSE)

  out <- data.frame(
    chr = as.character(df[[chr]]),
    start = suppressWarnings(as.numeric(df[[start]])),
    end = suppressWarnings(as.numeric(df[[end]])),
    gene = as.character(df[[gene]]),
    gene_location = as.character(df[[loc]]),
    AF = suppressWarnings(as.numeric(df[[af]])),
    DP = suppressWarnings(as.numeric(df[[dp]])),
    exon = if (!is.na(exon)) as.character(df[[exon]]) else NA_character_,
    dbSNP = if (!is.na(dbsnp)) as.character(df[[dbsnp]]) else NA_character_,
    g1000 = if (!is.na(g1000)) as.character(df[[g1000]]) else NA_character_,
    stringsAsFactors = FALSE
  )
  out$id <- paste(out$chr, out$start, out$end, sep = "_")
  out
}

run_mutation_comparison <- function(inputs, params, output_dir) {
  dir.create(output_dir, recursive = TRUE, showWarnings = FALSE)
  dp_cutoff <- as.numeric(params$dp_cutoff)[1]
  delta_af_cutoff <- as.numeric(params$delta_af_cutoff)[1]
  af_high_cutoff <- as.numeric(params$af_high_cutoff)[1]
  gene_str <- as.character(params$resistance_genes)[1]
  resistance_genes <- unique(trimws(strsplit(gene_str, ",", fixed = TRUE)[[1]]))
  resistance_genes <- resistance_genes[nzchar(resistance_genes)]
  warnings <- character(0)

  par_df <- .rda_standardize_mut(.rda_read_table(inputs$parental_tsv))
  res_df <- .rda_standardize_mut(.rda_read_table(inputs$resistance_tsv))

  if (sum(is.na(par_df$DP)) > 0) warnings <- c(warnings, "parental 中存在无法解析的 DP，已剔除。")
  if (sum(is.na(res_df$DP)) > 0) warnings <- c(warnings, "resistance 中存在无法解析的 DP，已剔除。")
  par_f <- par_df[!is.na(par_df$DP) & par_df$DP > dp_cutoff, , drop = FALSE]
  res_f <- res_df[!is.na(res_df$DP) & res_df$DP > dp_cutoff, , drop = FALSE]

  geneLocation_types <- c(
    "missense_variant", "inframe_deletion", "frameshift_variant",
    "inframe_insertion", "splice_donor_variant", "splice_acceptor_variant",
    "stop_gained"
  )
  # also accept common ANNOVAR / VEP aliases
  loc_norm <- function(x) {
    x <- as.character(x)
    x <- gsub("Missense_Mutation", "missense_variant", x)
    x <- gsub("Frame_Shift_Del|Frame_Shift_Ins", "frameshift_variant", x)
    x <- gsub("In_Frame_Del|In_Frame_Ins", "inframe_deletion", x)
    x <- gsub("Nonsense_Mutation", "stop_gained", x)
    x <- gsub("Splice_Site", "splice_donor_variant", x)
    x
  }
  par_f$gene_location <- loc_norm(par_f$gene_location)
  res_f$gene_location <- loc_norm(res_f$gene_location)
  if (nrow(res_f)) {
    keep <- res_f$gene_location %in% geneLocation_types
    if (sum(!keep) > 0) warnings <- c(warnings, sprintf("resistance 中 %d 条非编码/非剪接变异未纳入候选。", sum(!keep)))
  }

  # ---- resistance-specific ----
  spec <- res_f[!(res_f$id %in% par_f$id), , drop = FALSE]
  spec <- spec[spec$gene_location %in% geneLocation_types, , drop = FALSE]
  if (nrow(spec)) {
    spec$score <- 5 +
      ifelse(spec$gene_location %in% c("frameshift_variant", "stop_gained",
                                       "splice_acceptor_variant", "splice_donor_variant"), 5, 0) +
      ifelse(spec$gene_location == "missense_variant", 3, 0) +
      ifelse(!is.na(spec$AF) & spec$AF > af_high_cutoff, 3, 0) +
      ifelse(spec$gene %in% resistance_genes, 5, 0)
    spec <- spec[order(-spec$score, -spec$AF), , drop = FALSE]
    spec_out <- data.frame(
      id = spec$id, gene = spec$gene, exon = spec$exon,
      gene_location = spec$gene_location, AF = spec$AF, DP = spec$DP,
      score = spec$score,
      stringsAsFactors = FALSE
    )
  } else {
    spec_out <- data.frame(id = character(0), gene = character(0), exon = character(0),
                           gene_location = character(0), AF = numeric(0),
                           DP = numeric(0), score = numeric(0), stringsAsFactors = FALSE)
    warnings <- c(warnings, "未找到耐药特异候选突变。")
  }
  .rda_write_csv(spec_out, file.path(output_dir, "resistance_specific.csv"))

  # ---- shared loci with increased AF in resistance ----
  keep_cols <- c("id", "gene", "gene_location", "exon", "dbSNP", "g1000", "AF", "DP")
  m1 <- res_f[, keep_cols, drop = FALSE]
  m2 <- par_f[, keep_cols, drop = FALSE]
  names(m1)[names(m1) != "id"] <- paste0(names(m1)[names(m1) != "id"], "_R")
  names(m2)[names(m2) != "id"] <- paste0(names(m2)[names(m2) != "id"], "_S")
  if (nrow(m1) && nrow(m2)) {
    shared <- merge(m1, m2, by = "id", all = FALSE)
    shared$delta_AF <- shared$AF_R - shared$AF_S
    shared <- shared[shared$gene_location_R %in% geneLocation_types &
                       !is.na(shared$delta_AF) & shared$delta_AF > delta_af_cutoff, , drop = FALSE]
    shared <- shared[order(-shared$delta_AF), , drop = FALSE]
  } else {
    shared <- data.frame(id = character(0), gene_R = character(0),
                         gene_location_R = character(0), exon_R = character(0),
                         dbSNP_R = character(0), g1000_R = character(0),
                         AF_R = numeric(0), DP_R = numeric(0),
                         gene_S = character(0), gene_location_S = character(0),
                         exon_S = character(0), dbSNP_S = character(0),
                         g1000_S = character(0), AF_S = numeric(0),
                         DP_S = numeric(0), delta_AF = numeric(0),
                         stringsAsFactors = FALSE)
  }
  if (nrow(shared)) {
    shared_out <- data.frame(
      id = shared$id, gene = shared$gene_R,
      gene_location = shared$gene_location_R, exon = shared$exon_R,
      dbSNP = shared$dbSNP_R, g1000 = shared$g1000_R,
      AF_R = shared$AF_R, DP_R = shared$DP_R,
      AF_S = shared$AF_S, DP_S = shared$DP_S,
      delta_AF = shared$delta_AF,
      stringsAsFactors = FALSE
    )
  } else {
    shared_out <- data.frame(id = character(0), gene = character(0),
                             gene_location = character(0), exon = character(0),
                             dbSNP = character(0), g1000 = character(0),
                             AF_R = numeric(0), DP_R = numeric(0),
                             AF_S = numeric(0), DP_S = numeric(0),
                             delta_AF = numeric(0), stringsAsFactors = FALSE)
  }
  .rda_write_csv(shared_out, file.path(output_dir, "resistance_AF_increased.csv"))

  # ---- summary ----
  summary_obj <- list(
    n_parental_mutations = nrow(par_df),
    n_resistance_mutations = nrow(res_df),
    n_parental_passing_dp = nrow(par_f),
    n_resistance_passing_dp = nrow(res_f),
    n_resistance_specific = nrow(spec_out),
    n_af_increased = nrow(shared_out),
    dp_cutoff = dp_cutoff,
    delta_af_cutoff = delta_af_cutoff,
    af_high_cutoff = af_high_cutoff,
    top_resistance_genes = head(unique(spec_out$gene), 10),
    warnings = warnings
  )
  .rda_write_json(summary_obj, file.path(output_dir, "mutation_comparison_summary.json"))

  # ---- top candidates plot ----
  if (!nrow(spec_out)) {
    p <- bioa_empty_plot("Resistance-specific candidates",
                         "No resistance-specific candidates", params = params)
  } else {
    top <- head(spec_out, 20)
    top <- top[order(top$score), , drop = FALSE]
    top$label <- paste0(top$gene, " (", top$gene_location, ")")
    top$label <- factor(top$label, levels = unique(top$label))
    p <- ggplot2::ggplot(top, ggplot2::aes(x = score, y = label)) +
      ggplot2::geom_col(fill = bioa_palette_from_params(params, 1)[1], width = 0.7) +
      ggplot2::geom_text(ggplot2::aes(label = score), hjust = -0.1,
                         size = bioa_style_from_params(params)$label_size) +
      ggplot2::scale_x_continuous(expand = ggplot2::expansion(mult = c(0, 0.15))) +
      ggplot2::labs(x = "Priority score", y = "",
                    title = "Top resistance-specific mutation candidates") +
      bioa_theme_from_params(params) +
      ggplot2::theme(axis.text.y = ggplot2::element_text(size = 8))
  }
  bioa_save_from_params(p, file.path(output_dir, "top_candidates.png"), params)

  cat(sprintf("[mutation_comparison] specific=%d af_increased=%d\n",
              nrow(spec_out), nrow(shared_out)))
  invisible(summary_obj)
}
