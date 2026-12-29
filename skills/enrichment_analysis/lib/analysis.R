# enrichment_analysis :: core analysis library
#
# Entry point: run_enrichment(inputs, params, output_dir)
# Hypergeometric over-representation test with BH multiple-testing correction.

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


.rda_membership_env <- function(values) {
  vals <- unique(as.character(values))
  vals <- vals[!is.na(vals) & nzchar(vals)]
  env <- new.env(hash = TRUE, parent = emptyenv())
  for (v in vals) assign(v, TRUE, envir = env)
  env
}

.rda_in_env <- function(values, env) {
  vals <- unique(as.character(values))
  vals <- vals[!is.na(vals) & nzchar(vals)]
  if (!length(vals)) return(character(0))
  vals[vapply(vals, function(x) exists(x, envir = env, inherits = FALSE), logical(1))]
}

.rda_go_cache_dir <- function() {
  root <- Sys.getenv("BIOA_CACHE_DIR", "")
  if (!nzchar(root)) {
    home <- Sys.getenv("HOME", "")
    root <- if (nzchar(home)) file.path(home, ".cache", "BioA") else file.path(tempdir(), "bioa_cache")
  }
  dir.create(root, recursive = TRUE, showWarnings = FALSE)
  root
}

.rda_go_pkg_version <- function(pkg) {
  tryCatch(as.character(utils::packageVersion(pkg)), error = function(e) "na")
}

.rda_go_sets_cache_path <- function(ontology) {
  key <- paste(
    toupper(ontology),
    as.character(getRversion()),
    .rda_go_pkg_version("org.Hs.eg.db"),
    .rda_go_pkg_version("GO.db"),
    .rda_go_pkg_version("AnnotationDbi"),
    sep = "_"
  )
  key <- gsub("[^A-Za-z0-9_.-]+", "_", key)
  file.path(.rda_go_cache_dir(), paste0("go_sets_", key, ".rds"))
}

