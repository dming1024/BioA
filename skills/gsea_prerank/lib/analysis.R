# gsea_prerank :: core analysis library
#
# Entry point: run_gsea_prerank(inputs, params, output_dir)
# Pre-ranked gene set enrichment analysis (fgsea) over a DE result table.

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


.rda_go_gene_sets <- function(background, ontology, min_size, max_size) {
  if (!requireNamespace("org.Hs.eg.db", quietly = TRUE) ||
      !requireNamespace("GO.db", quietly = TRUE) ||
      !requireNamespace("AnnotationDbi", quietly = TRUE)) {
    return(NULL)
  }
  ontology <- toupper(as.character(ontology)[1])
  if (!ontology %in% c("BP", "CC", "MF")) return(NULL)
  bg <- unique(as.character(background))
  bg <- bg[!is.na(bg) & nzchar(bg)]
  if (!length(bg)) return(NULL)
  m <- NULL
  key_col <- NULL
  for (kt in c("SYMBOL", "ENSEMBL", "ENTREZID", "ALIAS")) {
    valid <- tryCatch(
      intersect(bg, AnnotationDbi::keys(org.Hs.eg.db::org.Hs.eg.db, keytype = kt)),
      error = function(e) character(0)
    )
    if (!length(valid)) next
    cand <- tryCatch(suppressMessages(suppressWarnings(
      AnnotationDbi::select(
        org.Hs.eg.db::org.Hs.eg.db,
        keys = valid,
        columns = c("GO", "ONTOLOGY"),
        keytype = kt
      )
    )), error = function(e) NULL)
    if (!is.null(cand) && nrow(cand) &&
        all(c(kt, "GO", "ONTOLOGY") %in% colnames(cand))) {
      m <- cand
      key_col <- kt
      break
    }
  }
  if (is.null(m) || is.null(key_col)) return(NULL)
  m <- m[!is.na(m$GO) & !is.na(m$ONTOLOGY) & m$ONTOLOGY == ontology,
         c(key_col, "GO"), drop = FALSE]
  if (!nrow(m)) return(NULL)
  colnames(m) <- c("GENE", "GO")
  sets <- split(as.character(m$GENE), as.character(m$GO))
  sets <- lapply(sets, unique)
  keep <- vapply(sets, function(g) {
    n <- length(g)
    n >= min_size && n <= max_size
  }, logical(1))
  sets <- sets[keep]
  if (!length(sets)) return(NULL)
  ids <- names(sets)
  terms <- tryCatch(suppressMessages(suppressWarnings(
    AnnotationDbi::select(GO.db::GO.db, keys = ids, columns = "TERM", keytype = "GOID")
  )), error = function(e) NULL)
  term_map <- character(0)
  if (!is.null(terms) && nrow(terms) && all(c("GOID", "TERM") %in% colnames(terms))) {
    term_map <- stats::setNames(as.character(terms$TERM), as.character(terms$GOID))
  }
  labels <- vapply(ids, function(id) {
    term <- term_map[[id]]
    if (is.null(term) || is.na(term) || !nzchar(term)) id else paste0(id, " ", term)
  }, character(1))
  names(sets) <- make.unique(labels)
  sets
}

.rda_read_gmt <- function(path) {
  lines <- readLines(path, warn = FALSE)
  lines <- lines[nzchar(trimws(lines))]
  sets <- list()
  for (line in lines) {
    parts <- strsplit(line, "\t", fixed = TRUE)[[1]]
    if (length(parts) < 3L) next
    name <- trimws(parts[1])
    genes <- trimws(parts[3:length(parts)])
    genes <- unique(genes[nzchar(genes)])
    if (nzchar(name) && length(genes)) sets[[name]] <- genes
  }
  sets
}

