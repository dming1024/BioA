# differential_expression :: core analysis library
#
# Entry point: run_de(inputs, params, output_dir)
#   inputs     named list of workspace-relative paths (counts, group)
#   params     validated scalar parameters (see skill.yaml)
#   output_dir absolute path to the workspace outputs directory
#
# This file is the *only* place the differential-expression statistics live.
# The executor never re-implements or rewrites it; generated glue only calls it.
#
# Logic is ported from the validated project_v1 template
# (skills/differential_expression/templates/de_analysis.R.tmpl).

# --------------------------------------------------------------------------
# Internal helpers (deterministic I/O only)
# --------------------------------------------------------------------------

.rda_workspace <- function() Sys.getenv("BIOA_WORKSPACE")

.rda_resolve <- function(rel) {
  rel <- as.character(rel)[1]
  is_abs <- grepl("^(/|[A-Za-z]:[\\\\/])", rel)
  p <- if (is_abs) rel else file.path(.rda_workspace(), rel)
  normalizePath(p, winslash = "/", mustWork = FALSE)
}

.rda_ensure_dir <- function(path) {
  if (!dir.exists(path)) dir.create(path, recursive = TRUE, showWarnings = FALSE)
  invisible(path)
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

.rda_validate_duplicate_annotation <- function(annotation_path, dup_ids) {
  ann <- .rda_read_table(annotation_path)
  header <- colnames(ann)
  nh <- vapply(header, .rda_norm, character(1))
  find_col <- function(aliases) {
    target <- vapply(aliases, .rda_norm, character(1))
    hit <- header[nh %in% target]
    if (length(hit)) hit[1] else NULL
  }
  gc <- find_col(c("gene_id", "gene", "geneid"))
  fc <- find_col(c("feature_id", "feature", "featureid", "exon_id", "segment_id"))
  sc <- find_col(c("start", "feature_start", "pos_start", "begin"))
  ec <- find_col(c("end", "feature_end", "pos_end", "stop"))
  if (any(vapply(list(gc, fc, sc, ec), is.null, logical(1)))) {
    stop("explicit duplicate_gene_policy requires reliable gene_annotation with columns gene_id, feature_id, start, end")
  }
  gid <- trimws(as.character(ann[[gc]]))
  fid <- trimws(as.character(ann[[fc]]))
  valid <- !is.na(gid) & nzchar(gid) & !is.na(fid) & nzchar(fid)
  gid <- gid[valid]; fid <- fid[valid]
  starts <- suppressWarnings(as.numeric(as.character(ann[[sc]][valid])))
  ends <- suppressWarnings(as.numeric(as.character(ann[[ec]][valid])))
  if (anyNA(starts) || anyNA(ends)) stop("gene_annotation contains non-numeric start/end coordinates")
  if (any(starts >= ends)) stop("gene_annotation has invalid coordinates (start >= end)")
  if (anyDuplicated(fid)) stop("gene_annotation contains duplicate feature_id values; cannot confirm independent non-overlapping features")
  for (g in dup_ids) {
    idx <- which(gid == g)
    if (!length(idx)) stop(sprintf("gene_annotation does not cover duplicated gene_id: %s", g))
    feats <- unique(fid[idx])
    if (length(feats) < 2L) stop(sprintf("gene_annotation has fewer than 2 distinct features for duplicated gene_id: %s", g))
    ord <- order(starts[idx], ends[idx])
    st <- starts[idx][ord]; en <- ends[idx][ord]; fids <- fid[idx][ord]
    if (length(st) > 1L) {
      for (k in seq_len(length(st) - 1L)) {
        if (st[k + 1L] < en[k]) {
          stop(sprintf("gene_annotation features overlap for gene_id=%s: %s[%s,%s] vs %s[%s,%s]",
                       g, fids[k], st[k], en[k], fids[k + 1L], st[k + 1L], en[k + 1L]))
        }
      }
    }
  }
  invisible(TRUE)
}

.rda_read_counts <- function(path, duplicate_policy = "error", gene_annotation = NULL) {
  df <- .rda_read_table(path)
  if (ncol(df) < 2L) stop("counts matrix needs a gene-id column plus sample columns")
  gene <- as.character(df[[1L]])
  mat <- as.matrix(df[, -1L, drop = FALSE])
  storage.mode(mat) <- "double"
  if (anyNA(mat)) {
    stop("counts matrix contains non-numeric or missing values (check sample columns)")
  }
  # Literal "NA" gene symbols are read as missing by read.table; they are not
  # valid feature IDs and would break data.frame row names downstream.
  bad <- is.na(gene) | !nzchar(trimws(gene))
  if (any(bad)) {
    message(sprintf("[DE] dropped %d row(s) with missing/NA gene IDs", sum(bad)))
    gene <- gene[!bad]
    mat <- mat[!bad, , drop = FALSE]
  }
  if (!length(gene)) stop("no valid gene IDs remain in counts matrix")
  if (anyDuplicated(gene)) {
    dup_ids <- unique(gene[duplicated(gene)])
    pol <- tolower(trimws(as.character(duplicate_policy)[1]))
    if (is.na(pol) || !nzchar(pol)) pol <- "error"
    if (!(pol %in% c("sum", "mean"))) {
      stop(sprintf(
        paste0("duplicate gene IDs detected (%s); automatic aggregation is forbidden by default. ",
               "Provide reliable gene_annotation (gene_id, feature_id, start, end) and explicit ",
               "duplicate_gene_policy=sum|mean; same gene_symbol with different gene_id must remain separate."),
        paste(head(dup_ids, 5), collapse = ", ")
      ))
    }
    if (is.null(gene_annotation) || is.na(gene_annotation) || !nzchar(as.character(gene_annotation)[1])) {
      stop(sprintf("explicit duplicate_gene_policy=%s requires reliable gene_annotation (gene_id, feature_id, start, end)", pol))
    }
    .rda_validate_duplicate_annotation(gene_annotation, dup_ids)
    n_dup_rows <- sum(duplicated(gene))
    keep_idx <- integer(0)
    for (g in unique(gene)) {
      idx <- which(gene == g)
      if (length(idx) > 1L) {
        agg <- if (pol == "sum") colSums(mat[idx, , drop = FALSE], na.rm = TRUE) else colMeans(mat[idx, , drop = FALSE], na.rm = TRUE)
        mat[idx[1L], ] <- agg
        keep_idx <- c(keep_idx, idx[1L])
      } else {
        keep_idx <- c(keep_idx, idx)
      }
    }
    mat <- mat[keep_idx, , drop = FALSE]
    gene <- gene[keep_idx]
    message(sprintf("[DE] aggregated %d duplicated gene ID row(s) using duplicate_gene_policy=%s after gene_annotation validation", n_dup_rows, pol))
  }
  rownames(mat) <- gene
  mat
}

.rda_resolve_group_level <- function(token, levels) {
  token <- trimws(as.character(token)[1])
  if (token %in% levels) return(token)
  norm <- function(x) gsub("[[:space:]_./-]+", "", tolower(trimws(x)))
  hits <- levels[norm(levels) == norm(token)]
  if (length(hits) == 1L) return(hits)
  NULL
}

.rda_atomic_write <- function(writer, path) {
  .rda_ensure_dir(dirname(path))
  tmp <- tempfile(pattern = paste0(".", basename(path), "."), tmpdir = dirname(path))
  on.exit(unlink(tmp), add = TRUE)
  writer(tmp)
  if (!file.rename(tmp, path) && !file.copy(tmp, path, overwrite = TRUE)) {
    stop(sprintf("failed to write: %s", path))
  }
  invisible(path)
}

.rda_write_csv <- function(df, path) {
  .rda_atomic_write(function(tmp) {
    utils::write.csv(df, tmp, row.names = FALSE, na = "", fileEncoding = "UTF-8")
  }, path)
}

.rda_write_json <- function(obj, path) {
  js <- jsonlite::toJSON(obj, auto_unbox = TRUE, null = "null", na = "null",
                         digits = NA, pretty = TRUE)
  .rda_atomic_write(function(tmp) {
    writeLines(as.character(js), tmp, useBytes = TRUE)
  }, path)
}

.rda_pkg_version <- function(pkg) {
  tryCatch(as.character(utils::packageVersion(pkg)), error = function(e) NA_character_)
}

# --------------------------------------------------------------------------
# Gene identifier normalization (SYMBOL + ENTREZID via org.Hs.eg.db)
# --------------------------------------------------------------------------

.rda_map_gene_ids <- function(genes) {
  raw <- as.character(genes)
  raw_trim <- trimws(raw)
  raw_trim[is.na(raw_trim)] <- ""
  clean <- raw_trim
  # Normalize Ensembl / RefSeq version suffixes for annotation lookup while
  # keeping the original identifier in the `gene` column.
  ens_mask <- grepl("^ENS[A-Za-z]*G[0-9]+(\\.[0-9]+)?$", clean, ignore.case = TRUE)
  clean[ens_mask] <- toupper(sub("\\.[0-9]+$", "", clean[ens_mask]))
  ref_mask <- !ens_mask & grepl(
    "^(NM_|NR_|XM_|XR_|NP_|XP_|YP_|AC_|NC_|NG_)", clean, ignore.case = TRUE
  )
  clean[ref_mask] <- sub("\\.[0-9]+$", "", clean[ref_mask])

  unique_ids <- unique(clean[nzchar(clean)])
  n_ids <- length(unique_ids)
  sym_map <- stats::setNames(rep(NA_character_, n_ids), unique_ids)
  ent_map <- stats::setNames(rep(NA_character_, n_ids), unique_ids)
  type_map <- stats::setNames(rep("unmapped", n_ids), unique_ids)
  warnings <- character(0)

  have_annotation <- requireNamespace("org.Hs.eg.db", quietly = TRUE) &&
    requireNamespace("AnnotationDbi", quietly = TRUE)
  if (have_annotation && n_ids > 0L) {
    db <- org.Hs.eg.db::org.Hs.eg.db
    key_cache <- new.env(parent = emptyenv())
    get_keys <- function(kt) {
      if (!is.null(key_cache[[kt]])) return(key_cache[[kt]])
      vals <- tryCatch(
        as.character(AnnotationDbi::keys(db, keytype = kt)),
        error = function(e) character(0)
      )
      assign(kt, vals, envir = key_cache)
      vals
    }
    safe_map <- function(ids, from_kt, to_col) {
      ids <- unique(ids[!is.na(ids) & nzchar(ids)])
      out <- stats::setNames(rep(NA_character_, length(ids)), ids)
      if (!length(ids)) return(out)
      valid <- get_keys(from_kt)
      hit <- ids[ids %in% valid]
      if (!length(hit)) return(out)
      vals <- tryCatch(
        suppressMessages(suppressWarnings(
          AnnotationDbi::mapIds(
            db, keys = hit, column = to_col, keytype = from_kt,
            multiVals = "first"
          )
        )),
        error = function(e) NULL
      )
      if (!is.null(vals)) out[names(vals)] <- as.character(vals)
      out
    }
    # Case-insensitive retry (many tables contain lower-case symbols/aliases).
    map_case <- function(ids, from_kt) {
      sym <- safe_map(ids, from_kt, "SYMBOL")
      ent <- safe_map(ids, from_kt, "ENTREZID")
      miss <- ids[is.na(sym[ids]) | is.na(ent[ids])]
      if (length(miss)) {
        upper <- toupper(miss)
        valid <- get_keys(from_kt)
        hit <- miss[upper %in% valid]
        if (length(hit)) {
          ukeys <- unique(toupper(hit))
          sym2 <- safe_map(ukeys, from_kt, "SYMBOL")
          ent2 <- safe_map(ukeys, from_kt, "ENTREZID")
          for (orig in hit) {
            u <- toupper(orig)
            if (is.na(sym[orig]) && !is.na(sym2[u])) sym[orig] <- sym2[u]
            if (is.na(ent[orig]) && !is.na(ent2[u])) ent[orig] <- ent2[u]
          }
        }
      }
      list(symbol = sym, entrez = ent)
    }

    remaining <- unique_ids
    ens_ids <- remaining[grepl("^ENS[A-Z]*G[0-9]+$", toupper(remaining))]
    if (length(ens_ids)) {
      type_map[ens_ids] <- "ensembl"
      m <- map_case(ens_ids, "ENSEMBL")
      sym_map[ens_ids] <- m$symbol[ens_ids]
      ent_map[ens_ids] <- m$entrez[ens_ids]
    }
    remaining <- setdiff(remaining, ens_ids)

    ref_ids <- remaining[grepl(
      "^(NM_|NR_|XM_|XR_|NP_|XP_|YP_|AC_|NC_|NG_)", toupper(remaining)
    )]
    if (length(ref_ids)) {
      type_map[ref_ids] <- "refseq"
      m <- map_case(ref_ids, "REFSEQ")
      sym_map[ref_ids] <- m$symbol[ref_ids]
      ent_map[ref_ids] <- m$entrez[ref_ids]
    }
    remaining <- setdiff(remaining, ref_ids)

    num_ids <- remaining[grepl("^[0-9]+(\\.0+)?$", remaining)]
    if (length(num_ids)) {
      type_map[num_ids] <- "entrez"
      num_keys <- sub("\\.0+$", "", num_ids)
      # Use the normalized key for lookups; report original input key in map.
      sym_v <- safe_map(num_keys, "ENTREZID", "SYMBOL")
      ent_v <- safe_map(num_keys, "ENTREZID", "ENTREZID")
      sym_map[num_ids] <- unname(sym_v[num_keys])
      ent_map[num_ids] <- unname(ent_v[num_keys])
    }
    remaining <- setdiff(remaining, num_ids)

    # Remaining identifiers are treated as gene symbols, then aliases, then
    # UniProt accessions (covers mixed tables and legacy symbol annotations).
    if (length(remaining)) {
      type_map[remaining] <- "symbol"
      m_sym <- map_case(remaining, "SYMBOL")
      m_alias <- map_case(remaining, "ALIAS")
      for (id in remaining) {
        s <- m_sym$symbol[[id]]
        if (is.na(s) || !nzchar(s)) s <- m_alias$symbol[[id]]
        e <- m_sym$entrez[[id]]
        if (is.na(e) || !nzchar(e)) e <- m_alias$entrez[[id]]
        if (!is.na(s) && nzchar(s)) sym_map[[id]] <- s
        if (!is.na(e) && nzchar(e)) ent_map[[id]] <- e
      }
      still_missing <- remaining[
        (is.na(sym_map[remaining]) | !nzchar(sym_map[remaining])) &
        (is.na(ent_map[remaining]) | !nzchar(ent_map[remaining]))
      ]
      # UniProt IDs have a distinctive shape.
      if (length(still_missing)) {
        up_ids <- still_missing[grepl(
          "^([OPQ][0-9][A-Z0-9]{3}[0-9]|[A-NR-Z][0-9]([A-Z][A-Z0-9]{2}[0-9]){1,2})$",
          still_missing
        )]
        if (length(up_ids)) {
          m_up <- map_case(up_ids, "UNIPROT")
          for (id in up_ids) {
            s <- m_up$symbol[[id]]
            e <- m_up$entrez[[id]]
            if (!is.na(s) && nzchar(s)) {
              sym_map[[id]] <- s
              type_map[[id]] <- "uniprot"
            }
            if (!is.na(e) && nzchar(e)) ent_map[[id]] <- e
          }
        }
      }
    }

    # Cross-fill: symbol -> Entrez and Entrez -> symbol.
    need_sym <- unique_ids[
      (is.na(sym_map[unique_ids]) | !nzchar(sym_map[unique_ids])) &
      !is.na(ent_map[unique_ids]) & nzchar(ent_map[unique_ids])
    ]
    if (length(need_sym)) {
      lu <- safe_map(unique(unname(ent_map[need_sym])), "ENTREZID", "SYMBOL")
      sym_map[need_sym] <- unname(lu[unname(ent_map[need_sym])])
    }
    need_ent <- unique_ids[
      !is.na(sym_map[unique_ids]) & nzchar(sym_map[unique_ids]) &
      (is.na(ent_map[unique_ids]) | !nzchar(ent_map[unique_ids]))
    ]
    if (length(need_ent)) {
      lu <- safe_map(unique(unname(sym_map[need_ent])), "SYMBOL", "ENTREZID")
      ent_map[need_ent] <- unname(lu[unname(sym_map[need_ent])])
    }
  } else if (!have_annotation && n_ids > 0L) {
    warnings <- c(warnings, paste0(
      "org.Hs.eg.db/AnnotationDbi unavailable; genesymbol falls back to the ",
      "original gene IDs and entrezid is left empty"
    ))
  }

  sym_row <- unname(sym_map[clean])
  ent_row <- unname(ent_map[clean])
  sym_row[is.na(sym_row)] <- ""
  ent_row[is.na(ent_row)] <- ""
  mapped_symbol <- nzchar(raw_trim) & nzchar(sym_row)
  mapped_entrez <- nzchar(raw_trim) & nzchar(ent_row)
  # Keep a stable non-empty symbol column for downstream tools/tests when an
  # identifier has no human annotation (e.g. demo/probe IDs): fall back to the
  # original trimmed identifier.
  sym_row[!mapped_symbol] <- raw_trim[!mapped_symbol]
  type_row <- unname(type_map[clean])
  type_row[is.na(type_row) | !nzchar(raw_trim)] <- "unmapped"
  n_nonempty <- sum(nzchar(raw_trim))
  if (have_annotation && n_nonempty > 0L && sum(mapped_symbol) / n_nonempty < 0.5) {
    warnings <- c(warnings, sprintf(
      "low gene ID mapping fraction (%.1f%% symbol, %.1f%% EntrezID); check species (human org.Hs.eg.db) or identifier type",
      100 * sum(mapped_symbol) / n_nonempty,
      100 * sum(mapped_entrez) / n_nonempty
    ))
  }
  out_df <- data.frame(
    gene = raw,
    genesymbol = sym_row,
    entrezid = ent_row,
    source_type = type_row,
    symbol_mapped = mapped_symbol,
    entrez_mapped = mapped_entrez,
    stringsAsFactors = FALSE
  )
  type_counts <- as.list(base::table(type_row[nzchar(raw_trim)]))
  list(
    table = out_df,
    warnings = warnings,
    n_genes = length(raw),
    n_nonempty = n_nonempty,
    n_symbol_mapped = sum(mapped_symbol),
    n_entrez_mapped = sum(mapped_entrez),
    symbol_mapped_fraction = if (n_nonempty > 0L) round(sum(mapped_symbol) / n_nonempty, 4) else 0,
    entrez_mapped_fraction = if (n_nonempty > 0L) round(sum(mapped_entrez) / n_nonempty, 4) else 0,
    source_types = type_counts,
    unmapped_examples = as.list(utils::head(unique(raw_trim[nzchar(raw_trim) & !mapped_symbol]), 10L))
  )
}

# --------------------------------------------------------------------------
# Core entry point
# --------------------------------------------------------------------------

# --------------------------------------------------------------------------
# Design-aware helpers (v1: paired fixed subject, batch covariate, multi-contrast)
# --------------------------------------------------------------------------

.rda_norm <- function(x) gsub("[^0-9a-z一-鿿]+", "", tolower(trimws(as.character(x))))

.rda_alias_sets <- list(
  batch = c("batch","plate","run","lane","center","site","批次","测序批次","板"),
  subject = c("subject","subjectid","subject_id","patient","patientid","patient_id","donor","donorid","donor_id",
              "pair","pairid","pair_id","individual","individualid","individual_id","受试者","病人","患者","个体","配对"),
  technical = c("technicalreplicate","technical_replicate","technicalreplicateid","technical_replicate_id",
                "techreplicate","tech_replicate","techrep","tech_rep","technicalrep","technical_rep"),
  biological = c("biologicalsample","biological_sample","biologicalsampleid","biological_sample_id",
                 "biologicalunit","biological_unit","biologicalunitid","biological_unit_id","biosample","biosampleid","biosample_id"),
  replicate_type = c("replicatetype","replicate_type"),
  timepoint = c("timepoint","time_point","visit","visitday","visit_day","day","week","month","timeseries","time_series","longitudinal","时间点","随访时间")
)

.rda_find_meta_col <- function(header, aliases) {
  nh <- vapply(header, .rda_norm, character(1))
  na <- vapply(aliases, .rda_norm, character(1))
  for (i in seq_along(header)) {
    if (nh[[i]] %in% na) return(header[[i]])
  }
  NULL
}

.rda_parse_contrasts <- function(params, levels) {
  raw <- params$contrasts
  vals <- character(0)
  if (!is.null(raw)) {
    if (is.list(raw)) raw <- unlist(raw, use.names = FALSE)
    if (is.character(raw) && length(raw) == 1L && grepl("^\\s*\\[", raw[1])) {
      parsed <- tryCatch(jsonlite::fromJSON(raw[1]), error = function(e) NULL)
      if (is.character(parsed)) raw <- parsed
    }
    if (is.character(raw)) vals <- trimws(raw)
  }
  scalar <- if (!is.null(params$contrast)) trimws(as.character(params$contrast)[1]) else ""
  if (nzchar(scalar)) {
    if (length(vals) == 0L) {
      vals <- scalar
    } else if (!any(vapply(vals, function(v) identical(.rda_norm(v), .rda_norm(scalar)), logical(1)))) {
      vals <- c(scalar, vals)
    }
  }
  vals <- vals[nzchar(vals)]
  if (length(vals) == 0L) stop("missing contrast/contrasts definition (expected A_vs_B)")
  out <- list()
  seen <- character(0)
  for (raw_c in vals) {
    parts <- strsplit(raw_c, "_vs_", fixed = TRUE)[[1]]
    if (length(parts) != 2L) stop(sprintf("bad contrast %s (expected A_vs_B)", raw_c))
    num <- .rda_resolve_group_level(parts[1], levels)
    den <- .rda_resolve_group_level(parts[2], levels)
    if (is.null(num) || is.null(den)) {
      stop(sprintf("contrast %s does not match group levels: %s", raw_c, paste(levels, collapse = ", ")))
    }
    if (identical(num, den)) stop(sprintf("contrast %s numerator and denominator are identical", raw_c))
    key <- paste0(num, "_vs_", den)
    if (key %in% seen) next
    seen <- c(seen, key)
    out[[length(out) + 1L]] <- list(
      contrast = raw_c,
      numerator = num,
      denominator = den,
      reference_level = den,
      log2fc_direction = sprintf("logFC > 0 means %s up relative to %s", num, den)
    )
  }
  out
}

.rda_contrast_vector <- function(design_cols, numerator, denominator, model_reference) {
  vec <- stats::setNames(numeric(length(design_cols)), design_cols)
  if (!identical(numerator, model_reference)) {
    nm <- paste0("condition", make.names(numerator))
    if (!(nm %in% design_cols)) stop(sprintf("cannot locate condition coefficient for %s (design: %s)", numerator, paste(design_cols, collapse = ", ")))
    vec[[nm]] <- vec[[nm]] + 1
  }
  if (!identical(denominator, model_reference)) {
    nm <- paste0("condition", make.names(denominator))
    if (!(nm %in% design_cols)) stop(sprintf("cannot locate condition coefficient for %s (design: %s)", denominator, paste(design_cols, collapse = ", ")))
    vec[[nm]] <- vec[[nm]] - 1
  }
  if (all(abs(vec) < 1e-12)) stop("contrast vector is zero / not estimable")
  vec
}

.rda_build_design <- function(group_df, g_sample, g_group, params, contrasts, warnings) {
  header <- colnames(group_df)
  norm_header <- vapply(header, .rda_norm, character(1))
  pick_param_col <- function(param_key, aliases) {
    raw <- if (!is.null(params[[param_key]])) trimws(as.character(params[[param_key]])[1]) else ""
    if (nzchar(raw)) {
      if (.rda_norm(raw) %in% c("none","off","false","no","无")) return(NULL)
      if (raw %in% header) return(raw)
      hit <- header[norm_header == .rda_norm(raw)]
      if (length(hit)) return(hit[1])
      stop(sprintf("%s=%s not found in group metadata columns: %s", param_key, raw, paste(header, collapse = ", ")))
    }
    .rda_find_meta_col(header, aliases)
  }
  tech_col <- .rda_find_meta_col(header, .rda_alias_sets$technical)
  bio_col <- .rda_find_meta_col(header, .rda_alias_sets$biological)
  rep_type_col <- .rda_find_meta_col(header, .rda_alias_sets$replicate_type)
  timepoint_col <- .rda_find_meta_col(header, .rda_alias_sets$timepoint)
  technical_present <- !is.null(tech_col) || (!is.null(rep_type_col) && any(grepl("tech|技术", tolower(as.character(group_df[[rep_type_col]])), ignore.case = TRUE)))
  if (technical_present) {
    unit_col <- if (!is.null(bio_col)) bio_col else NULL
    bio_n <- NULL
    if (!is.null(unit_col)) {
      bio_n <- lapply(levels_all <- sort(unique(g_group)), function(lv) length(unique(as.character(group_df[[unit_col]][g_group == lv]))))
      names(bio_n) <- levels_all
    }
    stop(sprintf(paste0("technical replicates detected (column: %s); v1 does not treat technical replicates as independent ",
                        "biological replicates and requires explicit reduction/aggregation before DE (biological n: %s)"),
                 if (!is.null(tech_col)) tech_col else rep_type_col,
                 if (is.null(bio_n)) "unknown (missing biological_sample_id)" else paste(names(bio_n), unlist(bio_n), sep="=", collapse=", ")))
  }
  if (!is.null(timepoint_col) && any(nzchar(as.character(group_df[[timepoint_col]])))) {
    stop(sprintf("timepoint/longitudinal metadata column %s detected; v1 does not support time-series/longitudinal/mixed-effects designs", timepoint_col))
  }
  subject_col <- pick_param_col("subject_column", .rda_alias_sets$subject)
  batch_col <- pick_param_col("batch_column", .rda_alias_sets$batch)
  paired <- FALSE
  subject_values <- NULL
  if (!is.null(subject_col)) {
    sv <- as.character(group_df[[subject_col]])
    subject_values <- sv
    tab <- table(sv, g_group)
    multi_subject <- rownames(tab)[rowSums(tab > 0) > 1]
    if (length(multi_subject) > 0L) {
      max_levels <- max(rowSums(tab > 0))
      dup_same <- any(apply(tab, 1, function(row) any(row > 1)))
      if (max_levels > 2L) stop(sprintf("subject column %s has a subject with more than 2 condition levels; v1 only supports complete two-condition paired fixed subject effect", subject_col))
      if (dup_same) stop(sprintf("subject column %s has repeated observations in the same condition without technical replicate labels; v1 does not support this repeated-measures design", subject_col))
      expected <- sort(unique(g_group))
      incomplete <- rownames(tab)[rowSums(tab > 0) < length(expected)]
      if (length(incomplete) > 0L) stop(sprintf("incomplete pairing in subject column %s: subjects %s missing condition(s) among %s; each subject must have both conditions", subject_col, paste(head(incomplete, 10), collapse = ", "), paste(expected, collapse = ", ")))
      paired <- TRUE
    }
  }
  model_ref <- contrasts[[1]]$denominator
  cond_levels <- c(model_ref, sort(setdiff(unique(g_group), model_ref)))
  groups <- factor(g_group, levels = cond_levels)
  meta <- data.frame(row.names = g_sample)
  meta$condition <- groups
  terms <- character(0)
  if (paired) {
    meta$subject <- factor(subject_values)
    terms <- c(terms, "subject")
  }
  batch_table <- NULL
  batch_term <- FALSE
  if (!is.null(batch_col)) {
    bv <- as.character(group_df[[batch_col]])
    blevels <- sort(unique(bv[nzchar(bv)]))
    if (length(blevels) < 2L) {
      warnings <- c(warnings, sprintf("batch column %s has a single level; no batch covariate term added", batch_col))
    } else {
      batch_term <- TRUE
      meta$batch <- factor(bv, levels = blevels)
      terms <- c(terms, "batch")
      bt <- table(meta$batch, groups)
      batch_table <- lapply(seq_len(nrow(bt)), function(i) {
        row <- as.list(as.integer(bt[i, ])); names(row) <- colnames(bt); row
      })
      names(batch_table) <- rownames(bt)
      cells <- as.integer(bt)
      if (any(cells == 0) || length(unique(cells)) > 1L) {
        warnings <- c(warnings, sprintf("Batch x Condition is unbalanced (allowed if full rank and contrast estimable); distribution: %s", jsonlite::toJSON(batch_table, auto_unbox = TRUE)))
      }
    }
  }
  terms <- c(terms, "condition")
  design_formula <- stats::as.formula(paste("~", paste(terms, collapse = " + ")))
  design <- stats::model.matrix(design_formula, data = meta)
  colnames(design) <- make.names(colnames(design))
  rank <- qr(design)$rank
  if (rank < ncol(design)) {
    stop(sprintf("design matrix is rank deficient (rank=%d < columns=%d; columns=%s): condition effect is not estimable (e.g. condition and batch fully confounded); v1 blocks DE and exploratory override is not allowed", rank, ncol(design), paste(colnames(design), collapse=", ")))
  }
  residual_df <- nrow(meta) - rank
  if (residual_df <= 0) stop(sprintf("residual degrees of freedom = %d <= 0; cannot perform differential inference", residual_df))
  if (residual_df <= 2) warnings <- c(warnings, sprintf("residual degrees of freedom = %d (1-2): low residual df; interpret model diagnostics and uncertainty cautiously", residual_df))
  for (cm in contrasts) {
    .rda_contrast_vector(colnames(design), cm$numerator, cm$denominator, model_ref)
  }
  if (paired) {
    bio_n <- vapply(cond_levels, function(lv) length(unique(subject_values[g_group == lv])), integer(1))
  } else {
    bio_n <- as.integer(table(groups))
    names(bio_n) <- cond_levels
  }
  compared <- unique(unlist(lapply(contrasts, function(cm) c(cm$numerator, cm$denominator))))
  low <- bio_n[compared]
  if (any(low <= 1L)) {
    stop(sprintf("at least one compared group has only 1 independent biological replicate (biological n by group: %s); confirmatory differential inference is blocked (descriptive analysis only)", paste(names(bio_n), bio_n, sep="=", collapse=", ")))
  }
  if (any(low == 2L)) {
    warnings <- c(warnings, sprintf("low biological replication: compared group(s) with n=2 (%s; biological n by group: %s)", paste(names(low)[low == 2L], collapse=", "), paste(names(bio_n), bio_n, sep="=", collapse=", ")))
  }
  limitations <- character(0)
  if (all(low >= 3L)) {
    limitations <- c(limitations, "biological n >= 3 does not guarantee sufficient statistical power; effect size, dispersion and design still determine power")
  }
  design_kind <- if (paired && batch_term) "paired_batch" else if (paired) "paired" else if (batch_term) "batch_covariate" else "independent"
  list(
    meta = meta, groups = groups, design = design, design_formula = design_formula,
    design_kind = design_kind,
    design_columns = colnames(design), design_rank = rank, residual_df = residual_df,
    paired = paired, subject_column = if (paired) subject_col else NULL,
    batch_column = if (batch_term) batch_col else NULL, batch_condition_table = batch_table,
    model_reference = model_ref, condition_levels = cond_levels,
    biological_n_by_group = as.list(bio_n), limitations = limitations,
    warnings = warnings
  )
}

.rda_make_de_summary <- function(res_df, cm, method, requested_method, expression_type,
                                 inference_type, requested_inference, padj_cut, lfc_cut,
                                 n_filtered, warnings, design_info, dispersion_fit,
                                 highlight_genes, include_meta = TRUE) {
  sig <- !is.na(res_df$padj) & res_df$padj < padj_cut & abs(res_df$logFC) > lfc_cut
  n_up <- sum(sig & res_df$logFC > 0, na.rm = TRUE)
  n_down <- sum(sig & res_df$logFC < 0, na.rm = TRUE)
  highlight_candidates <- unique(c(
    res_df$gene,
    if ("genesymbol" %in% names(res_df)) as.character(res_df$genesymbol) else character(0)
  ))
  highlight_candidates <- highlight_candidates[!is.na(highlight_candidates) & nzchar(highlight_candidates)]
  highlight_matched <- intersect(highlight_genes, highlight_candidates)
  out <- list(
    method = method,
    requested_method = requested_method,
    contrast = cm$contrast,
    numerator = cm$numerator,
    denominator = cm$denominator,
    reference_level = cm$reference_level,
    model_reference_level = design_info$model_reference,
    log2fc_direction = cm$log2fc_direction,
    fdr_scope = "within_contrast_bh",
    fdr_method = "BH",
    treatment = cm$numerator,
    control = cm$denominator,
    expression_type = expression_type,
    inference_type = inference_type,
    requested_inference_type = requested_inference,
    padj_cutoff = padj_cut,
    lfc_cutoff = lfc_cut,
    n_tested = nrow(res_df),
    n_significant = as.integer(n_up + n_down),
    n_up = as.integer(n_up),
    n_down = as.integer(n_down),
    n_filtered = as.integer(n_filtered),
    top_genes = as.list(head(res_df$gene, 10L)),
    top_significant_genes = as.list(head(res_df$gene[sig], 10L)),
    logfc_range = if (any(is.finite(res_df$logFC))) as.list(range(res_df$logFC, na.rm = TRUE)) else NULL,
    padj_min = if (any(is.finite(res_df$padj))) min(res_df$padj, na.rm = TRUE) else NULL,
    highlight_genes_requested = as.list(highlight_genes),
    highlight_genes_matched = as.list(highlight_matched),
    highlight_genes_missing = as.list(setdiff(highlight_genes, highlight_candidates)),
    design_kind = design_info$design_kind,
    design_formula = paste(deparse(design_info$design_formula), collapse = ""),
    formula = paste(deparse(design_info$design_formula), collapse = ""),
    design_columns = as.list(design_info$design_columns),
    design_rank = design_info$design_rank,
    residual_df = design_info$residual_df,
    paired = design_info$paired,
    subject_column = design_info$subject_column,
    batch_column = design_info$batch_column,
    batch_condition_table = design_info$batch_condition_table,
    biological_n_by_group = design_info$biological_n_by_group,
    limitations = as.list(design_info$limitations),
    dispersion_fit = dispersion_fit,
    warnings = as.list(warnings),
    software = list(
      r_version = paste(R.version$major, R.version$minor, sep = "."),
      packages = list(
        edgeR = .rda_pkg_version("edgeR"),
        limma = .rda_pkg_version("limma"),
        DESeq2 = .rda_pkg_version("DESeq2")
      )
    )
  )
  out
}

.rda_plot_volcano <- function(res_df, cm, method, padj_cut, lfc_cut, out_path,
                              params, highlight_genes, style_meta = NULL) {
  sig <- !is.na(res_df$padj) & res_df$padj < padj_cut & abs(res_df$logFC) > lfc_cut
  n_up <- sum(sig & res_df$logFC > 0, na.rm = TRUE)
  n_down <- sum(sig & res_df$logFC < 0, na.rm = TRUE)
  label_genes <- if ("genesymbol" %in% names(res_df)) {
    sym <- as.character(res_df$genesymbol)
    ifelse(!is.na(sym) & nzchar(sym), sym, as.character(res_df$gene))
  } else {
    as.character(res_df$gene)
  }
  highlight_matched <- intersect(highlight_genes, unique(c(res_df$gene, label_genes)))
  p <- res_df$pvalue
  pos <- p[is.finite(p) & p > 0]
  floor_p <- if (length(pos)) min(pos) else .Machine$double.eps
  p[!is.finite(p) | p <= 0] <- floor_p
  y <- -log10(p)
  style <- bioa_style_from_params(params)
  plot_df <- data.frame(
    gene = label_genes,
    orig_gene = res_df$gene,
    logFC = res_df$logFC,
    neglog10p = y,
    direction = ifelse(sig, ifelse(res_df$logFC > 0, "Up", "Down"), "NS"),
    stringsAsFactors = FALSE
  )
  plot_df <- plot_df[is.finite(plot_df$logFC) & is.finite(plot_df$neglog10p), , drop = FALSE]
  plot_df$direction <- factor(plot_df$direction, levels = c("Up", "Down", "NS"))
  sem <- bioa_semantic_colors(style$palette)
  plot_obj <- ggplot2::ggplot(plot_df,
                       ggplot2::aes(x = logFC, y = neglog10p, colour = direction)) +
    ggplot2::geom_point(size = 1.5, alpha = 0.8) +
    ggplot2::scale_colour_manual(
      values = c(Up = sem[["up"]], Down = sem[["down"]], NS = sem[["ns"]]),
      labels = c(Up = sprintf("Up (%d)", n_up),
                 Down = sprintf("Down (%d)", n_down), NS = "NS"),
      drop = FALSE) +
    ggplot2::geom_vline(xintercept = c(-lfc_cut, lfc_cut), linetype = 2, colour = "grey40") +
    ggplot2::geom_hline(yintercept = -log10(padj_cut), linetype = 2, colour = "grey40") +
    ggplot2::labs(x = sprintf("log2 fold change (%s / %s)", cm$numerator, cm$denominator),
                  y = "-log10(p-value)", colour = NULL,
                  title = sprintf("Volcano: %s (%s)", cm$contrast, method)) +
    bioa_theme_from_params(params)
  hl <- plot_df[
    toupper(plot_df$gene) %in% toupper(highlight_matched) |
      toupper(plot_df$orig_gene) %in% toupper(highlight_matched),
    , drop = FALSE
  ]
  if (nrow(hl)) {
    if (requireNamespace("ggrepel", quietly = TRUE)) {
      plot_obj <- plot_obj + ggrepel::geom_text_repel(
        data = hl, ggplot2::aes(label = gene), size = style$label_size,
        show.legend = FALSE, max.overlaps = Inf)
    } else {
      plot_obj <- plot_obj + ggplot2::geom_text(
        data = hl, ggplot2::aes(label = gene), size = style$label_size,
        vjust = -0.8, check_overlap = TRUE, show.legend = FALSE)
    }
  }
  bioa_save_from_params(plot_obj, out_path, params)
  invisible(NULL)
}

run_de <- function(inputs, params, output_dir) {
  dup_policy <- if (!is.null(params$duplicate_gene_policy)) as.character(params$duplicate_gene_policy)[1] else "error"
  counts <- .rda_read_counts(inputs$counts, duplicate_policy = dup_policy, gene_annotation = inputs$gene_annotation)
  group_df <- .rda_read_table(inputs$group)
  if (!is.matrix(counts) || !is.numeric(counts)) {
    stop("counts matrix must be numeric (check the first column is a gene id)")
  }
  cn <- tolower(colnames(group_df))
  need <- c("sample", "group")
  if (!all(need %in% cn)) {
    stop(sprintf("group table must have columns sample/group; found: %s", paste(colnames(group_df), collapse = ", ")))
  }
  g_sample <- as.character(group_df[[match("sample", cn)]])
  g_group <- as.character(group_df[[match("group", cn)]])
  if (anyDuplicated(g_sample)) stop("duplicate sample ids in group table")
  if (!all(g_sample %in% colnames(counts))) {
    stop(sprintf("group samples missing from counts columns: %s", paste(setdiff(g_sample, colnames(counts)), collapse = ", ")))
  }
  counts <- counts[, g_sample, drop = FALSE]
  levels_all <- sort(unique(g_group))
  if (length(levels_all) < 2L) stop("group must have at least two levels")

  contrasts_list <- .rda_parse_contrasts(params, levels_all)
  expression_type <- tolower(as.character(params$expression_type)[1])
  is_counts <- expression_type %in% c("counts", "")
  requested_inference <- as.character(params$inference_type)[1]
  inference_type <- if (is_counts) requested_inference else "exploratory"
  requested_method <- tolower(as.character(params$method)[1])
  method <- requested_method
  if (method %in% c("auto", "", "recommend")) {
    method <- if (is_counts) {
      if (requireNamespace("DESeq2", quietly = TRUE)) "deseq2" else "edger"
    } else "limma"
  }
  warnings <- character(0)
  if (!is_counts && method %in% c("edger", "deseq2")) {
    warnings <- c(warnings, sprintf(
      paste0(
        "非 counts 输入（expression_type=%s）但用户显式指定 method=%s；保留该 method，",
        "count-based assumptions apply and results are 探索性 only. ",
        "non-count input (expression_type=%s) with explicit method=%s."
      ),
      expression_type, method, expression_type, method))
    if (any(counts < 0, na.rm = TRUE)) {
      stop(sprintf(paste0(
        "explicit method=%s requires non-negative counts but matrix has negative values ",
        "(expression_type=%s); 未自动改用 limma (method=%s kept; use limma or non-negative input)"
      ), method, expression_type, method))
    }
  }

  min_count <- as.numeric(params$min_count)[1]
  compared_levels <- unique(unlist(lapply(contrasts_list, function(cm) c(cm$numerator, cm$denominator))))
  compared_g <- g_group[g_group %in% compared_levels]
  min_n <- if (length(compared_g)) min(table(factor(compared_g, levels = compared_levels))) else min(table(g_group))
  is_log_scale <- expression_type %in% c("logcpm", "log2cpm", "log2-cpm")
  if (is_counts) {
    keep <- rowSums(counts >= min_count, na.rm = TRUE) >= max(1L, min_n)
  } else if (is_log_scale) {
    storage.mode(counts) <- "double"
    keep <- rowSums(is.finite(counts), na.rm = TRUE) == ncol(counts)
  } else {
    storage.mode(counts) <- "double"
    keep <- rowSums(counts > 0, na.rm = TRUE) >= max(1L, min_n)
  }
  counts_f <- counts[keep, , drop = FALSE]
  if (nrow(counts_f) < 10L) stop("fewer than 10 genes remain after filtering; check the expression matrix")

  design_info <- .rda_build_design(group_df, g_sample, g_group, params, contrasts_list, warnings)
  warnings <- design_info$warnings
  gene_map_info <- .rda_map_gene_ids(rownames(counts_f))
  warnings <- c(warnings, gene_map_info$warnings)
  gene_mapping_summary <- list(
    annotation = "org.Hs.eg.db",
    n_genes = gene_map_info$n_genes,
    n_nonempty = gene_map_info$n_nonempty,
    n_symbol_mapped = gene_map_info$n_symbol_mapped,
    n_entrez_mapped = gene_map_info$n_entrez_mapped,
    symbol_mapped_fraction = gene_map_info$symbol_mapped_fraction,
    entrez_mapped_fraction = gene_map_info$entrez_mapped_fraction,
    source_types = gene_map_info$source_types,
    unmapped_examples = gene_map_info$unmapped_examples
  )
  meta <- design_info$meta
  groups <- design_info$groups
  model_reference <- design_info$model_reference
  design_formula <- design_info$design_formula
  design <- design_info$design
  dispersion_fit <- list(type = "default", reason = NULL)
  res_list <- list()
  contrast_meta <- list()

  if (!is_counts && method == "limma") {
    if (!requireNamespace("limma", quietly = TRUE)) stop("package 'limma' is not installed")
    x <- if (is_log_scale) counts_f else log2(counts_f + 1)
    fit <- limma::lmFit(x, design)
    for (cm in contrasts_list) {
      vec <- .rda_contrast_vector(colnames(design), cm$numerator, cm$denominator, model_reference)
      con <- matrix(vec, ncol = 1, dimnames = list(colnames(design), cm$contrast))
      fit2 <- limma::contrasts.fit(fit, con)
      fit2 <- limma::eBayes(fit2, trend = TRUE)
      tt <- limma::topTable(fit2, coef = 1, number = Inf, sort.by = "none")
      res_list[[cm$contrast]] <- data.frame(gene = rownames(tt), logFC = tt$logFC,
                                            pvalue = tt$P.Value, padj = tt$adj.P.Val, stringsAsFactors = FALSE)
      contrast_meta[[length(contrast_meta) + 1L]] <- cm
    }
  } else if (method == "deseq2") {
    if (!requireNamespace("DESeq2", quietly = TRUE)) stop("package 'DESeq2' is not installed")
    col_data <- meta
    dds <- DESeq2::DESeqDataSetFromMatrix(countData = round(counts_f), colData = col_data, design = design_formula)
    dds <- tryCatch(
      DESeq2::DESeq(dds, quiet = TRUE),
      error = function(e) {
        msg <- conditionMessage(e)
        if (grepl("dispersion", msg, ignore.case = TRUE) || grepl("fitType", msg, ignore.case = TRUE)) {
          dispersion_fit <<- list(type = "gene_wise_fallback", reason = msg)
          dds <<- DESeq2::estimateSizeFactors(dds)
          dds <<- DESeq2::estimateDispersionsGeneEst(dds)
          DESeq2::dispersions(dds) <<- S4Vectors::mcols(dds)$dispGeneEst
          dds <<- DESeq2::nbinomWaldTest(dds, quiet = TRUE)
          return(dds)
        }
        stop(e)
      }
    )
    if (identical(dispersion_fit$type, "gene_wise_fallback")) {
      warnings <- c(warnings, paste0(
        "DESeq2 dispersion-fit fallback (separate from low-power diagnostics): ",
        "gene-wise dispersion estimates were used (dispGeneEst) after DESeq() fit error: ",
        dispersion_fit$reason
      ))
    }
    for (cm in contrasts_list) {
      res <- DESeq2::results(dds, contrast = c("condition", cm$numerator, cm$denominator))
      res_list[[cm$contrast]] <- data.frame(gene = rownames(res), logFC = res$log2FoldChange,
                                            pvalue = res$pvalue, padj = res$padj, stringsAsFactors = FALSE)
      contrast_meta[[length(contrast_meta) + 1L]] <- cm
    }
  } else if (method == "edger") {
    if (!requireNamespace("edgeR", quietly = TRUE)) stop("package 'edgeR' is not installed")
    y <- edgeR::DGEList(counts = round(counts_f), group = groups)
    y <- edgeR::calcNormFactors(y)
    y <- edgeR::estimateDisp(y, design)
    fit <- edgeR::glmQLFit(y, design)
    for (cm in contrasts_list) {
      vec <- .rda_contrast_vector(colnames(design), cm$numerator, cm$denominator, model_reference)
      qlf <- edgeR::glmQLFTest(fit, contrast = vec)
      tt <- edgeR::topTags(qlf, n = Inf, sort.by = "none")$table
      res_list[[cm$contrast]] <- data.frame(gene = rownames(tt), logFC = tt$logFC,
                                            pvalue = tt$PValue, padj = tt$FDR, stringsAsFactors = FALSE)
      contrast_meta[[length(contrast_meta) + 1L]] <- cm
    }
  } else if (method %in% c("limma", "limma-voom", "voom")) {
    if (!requireNamespace("limma", quietly = TRUE)) stop("package 'limma' is not installed")
    if (!requireNamespace("edgeR", quietly = TRUE)) stop("package 'edgeR' is not installed")
    y <- edgeR::DGEList(counts = round(counts_f), group = groups)
    y <- edgeR::calcNormFactors(y)
    v <- limma::voom(y, design, plot = FALSE)
    fit <- limma::lmFit(v, design)
    for (cm in contrasts_list) {
      vec <- .rda_contrast_vector(colnames(design), cm$numerator, cm$denominator, model_reference)
      con <- matrix(vec, ncol = 1, dimnames = list(colnames(design), cm$contrast))
      fit2 <- limma::contrasts.fit(fit, con)
      fit2 <- limma::eBayes(fit2)
      tt <- limma::topTable(fit2, coef = 1, number = Inf, sort.by = "none")
      res_list[[cm$contrast]] <- data.frame(gene = rownames(tt), logFC = tt$logFC,
                                            pvalue = tt$P.Value, padj = tt$adj.P.Val, stringsAsFactors = FALSE)
      contrast_meta[[length(contrast_meta) + 1L]] <- cm
    }
  } else {
    stop(sprintf("unsupported method %s (use deseq2 / edger / limma)", method))
  }

  padj_cut <- as.numeric(params$padj_cutoff)[1]
  lfc_cut <- as.numeric(params$lfc_cutoff)[1]
  highlight_genes <- bioa_parse_highlight_genes(params)
  style_meta <- NULL
  if (exists("bioa_style_summary", mode = "function")) style_meta <- bioa_style_summary(params)
  primary_summary <- NULL
  manifest_contrasts <- list()
  multi <- length(contrast_meta) > 1L
  for (i in seq_along(contrast_meta)) {
    cm <- contrast_meta[[i]]
    res_df <- res_list[[cm$contrast]]
    res_df$padj[!is.finite(res_df$padj)] <- NA
    res_df$pvalue[!is.finite(res_df$pvalue)] <- NA
    res_df <- res_df[order(res_df$padj, res_df$pvalue, na.last = TRUE), , drop = FALSE]
    map_idx <- match(res_df$gene, gene_map_info$table$gene)
    res_df$genesymbol <- gene_map_info$table$genesymbol[map_idx]
    res_df$entrezid <- gene_map_info$table$entrezid[map_idx]
    res_df <- res_df[, c("gene", "genesymbol", "entrezid", "logFC", "pvalue", "padj"), drop = FALSE]
    rownames(res_df) <- NULL
    summ <- .rda_make_de_summary(
      res_df, cm, method = method, requested_method = requested_method,
      expression_type = expression_type, inference_type = inference_type,
      requested_inference = requested_inference, padj_cut = padj_cut, lfc_cut = lfc_cut,
      n_filtered = nrow(counts) - nrow(counts_f), warnings = warnings,
      design_info = design_info, dispersion_fit = dispersion_fit,
      highlight_genes = highlight_genes
    )
    summ$gene_id_mapping <- gene_mapping_summary
    if (i == 1L) {
      .rda_write_csv(res_df[, c("gene", "genesymbol", "entrezid", "logFC", "pvalue", "padj")], file.path(output_dir, "DE_result.csv"))
      .rda_plot_volcano(res_df, cm, method, padj_cut, lfc_cut, file.path(output_dir, "volcano.png"), params, highlight_genes, style_meta)
      primary_summary <- summ
      primary_summary$style <- style_meta
      primary_summary$figures <- list(list(file = "volcano.png", format = "png"))
    }
    if (multi) {
      cid <- gsub("^_+|_+$", "", gsub("[^A-Za-z0-9_.-]+", "_", cm$contrast))
      if (!nzchar(cid)) cid <- paste0("contrast_", i)
      cdir <- file.path(output_dir, "contrasts", cid)
      .rda_ensure_dir(cdir)
      .rda_write_csv(res_df[, c("gene", "genesymbol", "entrezid", "logFC", "pvalue", "padj")], file.path(cdir, "DE_result.csv"))
      .rda_plot_volcano(res_df, cm, method, padj_cut, lfc_cut, file.path(cdir, "volcano.png"), params, highlight_genes, style_meta)
      summ$style <- style_meta
      summ$figures <- list(list(file = "volcano.png", format = "png"))
      summ$is_multi_contrast <- TRUE
      summ$contrast_count <- length(contrast_meta)
      .rda_write_json(summ, file.path(cdir, "de_summary.json"))
      manifest_contrasts[[length(manifest_contrasts) + 1L]] <- list(
        contrast_id = cid,
        contrast = cm$contrast,
        numerator = cm$numerator,
        denominator = cm$denominator,
        reference_level = cm$reference_level,
        model_reference_level = model_reference,
        log2fc_direction = cm$log2fc_direction,
        fdr_scope = "within_contrast_bh",
        fdr_method = "BH",
        result_csv = file.path("outputs", "contrasts", cid, "DE_result.csv"),
        summary_json = file.path("outputs", "contrasts", cid, "de_summary.json"),
        figure_png = file.path("outputs", "contrasts", cid, "volcano.png"),
        summary = summ
      )
    }
  }
  if (multi) {
    primary_summary$is_multi_contrast <- TRUE
    primary_summary$contrast_count <- length(contrast_meta)
    primary_summary$contrasts <- lapply(manifest_contrasts, function(x) {
      list(contrast_id = x$contrast_id, contrast = x$contrast,
           numerator = x$numerator, denominator = x$denominator,
           reference_level = x$reference_level, model_reference_level = x$model_reference_level,
           log2fc_direction = x$log2fc_direction, fdr_scope = x$fdr_scope,
           fdr_method = x$fdr_method, result_csv = x$result_csv,
           summary_json = x$summary_json, figure_png = x$figure_png)
    })
    manifest <- list(
      manifest_version = "bioa.de_contrasts/v1",
      fdr_scope = "within_contrast_bh",
      fdr_method = "BH",
      method = method,
      expression_type = expression_type,
      inference_type = inference_type,
      design_kind = design_info$design_kind,
      design_formula = paste(deparse(design_formula), collapse = ""),
      formula = paste(deparse(design_formula), collapse = ""),
      contrasts = manifest_contrasts
    )
    .rda_write_json(manifest, file.path(output_dir, "contrasts", "multi_contrast_manifest.json"))
  } else {
    primary_summary$is_multi_contrast <- FALSE
    primary_summary$contrast_count <- 1L
    primary_summary$contrasts <- list()
  }
  .rda_write_json(primary_summary, file.path(output_dir, "de_summary.json"))
  cat(sprintf(
    "[DE] expression_type=%s inference_type=%s method=%s design=%s contrasts=%d\n",
    expression_type, inference_type, method, paste(deparse(design_formula), collapse=""), length(contrast_meta)))
  invisible(primary_summary)
}
