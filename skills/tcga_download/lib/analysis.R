# tcga_download :: core library
#
# Entry point: run_tcga_download(inputs, params, output_dir)
# Downloads open-access TCGA Gene Expression Quantification files from the GDC
# REST API for one TCGA project, saves one file per sample named by its TCGA
# sample barcode, and writes sample metadata + a download manifest.

.tcga_strip_slash <- function(x) sub("/+$", "", as.character(x)[1])

.tcga_first <- function(x, default) {
  if (is.null(x) || !length(x) || is.na(x[1])) return(default)
  as.character(x[1])
}

.tcga_safe_name <- function(name) {
  if (is.na(name) || !nzchar(name)) return(FALSE)
  if (name %in% c(".", "..")) return(FALSE)
  if (startsWith(name, ".")) return(FALSE)
  if (grepl("[/\\\\\r\n\t]", name)) return(FALSE)
  TRUE
}

.tcga_get_json <- function(url, timeout_sec = 120, attempts = 2L) {
  old <- getOption("timeout")
  options(timeout = max(5, as.numeric(timeout_sec)))
  on.exit(options(timeout = old), add = TRUE)
  last_err <- NULL
  for (attempt in seq_len(attempts)) {
    parsed <- tryCatch({
      con <- url(url, open = "rt", encoding = "UTF-8")
      on.exit(try(close(con), silent = TRUE), add = TRUE)
      txt <- paste(
        withCallingHandlers(
          readLines(con, warn = FALSE),
          warning = function(w) invokeRestart("muffleWarning")
        ),
        collapse = "\n"
      )
      close(con)
      jsonlite::fromJSON(txt, simplifyVector = FALSE)
    }, error = function(e) {
      last_err <<- conditionMessage(e)
      NULL
    })
    if (!is.null(parsed)) return(parsed)
    if (attempt < attempts) Sys.sleep(min(2, attempt))
  }
  stop(sprintf("failed to fetch JSON from %s: %s", url,
               if (is.null(last_err)) "unknown error" else last_err), call. = FALSE)
}

.tcga_download_file <- function(url, dest, timeout_sec = 600, max_bytes = Inf,
                                expected_bytes = NA_real_, attempts = 2L) {
  dir.create(dirname(dest), recursive = TRUE, showWarnings = FALSE)
  if (!is.na(expected_bytes) && expected_bytes > max_bytes) {
    stop(sprintf("file exceeds size cap (%.1f MiB > %.1f MiB): %s",
                 expected_bytes / 1024^2, max_bytes / 1024^2, url), call. = FALSE)
  }
  old <- getOption("timeout")
  options(timeout = max(5, as.numeric(timeout_sec)))
  on.exit(options(timeout = old), add = TRUE)
  last_err <- NULL
  for (attempt in seq_len(attempts)) {
    if (file.exists(dest)) unlink(dest)
    ok <- tryCatch({
      status <- utils::download.file(
        url, destfile = dest, mode = "wb", method = "libcurl", quiet = TRUE
      )
      if (!identical(as.integer(status), 0L)) {
        stop(sprintf("download.file returned status %s", status))
      }
      file.exists(dest) && file.info(dest)$size > 0
    }, error = function(e) {
      last_err <<- conditionMessage(e)
      FALSE
    }, warning = function(w) {
      last_err <<- conditionMessage(w)
      FALSE
    })
    if (isTRUE(ok)) {
      size <- file.info(dest)$size
      if (!is.na(expected_bytes) && size != expected_bytes) {
        last_err <- sprintf("incomplete download: got %s bytes, expected %s",
                            size, expected_bytes)
        unlink(dest)
      } else if (size > max_bytes) {
        last_err <- sprintf("file exceeds size cap (%.1f MiB > %.1f MiB)",
                            size / 1024^2, max_bytes / 1024^2)
        unlink(dest)
      } else {
        return(invisible(size))
      }
    }
    if (attempt < attempts) Sys.sleep(min(2, attempt))
  }
  if (file.exists(dest)) unlink(dest)
  stop(sprintf("failed to download %s: %s", url,
               if (is.null(last_err)) "unknown error" else last_err), call. = FALSE)
}