.rda_go_sets_all_cached <- function(ontology) {
  ontology <- toupper(as.character(ontology)[1])
  cache <- .rda_go_sets_cache_path(ontology)
  if (file.exists(cache)) {
    cached <- tryCatch(readRDS(cache), error = function(e) NULL)
    if (is.list(cached) && length(cached)) return(cached)
  }
  # Build a background-independent GO ontology mapping (SYMBOL based) once
  # and cache it; every run only intersects with its own background genes.
  keys <- tryCatch(
    AnnotationDbi::keys(org.Hs.eg.db::org.Hs.eg.db, keytype = "SYMBOL"),
    error = function(e) character(0)
  )
  if (!length(keys)) return(NULL)
  sel <- tryCatch(suppressMessages(suppressWarnings(
    AnnotationDbi::select(
      org.Hs.eg.db::org.Hs.eg.db,
      keys = keys,
      columns = c("GO", "ONTOLOGY"),
      keytype = "SYMBOL"
    )
  )), error = function(e) NULL)
  if (is.null(sel) || !nrow(sel) || !all(c("SYMBOL", "GO", "ONTOLOGY") %in% colnames(sel))) {
    return(NULL)
  }
  sel <- sel[!is.na(sel$GO) & !is.na(sel$ONTOLOGY) & sel$ONTOLOGY == ontology,
             c("SYMBOL", "GO"), drop = FALSE]
  if (!nrow(sel)) return(NULL)
  colnames(sel) <- c("GENE", "GO")
  sets <- split(as.character(sel$GENE), as.character(sel$GO))
  sets <- lapply(sets, unique)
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
  tmp <- paste0(cache, ".tmp.", Sys.getpid())
  ok <- tryCatch({
    saveRDS(sets, tmp)
    file.rename(tmp, cache)
  }, error = function(e) FALSE)
  if (!isTRUE(ok)) try(unlink(tmp), silent = TRUE)
  sets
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
  # Map versioned Ensembl IDs to symbols when present; keep symbols as-is.
  bg_norm <- sub("^(ENS[A-Z]*G[0-9]+)\\.[0-9]+$", "\\1", bg)
  is_ensg <- grepl("^ENSG[0-9]+$", bg_norm)
  if (any(is_ensg)) {
    sym <- tryCatch(suppressMessages(suppressWarnings(
      AnnotationDbi::mapIds(
        org.Hs.eg.db::org.Hs.eg.db,
        keys = unique(bg_norm[is_ensg]),
        column = "SYMBOL",
        keytype = "ENSEMBL",
        multiVals = "first"
      )
    )), error = function(e) NULL)
    symbols <- bg_norm[!is_ensg]
    if (!is.null(sym) && length(sym)) {
      symbols <- c(symbols, unname(sym[!is.na(sym) & nzchar(sym)]))
    }
    # Keep unmapped Ensembl IDs too (they simply will not overlap SYMBOL sets).
    symbols <- c(symbols, bg_norm[is_ensg])
    bg <- unique(symbols)
  } else {
    bg <- unique(bg_norm)
  }
  bg <- bg[!is.na(bg) & nzchar(bg)]
  if (!length(bg)) return(NULL)
  all_sets <- .rda_go_sets_all_cached(ontology)
  if (is.null(all_sets) || !length(all_sets)) return(NULL)
  bg_env <- .rda_membership_env(bg)
  sets <- lapply(all_sets, function(g) .rda_in_env(g, bg_env))
  sets <- sets[vapply(sets, length, integer(1)) > 0L]
  keep <- vapply(sets, function(g) {
    n <- length(g)
    n >= min_size && n <= max_size
  }, logical(1))
  sets <- sets[keep]
  if (!length(sets)) return(NULL)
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

.rda_read_gene_list <- function(path) {
  p <- .rda_resolve(path)
  if (!file.exists(p)) stop(sprintf("file not found: %s", p))
  probe <- readLines(p, n = 1L, warn = FALSE)
  if (!length(probe) || !nzchar(trimws(probe[1]))) {
    stop(sprintf("empty file: %s", p))
  }
  aliases <- c(
    "gene", "genes", "genesymbol", "symbol", "symbols", "geneid", "id",
    "ensembl", "feature", "entrez", "entrezid"
  )
  has_delim <- grepl("\t", probe[1], fixed = TRUE) ||
    grepl(",", probe[1], fixed = TRUE) ||
    grepl(";", probe[1], fixed = TRUE)
  is_xlsx <- grepl("\\.xlsx?$", p, ignore.case = TRUE)
  if (!has_delim && !is_xlsx) {
    # Plain single-column text gene list: accept both headered ("gene") and
    # headerless (one gene symbol per line) files.
    lines <- trimws(readLines(p, warn = FALSE))
    lines <- lines[!is.na(lines) & nzchar(lines)]
    if (!length(lines)) stop(sprintf("empty file: %s", p))
    norm_first <- gsub("[^a-z0-9]+", "", tolower(lines[1]))
    if (norm_first %in% aliases) lines <- lines[-1]
    lines <- gsub('^"|"$', "", lines)
    lines <- trimws(lines)
    lines <- lines[nzchar(lines)]
    return(list(genes = unique(lines), column = "gene"))
  }
  df <- .rda_read_table(path)
  if (!ncol(df)) stop(sprintf("gene_list has no columns: %s", path))
  cn <- tolower(trimws(colnames(df)))
  candidates <- c(
    "gene", "genesymbol", "gene_symbol", "gene_symbols", "symbol",
    "gene_id", "geneid", "id", "ensembl", "feature"
  )
  idx <- NA_integer_
  for (cand in candidates) {
    i <- match(cand, cn)
    if (!is.na(i)) {
      idx <- i
      break
    }
  }
  if (is.na(idx)) idx <- 1L
  gene <- trimws(as.character(df[[idx]]))
  gene <- gene[!is.na(gene) & nzchar(gene)]
  list(genes = unique(gene), column = colnames(df)[idx])
}

.rda_go_universe <- function(ontology) {
  all_sets <- .rda_go_sets_all_cached(ontology)
  if (is.null(all_sets) || !length(all_sets)) return(character(0))
  genes <- trimws(as.character(unique(unlist(all_sets, use.names = FALSE))))
  unique(genes[!is.na(genes) & nzchar(genes)])
}

run_enrichment <- function(inputs, params, output_dir) {
  de_path <- if (!is.null(inputs$de_result) && nzchar(as.character(inputs$de_result)[1]))
    as.character(inputs$de_result)[1] else ""
  gene_list_path <- if (!is.null(inputs$gene_list) && nzchar(as.character(inputs$gene_list)[1]))
    as.character(inputs$gene_list)[1] else ""
  if (!nzchar(de_path) && !nzchar(gene_list_path)) {
    stop("either de_result or gene_list input is required")
  }
  input_kind <- if (nzchar(de_path)) "de_result" else "gene_list"
  explicit_gmt <- !is.null(inputs$gene_sets) && nzchar(as.character(inputs$gene_sets)[1])
  padj_cut <- as.numeric(params$padj_cutoff)[1]
  lfc_cut <- as.numeric(params$lfc_cutoff)[1]
  direction <- tolower(as.character(params$direction)[1])
  if (!direction %in% c("up", "down", "all")) stop("direction must be up/down/all")
  min_size <- as.integer(params$min_gene_set_size)[1]
  max_size <- as.integer(params$max_gene_set_size)[1]
  direction_requested <- direction

  gene_column <- ""
  gene_source <- ""
  background <- character(0)
  selected <- character(0)
  n_sel_up <- 0L
  n_sel_down <- 0L
  n_input_genes <- NA_integer_
  input_warnings <- character(0)
  gene <- character(0)
  logfc <- numeric(0)
  padj <- numeric(0)

  if (input_kind == "de_result") {
    df <- .rda_read_table(de_path)
    cn <- tolower(trimws(colnames(df)))
    if (!all(c("logfc", "padj") %in% cn)) {
      stop(sprintf("de_result must have columns logFC and padj; found: %s",
                   paste(colnames(df), collapse = ", ")))
    }
    # Always use standard gene symbols for enrichment when the column exists;
    # only fall back to the legacy `gene` column for older DE result tables.
    symbol_idx <- NA_integer_
    for (candidate in c("genesymbol", "gene_symbol", "genesymbols", "symbol")) {
      idx <- match(candidate, cn)
      if (!is.na(idx)) {
        symbol_idx <- idx
        break
      }
    }
    gene_idx <- match("gene", cn)
    if (!is.na(symbol_idx)) {
      gene <- as.character(df[[symbol_idx]])
      gene_column <- colnames(df)[symbol_idx]
      gene_source <- "genesymbol"
    } else if (!is.na(gene_idx)) {
      gene <- as.character(df[[gene_idx]])
      gene_column <- colnames(df)[gene_idx]
      gene_source <- "gene"
    } else {
      stop(sprintf(
        "de_result must contain a genesymbol column (or legacy gene column); found: %s",
        paste(colnames(df), collapse = ", ")
      ))
    }
    gene <- trimws(gene)
    gene[is.na(gene)] <- ""
    logfc <- suppressWarnings(as.numeric(df[[match("logfc", cn)]]))
    padj <- suppressWarnings(as.numeric(df[[match("padj", cn)]]))
  } else {
    parsed <- .rda_read_gene_list(gene_list_path)
    gene <- parsed$genes
    gene_column <- parsed$column
    gene_source <- "gene_list"
    if (!length(gene)) {
      stop(sprintf("gene_list column %s contains no valid gene identifiers", gene_column))
    }
    if (direction != "all") {
      input_warnings <- c(input_warnings, sprintf(
        "direction=%s ignored for gene_list input: all listed genes are tested as the query set",
        direction
      ))
      direction <- "all"
    }
  }

  if (!explicit_gmt && length(gene)) {
    # Map versioned/unversioned Ensembl IDs to symbols so bundled SYMBOL-based
    # GO gene sets overlap correctly; leave other identifiers unchanged.
    stripped <- sub("^(ENS[A-Z]*G[0-9]+)\\.[0-9]+$", "\\1", gene)
    is_ensg <- grepl("^ENSG[0-9]+$", stripped)
    if (any(is_ensg) &&
        requireNamespace("org.Hs.eg.db", quietly = TRUE) &&
        requireNamespace("AnnotationDbi", quietly = TRUE)) {
      sym <- tryCatch(suppressMessages(suppressWarnings(
        AnnotationDbi::mapIds(
          org.Hs.eg.db::org.Hs.eg.db,
          keys = unique(stripped[is_ensg]),
          column = "SYMBOL",
          keytype = "ENSEMBL",
          multiVals = "first"
        )
      )), error = function(e) NULL)
      if (!is.null(sym) && length(sym)) {
        mapped <- unname(sym[stripped])
        use <- is_ensg & !is.na(mapped) & nzchar(mapped)
        gene[use] <- mapped[use]
      }
    }
    gene <- trimws(gene)
    gene[is.na(gene)] <- ""
  }

  if (input_kind == "de_result") {
    background <- unique(gene[!is.na(gene) & nzchar(gene)])
    if (!length(background)) {
      stop(sprintf(
        "de_result column %s contains no valid gene symbols for enrichment",
        gene_column
      ))
    }
    sig <- !is.na(padj) & padj < padj_cut & !is.na(logfc) & abs(logfc) > lfc_cut
    if (direction == "up") sig <- sig & logfc > 0
    if (direction == "down") sig <- sig & logfc < 0
    selected <- unique(gene[sig])
    selected <- intersect(selected, background)
    n_sel_up <- length(unique(gene[sig & !is.na(logfc) & logfc > 0]))
    n_sel_down <- length(unique(gene[sig & !is.na(logfc) & logfc < 0]))
    n_input_genes <- length(background)
  } else {
    selected <- unique(gene[!is.na(gene) & nzchar(gene)])
    n_input_genes <- length(selected)
    if (length(selected) < 1L) {
      stop("gene_list contains no valid gene identifiers for enrichment")
    }
  }

  collection <- tolower(as.character(params$gene_set_collection)[1])
  if (is.na(collection) || !nzchar(collection)) collection <- "auto"
  demo_path <- file.path(Sys.getenv("BIOA_SKILL_DIR"), "resources", "demo_pathways.gmt")
  background_source <- if (input_kind == "de_result") "de_result_background" else ""
  if (explicit_gmt) {
    gmt_path <- .rda_resolve(inputs$gene_sets)
    source_label <- basename(gmt_path)
    if (!file.exists(gmt_path)) stop(sprintf("gene set GMT not found: %s", gmt_path))
    gene_sets <- .rda_read_gmt(gmt_path)
    if (input_kind == "gene_list") {
      background <- unique(unlist(gene_sets, use.names = FALSE))
      background <- trimws(as.character(background))
      background <- unique(background[!is.na(background) & nzchar(background)])
      background_source <- "gene_set_universe"
    }
  } else if (collection %in% c("go_bp", "go_cc", "go_mf")) {
    ontology <- toupper(sub("go_", "", collection))
    if (input_kind == "gene_list") {
      background <- .rda_go_universe(ontology)
      if (!length(background)) {
        stop("cannot build offline GO background annotation (need org.Hs.eg.db, GO.db, AnnotationDbi)")
      }
      background_source <- paste0("go_", tolower(ontology), "_universe")
    }
    gene_sets <- .rda_go_gene_sets(background, ontology, min_size, max_size)
    source_label <- paste0("bundled_", collection, "_gene_sets")
    if (is.null(gene_sets) || !length(gene_sets)) {
      stop(sprintf("cannot build offline GO %s gene sets (need org.Hs.eg.db, GO.db, AnnotationDbi)", ontology))
    }
  } else if (collection == "demo") {
    if (!file.exists(demo_path)) stop(sprintf("gene set GMT not found: %s", demo_path))
    gene_sets <- .rda_read_gmt(demo_path)
    source_label <- "bundled_demo_gene_sets"
    if (input_kind == "gene_list") {
      background <- unique(unlist(gene_sets, use.names = FALSE))
      background <- trimws(as.character(background))
      background <- unique(background[!is.na(background) & nzchar(background)])
      background_source <- "gene_set_universe"
    }
  } else {
    if (!file.exists(demo_path)) stop(sprintf("gene set GMT not found: %s", demo_path))
    gene_sets <- .rda_read_gmt(demo_path)
    source_label <- "bundled_demo_gene_sets"
    demo_genes <- unique(unlist(gene_sets, use.names = FALSE))
    overlap_ref <- if (input_kind == "gene_list") selected else background
    if (input_kind == "gene_list") {
      background <- unique(demo_genes)
      background <- trimws(as.character(background))
      background <- unique(background[!is.na(background) & nzchar(background)])
      background_source <- "gene_set_universe"
    }
    if (length(intersect(demo_genes, overlap_ref)) < 2L) {
      if (input_kind == "gene_list") {
        go_bg <- .rda_go_universe("BP")
        go_sets <- if (length(go_bg)) {
          .rda_go_gene_sets(go_bg, "BP", min_size, max_size)
        } else NULL
        if (!is.null(go_sets) && length(go_sets)) {
          gene_sets <- go_sets
          background <- go_bg
          background_source <- "go_bp_universe"
          source_label <- "bundled_go_bp_gene_sets"
        }
      } else {
        go_sets <- .rda_go_gene_sets(background, "BP", min_size, max_size)
        if (!is.null(go_sets) && length(go_sets)) {
          gene_sets <- go_sets
          source_label <- "bundled_go_bp_gene_sets"
        }
      }
    }
  }
  if (!length(gene_sets)) stop("gene set file contained no valid GMT entries")

  if (input_kind == "gene_list") {
    if (!length(background)) {
      stop("gene_list input requires a non-empty background universe")
    }
    missing_n <- sum(!selected %in% background)
    if (missing_n > 0L) {
      input_warnings <- c(input_warnings, sprintf(
        "%d gene_list gene(s) are not present in the background universe (%d remain)",
        missing_n, length(intersect(selected, background))
      ))
    }
    selected <- intersect(selected, background)
    if (!length(selected)) {
      stop(sprintf(
        "none of the %d gene_list genes overlap the background universe (%d genes)",
        n_input_genes, length(background)
      ))
    }
  }

  bg_env <- .rda_membership_env(background)
  sel_env <- .rda_membership_env(selected)
  background_overlap_by_set <- lapply(
    gene_sets, function(g) .rda_in_env(g, bg_env)
  )
  zero_background_overlap_sets <- sort(as.character(names(gene_sets)[vapply(
    background_overlap_by_set, length, integer(1)
  ) == 0L]))
  if (explicit_gmt && length(gene_sets) > 0L &&
      length(zero_background_overlap_sets) == length(gene_sets)) {
    stop(sprintf(
      "zero-overlap gene-set mismatch: none of %d gene sets overlap the %d background genes",
      length(gene_sets), length(background)
    ))
  }
  if (input_kind == "gene_list" && explicit_gmt && length(gene_sets) > 0L) {
    all_zero_selected <- all(vapply(
      gene_sets, function(g) length(.rda_in_env(g, sel_env)) == 0L, logical(1)
    ))
    if (all_zero_selected) {
      stop(sprintf(
        "zero-overlap gene-set mismatch: none of %d gene sets overlap the %d gene_list genes",
        length(gene_sets), length(selected)
      ))
    }
  }
  zero_selected_overlap_sets <- sort(as.character(names(gene_sets)[vapply(
    gene_sets,
    function(g) length(.rda_in_env(.rda_in_env(g, bg_env), sel_env)) == 0L,
    logical(1)
  )]))

  N <- length(background)
  n <- length(selected)
  rows <- list()
  for (name in names(gene_sets)) {
    in_bg <- .rda_in_env(gene_sets[[name]], bg_env)
    K <- length(in_bg)
    if (K < min_size || K > max_size) next
    overlap <- .rda_in_env(in_bg, sel_env)
    k <- length(overlap)
    if (N <= 1L) next
    expected <- n * K / N
    fold <- if (expected > 0) k / expected else 0
    pval <- if (k < 1L) 1 else stats::phyper(k - 1L, K, N - K, n, lower.tail = FALSE)
    rows[[length(rows) + 1L]] <- list(
      pathway = name, n_genes = K, n_background = N, n_overlap = k,
      expected = expected, fold_enrichment = fold, pvalue = pval
    )
  }

  if (length(rows)) {
    res <- do.call(rbind, lapply(rows, as.data.frame, stringsAsFactors = FALSE))
    res$padj <- stats::p.adjust(res$pvalue, method = "BH")
    res <- res[order(res$padj, res$pvalue, -res$fold_enrichment), , drop = FALSE]
    rownames(res) <- NULL
  } else {
    res <- data.frame(
      pathway = character(0), n_genes = numeric(0), n_background = numeric(0),
      n_overlap = numeric(0), expected = numeric(0),
      fold_enrichment = numeric(0), pvalue = numeric(0), padj = numeric(0),
      stringsAsFactors = FALSE
    )
  }

  .rda_write_csv(res, file.path(output_dir, "enrichment_result.csv"))
  n_sig_pathway <- sum(!is.na(res$padj) & res$padj < padj_cut)
  hit_idx <- which(res$n_overlap > 0)
  top_pathway <- if (length(hit_idx)) res$pathway[hit_idx[1]] else NA_character_
  enrich_warnings <- input_warnings
  if (length(zero_background_overlap_sets)) {
    enrich_warnings <- c(enrich_warnings, sprintf(
      "zero-overlap gene sets (no overlap with background genes): %s",
      paste(zero_background_overlap_sets, collapse = ", ")
    ))
  }
  summary_obj <- list(
    input_kind = input_kind,
    direction = direction,
    direction_requested = direction_requested,
    gene_id_column = gene_column,
    gene_id_source = gene_source,
    n_input_genes = as.integer(n_input_genes),
    n_selected_genes = n,
    n_selected_up = if (input_kind == "gene_list") NA_integer_ else as.integer(n_sel_up),
    n_selected_down = if (input_kind == "gene_list") NA_integer_ else as.integer(n_sel_down),
    n_background_genes = N,
    background_source = background_source,
    n_gene_sets = length(gene_sets),
    n_pathways_tested = nrow(res),
    n_significant_pathways = as.integer(n_sig_pathway),
    top_pathway = top_pathway,
    padj_cutoff = if (input_kind == "gene_list") NA_real_ else padj_cut,
    lfc_cutoff = if (input_kind == "gene_list") NA_real_ else lfc_cut,
    gene_set_source = source_label,
    n_zero_background_overlap_sets = length(zero_background_overlap_sets),
    zero_background_overlap_sets = as.list(zero_background_overlap_sets),
    n_zero_selected_overlap_sets = length(zero_selected_overlap_sets),
    zero_selected_overlap_sets = as.list(zero_selected_overlap_sets),
    warnings = as.list(enrich_warnings)
  )
  .rda_write_json(summary_obj, file.path(output_dir, "enrichment_summary.json"))

  if (nrow(res)) {
    top <- utils::head(res, 10L)
    score <- -log10(pmax(top$padj, .Machine$double.xmin))
    plot_df <- data.frame(
      pathway = top$pathway,
      score = score,
      significant = ifelse(!is.na(top$padj) & top$padj < padj_cut,
                           "Significant", "Not significant"),
      stringsAsFactors = FALSE
    )
    plot_df <- plot_df[order(plot_df$score), , drop = FALSE]
    plot_df$pathway <- factor(plot_df$pathway, levels = unique(plot_df$pathway))
    style <- bioa_style_from_params(params)
    sem <- bioa_semantic_colors(style$palette)
    p <- ggplot2::ggplot(plot_df,
                         ggplot2::aes(x = score, y = pathway, fill = significant)) +
      ggplot2::geom_col(width = 0.7) +
      ggplot2::scale_fill_manual(
        values = c(Significant = sem[["up"]], `Not significant` = sem[["ns"]]),
        drop = FALSE) +
      ggplot2::labs(x = "-log10(adjusted p-value)", y = "",
                    fill = NULL,
                    title = sprintf("Enrichment (%s, %d selected genes)",
                                    direction, n)) +
      bioa_theme_from_params(params) +
      ggplot2::theme(axis.text.y = ggplot2::element_text(size = 9))
  } else {
    p <- bioa_empty_plot("No gene sets tested",
                         sprintf("%d selected genes; no overlap with gene sets", n),
                         params = params)
  }
  bioa_save_from_params(p, file.path(output_dir, "enrichment.png"), params)
  cat(sprintf("[enrichment] direction=%s selected=%d sets_tested=%d significant=%d\n",
              direction, n, nrow(res), n_sig_pathway))
  invisible(summary_obj)
}