run_gsea_prerank <- function(inputs, params, output_dir) {
  df <- .rda_read_table(inputs$de_result)
  cn <- tolower(colnames(df))
  if (!all(c("gene", "logfc") %in% cn)) {
    stop(sprintf("de_result must have columns gene, logFC; found: %s",
                 paste(colnames(df), collapse = ", ")))
  }
  gene <- as.character(df[[match("gene", cn)]])
  logfc <- suppressWarnings(as.numeric(df[[match("logfc", cn)]]))

  metric <- tolower(as.character(params$ranking_metric)[1])
  if (!metric %in% c("signed_logp", "logfc")) {
    stop("ranking_metric must be signed_logp or logfc")
  }
  if (metric == "signed_logp") {
    pidx <- if ("pvalue" %in% cn) match("pvalue", cn)
            else if ("padj" %in% cn) match("padj", cn)
            else NA_integer_
    if (is.na(pidx)) {
      stop("de_result needs pvalue or padj for signed_logp ranking")
    }
    p <- suppressWarnings(as.numeric(df[[pidx]]))
    p[!is.finite(p) | p <= 0] <- .Machine$double.xmin
    p[p > 1] <- 1
    score <- sign(logfc) * -log10(p)
  } else {
    score <- logfc
  }

  keep <- !is.na(gene) & nzchar(gene) & is.finite(logfc) & is.finite(score)
  gene <- gene[keep]
  score <- score[keep]
  if (length(gene) < 2L) stop("fewer than 2 genes with valid ranking scores")

  # Deduplicate gene ids deterministically: keep the largest |score|.
  ord <- order(-abs(score), gene)
  gene <- gene[ord]
  score <- score[ord]
  uniq <- !duplicated(gene)
  gene <- gene[uniq]
  score <- score[uniq]
  stats_vec <- stats::setNames(score, gene)
  stats_vec <- stats_vec[!is.na(stats_vec) & is.finite(stats_vec)]
  if (length(stats_vec) < 2L) stop("fewer than 2 unique genes with valid scores")

  min_size <- as.integer(params$min_gene_set_size)[1]
  max_size <- as.integer(params$max_gene_set_size)[1]
  padj_cut <- as.numeric(params$padj_cutoff)[1]

  collection <- tolower(as.character(params$gene_set_collection)[1])
  if (is.na(collection) || !nzchar(collection)) collection <- "auto"
  demo_path <- file.path(Sys.getenv("BIOA_SKILL_DIR"), "resources", "demo_pathways.gmt")
  if (!is.null(inputs$gene_sets) && nzchar(as.character(inputs$gene_sets)[1])) {
    gmt_path <- .rda_resolve(inputs$gene_sets)
    source_label <- basename(gmt_path)
    if (!file.exists(gmt_path)) stop(sprintf("gene set GMT not found: %s", gmt_path))
    gene_sets <- .rda_read_gmt(gmt_path)
  } else if (collection %in% c("go_bp", "go_cc", "go_mf")) {
    ontology <- toupper(sub("go_", "", collection))
    gene_sets <- .rda_go_gene_sets(names(stats_vec), ontology, min_size, max_size)
    source_label <- paste0("bundled_", collection, "_gene_sets")
    if (is.null(gene_sets) || !length(gene_sets)) {
      stop(sprintf("cannot build offline GO %s gene sets (need org.Hs.eg.db, GO.db, AnnotationDbi)", ontology))
    }
  } else if (collection == "demo") {
    if (!file.exists(demo_path)) stop(sprintf("gene set GMT not found: %s", demo_path))
    gene_sets <- .rda_read_gmt(demo_path)
    source_label <- "bundled_demo_gene_sets"
  } else {
    if (!file.exists(demo_path)) stop(sprintf("gene set GMT not found: %s", demo_path))
    gene_sets <- .rda_read_gmt(demo_path)
    source_label <- "bundled_demo_gene_sets"
    demo_genes <- unique(unlist(gene_sets, use.names = FALSE))
    if (length(intersect(demo_genes, names(stats_vec))) < 2L) {
      go_sets <- .rda_go_gene_sets(names(stats_vec), "BP", min_size, max_size)
      if (!is.null(go_sets) && length(go_sets)) {
        gene_sets <- go_sets
        source_label <- "bundled_go_bp_gene_sets"
      }
    }
  }
  if (!length(gene_sets)) stop("gene set file contained no valid GMT entries")

  sets_filtered <- lapply(gene_sets, function(g) intersect(unique(g), names(stats_vec)))
  sets_filtered <- sets_filtered[vapply(sets_filtered, length, integer(1)) > 0L]

  empty_out <- data.frame(
    pathway = character(0), size = numeric(0), ES = numeric(0),
    NES = numeric(0), pvalue = numeric(0), padj = numeric(0),
    leading_edge = character(0), stringsAsFactors = FALSE
  )

  if (!length(sets_filtered)) {
    out <- empty_out
  } else {
    res <- tryCatch({
      set.seed(42)
      suppressWarnings(
        fgsea::fgsea(
          pathways = sets_filtered,
          stats = stats_vec,
          minSize = min_size,
          maxSize = max_size,
          nPermSimple = 1000L,
          nproc = 1L
        )
      )
    }, error = function(e) {
      stop(sprintf("fgsea failed: %s", conditionMessage(e)))
    })

    if (nrow(res) == 0L) {
      out <- empty_out
    } else {
      leading <- vapply(
        res$leadingEdge,
        function(x) paste(as.character(x), collapse = "/"),
        character(1)
      )
      out <- data.frame(
        pathway = as.character(res$pathway),
        size = as.numeric(res$size),
        ES = as.numeric(res$ES),
        NES = as.numeric(res$NES),
        pvalue = as.numeric(res$pval),
        padj = as.numeric(res$padj),
        leading_edge = leading,
        stringsAsFactors = FALSE
      )
      out <- out[order(out$padj, out$pvalue, -abs(out$NES), out$pathway), , drop = FALSE]
      rownames(out) <- NULL
    }
  }

  .rda_write_csv(out, file.path(output_dir, "gsea_result.csv"))
  n_sig <- sum(!is.na(out$padj) & out$padj < padj_cut)
  top_pathway <- if (nrow(out)) out$pathway[1] else NA_character_
  summary_obj <- list(
    ranking_metric = metric,
    n_genes = length(stats_vec),
    n_gene_sets = length(gene_sets),
    n_pathways_tested = nrow(out),
    n_significant_pathways = as.integer(n_sig),
    top_pathway = top_pathway,
    padj_cutoff = padj_cut,
    min_gene_set_size = min_size,
    max_gene_set_size = max_size,
    gene_set_source = source_label
  )
  .rda_write_json(summary_obj, file.path(output_dir, "gsea_summary.json"))

  if (nrow(out)) {
    top <- utils::head(out, 10L)
    vals <- top$NES
    if (all(is.na(vals))) vals <- rep(0, length(vals))
    sig_flag <- !is.na(top$padj) & top$padj < padj_cut
    plot_df <- data.frame(
      pathway = top$pathway,
      NES = vals,
      group = ifelse(sig_flag,
                     ifelse(vals >= 0, "Up (significant)", "Down (significant)"),
                     "Not significant"),
      stringsAsFactors = FALSE
    )
    plot_df <- plot_df[order(plot_df$NES), , drop = FALSE]
    plot_df$pathway <- factor(plot_df$pathway, levels = unique(plot_df$pathway))
    style <- bioa_style_from_params(params)
    sem <- bioa_semantic_colors(style$palette)
    p <- ggplot2::ggplot(plot_df,
                         ggplot2::aes(x = NES, y = pathway, fill = group)) +
      ggplot2::geom_col(width = 0.7) +
      ggplot2::scale_fill_manual(
        values = c(`Up (significant)` = sem[["up"]],
                   `Down (significant)` = sem[["down"]],
                   `Not significant` = sem[["ns"]]),
        drop = FALSE) +
      ggplot2::geom_vline(xintercept = 0, linetype = 2, colour = "grey40") +
      ggplot2::labs(x = "Normalized enrichment score (NES)", y = "",
                    fill = NULL,
                    title = sprintf("Pre-ranked GSEA (%s, %d genes)", metric,
                                    length(stats_vec))) +
      bioa_theme_from_params(params) +
      ggplot2::theme(axis.text.y = ggplot2::element_text(size = 9))
  } else {
    p <- bioa_empty_plot("No gene sets tested",
                         "No gene sets passed size/overlap filters",
                         params = params)
  }
  bioa_save_from_params(p, file.path(output_dir, "gsea_plot.png"), params)
  cat(sprintf("[gsea_prerank] genes=%d sets_tested=%d significant=%d\n",
              length(stats_vec), nrow(out), n_sig))
  invisible(summary_obj)
}