.tcga_write_csv <- function(df, path) {
  dir.create(dirname(path), recursive = TRUE, showWarnings = FALSE)
  utils::write.csv(df, path, row.names = FALSE, na = "", fileEncoding = "UTF-8")
}

.tcga_write_json <- function(obj, path) {
  js <- jsonlite::toJSON(obj, auto_unbox = TRUE, null = "null", na = "null",
                         digits = NA, pretty = TRUE)
  dir.create(dirname(path), recursive = TRUE, showWarnings = FALSE)
  writeLines(as.character(js), path, useBytes = TRUE)
}

.tcga_broad_group <- function(sample_type) {
  st <- tolower(trimws(as.character(sample_type)))
  if (is.na(st) || !nzchar(st)) return(NA_character_)
  if (grepl("normal", st, fixed = TRUE)) return("Normal")
  if (grepl("tumor|tumour|cancer|metastatic|recurrent|leukemia|lymphoma|sarcoma|glioma", st)) {
    return("Tumor")
  }
  "Other"
}

.tcga_query_entries <- function(base_url, project, workflow, fields, page_size = 10000L,
                                timeout_sec = 120) {
  filters <- list(
    op = "and",
    content = list(
      list(op = "in", content = list(field = "cases.project.project_id", value = list(project))),
      list(op = "in", content = list(field = "data_category", value = list("Transcriptome Profiling"))),
      list(op = "in", content = list(field = "data_type", value = list("Gene Expression Quantification"))),
      list(op = "in", content = list(field = "analysis.workflow_type", value = list(workflow))),
      list(op = "in", content = list(field = "access", value = list("open")))
    )
  )
  filters_json <- as.character(jsonlite::toJSON(filters, auto_unbox = TRUE, null = "null"))
  fields_enc <- utils::URLencode(paste(fields, collapse = ","), reserved = TRUE)
  filters_enc <- utils::URLencode(filters_json, reserved = TRUE)
  entries <- list()
  from <- 0L
  total <- NA_integer_
  repeat {
    url <- sprintf(
      "%s/files?filters=%s&fields=%s&format=JSON&size=%d&from=%d",
      base_url, filters_enc, fields_enc, as.integer(page_size), as.integer(from)
    )
    resp <- .tcga_get_json(url, timeout_sec = timeout_sec)
    data <- resp$data
    if (is.null(data)) stop("GDC /files response missing data field", call. = FALSE)
    hits <- data$hits
    if (is.null(hits)) hits <- list()
    pagination <- data$pagination
    if (!is.null(pagination$total)) {
      total <- suppressWarnings(as.integer(pagination$total))
      if (is.na(total)) total <- NA_integer_
    }
    if (!length(hits)) break
    for (hit in hits) {
      fid <- .tcga_first(hit$file_id, .tcga_first(hit$id, ""))
      fname <- .tcga_first(hit$file_name, "")
      md5 <- .tcga_first(hit$md5sum, "")
      fsize <- suppressWarnings(as.numeric(.tcga_first(hit$file_size, NA)))
      cases <- hit$cases
      sample_rows <- list()
      if (!is.null(cases)) {
        for (case in cases) {
          patient <- .tcga_first(case$submitter_id, "")
          samples <- case$samples
          if (!is.null(samples) && length(samples)) {
            for (s in samples) {
              sample_rows[[length(sample_rows) + 1L]] <- list(
                sample_barcode = .tcga_first(s$submitter_id, ""),
                sample_type = .tcga_first(s$sample_type, ""),
                patient_barcode = patient
              )
            }
          }
        }
      }
      if (!length(sample_rows)) {
        sample_rows <- list(list(
          sample_barcode = fid, sample_type = "", patient_barcode = ""
        ))
      }
      srow <- sample_rows[[1L]]
      entries[[length(entries) + 1L]] <- list(
        file_id = fid,
        file_name = fname,
        md5sum = md5,
        file_size = fsize,
        sample_barcode = srow$sample_barcode,
        patient_barcode = srow$patient_barcode,
        sample_type = srow$sample_type,
        n_samples_in_file = length(sample_rows)
      )
    }
    from <- from + length(hits)
    if (is.na(total) || from >= total) break
  }
  list(
    filters = filters,
    total = if (is.na(total)) length(entries) else total,
    entries = entries
  )
}

