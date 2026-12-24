# visualize_de :: core analysis library
#
# Entry point: run_visualize_de(inputs, params, output_dir)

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

run_visualize_de <- function(inputs, params, output_dir) {
  df <- .rda_read_table(inputs$de_result)
  cn <- tolower(colnames(df))
  need <- c("gene", "logfc", "pvalue", "padj")
  if (!all(need %in% cn)) {
    stop(sprintf("de_result must have columns gene, logFC, pvalue, padj; found: %s",
                 paste(colnames(df), collapse = ", ")))
  }
  gene <- as.character(df[[match("gene", cn)]])
  logfc <- suppressWarnings(as.numeric(df[[match("logfc", cn)]]))
  pvalue <- suppressWarnings(as.numeric(df[[match("pvalue", cn)]]))
  padj <- suppressWarnings(as.numeric(df[[match("padj", cn)]]))

  lfc_cut <- as.numeric(params$lfc_cutoff)[1]
  padj_cut <- as.numeric(params$padj_cutoff)[1]
  top_n <- as.integer(params$top_n)[1]
  if (!is.finite(top_n) || top_n < 1L) top_n <- 20L
  plot_type <- tolower(as.character(params$plot_type)[1])
  if (is.na(plot_type) || !nzchar(plot_type)) plot_type <- "bar"
  if (!plot_type %in% c("bar", "volcano")) plot_type <- "bar"
  plot_title <- as.character(params$title)[1]
  if (is.na(plot_title)) plot_title <- ""
  plot_title <- trimws(plot_title)
  style <- bioa_style_from_params(params)

  sig <- !is.na(padj) & padj < padj_cut & !is.na(logfc) & abs(logfc) > lfc_cut
  n_up <- sum(sig & logfc > 0)
  n_down <- sum(sig & logfc < 0)
  direction <- ifelse(sig, ifelse(logfc > 0, "up", "down"), "ns")

  ord <- order(!sig, padj, pvalue, -abs(logfc), na.last = TRUE)
  idx <- ord[seq_len(min(top_n, length(ord)))]

  # Highlighted genes requested by the user are always included, even when
  # they fall outside the top-N selection (visualization only; stats unchanged).
  highlights <- bioa_parse_highlight_genes(params)
  highlight_matched <- intersect(highlights, gene)
  highlight_missing <- setdiff(highlights, gene)
  extra <- integer(0)
  if (length(highlight_matched)) {
    extra <- which(gene %in% highlight_matched & !(seq_along(gene) %in% idx))
  }
  idx <- c(idx, extra)
  idx <- idx[!duplicated(idx)]

  top <- data.frame(
    gene = gene[idx],
    logFC = logfc[idx],
    pvalue = pvalue[idx],
    padj = padj[idx],
    direction = direction[idx],
    highlight = gene[idx] %in% highlight_matched,
    stringsAsFactors = FALSE
  )
  .rda_write_csv(top[, c("gene", "logFC", "pvalue", "padj", "direction")],
                 file.path(output_dir, "top_genes.csv"))

  summary_obj <- list(
    n_genes = nrow(df),
    n_significant = as.integer(n_up + n_down),
    n_up = as.integer(n_up),
    n_down = as.integer(n_down),
    n_plotted = nrow(top),
    lfc_cutoff = lfc_cut,
    padj_cutoff = padj_cut,
    top_gene = if (nrow(top)) top$gene[1] else NA_character_,
    top_genes = as.list(head(top$gene, 10L)),
    logfc_range = if (any(is.finite(logfc))) {
      as.list(range(logfc, na.rm = TRUE))
    } else NULL,
    padj_min = if (any(is.finite(padj))) min(padj, na.rm = TRUE) else NULL,
    highlight_genes_requested = as.list(highlights),
    highlight_genes_matched = as.list(highlight_matched),
    highlight_genes_missing = as.list(highlight_missing),
    top_n = top_n,
    plot_type = plot_type,
    title = plot_title
  )
  .rda_write_json(summary_obj, file.path(output_dir, "viz_summary.json"))

  sem <- bioa_semantic_colors(style$palette)
  if (identical(plot_type, "volcano")) {
    y_raw <- ifelse(is.finite(padj), padj, pvalue)
    y_label <- if (any(is.finite(padj))) "-log10 adjusted p-value" else "-log10 p-value"
    vdf <- data.frame(
      gene = gene,
      logFC = logfc,
      direction = direction,
      neglog = -log10(pmax(y_raw, .Machine$double.xmin)),
      stringsAsFactors = FALSE
    )
    vdf <- vdf[is.finite(vdf$logFC) & is.finite(vdf$neglog), , drop = FALSE]
    if (nrow(vdf)) {
      vdf$direction <- factor(vdf$direction, levels = c("up", "down", "ns"))
      p <- ggplot2::ggplot(vdf,
                           ggplot2::aes(x = logFC, y = neglog, colour = direction)) +
        ggplot2::geom_point(size = 1.6, alpha = 0.8) +
        ggplot2::scale_colour_manual(
          values = c(up = sem[["up"]], down = sem[["down"]], ns = sem[["ns"]]),
          labels = c(up = "Up", down = "Down", ns = "NS"), drop = FALSE) +
        ggplot2::geom_vline(xintercept = c(-lfc_cut, lfc_cut),
                            linetype = 2, colour = "grey40") +
        ggplot2::geom_hline(yintercept = -log10(padj_cut),
                            linetype = 2, colour = "grey40") +
        ggplot2::labs(x = "log2 fold change", y = y_label, colour = "Direction",
                      title = if (nzchar(plot_title)) plot_title else "Volcano plot") +
        bioa_theme_from_params(params)
      label_df <- top[is.finite(top$logFC) &
                        (is.finite(top$padj) | is.finite(top$pvalue)), , drop = FALSE]
      if (nrow(label_df)) {
        label_df$neglog <- -log10(pmax(
          ifelse(is.finite(label_df$padj), label_df$padj, label_df$pvalue),
          .Machine$double.xmin))
        label_df <- label_df[seq_len(min(top_n, nrow(label_df))), , drop = FALSE]
        if (requireNamespace("ggrepel", quietly = TRUE)) {
          p <- p + ggrepel::geom_text_repel(
            data = label_df,
            ggplot2::aes(x = logFC, y = neglog, label = gene),
            inherit.aes = FALSE, size = style$label_size, fontface = "bold",
            show.legend = FALSE, max.overlaps = Inf, min.segment.length = 0)
        } else {
          p <- p + ggplot2::geom_text(
            data = label_df,
            ggplot2::aes(x = logFC, y = neglog, label = gene),
            inherit.aes = FALSE, size = style$label_size, fontface = "bold",
            check_overlap = TRUE)
        }
      }
    } else {
      p <- bioa_empty_plot(if (nzchar(plot_title)) plot_title else "Volcano plot",
                           "No genes with finite logFC/padj to plot", params = params)
    }
  } else {
    plot_df <- top
    plot_df <- plot_df[!is.na(plot_df$logFC), , drop = FALSE]
    if (nrow(plot_df)) {
      plot_df <- plot_df[order(plot_df$logFC), , drop = FALSE]
      plot_df$gene <- factor(plot_df$gene, levels = plot_df$gene)
      plot_df$direction <- factor(plot_df$direction, levels = c("up", "down", "ns"))
      p <- ggplot2::ggplot(plot_df,
                           ggplot2::aes(x = logFC, y = gene, fill = direction)) +
        ggplot2::geom_col(width = 0.7) +
        ggplot2::scale_fill_manual(
          values = c(up = sem[["up"]], down = sem[["down"]], ns = sem[["ns"]]),
          labels = c(up = "Up", down = "Down", ns = "NS"), drop = FALSE) +
        ggplot2::geom_vline(xintercept = c(-lfc_cut, lfc_cut),
                            linetype = 2, colour = "grey40") +
        ggplot2::labs(x = "log2 fold change", y = "", fill = "Direction",
                      title = if (nzchar(plot_title)) plot_title
                              else sprintf("Top %d genes by significance", nrow(plot_df))) +
        bioa_theme_from_params(params) +
        ggplot2::theme(axis.text.y = ggplot2::element_text(
          size = max(7, style$font_size * 0.6)))
      hl <- plot_df[plot_df$highlight %in% TRUE, , drop = FALSE]
      if (nrow(hl)) {
        span <- diff(range(plot_df$logFC, na.rm = TRUE))
        if (!is.finite(span) || span <= 0) span <- 1
        nudge <- span * 0.02
        hl$label_x <- ifelse(hl$logFC >= 0, hl$logFC + nudge, hl$logFC - nudge)
        hl$hjust <- ifelse(hl$logFC >= 0, 0, 1)
        p <- p + ggplot2::geom_text(
          data = hl,
          ggplot2::aes(x = label_x, y = gene, label = gene, hjust = hjust),
          inherit.aes = FALSE, size = style$label_size, fontface = "bold") +
          ggplot2::scale_x_continuous(
            expand = ggplot2::expansion(mult = c(0.08, 0.12)))
      }
    } else {
      p <- bioa_empty_plot(if (nzchar(plot_title)) plot_title else "Top genes by significance",
                           "No genes with finite logFC to plot", params = params)
    }
  }
  bioa_save_from_params(p, file.path(output_dir, "top_genes.png"), params)
  cat(sprintf("[visualize_de] genes=%d significant=%d plotted=%d\n",
              nrow(df), n_up + n_down, nrow(top)))
  invisible(summary_obj)
}
