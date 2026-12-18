# geo_download :: core library
#
# Entry point: run_geo_download(inputs, params, output_dir)
# Downloads a GEO Series (GSE accession) from the NCBI GEO HTTP tree:
#   - series matrix file(s) under matrix/ -> outputs/series_matrix.txt.gz (+ series_matrix_files/)
#   - optional supplementary files under suppl/ -> outputs/supplementary/
#   - optional family SOFT metadata under soft/ -> outputs/soft_metadata.soft.gz
#   - download manifest -> outputs/download_manifest.json

.geo_strip_slash <- function(x) sub("/+$", "", as.character(x)[1])

.geo_bucket <- function(acc) {
  digits <- sub("^GSE", "", acc)
  if (nchar(digits) <= 3L) {
    "GSEnnn"
  } else {
    paste0("GSE", substr(digits, 1L, nchar(digits) - 3L), "nnn")
  }
}

.geo_safe_name <- function(name) {
  if (is.na(name) || !nzchar(name)) return(FALSE)
  if (name %in% c(".", "..")) return(FALSE)
  if (startsWith(name, ".")) return(FALSE)
  if (grepl("[/\\\\\r\n\t]", name)) return(FALSE)
  TRUE
}

.geo_decode_name <- function(x) {
  out <- tryCatch(utils::URLdecode(x), error = function(e) x)
  out <- gsub("&amp;", "&", out, fixed = TRUE)
  out <- gsub("&quot;", "\"", out, fixed = TRUE)
  out <- gsub("&#39;", "'", out, fixed = TRUE)
  out
}

.geo_list_dir <- function(url, timeout_sec = 60) {
  old <- getOption("timeout")
  options(timeout = max(5, as.numeric(timeout_sec)))
  on.exit(options(timeout = old), add = TRUE)
  con <- tryCatch(
    withCallingHandlers(
      url(url, open = "rt"),
      warning = function(w) invokeRestart("muffleWarning")
    ),
    error = function(e) stop(sprintf("cannot open directory URL %s: %s", url, conditionMessage(e)), call. = FALSE)
  )
  on.exit(try(close(con), silent = TRUE), add = TRUE)
  html <- tryCatch(
    withCallingHandlers(
      readLines(con, warn = FALSE),
      warning = function(w) invokeRestart("muffleWarning")
    ),
    error = function(e) stop(sprintf("cannot read directory URL %s: %s", url, conditionMessage(e)), call. = FALSE)
  )
  pat <- '<a href="([^"]+)"'
  matches <- regmatches(html, gregexpr(pat, html, ignore.case = TRUE, perl = TRUE))
  vals <- unlist(lapply(matches, function(v) {
    if (!length(v)) return(character(0))
    sub(paste0("^", pat, "$"), "\\1", v, ignore.case = TRUE, perl = TRUE)
  }), use.names = FALSE)
  if (!length(vals)) {
    return(data.frame(name = character(0), href = character(0), stringsAsFactors = FALSE))
  }
  keep <- !grepl("^(/|https?://|#|\\?|mailto:|javascript:)", vals, ignore.case = TRUE)
  vals <- vals[keep]
  vals <- sub("[?#].*$", "", vals)
  vals <- sub("^\\./", "", vals)
  vals <- vals[nzchar(vals) & !endsWith(vals, "/")]
  if (!length(vals)) {
    return(data.frame(name = character(0), href = character(0), stringsAsFactors = FALSE))
  }
  df <- data.frame(name = .geo_decode_name(vals), href = vals, stringsAsFactors = FALSE)
  df <- df[!duplicated(df$name), , drop = FALSE]
  df
}

.geo_content_length <- function(url, timeout_sec = 60) {
  headers <- tryCatch(
    curlGetHeaders(url, redirect = TRUE, timeout = as.integer(max(5, timeout_sec))),
    error = function(e) NULL
  )
  if (is.null(headers) || !length(headers)) return(NA_real_)
  status <- trimws(headers[[1]])
  if (!grepl("^HTTP/[0-9.]+\\s+200", status)) return(NA_real_)
  lower <- tolower(trimws(headers))
  if (any(grepl("^content-encoding:\\s*(gzip|br|deflate)", lower))) return(NA_real_)
  cl <- grep("^content-length:", lower, value = TRUE)
  if (!length(cl)) return(NA_real_)
  val <- suppressWarnings(as.numeric(trimws(sub("^content-length:", "", cl[[1]]))))
  if (is.na(val) || val < 0) NA_real_ else val
}

