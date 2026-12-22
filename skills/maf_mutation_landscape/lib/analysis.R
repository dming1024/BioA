# maf_mutation_landscape :: core analysis library
# Entry point: run_maf_mutation_landscape(inputs, params, output_dir)
# Source scripts: rfiles/maftools.R, rfiles/heterogeneity.R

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

.rda_find_col <- function(df, cands, label, required = TRUE) {
  nm <- tolower(names(df))
  idx <- which(nm %in% tolower(cands))
  if (length(idx)) return(names(df)[idx[1]])
  if (required) {
    stop(sprintf("MAF 缺少 %s 列；可用列: %s", label, paste(names(df), collapse = ", ")))
  }
  NA_character_
}

run_maf_mutation_landscape <- function(inputs, params, output_dir) {
  dir.create(output_dir, recursive = TRUE, showWarnings = FALSE)
  if (!requireNamespace("ggplot2", quietly = TRUE)) stop("缺少 R 包 ggplot2。")
  top_n <- as.integer(params$top_n_genes)[1]
  max_samples <- as.integer(params$max_samples_plot)[1]
  min_samples <- as.integer(params$min_samples)[1]
  warnings <- character(0)

  maf <- .rda_read_table(inputs$maf)
  if (!nrow(maf)) stop("MAF 表为空。")
  gene_col <- .rda_find_col(maf, c("Hugo_Symbol", "gene", "Gene", "SYMBOL",
                                   "Gene.refGene"), "基因列(Hugo_Symbol)")
  sample_col <- .rda_find_col(maf, c("Tumor_Sample_Barcode", "sample", "Sample",
                                     "Tumor_Sample", "sample_id"), "样本列(Tumor_Sample_Barcode)")
  class_col <- .rda_find_col(maf, c("Variant_Classification", "variant_classification",
                                    "class", "type", "Effect"), "变异分类列(Variant_Classification)")
  ref_col <- .rda_find_col(maf, c("Reference_Allele", "ref", "REF", "Reference"),
                           "参考等位基因列(Reference_Allele)", required = FALSE)
  alt_col <- .rda_find_col(maf, c("Tumor_Seq_Allele2", "alt", "ALT", "Tumor_Seq_Allele1",
                                  "Allele"), "替代等位基因列", required = FALSE)

  df <- data.frame(
    gene = as.character(maf[[gene_col]]),
    sample = as.character(maf[[sample_col]]),
    class = as.character(maf[[class_col]]),
    ref = if (!is.na(ref_col)) as.character(maf[[ref_col]]) else NA_character_,
    alt = if (!is.na(alt_col)) as.character(maf[[alt_col]]) else NA_character_,
    stringsAsFactors = FALSE
  )
  bad <- is.na(df$gene) | !nzchar(trimws(df$gene)) |
    is.na(df$sample) | !nzchar(trimws(df$sample))
  if (any(bad)) {
    warnings <- c(warnings, sprintf("剔除 %d 行缺少基因或样本名的记录。", sum(bad)))
    df <- df[!bad, , drop = FALSE]
  }
  if (!nrow(df)) stop("MAF 表没有有效突变记录。")
  df$class[is.na(df$class) | !nzchar(trimws(df$class))] <- "Other"

  n_samples <- length(unique(df$sample))
  n_genes <- length(unique(df$gene))

  # ---- sample summary ----
  sample_summary <- do.call(rbind, lapply(split(df, df$sample), function(d) {
    data.frame(sample = d$sample[1], n_mutations = nrow(d),
               n_genes = length(unique(d$gene)), stringsAsFactors = FALSE)
  }))
  sample_summary <- sample_summary[order(-sample_summary$n_mutations), , drop = FALSE]
  rownames(sample_summary) <- NULL
  .rda_write_csv(sample_summary, file.path(output_dir, "sample_summary.csv"))

  # ---- gene summary ----
  gene_summary <- do.call(rbind, lapply(split(df, df$gene), function(d) {
    data.frame(gene = d$gene[1],
               n_mutated_samples = length(unique(d$sample)),
               n_mutations = nrow(d),
               frequency = length(unique(d$sample)) / n_samples,
               stringsAsFactors = FALSE)
  }))
  gene_summary <- gene_summary[gene_summary$n_mutated_samples >= min_samples, , drop = FALSE]
  gene_summary <- gene_summary[order(-gene_summary$n_mutated_samples, -gene_summary$n_mutations), , drop = FALSE]
  rownames(gene_summary) <- NULL
  .rda_write_csv(gene_summary, file.path(output_dir, "gene_summary.csv"))

  # ---- Ti/Tv ----
  ref <- toupper(trimws(df$ref))
  alt <- toupper(trimws(df$alt))
  is_snp <- nchar(ref) == 1 & nchar(alt) == 1 &
    ref %in% c("A", "C", "G", "T") & alt %in% c("A", "C", "G", "T") &
    ref != alt
  trans_pairs <- (ref == "A" & alt == "G") | (ref == "G" & alt == "A") |
    (ref == "C" & alt == "T") | (ref == "T" & alt == "C")
  n_transition <- sum(is_snp & trans_pairs, na.rm = TRUE)
  n_transversion <- sum(is_snp & !trans_pairs, na.rm = TRUE)
  titv_df <- data.frame(
    class = c("Transition", "Transversion"),
    n = c(n_transition, n_transversion),
    stringsAsFactors = FALSE
  )
  .rda_write_csv(titv_df, file.path(output_dir, "titv_summary.csv"))
  titv_ratio <- if (n_transversion > 0) n_transition / n_transversion else NA_real_

  # ---- summary ----
  top_gene <- if (nrow(gene_summary)) gene_summary$gene[1] else NA_character_
  summary_obj <- list(
    n_mutations = nrow(df),
    n_samples = n_samples,
    n_genes = n_genes,
    top_gene = top_gene,
    top_genes = head(gene_summary$gene, 10),
    n_snp_for_titv = sum(is_snp, na.rm = TRUE),
    n_transitions = n_transition,
    n_transversions = n_transversion,
    titv_ratio = titv_ratio,
    warnings = warnings
  )
  .rda_write_json(summary_obj, file.path(output_dir, "mutation_summary.json"))

  # ---- top genes barplot ----
  style <- bioa_style_from_params(params)
  pal <- bioa_palette_from_params(params)
  top_genes <- head(gene_summary, max(1L, top_n))
  top_genes$gene <- factor(top_genes$gene, levels = rev(top_genes$gene))
  p_bar <- ggplot2::ggplot(top_genes, ggplot2::aes(x = n_mutated_samples, y = gene)) +
    ggplot2::geom_col(fill = pal[1], width = 0.7) +
    ggplot2::geom_text(ggplot2::aes(label = sprintf("%d (%.1f%%)", n_mutated_samples,
                                                    100 * frequency)),
                       hjust = -0.1, size = style$label_size) +
    ggplot2::scale_x_continuous(expand = ggplot2::expansion(mult = c(0, 0.25))) +
    ggplot2::labs(x = "Mutated samples", y = "",
                  title = "Top mutated genes") +
    bioa_theme_from_params(params) +
    ggplot2::theme(axis.text.y = ggplot2::element_text(size = 9))
  bioa_save_from_params(p_bar, file.path(output_dir, "top_genes.png"), params)

  # ---- oncoplot ----
  plot_genes <- head(gene_summary$gene, max(1L, top_n))
  plot_samples <- head(sample_summary$sample, max(1L, max_samples))
  sub <- df[df$gene %in% plot_genes & df$sample %in% plot_samples, , drop = FALSE]
  if (nrow(sub)) {
    class_map <- c(
      "Nonsense_Mutation" = "Nonsense", "Frame_Shift_Del" = "Frame_Shift",
      "Frame_Shift_Ins" = "Frame_Shift", "Splice_Site" = "Splice",
      "Translation_Start_Site" = "Start", "Missense_Mutation" = "Missense",
      "In_Frame_Del" = "In_Frame", "In_Frame_Ins" = "In_Frame",
      "Silent" = "Silent", "Nonstop_Mutation" = "Nonstop",
      "Targeted_Region" = "Other", "Intron" = "Other", "RNA" = "Other"
    )
    cls_src <- gsub("[^A-Za-z0-9_]+", "_", sub$class)
    sub$class_short <- class_map[cls_src]
    sub$class_short[is.na(sub$class_short)] <- "Other"
    priority <- c("Nonsense" = 7, "Frame_Shift" = 6, "Splice" = 5,
                  "Start" = 4, "Missense" = 3, "In_Frame" = 2,
                  "Nonstop" = 2, "Other" = 1, "Silent" = 0)
    sub$prio <- priority[sub$class_short]
    sub$prio[is.na(sub$prio)] <- 1
    # pick highest-priority class per sample-gene
    key <- paste(sub$sample, sub$gene, sep = "||")
    sub <- sub[order(key, -sub$prio), , drop = FALSE]
    sub <- sub[!duplicated(paste(sub$sample, sub$gene, sep = "||")), , drop = FALSE]
    sub$gene <- factor(sub$gene, levels = rev(plot_genes))
    sub$sample <- factor(sub$sample, levels = plot_samples)
    sub$class_short <- factor(sub$class_short, levels = names(priority))
    cls_levels <- levels(sub$class_short)
    pal_cls <- stats::setNames(bioa_palette_from_params(params, length(cls_levels)),
                               cls_levels)
    p_onco <- ggplot2::ggplot(sub, ggplot2::aes(x = sample, y = gene, fill = class_short)) +
      ggplot2::geom_tile(color = "white", linewidth = 0.25) +
      ggplot2::scale_fill_manual(values = pal_cls, drop = FALSE, na.value = "#BDBDBD") +
      ggplot2::labs(x = "Samples", y = "", fill = "Variant",
                    title = "Oncoplot (top mutated genes)") +
      bioa_theme_from_params(params) +
      ggplot2::theme(axis.text.x = ggplot2::element_blank(),
                     axis.ticks.x = ggplot2::element_blank(),
                     axis.text.y = ggplot2::element_text(size = 9),
                     legend.position = "right")
    bioa_save_from_params(p_onco, file.path(output_dir, "oncoplot.png"), params)
  } else {
    bioa_save_from_params(bioa_empty_plot("Oncoplot", "No mutations to plot",
                                          params = params),
              file.path(output_dir, "oncoplot.png"), params)
  }

  cat(sprintf("[maf_mutation_landscape] mutations=%d samples=%d genes=%d titv=%s\n",
              nrow(df), n_samples, n_genes,
              ifelse(is.na(titv_ratio), "NA", sprintf("%.2f", titv_ratio))))
  invisible(summary_obj)
}
