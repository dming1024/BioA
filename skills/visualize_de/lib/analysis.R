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

  sig <- !is.na(padj) & padj < padj_cut & !is.na(logfc) & abs(logfc) > lfc_cut
  n_up <- sum(sig & logfc > 0)
  n_down <- sum(sig & logfc < 0)
  direction <- ifelse(sig, ifelse(logfc > 0, "up", "down"), "ns")

  ord <- order(!sig, padj, pvalue, -abs(logfc), na.last = TRUE)
  idx <- ord[seq_len(min(top_n, length(ord)))]
  top <- data.frame(
    gene = gene[idx],
    logFC = logfc[idx],
    pvalue = pvalue[idx],
    padj = padj[idx],
    direction = direction[idx],
    stringsAsFactors = FALSE
  )
  .rda_write_csv(top, file.path(output_dir, "top_genes.csv"))

  summary_obj <- list(
    n_genes = nrow(df),
    n_significant = as.integer(n_up + n_down),
    n_up = as.integer(n_up),
    n_down = as.integer(n_down),
    n_plotted = nrow(top),
    lfc_cutoff = lfc_cut,
    padj_cutoff = padj_cut,
    top_gene = if (nrow(top)) top$gene[1] else NA_character_
  )
  .rda_write_json(summary_obj, file.path(output_dir, "viz_summary.json"))

  png(file.path(output_dir, "top_genes.png"), width = 1200, height = 900, res = 150)
  on.exit(grDevices::dev.off(), add = TRUE)
  plot_df <- top
  plot_df <- plot_df[!is.na(plot_df$logFC), , drop = FALSE]
  if (nrow(plot_df)) {
    plot_df <- plot_df[order(plot_df$logFC), , drop = FALSE]
    cols <- ifelse(plot_df$direction == "up", "#d62728",
                   ifelse(plot_df$direction == "down", "#1f77b4", "grey60"))
    graphics::par(mar = c(5, 9, 4, 2) + 0.1)
    graphics::barplot(plot_df$logFC, names.arg = plot_df$gene, horiz = TRUE,
                      las = 1, cex.names = 0.7, col = cols, border = NA,
                      xlab = "log2 fold change",
                      main = sprintf("Top %d genes by significance", nrow(plot_df)))
    graphics::abline(v = c(-lfc_cut, lfc_cut), lty = 2, col = "grey40")
  } else {
    graphics::plot.new()
    graphics::title(main = "No genes with finite logFC to plot")
  }
  grDevices::dev.off()
  on.exit()
  cat(sprintf("[visualize_de] genes=%d significant=%d plotted=%d\n",
              nrow(df), n_up + n_down, nrow(top)))
  invisible(summary_obj)
}