.geo_download_file <- function(url, dest, timeout_sec = 600, max_bytes = Inf,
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
        last_err <- sprintf("incomplete download: got %s bytes, expected %s", size, expected_bytes)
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

.geo_validate_series_matrix <- function(path) {
  magic <- readBin(path, what = "raw", n = 2L)
  is_gz <- length(magic) == 2L && magic[1] == as.raw(0x1f) && magic[2] == as.raw(0x8b)
  con <- if (is_gz) gzfile(path, open = "rt") else file(path, open = "rt")
  on.exit(try(close(con), silent = TRUE), add = TRUE)
  lines <- tryCatch(
    withCallingHandlers(
      readLines(con, n = 500L, warn = FALSE),
      warning = function(w) invokeRestart("muffleWarning")
    ),
    error = function(e) {
      stop(sprintf("downloaded file is not a readable text/gzip series matrix: %s",
                   conditionMessage(e)), call. = FALSE)
    }
  )
  if (!any(grepl("^!series_matrix_table_begin", lines))) {
    stop("downloaded series matrix lacks '!series_matrix_table_begin' marker", call. = FALSE)
  }
  invisible(TRUE)
}

.geo_write_json <- function(obj, path) {
  js <- jsonlite::toJSON(obj, auto_unbox = TRUE, null = "null", na = "null",
                         digits = NA, pretty = TRUE)
  dir.create(dirname(path), recursive = TRUE, showWarnings = FALSE)
  writeLines(as.character(js), path, useBytes = TRUE)
}

run_geo_download <- function(inputs, params, output_dir) {
  dir.create(output_dir, recursive = TRUE, showWarnings = FALSE)

  warnings <- character(0)
  skipped <- list()
  total_bytes <- 0

  acc <- toupper(trimws(as.character(params$accession)[1]))
  if (is.na(acc) || !grepl("^GSE[0-9]+$", acc)) {
    stop(sprintf("invalid GEO series accession: %s (expected GSE<digits>)", acc), call. = FALSE)
  }
  base <- .geo_strip_slash(params$base_url)
  if (!nzchar(base) || !grepl("^https?://", base)) {
    stop("base_url must be an http(s) URL", call. = FALSE)
  }
  scope <- tolower(trimws(as.character(params$supplementary)[1]))
  if (!scope %in% c("processed", "all", "raw", "none")) {
    stop(sprintf("invalid supplementary scope: %s", scope), call. = FALSE)
  }
  pattern <- if (is.null(params$supplementary_pattern)) "" else as.character(params$supplementary_pattern)[1]
  if (is.na(pattern)) pattern <- ""
  include_soft <- isTRUE(params$include_soft)
  max_mb <- suppressWarnings(as.numeric(params$max_file_mb))
  if (is.na(max_mb) || max_mb < 0) {
    stop("max_file_mb must be a non-negative number (0 = unlimited)", call. = FALSE)
  }
  max_bytes <- if (max_mb > 0) max_mb * 1024^2 else Inf
  timeout_sec <- 600

  bucket <- .geo_bucket(acc)
  series_url <- paste(base, bucket, acc, sep = "/")

  # ---- 1) series matrix file(s) -------------------------------------------
  matrix_url <- paste0(series_url, "/matrix/")
  matrix_list <- tryCatch(.geo_list_dir(matrix_url, timeout_sec), error = function(e) NULL)
  if (is.null(matrix_list)) {
    stop(sprintf(
      "GEO series %s not found or matrix directory unavailable at %s",
      acc, matrix_url
    ), call. = FALSE)
  }
  sm <- matrix_list[grepl("_series_matrix\\.txt\\.gz$", matrix_list$name, ignore.case = TRUE), , drop = FALSE]
  sm <- sm[order(sm$name), , drop = FALSE]
  if (!nrow(sm)) {
    stop(sprintf("no '*_series_matrix.txt.gz' file found in %s", matrix_url), call. = FALSE)
  }
  multi <- nrow(sm) > 1L
  multi_dir <- file.path(output_dir, "series_matrix_files")
  primary_dest <- file.path(output_dir, "series_matrix.txt.gz")
  primary <- sm[1, , drop = FALSE]
  primary_url <- paste0(matrix_url, primary$href[[1]])
  primary_downloaded <- NULL
  matrix_entries <- list()

  for (i in seq_len(nrow(sm))) {
    nm <- sm$name[[i]]
    url <- paste0(matrix_url, sm$href[[i]])
    is_primary <- i == 1L
    if (!.geo_safe_name(nm)) {
      msg <- sprintf("unsafe matrix filename from GEO listing: %s", nm)
      if (is_primary) stop(msg, call. = FALSE)
      warnings <- c(warnings, msg)
      skipped <- c(skipped, list(list(name = nm, url = url, reason = "unsafe filename", size_bytes = NA_real_)))
      next
    }
    expected <- .geo_content_length(url, timeout_sec)
    if (!is.na(expected) && expected > max_bytes) {
      msg <- sprintf(
        "series matrix %s is %.1f MiB > max_file_mb=%s; raise max_file_mb (0 = unlimited)",
        nm, expected / 1024^2, format(max_mb)
      )
      if (is_primary) stop(msg, call. = FALSE)
      warnings <- c(warnings, paste0("skipped ", msg))
      skipped <- c(skipped, list(list(
        name = nm, url = url,
        reason = sprintf("exceeds max_file_mb (%s)", format(max_mb)),
        size_bytes = expected
      )))
      next
    }
    dest <- if (multi) file.path(multi_dir, nm) else if (is_primary) primary_dest else file.path(multi_dir, nm)
    result <- tryCatch(
      .geo_download_file(url, dest, timeout_sec = timeout_sec, max_bytes = max_bytes,
                         expected_bytes = expected),
      error = function(e) conditionMessage(e)
    )
    if (is.character(result)) {
      if (is_primary) {
        stop(sprintf("failed to download primary series matrix %s: %s", nm, result), call. = FALSE)
      }
      warnings <- c(warnings, sprintf("failed to download series matrix %s: %s", nm, result))
      skipped <- c(skipped, list(list(name = nm, url = url, reason = result, size_bytes = NA_real_)))
      next
    }
    if (is_primary) primary_downloaded <- dest
    total_bytes <- total_bytes + as.numeric(result)
    matrix_entries <- c(matrix_entries, list(list(
      name = nm,
      url = url,
      path = if (multi) sprintf("outputs/series_matrix_files/%s", nm) else "outputs/series_matrix.txt.gz",
      size_bytes = as.numeric(result),
      primary = is_primary
    )))
  }

  if (is.null(primary_downloaded)) {
    stop("primary series matrix could not be downloaded", call. = FALSE)
  }
  if (multi) {
    if (!file.copy(primary_downloaded, primary_dest, overwrite = TRUE)) {
      stop("failed to copy primary series matrix into outputs/series_matrix.txt.gz", call. = FALSE)
    }
  }
  .geo_validate_series_matrix(primary_dest)
  primary_size <- file.info(primary_dest)$size
  primary_md5 <- unname(tools::md5sum(primary_dest))

  # ---- 2) supplementary files --------------------------------------------
  supp_summary <- list(
    scope = scope,
    pattern = pattern,
    requested_count = 0L,
    downloaded_count = 0L,
    files = list(),
    skipped = list()
  )
  if (scope != "none") {
    supp_url <- paste0(series_url, "/suppl/")
    supp_list <- tryCatch(.geo_list_dir(supp_url, timeout_sec), error = function(e) NULL)
    if (is.null(supp_list) || !nrow(supp_list)) {
      warnings <- c(warnings, sprintf("no supplementary directory or files found at %s", supp_url))
    } else {
      names_all <- supp_list$name
      is_raw <- grepl("_RAW\\.tar$", names_all, ignore.case = TRUE)
      is_filelist <- tolower(names_all) == "filelist.txt"
      keep <- switch(
        scope,
        processed = !is_raw & !is_filelist,
        raw = is_raw,
        all = !is_filelist,
        rep(FALSE, length(names_all))
      )
      if (nzchar(pattern)) {
        matched <- tryCatch(
          grepl(pattern, names_all, ignore.case = TRUE, perl = TRUE),
          error = function(e) {
            stop(sprintf("invalid supplementary_pattern regex: %s", conditionMessage(e)), call. = FALSE)
          }
        )
        keep <- keep & matched
      }
      idx <- which(keep)
      supp_summary$requested_count <- length(idx)
      if (!length(idx)) {
        warnings <- c(warnings, sprintf(
          "no supplementary files matched scope=%s%s",
          scope, if (nzchar(pattern)) paste0(", pattern=", pattern) else ""
        ))
      }
      for (j in idx) {
        nm <- supp_list$name[[j]]
        href <- supp_list$href[[j]]
        url <- paste0(supp_url, href)
        if (!.geo_safe_name(nm)) {
          msg <- sprintf("skipped supplementary file with unsafe name: %s", nm)
          warnings <- c(warnings, msg)
          supp_summary$skipped <- c(supp_summary$skipped, list(list(
            name = nm, url = url, reason = "unsafe filename", size_bytes = NA_real_
          )))
          next
        }
        expected <- .geo_content_length(url, timeout_sec)
        if (!is.na(expected) && expected > max_bytes) {
          reason <- sprintf("exceeds max_file_mb (%s)", format(max_mb))
          warnings <- c(warnings, sprintf(
            "skipped %s: %.1f MiB exceeds max_file_mb=%s", nm, expected / 1024^2, format(max_mb)
          ))
          entry <- list(name = nm, url = url, reason = reason, size_bytes = expected)
          supp_summary$skipped <- c(supp_summary$skipped, list(entry))
          skipped <- c(skipped, list(entry))
          next
        }
        dest <- file.path(output_dir, "supplementary", nm)
        result <- tryCatch(
          .geo_download_file(url, dest, timeout_sec = timeout_sec, max_bytes = max_bytes,
                             expected_bytes = expected),
          error = function(e) conditionMessage(e)
        )
        if (is.character(result)) {
          msg <- sprintf("failed to download supplementary file %s: %s", nm, result)
          warnings <- c(warnings, msg)
          entry <- list(name = nm, url = url, reason = result, size_bytes = NA_real_)
          supp_summary$skipped <- c(supp_summary$skipped, list(entry))
          skipped <- c(skipped, list(entry))
          next
        }
        total_bytes <- total_bytes + as.numeric(result)
        supp_summary$downloaded_count <- supp_summary$downloaded_count + 1L
        supp_summary$files <- c(supp_summary$files, list(list(
          name = nm,
          url = url,
          path = sprintf("outputs/supplementary/%s", nm),
          size_bytes = as.numeric(result)
        )))
      }
    }
  }

  # ---- 3) optional SOFT family metadata -----------------------------------
  soft_info <- list(requested = include_soft, downloaded = FALSE, path = NULL, url = NULL, size_bytes = 0)
  if (include_soft) {
    soft_url <- paste0(series_url, "/soft/")
    soft_list <- tryCatch(.geo_list_dir(soft_url, timeout_sec), error = function(e) NULL)
    target_name <- paste0(acc, "_family.soft.gz")
    idx <- integer(0)
    if (!is.null(soft_list) && nrow(soft_list)) {
      idx <- which(tolower(soft_list$name) == tolower(target_name))
      if (!length(idx)) {
        idx <- which(grepl("_family\\.soft\\.gz$", soft_list$name, ignore.case = TRUE))
      }
    }
    if (!length(idx)) {
      warnings <- c(warnings, sprintf("SOFT family metadata not available at %s", soft_url))
      skipped <- c(skipped, list(list(
        name = target_name, url = paste0(soft_url, target_name),
        reason = "SOFT family file not available", size_bytes = NA_real_
      )))
    } else {
      nm <- soft_list$name[[idx[[1]]]]
      url <- paste0(soft_url, soft_list$href[[idx[[1]]]])
      expected <- .geo_content_length(url, timeout_sec)
      if (!is.na(expected) && expected > max_bytes) {
        reason <- sprintf("exceeds max_file_mb (%s)", format(max_mb))
        warnings <- c(warnings, sprintf(
          "skipped SOFT metadata %s: %.1f MiB exceeds max_file_mb=%s", nm, expected / 1024^2, format(max_mb)
        ))
        skipped <- c(skipped, list(list(name = nm, url = url, reason = reason, size_bytes = expected)))
      } else {
        dest <- file.path(output_dir, "soft_metadata.soft.gz")
        result <- tryCatch(
          .geo_download_file(url, dest, timeout_sec = timeout_sec, max_bytes = max_bytes,
                             expected_bytes = expected),
          error = function(e) conditionMessage(e)
        )
        if (is.character(result)) {
          warnings <- c(warnings, sprintf("failed to download SOFT metadata %s: %s", nm, result))
          skipped <- c(skipped, list(list(name = nm, url = url, reason = result, size_bytes = NA_real_)))
        } else {
          total_bytes <- total_bytes + as.numeric(result)
          soft_info <- list(
            requested = TRUE,
            downloaded = TRUE,
            path = "outputs/soft_metadata.soft.gz",
            url = url,
            size_bytes = as.numeric(result)
          )
        }
      }
    }
  }

  # ---- 4) manifest --------------------------------------------------------
  manifest <- list(
    skill = "geo_download",
    version = "0.1.0",
    accession = acc,
    geo_bucket = bucket,
    source_base_url = base,
    series_url = series_url,
    downloaded_at = format(Sys.time(), "%Y-%m-%dT%H:%M:%SZ", tz = "UTC"),
    params = list(
      accession = acc,
      supplementary = scope,
      supplementary_pattern = pattern,
      include_soft = include_soft,
      max_file_mb = max_mb
    ),
    series_matrix = list(
      artifact = "series_matrix",
      path = "outputs/series_matrix.txt.gz",
      original_name = primary$name[[1]],
      source_url = primary_url,
      size_bytes = as.numeric(primary_size),
      md5 = primary_md5,
      n_matrix_files = nrow(sm)
    ),
    matrix_files = matrix_entries,
    supplementary = supp_summary,
    soft = soft_info,
    skipped = skipped,
    warnings = as.list(warnings),
    total_bytes = total_bytes,
    notes = paste(
      "series_matrix.txt.gz is ready for geo_series_matrix_extract;",
      "supplementary files are saved under outputs/supplementary/."
    )
  )
  .geo_write_json(manifest, file.path(output_dir, "download_manifest.json"))
  manifest
}
