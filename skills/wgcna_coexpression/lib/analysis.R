# wgcna_coexpression :: core analysis library
# Entry point: run_wgcna_coexpression(inputs, params, output_dir)
# Source scripts: rfiles/WGCNA_Analysis.R, rfiles/wgcna_forlinux.R,
#                 ipynb_notebook/WGCNA-checkpoint.ipynb,
#                 ipynb_notebook/tcga_brca-checkpoint.ipynb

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

run_wgcna_coexpression <- function(inputs, params, output_dir) {
  dir.create(output_dir, recursive = TRUE, showWarnings = FALSE)
  if (!requireNamespace("WGCNA", quietly = TRUE)) {
    stop("缺少 R 包 WGCNA，请先安装（BiocManager::install('WGCNA')）。")
  }
  network_type <- as.character(params$network_type)[1]
  power_param <- as.integer(params$power)[1]
  min_module_size <- as.integer(params$min_module_size)[1]
  merge_cut <- as.numeric(params$merge_cut_height)[1]
  min_samples <- as.integer(params$min_samples)[1]
  min_genes <- as.integer(params$min_genes)[1]
  max_genes <- as.integer(params$max_genes)[1]
  warnings <- character(0)

  df <- .rda_read_table(inputs$expression)
  if (ncol(df) < 3) stop("表达矩阵至少需要基因列和两个样本列。")
  gene_ids <- as.character(df[[1]])
  mat <- as.matrix(df[, -1, drop = FALSE])
  storage.mode(mat) <- "double"
  rownames(mat) <- gene_ids
  if (anyDuplicated(rownames(mat))) {
    warnings <- c(warnings, "存在重复基因 ID，已按行名保留第一次出现。")
    mat <- mat[!duplicated(rownames(mat)), , drop = FALSE]
  }
  datExpr <- t(mat)  # samples x genes
  if (nrow(datExpr) < min_samples) {
    stop(sprintf("样本数=%d 小于 min_samples=%d，不适合 WGCNA。", nrow(datExpr), min_samples))
  }
  if (ncol(datExpr) < min_genes) {
    stop(sprintf("基因数=%d 小于 min_genes=%d。", ncol(datExpr), min_genes))
  }

  # drop non-finite/zero-variance genes
  gene_sd <- apply(datExpr, 2, stats::sd, na.rm = TRUE)
  keep <- is.finite(gene_sd) & gene_sd > 0
  if (sum(!keep)) {
    warnings <- c(warnings, sprintf("过滤 %d 个零方差/全缺失基因。", sum(!keep)))
  }
  datExpr <- datExpr[, keep, drop = FALSE]
  if (ncol(datExpr) > max_genes) {
    ord <- order(-gene_sd[keep])[seq_len(max_genes)]
    datExpr <- datExpr[, sort(ord), drop = FALSE]
    warnings <- c(warnings, sprintf("按方差保留前 %d 个基因。", max_genes))
  }
  # mean-impute residual NAs per gene
  if (anyNA(datExpr)) {
    n_na <- sum(is.na(datExpr))
    for (j in seq_len(ncol(datExpr))) {
      v <- datExpr[, j]
      if (anyNA(v)) {
        m <- mean(v, na.rm = TRUE)
        if (is.na(m)) m <- 0
        v[is.na(v)] <- m
        datExpr[, j] <- v
      }
    }
    warnings <- c(warnings, sprintf("对 %d 个缺失表达值做了基因均值填补。", n_na))
  }
  if (ncol(datExpr) < min_genes) stop("过滤后基因数不足 min_genes。")

  suppressPackageStartupMessages({
    library(WGCNA)
  })
  options(stringsAsFactors = FALSE)
  # avoid multithread issues in container
  WGCNA::disableWGCNAThreads()

  # ---- soft threshold ----
  powers <- c(1:10, seq(12, 20, by = 2))
  seed_set <- FALSE
  if (power_param > 0) {
    soft_power <- power_param
    sft <- tryCatch(
      WGCNA::pickSoftThreshold(datExpr, powerVector = powers,
                               networkType = network_type, verbose = 0),
      error = function(e) NULL
    )
    if (is.null(sft)) {
      fit_df <- data.frame(Power = powers, Fit = NA_real_, Connectivity = NA_real_)
    } else {
      fit_df <- data.frame(Power = sft$fitIndices[, 1],
                           Fit = -sign(sft$fitIndices[, 3]) * sft$fitIndices[, 2],
                           Connectivity = sft$fitIndices[, 5])
      seed_set <- TRUE
    }
  } else {
    sft <- WGCNA::pickSoftThreshold(datExpr, powerVector = powers,
                                    networkType = network_type, verbose = 0)
    fit_df <- data.frame(Power = sft$fitIndices[, 1],
                         Fit = -sign(sft$fitIndices[, 3]) * sft$fitIndices[, 2],
                         Connectivity = sft$fitIndices[, 5])
    if (!is.na(sft$powerEstimate)) {
      soft_power <- as.integer(sft$powerEstimate)
    } else {
      hit <- which(fit_df$Fit >= 0.85)
      if (length(hit)) {
        soft_power <- as.integer(fit_df$Power[hit[1]])
      } else {
        soft_power <- as.integer(fit_df$Power[which.max(fit_df$Fit)])
        warnings <- c(warnings, "未达到 scale-free fit R^2 >= 0.85，选择拟合最高对应的 power。")
      }
    }
    seed_set <- TRUE
  }

  # ---- network construction ----
  tom_type <- if (identical(network_type, "unsigned")) "unsigned" else "signed"
  max_block <- max(6000L, ncol(datExpr))
  if (max_block > 30000L) max_block <- 30000L
  set.seed(12345)
  net <- WGCNA::blockwiseModules(
    datExpr, power = soft_power,
    networkType = network_type,
    TOMType = tom_type,
    minModuleSize = min_module_size,
    reassignThreshold = 0,
    mergeCutHeight = merge_cut,
    numericLabels = TRUE,
    pamRespectsDendro = FALSE,
    saveTOMs = FALSE,
    maxBlockSize = max_block,
    verbose = 0,
    randomSeed = 12345
  )
  module_labels <- as.integer(net$colors)
  if (length(module_labels) != ncol(datExpr)) {
    stop(sprintf("blockwiseModules 返回的模块数(%d)与基因数(%d)不一致。",
                 length(module_labels), ncol(datExpr)))
  }
  module_colors <- WGCNA::labels2colors(module_labels)
  module_out <- data.frame(gene = colnames(datExpr),
                           module_color = module_colors,
                           module_label = module_labels,
                           stringsAsFactors = FALSE)
  .rda_write_csv(module_out, file.path(output_dir, "module_genes.csv"))

  # ---- eigengenes ----
  me <- tryCatch(WGCNA::moduleEigengenes(datExpr, module_colors)$eigengenes,
                 error = function(e) stop(paste("moduleEigengenes 失败:", conditionMessage(e))))
  me <- WGCNA::orderMEs(me)
  me_out <- data.frame(sample = rownames(me), me, check.names = FALSE)
  .rda_write_csv(me_out, file.path(output_dir, "module_eigengenes.csv"))

  # ---- module-trait correlations ----
  n_traits <- 0L
  corr_mat <- NULL
  trait_names <- character(0)
  trait_df <- NULL
  if (!is.null(inputs$traits) && nzchar(as.character(inputs$traits)[1])) {
    tr <- .rda_read_table(inputs$traits)
    if (ncol(tr) < 2) {
      warnings <- c(warnings, "traits 表少于 2 列，未进行模块-性状相关分析。")
    } else {
      s_col <- names(tr)[1]
      tr_ids <- as.character(tr[[s_col]])
      common <- intersect(rownames(datExpr), tr_ids)
      if (length(common) < 3) {
        warnings <- c(warnings, "traits 与表达矩阵匹配的样本少于 3 个，未进行模块-性状相关分析。")
      } else {
        tr <- tr[match(common, tr_ids), , drop = FALSE]
        rownames(tr) <- common
        tr_num <- data.frame(row.names = common)
        for (cn in names(tr)[-1]) {
          v <- tr[[cn]]
          if (is.numeric(v)) {
            tr_num[[cn]] <- as.numeric(v)
          } else {
            f <- factor(as.character(v))
            if (nlevels(f) >= 2) {
              tr_num[[cn]] <- as.numeric(f)
              warnings <- c(warnings, sprintf("性状 '%s' 为字符/因子，已按因子水平编码为整数。", cn))
            } else {
              warnings <- c(warnings, sprintf("性状 '%s' 只有一个水平，已忽略。", cn))
            }
          }
        }
        trait_names <- names(tr_num)
        n_traits <- length(trait_names)
        if (n_traits > 0) {
          me_common <- me[common, , drop = FALSE]
          trait_df <- tr_num
          rows <- list()
          for (mi in seq_len(ncol(me_common))) {
            for (ti in seq_len(n_traits)) {
              x <- as.numeric(me_common[, mi])
              y <- as.numeric(trait_df[[ti]])
              ok <- is.finite(x) & is.finite(y)
              if (sum(ok) < 4 || stats::sd(x[ok]) == 0 || stats::sd(y[ok]) == 0) next
              ct <- suppressWarnings(stats::cor.test(x[ok], y[ok], method = "pearson"))
              rows[[length(rows) + 1L]] <- data.frame(
                module = sub("^ME", "", colnames(me_common)[mi]),
                eigengene = colnames(me_common)[mi],
                trait = trait_names[ti],
                correlation = as.numeric(ct$estimate),
                pvalue = as.numeric(ct$p.value),
                stringsAsFactors = FALSE
              )
            }
          }
          if (length(rows)) {
            mt <- do.call(rbind, rows)
            mt$padj <- stats::p.adjust(mt$pvalue, method = "BH")
            mt <- mt[order(mt$padj, -abs(mt$correlation)), c(
              "module", "eigengene", "trait", "correlation", "pvalue", "padj"), drop = FALSE]
            corr_mat <- matrix(NA_real_, nrow = ncol(me_common), ncol = n_traits,
                               dimnames = list(sub("^ME", "", colnames(me_common)), trait_names))
            corr_mat[cbind(match(mt$module, rownames(corr_mat)),
                           match(mt$trait, colnames(corr_mat)))] <- mt$correlation
          } else {
            mt <- data.frame(module = character(0), eigengene = character(0),
                             trait = character(0), correlation = numeric(0),
                             pvalue = numeric(0), padj = numeric(0),
                             stringsAsFactors = FALSE)
          }
          .rda_write_csv(mt, file.path(output_dir, "module_trait_correlation.csv"))
        } else {
          mt <- data.frame(module = character(0), eigengene = character(0),
                           trait = character(0), correlation = numeric(0),
                           pvalue = numeric(0), padj = numeric(0),
                           stringsAsFactors = FALSE)
          .rda_write_csv(mt, file.path(output_dir, "module_trait_correlation.csv"))
        }
      }
    }
  } else {
    mt <- data.frame(module = character(0), eigengene = character(0),
                     trait = character(0), correlation = numeric(0),
                     pvalue = numeric(0), padj = numeric(0),
                     stringsAsFactors = FALSE)
    .rda_write_csv(mt, file.path(output_dir, "module_trait_correlation.csv"))
  }
  if (!file.exists(file.path(output_dir, "module_trait_correlation.csv"))) {
    mt <- data.frame(module = character(0), eigengene = character(0),
                     trait = character(0), correlation = numeric(0),
                     pvalue = numeric(0), padj = numeric(0),
                     stringsAsFactors = FALSE)
    .rda_write_csv(mt, file.path(output_dir, "module_trait_correlation.csv"))
  }

  # ---- summary ----
  mod_tab <- table(module_colors)
  module_sizes <- as.list(stats::setNames(as.integer(mod_tab), names(mod_tab)))
  summary_obj <- list(
    n_genes = ncol(datExpr),
    n_samples = nrow(datExpr),
    network_type = network_type,
    tom_type = tom_type,
    soft_power = soft_power,
    min_module_size = min_module_size,
    merge_cut_height = merge_cut,
    n_modules = length(mod_tab),
    module_sizes = module_sizes,
    n_traits = n_traits,
    warnings = warnings
  )
  .rda_write_json(summary_obj, file.path(output_dir, "wgcna_summary.json"))

  # ---- plots ----
  # soft power plot
  if (all(is.na(fit_df$Fit))) {
    p_power <- bioa_empty_plot("Soft threshold (not available)",
                               "Soft threshold data unavailable", params = params)
  } else {
    power_long <- rbind(
      data.frame(Power = fit_df$Power, value = fit_df$Fit,
                 panel = "Scale independence", stringsAsFactors = FALSE),
      data.frame(Power = fit_df$Power, value = fit_df$Connectivity,
                 panel = "Mean connectivity", stringsAsFactors = FALSE)
    )
    power_long$panel <- factor(power_long$panel,
                               levels = c("Scale independence",
                                          "Mean connectivity"))
    p_power <- ggplot2::ggplot(power_long,
                               ggplot2::aes(x = Power, y = value)) +
      ggplot2::geom_hline(data = data.frame(
        panel = factor("Scale independence",
                       levels = c("Scale independence", "Mean connectivity")),
        yint = 0.85), ggplot2::aes(yintercept = yint),
        linetype = 2, colour = "#E64B35") +
      ggplot2::geom_vline(xintercept = soft_power, linetype = 2,
                          colour = "#4DBBD5") +
      ggplot2::geom_text(ggplot2::aes(label = Power), colour = "#E64B35",
                         size = bioa_style_from_params(params)$label_size + 0.5) +
      ggplot2::facet_wrap(~panel, scales = "free_y", ncol = 1) +
      ggplot2::labs(x = "Soft threshold (power)", y = NULL,
                    title = "Soft-threshold power selection") +
      bioa_theme_from_params(params) +
      ggplot2::theme(axis.text = ggplot2::element_text(size = 9),
                     strip.text = ggplot2::element_text(size = 11))
  }
  bioa_save_from_params(p_power, file.path(output_dir, "soft_power.png"), params)

  # module dendrogram
  bioa_open_device_from_params(file.path(output_dir, "module_dendrogram.png"), params)
  dend_ok <- tryCatch({
    d1 <- net$dendrograms[[1]]
    if (is.null(d1)) stop("no dendrogram")
    WGCNA::plotDendroAndColors(
      d1,
      module_colors[net$blockGenes[[1]]],
      "Module colors",
      dendroLabels = FALSE, hang = 0.03,
      addGuide = TRUE, guideHang = 0.05,
      main = "Gene dendrogram and module colors"
    )
    TRUE
  }, error = function(e) FALSE)
  if (!dend_ok) {
    hc <- stats::hclust(stats::dist(datExpr), method = "average")
    graphics::plot(hc, labels = FALSE, hang = 0.03, main = "Gene dendrogram")
  }
  grDevices::dev.off()

  # module-trait heatmap (optional)
  if (!is.null(corr_mat) && nrow(corr_mat) >= 1 && ncol(corr_mat) >= 1 &&
      any(!is.na(corr_mat))) {
    if (requireNamespace("pheatmap", quietly = TRUE)) {
      bioa_open_device_from_params(file.path(output_dir, "module_trait_heatmap.png"), params)
      pheatmap::pheatmap(
        corr_mat,
        cluster_rows = nrow(corr_mat) > 1,
        cluster_cols = ncol(corr_mat) > 1,
        display_numbers = TRUE,
        number_format = "%.2f",
        color = grDevices::colorRampPalette(c("#3B4CC0", "white", "#B40426"))(101),
        breaks = seq(-1, 1, length.out = 102),
        main = "Module-trait correlations",
        fontsize = bioa_style_from_params(params)$font_size,
        silent = FALSE
      )
      grDevices::dev.off()
    } else {
      warnings <- c(warnings, "缺少 pheatmap，未绘制 module-trait 热图。")
    }
  }

  cat(sprintf("[wgcna_coexpression] genes=%d samples=%d power=%d modules=%d\n",
              ncol(datExpr), nrow(datExpr), soft_power, length(mod_tab)))
  invisible(summary_obj)
}