run_tcga_download <- function(inputs, params, output_dir) {
  dir.create(output_dir, recursive = TRUE, showWarnings = FALSE)
  warnings <- character(0)
  skipped <- list()
  total_bytes <- 0

  project <- toupper(trimws(as.character(params$project)[1]))
  if (is.na(project) || !grepl("^TCGA-[A-Z0-9]+$", project)) {
    stop(sprintf("invalid TCGA project ID: %s (expected TCGA-<CODE> e.g. TCGA-LUAD)", project), call. = FALSE)
  }
  workflow <- trimws(as.character(params$workflow)[1])
  allowed_workflows <- c("STAR - Counts", "HTSeq - Counts", "HTSeq - FPKM", "HTSeq - FPKM-UQ")
  if (!(workflow %in% allowed_workflows)) {
    stop(sprintf("unsupported workflow: %s", workflow), call. = FALSE)
  }
  base <- .tcga_strip_slash(params$base_url)
  if (!nzchar(base) || !grepl("^https?://", base)) {
    stop("base_url must be an http(s) URL", call. = FALSE)
  }
  sample_types_raw <- if (is.null(params$sample_types)) "" else as.character(params$sample_types)[1]
  if (is.na(sample_types_raw)) sample_types_raw <- ""
  wanted_types <- trimws(strsplit(sample_types_raw, ",", fixed = TRUE)[[1]])
  wanted_types <- wanted_types[nzchar(wanted_types)]
  max_files <- suppressWarnings(as.integer(params$max_files))
  if (is.na(max_files) || max_files < 0L) stop("max_files must be a non-negative integer", call. = FALSE)
  max_file_mb <- suppressWarnings(as.numeric(params$max_file_mb))
  if (is.na(max_file_mb) || max_file_mb < 0) stop("max_file_mb must be a non-negative number", call. = FALSE)
  max_total_mb <- suppressWarnings(as.numeric(params$max_total_mb))
  if (is.na(max_total_mb) || max_total_mb < 0) stop("max_total_mb must be a non-negative number", call. = FALSE)
  max_file_bytes <- if (max_file_mb > 0) max_file_mb * 1024^2 else Inf
  max_total_bytes <- if (max_total_mb > 0) max_total_mb * 1024^2 else Inf
  timeout_sec <- 600

  # ---- 1) project metadata (best effort) ----------------------------------
  project_name <- NA_character_
  project_url <- sprintf(
    "%s/projects/%s?format=JSON&fields=%s",
    base, utils::URLencode(project, reserved = TRUE),
    utils::URLencode("project_id,name,primary_site,program.name", reserved = TRUE)
  )
  project_info <- tryCatch(.tcga_get_json(project_url, timeout_sec = 120), error = function(e) e)
  if (inherits(project_info, "error")) {
    warnings <- c(warnings, sprintf("project metadata lookup failed: %s", conditionMessage(project_info)))
  } else {
    pdata <- project_info$data
    if (!is.null(pdata$name)) project_name <- as.character(pdata$name)[1]
  }

  # ---- 2) query expression files ------------------------------------------
  fields <- c(
    "file_id", "file_name", "md5sum", "file_size", "data_type",
    "analysis.workflow_type", "cases.submitter_id",
    "cases.samples.submitter_id", "cases.samples.sample_type"
  )
  query <- .tcga_query_entries(base, project, workflow, fields, timeout_sec = 120)
  entries <- query$entries
  if (length(wanted_types)) {
    keep <- vapply(entries, function(e) {
      tolower(trimws(e$sample_type)) %in% tolower(wanted_types)
    }, logical(1))
    entries <- entries[keep]
  }
  if (!length(entries)) {
    stop(sprintf(
      "no open-access Gene Expression Quantification files found for %s (workflow=%s%s)",
      project, workflow,
      if (length(wanted_types)) paste0(", sample_types=", paste(wanted_types, collapse = "|")) else ""
    ), call. = FALSE)
  }
  # Deterministic order by sample barcode then file id.
  order_key <- vapply(entries, function(e) {
    paste(.tcga_first(e$sample_barcode, ""), .tcga_first(e$file_id, ""), sep = "\t")
  }, character(1))
  entries <- entries[order(order_key)]

  # ---- 3) download one file per sample ------------------------------------
  expr_dir <- file.path(output_dir, "expression_files")
  dir.create(expr_dir, recursive = TRUE, showWarnings = FALSE)
  downloaded <- list()
  metadata_rows <- list()
  seen_barcodes <- character(0)
  attempted <- 0L
  limit_hit <- FALSE

  for (entry in entries) {
    barcode <- trimws(.tcga_first(entry$sample_barcode, ""))
    fid <- trimws(.tcga_first(entry$file_id, ""))
    fname <- trimws(.tcga_first(entry$file_name, fid))
    if (!nzchar(barcode) || !nzchar(fid)) {
      warnings <- c(warnings, "skipped entry with empty file_id or sample barcode")
      skipped <- c(skipped, list(list(
        file_id = fid, file_name = fname, sample_barcode = barcode,
        reason = "missing file_id or sample barcode", size_bytes = NA_real_
      )))
      next
    }
    if (barcode %in% seen_barcodes) {
      warnings <- c(warnings, sprintf(
        "duplicate sample barcode %s: skipped file %s", barcode, fid
      ))
      skipped <- c(skipped, list(list(
        file_id = fid, file_name = fname, sample_barcode = barcode,
        reason = "duplicate sample barcode", size_bytes = NA_real_
      )))
      next
    }
    seen_barcodes <- c(seen_barcodes, barcode)
    if (max_files > 0L && attempted >= max_files) {
      limit_hit <- TRUE
      break
    }
    safe_barcode <- gsub("[^A-Za-z0-9._-]+", "_", barcode)
    if (!.tcga_safe_name(safe_barcode)) {
      warnings <- c(warnings, sprintf("unsafe sample barcode/filename: %s", barcode))
      skipped <- c(skipped, list(list(
        file_id = fid, file_name = fname, sample_barcode = barcode,
        reason = "unsafe sample barcode", size_bytes = NA_real_
      )))
      next
    }
    expected <- entry$file_size
    if (!is.null(expected) && !is.na(expected) && expected > max_file_bytes) {
      reason <- sprintf("exceeds max_file_mb (%s)", format(max_file_mb))
      warnings <- c(warnings, sprintf(
        "skipped %s: %.1f MiB exceeds max_file_mb=%s",
        barcode, expected / 1024^2, format(max_file_mb)
      ))
      skipped <- c(skipped, list(list(
        file_id = fid, file_name = fname, sample_barcode = barcode,
        reason = reason, size_bytes = expected
      )))
      next
    }
    if (!is.null(expected) && !is.na(expected) &&
        is.finite(max_total_bytes) && total_bytes + expected > max_total_bytes) {
      reason <- sprintf("would exceed max_total_mb (%s)", format(max_total_mb))
      warnings <- c(warnings, sprintf(
        "skipped %s: would exceed max_total_mb=%s", barcode, format(max_total_mb)
      ))
      skipped <- c(skipped, list(list(
        file_id = fid, file_name = fname, sample_barcode = barcode,
        reason = reason, size_bytes = expected
      )))
      next
    }
    ext <- if (grepl("\\.gz$", fname, ignore.case = TRUE)) ".tsv.gz" else ".tsv"
    dest <- file.path(expr_dir, paste0(safe_barcode, ext))
    url <- paste0(base, "/data/", utils::URLencode(fid, reserved = TRUE))
    attempted <- attempted + 1L
    result <- tryCatch({
      nbytes <- .tcga_download_file(
        url, dest, timeout_sec = timeout_sec,
        max_bytes = max_file_bytes, expected_bytes = expected
      )
      md5_expected <- trimws(.tcga_first(entry$md5sum, ""))
      if (nzchar(md5_expected)) {
        got <- tolower(unname(tools::md5sum(dest)))
        if (!identical(got, tolower(md5_expected))) {
          stop(sprintf("md5 mismatch (expected %s, got %s)", md5_expected, got))
        }
      }
      as.numeric(nbytes)
    }, error = function(e) conditionMessage(e))
    if (is.character(result)) {
      if (file.exists(dest)) unlink(dest)
      warnings <- c(warnings, sprintf(
        "failed to download %s (%s): %s", barcode, fid, result
      ))
      skipped <- c(skipped, list(list(
        file_id = fid, file_name = fname, sample_barcode = barcode,
        reason = result, size_bytes = NA_real_
      )))
      next
    }
    total_bytes <- total_bytes + result
    rel_path <- sprintf("outputs/expression_files/%s", basename(dest))
    stype <- .tcga_first(entry$sample_type, "")
    group <- .tcga_broad_group(stype)
    downloaded[[length(downloaded) + 1L]] <- list(
      file_id = fid,
      original_file_name = fname,
      sample_barcode = barcode,
      patient_barcode = .tcga_first(entry$patient_barcode, ""),
      sample_type = stype,
      sample_type_group = group,
      n_samples_in_file = entry$n_samples_in_file,
      md5sum = .tcga_first(entry$md5sum, ""),
      url = url,
      path = rel_path,
      size_bytes = result
    )
    metadata_rows[[length(metadata_rows) + 1L]] <- data.frame(
      file_id = fid,
      original_file_name = fname,
      sample_barcode = barcode,
      patient_barcode = .tcga_first(entry$patient_barcode, ""),
      sample_type = stype,
      sample_type_group = group,
      path = rel_path,
      stringsAsFactors = FALSE
    )
  }

  if (limit_hit) {
    warnings <- c(warnings, sprintf(
      "max_files=%d reached; remaining matched files were not downloaded", max_files
    ))
  }
  if (!length(downloaded)) {
    stop(sprintf(
      "no expression files were downloaded successfully; warnings: %s",
      if (length(warnings)) paste(head(warnings, 5L), collapse = "; ") else "none"
    ), call. = FALSE)
  }

  # ---- 4) sample metadata table -------------------------------------------
  meta_df <- do.call(rbind, metadata_rows)
  .tcga_write_csv(meta_df, file.path(output_dir, "sample_metadata.csv"))

  # ---- 5) manifest --------------------------------------------------------
  type_counts <- table(meta_df$sample_type)
  manifest <- list(
    skill = "tcga_download",
    version = "0.1.0",
    project = project,
    project_name = if (is.na(project_name)) NULL else project_name,
    workflow = workflow,
    base_url = base,
    downloaded_at = format(Sys.time(), "%Y-%m-%dT%H:%M:%SZ", tz = "UTC"),
    params = list(
      project = project,
      workflow = workflow,
      sample_types = sample_types_raw,
      max_files = max_files,
      max_file_mb = max_file_mb,
      max_total_mb = max_total_mb
    ),
    filters = query$filters,
    total_files_reported = query$total,
    matched_files = length(entries),
    downloaded_count = length(downloaded),
    downloaded_by_sample_type = as.list(stats::setNames(
      as.integer(type_counts), names(type_counts)
    )),
    files = downloaded,
    skipped = skipped,
    warnings = as.list(warnings),
    total_bytes = total_bytes,
    expression_files_dir = "outputs/expression_files",
    sample_metadata = "outputs/sample_metadata.csv",
    notes = paste(
      "Each expression file is named by its TCGA sample barcode; the directory",
      "is ready for expression_import (source=outputs/expression_files)."
    )
  )
  .tcga_write_json(manifest, file.path(output_dir, "download_manifest.json"))

  for (w in warnings) message(sprintf("[tcga_download] warning: %s", w))
  invisible(TRUE)
}
