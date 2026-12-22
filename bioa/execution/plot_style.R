# BioA shared publication-style plotting helpers.
#
# Sourced by the execution runner before each skill entrypoint. All figure
# outputs follow one convention:
#   - selectable theme presets (classic default, minimal, nature, lancet,
#     nejm, jama, aaas, jco) with configurable font size / grid / label rotation
#   - SCI-grade discrete palettes selectable via style$palette or params$palette
#     (default npg)
#   - PNG output, 6 x 6 inches, 300 dpi, white background (overridable via
#     style$width / style$height / style$dpi)
#
# Style parameters may be supplied as a nested `style` object (the canonical
# contract) and/or as legacy flat top-level params (e.g. `palette`).  The
# execution glue calls `bioa_finalize_outputs()` after each skill so every JSON
# summary carries the effective style + figure metadata for follow-up turns.

BIOA_PALETTE_CHOICES <- c("npg", "lancet", "nejm", "jama", "aaas", "jco",
                          "okabe_ito", "viridis", "heat", "set1", "pastel",
                          "custom_blue_red")
BIOA_PALETTE_DEFAULT <- "npg"
BIOA_THEME_CHOICES <- c("classic", "minimal", "nature", "lancet", "cell",
                        "dark", "nejm", "jama", "aaas", "jco")
BIOA_THEME_DEFAULT <- "classic"
BIOA_BACKGROUND_CHOICES <- c("white", "transparent", "dark")
BIOA_FONT_CHOICES <- c("sans", "serif")
BIOA_STYLE_DEFAULTS <- list(
  theme = BIOA_THEME_DEFAULT,
  palette = BIOA_PALETTE_DEFAULT,
  background = "white",
  font_family = "sans",
  font_size = 15,
  label_size = 3,
  label_rotation = FALSE,
  show_grid = FALSE,
  width = 6,
  height = 6,
  dpi = 300
)
BIOA_FIG_WIDTH <- 6
BIOA_FIG_HEIGHT <- 6
BIOA_FIG_DPI <- 300

bioa_palettes <- list(
  npg = c("#E64B35", "#4DBBD5", "#00A087", "#3C5488", "#F39B7F",
          "#8491B4", "#91D1C2", "#DC0000", "#7E6148", "#B09C85"),
  lancet = c("#00468B", "#ED0000", "#42B6ED", "#0099B4", "#925E9F",
             "#759EDD", "#FDAF91", "#AD002A", "#ADB6B6", "#1B1919"),
  nejm = c("#BC3C29", "#0072B5", "#E18727", "#20854E", "#7876B1",
           "#6F99AD", "#FFDC91", "#EE4C97"),
  jama = c("#374E55", "#DF8F44", "#00A1D5", "#B24745", "#79AF97",
           "#6A6599", "#80796B"),
  aaas = c("#3B4992", "#EE0000", "#008B45", "#631879", "#008280",
           "#BB0021", "#5F559B", "#A20056", "#808180", "#1B1919"),
  jco = c("#0073C2", "#EFC000", "#868686", "#CD534C", "#7AA6DC",
          "#003C67", "#8F7700", "#3B3B3B", "#A73030", "#4A6990"),
  okabe_ito = c("#E69F00", "#56B4E9", "#009E73", "#F0E442",
                "#0072B2", "#D55E00", "#CC79A7", "#000000"),
  viridis = c("#440154", "#482878", "#3E4A89", "#31688E", "#26828E",
              "#1F9E89", "#35B779", "#6DCD59", "#B4DE2C", "#FDE725"),
  heat = c("#FFFFB2", "#FED976", "#FD8D3C", "#F03B20", "#BD0026", "#800026"),
  set1 = c("#E41A1C", "#377EB8", "#4DAF4A", "#984EA3", "#FF7F00",
           "#FFFF33", "#A65628", "#F781BF", "#999999"),
  pastel = c("#A6CEE3", "#1F78B4", "#B2DF8A", "#33A02C", "#FB9A99",
             "#E31A1C", "#FDBF6F", "#FF7F00", "#CAB2D6", "#6A3D9A"),
  custom_blue_red = c("#2166AC", "#4393C3", "#92C5DE", "#D1E5F0",
                      "#FDDBC7", "#F4A582", "#D6604D", "#B2182B")
)

bioa_theme <- function(base_size = 15, theme = BIOA_THEME_DEFAULT,
                       show_grid = FALSE, label_rotation = FALSE,
                       background = "white", font_family = "sans") {
  base_size <- suppressWarnings(as.numeric(base_size)[1])
  if (!is.finite(base_size) || base_size < 6) base_size <- 15
  theme <- tolower(as.character(theme)[1])
  if (is.na(theme) || !theme %in% BIOA_THEME_CHOICES) {
    theme <- BIOA_THEME_DEFAULT
  }
  background <- tolower(as.character(background)[1])
  if (is.na(background) || !background %in% BIOA_BACKGROUND_CHOICES) {
    background <- "white"
  }
  font_family <- tolower(as.character(font_family)[1])
  if (is.na(font_family) || !font_family %in% BIOA_FONT_CHOICES) {
    font_family <- "sans"
  }
  show_grid <- isTRUE(show_grid)
  label_rotation <- isTRUE(label_rotation)
  is_dark <- identical(theme, "dark") || identical(background, "dark")
  text_col <- if (is_dark) "#F2F2F2" else "black"

  base <- switch(
    theme,
    minimal = ggplot2::theme_minimal(base_size = base_size),
    nejm = ggplot2::theme_bw(base_size = base_size),
    jama = ggplot2::theme_bw(base_size = base_size),
    jco = ggplot2::theme_bw(base_size = base_size),
    dark = ggplot2::theme_classic(base_size = base_size),
    ggplot2::theme_classic(base_size = base_size)
  )
  p <- base +
    ggplot2::theme(
      text = ggplot2::element_text(colour = text_col, family = font_family),
      plot.title = ggplot2::element_text(hjust = 0.5, face = "bold",
                                         colour = text_col, family = font_family),
      plot.subtitle = ggplot2::element_text(hjust = 0.5, colour = text_col,
                                            family = font_family),
      axis.text = ggplot2::element_text(colour = text_col, family = font_family),
      axis.title = ggplot2::element_text(colour = text_col, family = font_family),
      legend.text = ggplot2::element_text(colour = text_col, family = font_family),
      legend.title = ggplot2::element_text(colour = text_col, family = font_family),
      legend.position = "right"
    )

  if (is_dark) {
    p <- p + ggplot2::theme(
      plot.background = ggplot2::element_rect(fill = "#111111", colour = NA),
      panel.background = ggplot2::element_rect(fill = "#111111", colour = NA),
      legend.background = ggplot2::element_rect(fill = "#111111", colour = NA),
      legend.key = ggplot2::element_rect(fill = "#111111", colour = NA),
      strip.background = ggplot2::element_rect(fill = "#222222", colour = NA),
      strip.text = ggplot2::element_text(colour = "#F2F2F2", family = font_family),
      axis.line = ggplot2::element_line(colour = "#BFBFBF"),
      axis.ticks = ggplot2::element_line(colour = "#BFBFBF")
    )
  } else if (identical(background, "transparent")) {
    p <- p + ggplot2::theme(
      plot.background = ggplot2::element_rect(fill = "transparent", colour = NA),
      panel.background = ggplot2::element_rect(fill = "transparent", colour = NA),
      legend.background = ggplot2::element_rect(fill = "transparent", colour = NA),
      legend.key = ggplot2::element_rect(fill = "transparent", colour = NA)
    )
  }

  if (theme %in% c("cell")) {
    p <- p + ggplot2::theme(
      plot.title = ggplot2::element_text(hjust = 0, face = "bold",
                                         colour = text_col, family = font_family),
      plot.subtitle = ggplot2::element_text(hjust = 0, colour = text_col,
                                            family = font_family),
      legend.position = "top",
      strip.background = ggplot2::element_rect(fill = "#EFEFEF",
                                               colour = "grey40"),
      strip.text = ggplot2::element_text(face = "bold", colour = text_col,
                                         family = font_family)
    )
  } else if (theme %in% c("nature")) {
    p <- p + ggplot2::theme(
      panel.grid = ggplot2::element_blank(),
      axis.line = ggplot2::element_line(linewidth = 0.35),
      axis.ticks = ggplot2::element_line(linewidth = 0.35),
      legend.position = "right"
    )
  } else if (theme %in% c("lancet", "jama")) {
    p <- p + ggplot2::theme(
      panel.grid = ggplot2::element_blank(),
      legend.position = "top",
      strip.background = ggplot2::element_rect(fill = "#F2F2F2",
                                               colour = "grey30")
    )
  } else if (theme == "aaas") {
    p <- p + ggplot2::theme(
      plot.title = ggplot2::element_text(hjust = 0, face = "bold"),
      plot.subtitle = ggplot2::element_text(hjust = 0),
      legend.position = "top"
    )
  } else if (theme == "nejm") {
    p <- p + ggplot2::theme(
      panel.border = ggplot2::element_blank(),
      axis.line = ggplot2::element_line(linewidth = 0.5)
    )
  } else if (theme == "jco") {
    p <- p + ggplot2::theme(
      legend.position = "bottom",
      panel.grid.minor = ggplot2::element_blank()
    )
  } else if (theme == "minimal") {
    p <- p + ggplot2::theme(legend.position = "right")
  }

  if (show_grid) {
    p <- p + ggplot2::theme(
      panel.grid.major = ggplot2::element_line(
        colour = if (is_dark) "grey35" else "grey88", linewidth = 0.3),
      panel.grid.minor = ggplot2::element_blank()
    )
  } else {
    p <- p + ggplot2::theme(panel.grid = ggplot2::element_blank())
  }

  if (label_rotation) {
    p <- p + ggplot2::theme(
      axis.text.x = ggplot2::element_text(angle = 45, hjust = 1, vjust = 1)
    )
  }
  p
}

bioa_palette <- function(name = BIOA_PALETTE_DEFAULT, n = NULL) {
  name <- as.character(name)[1]
  if (is.na(name) || !nzchar(name)) name <- BIOA_PALETTE_DEFAULT
  name <- tolower(name)
  if (!name %in% names(bioa_palettes)) {
    warning(sprintf("unknown palette '%s'; falling back to '%s'",
                    name, BIOA_PALETTE_DEFAULT))
    name <- BIOA_PALETTE_DEFAULT
  }
  cols <- bioa_palettes[[name]]
  if (is.null(n)) return(cols)
  n <- suppressWarnings(as.integer(n)[1])
  if (is.na(n) || n < 1L) return(character(0))
  if (n <= length(cols)) return(cols[seq_len(n)])
  grDevices::colorRampPalette(cols)(n)
}

bioa_as_flag <- function(value, default = FALSE) {
  if (is.null(value) || !length(value)) return(default)
  value <- value[[1]]
  if (is.logical(value)) return(isTRUE(value))
  if (is.numeric(value)) return(isTRUE(value != 0))
  txt <- tolower(trimws(as.character(value)))
  if (txt %in% c("true", "yes", "1", "on")) return(TRUE)
  if (txt %in% c("false", "no", "0", "off")) return(FALSE)
  default
}

bioa_num_or <- function(value, default, lo = -Inf, hi = Inf) {
  if (is.null(value) || !length(value)) return(default)
  num <- suppressWarnings(as.numeric(value[[1]]))
  if (!is.finite(num)) return(default)
  min(max(num, lo), hi)
}

bioa_style_from_params <- function(params) {
  p <- if (is.list(params)) params else list()
  nested <- if (is.list(p$style)) p$style else list()
  pick <- function(name, fallback) {
    if (!is.null(nested[[name]]) && length(nested[[name]])) {
      return(nested[[name]])
    }
    if (!is.null(p[[name]]) && length(p[[name]])) return(p[[name]])
    fallback
  }
  theme <- tolower(trimws(as.character(pick("theme", BIOA_STYLE_DEFAULTS$theme))[1]))
  if (is.na(theme) || !nzchar(theme) || !theme %in% BIOA_THEME_CHOICES) {
    theme <- BIOA_THEME_DEFAULT
  }
  palette_name <- pick("palette", BIOA_STYLE_DEFAULTS$palette)
  palette_name <- tolower(trimws(as.character(palette_name)[1]))
  if (is.na(palette_name) || !nzchar(palette_name) ||
      !palette_name %in% BIOA_PALETTE_CHOICES) {
    palette_name <- BIOA_PALETTE_DEFAULT
  }
  background <- tolower(trimws(as.character(
    pick("background", "white"))[1]))
  if (is.na(background) || !nzchar(background) ||
      !background %in% BIOA_BACKGROUND_CHOICES) {
    background <- "white"
  }
  # The dark theme always renders with a dark background; an explicit
  # transparent background is still honoured (e.g. slide overlay figures).
  if (identical(theme, "dark") && !identical(background, "transparent")) {
    background <- "dark"
  }
  font_family <- tolower(trimws(as.character(
    pick("font_family", BIOA_STYLE_DEFAULTS$font_family))[1]))
  if (is.na(font_family) || !nzchar(font_family) ||
      !font_family %in% BIOA_FONT_CHOICES) {
    font_family <- "sans"
  }
  list(
    theme = theme,
    palette = palette_name,
    background = background,
    font_family = font_family,
    font_size = as.integer(round(bioa_num_or(
      pick("font_size", BIOA_STYLE_DEFAULTS$font_size),
      BIOA_STYLE_DEFAULTS$font_size, 8, 36))),
    label_size = bioa_num_or(
      pick("label_size", BIOA_STYLE_DEFAULTS$label_size),
      BIOA_STYLE_DEFAULTS$label_size, 1, 12),
    label_rotation = bioa_as_flag(
      pick("label_rotation", BIOA_STYLE_DEFAULTS$label_rotation), FALSE),
    show_grid = bioa_as_flag(
      pick("show_grid", BIOA_STYLE_DEFAULTS$show_grid), FALSE),
    width = bioa_num_or(pick("width", BIOA_FIG_WIDTH), BIOA_FIG_WIDTH, 2, 30),
    height = bioa_num_or(pick("height", BIOA_FIG_HEIGHT), BIOA_FIG_HEIGHT, 2, 30),
    dpi = as.integer(round(bioa_num_or(
      pick("dpi", BIOA_FIG_DPI), BIOA_FIG_DPI, 72, 1200)))
  )
}

bioa_style_summary <- function(params) {
  style <- bioa_style_from_params(params)
  list(
    theme = style$theme,
    palette = style$palette,
    background = style$background,
    font_family = style$font_family,
    font_size = style$font_size,
    label_size = style$label_size,
    label_rotation = style$label_rotation,
    show_grid = style$show_grid,
    width = style$width,
    height = style$height,
    dpi = style$dpi
  )
}

bioa_theme_from_params <- function(params, base_size = NULL) {
  style <- bioa_style_from_params(params)
  sz <- if (is.null(base_size)) style$font_size else base_size
  bioa_theme(base_size = sz, theme = style$theme,
             show_grid = style$show_grid,
             label_rotation = style$label_rotation,
             background = style$background,
             font_family = style$font_family)
}

bioa_palette_from_params <- function(params, n = NULL) {
  style <- bioa_style_from_params(params)
  bioa_palette(style$palette, n)
}

bioa_parse_highlight_genes <- function(params) {
  p <- if (is.list(params)) params else list()
  raw <- p$highlight_genes
  if (is.null(raw) && is.list(p$style)) raw <- p$style$highlight_genes
  if (is.null(raw) || !length(raw)) return(character(0))
  if (is.list(raw)) raw <- unlist(raw, use.names = FALSE)
  tokens <- unlist(strsplit(
    paste(as.character(raw), collapse = ","),
    "[,;、，；\\s]+", perl = TRUE
  ))
  tokens <- trimws(tokens)
  unique(tokens[nzchar(tokens)])
}

# Fixed semantic colors shared across skills (up/down, positive/negative).
# Up/down follow the selected palette's first two colors; the default npg
# palette reproduces the historical #E64B35 / #4DBBD5 semantic colors.
bioa_semantic_colors <- function(palette = BIOA_PALETTE_DEFAULT) {
  pal <- bioa_palette(palette)
  c(up = pal[1], down = pal[2],
    positive = pal[1], negative = pal[2],
    ns = "#BDBDBD")
}

bioa_semantic <- function(key, palette = BIOA_PALETTE_DEFAULT) {
  bioa_semantic_colors(palette)[[key]]
}

bioa_save <- function(plot, path, width = BIOA_FIG_WIDTH,
                      height = BIOA_FIG_HEIGHT, dpi = BIOA_FIG_DPI,
                      format = NULL, bg = "white", ...) {
  if (is.null(format)) {
    ext <- tolower(tools::file_ext(as.character(path)[1]))
    format <- if (nzchar(ext)) ext else "png"
  }
  ggplot2::ggsave(filename = path, plot = plot, width = width, height = height,
                  units = "in", dpi = dpi, device = format, bg = bg, ...)
  invisible(path)
}

.bioa_style_bg <- function(style) {
  if (identical(style$background, "transparent")) return("transparent")
  if (identical(style$background, "dark")) return("#111111")
  "white"
}

bioa_save_from_params <- function(plot, path, params, ...) {
  style <- bioa_style_from_params(params)
  bioa_save(plot, path, width = style$width, height = style$height,
            dpi = style$dpi, bg = .bioa_style_bg(style), ...)
}

# Open a graphics device with the shared figure defaults for base-R or
# pheatmap plots that cannot be expressed as a ggplot object.
bioa_open_device <- function(path, width = BIOA_FIG_WIDTH,
                             height = BIOA_FIG_HEIGHT, res = BIOA_FIG_DPI,
                             bg = "white", ...) {
  ext <- tolower(tools::file_ext(as.character(path)[1]))
  if (identical(ext, "pdf")) {
    grDevices::pdf(path, width = width, height = height, bg = bg, ...)
  } else if (identical(ext, "svg")) {
    grDevices::svg(path, width = width, height = height, bg = bg, ...)
  } else if (identical(ext, "tiff")) {
    grDevices::tiff(path, width = width, height = height, units = "in",
                    res = res, bg = bg, ...)
  } else {
    grDevices::png(path, width = width, height = height, units = "in",
                   res = res, bg = bg, ...)
  }
  invisible(path)
}

bioa_open_device_from_params <- function(path, params, ...) {
  style <- bioa_style_from_params(params)
  bg <- .bioa_style_bg(style)
  bioa_open_device(path, width = style$width, height = style$height,
                   res = style$dpi, bg = bg, ...)
  if (identical(bg, "#111111")) {
    try(graphics::par(fg = "#F2F2F2", col.axis = "#F2F2F2",
                      col.lab = "#F2F2F2", col.main = "#F2F2F2",
                      bg = "#111111"), silent = TRUE)
  }
}

bioa_empty_plot <- function(title = "", message = "No data to plot",
                            params = NULL) {
  p <- ggplot2::ggplot() +
    ggplot2::annotate("text", x = 0, y = 0, label = message, size = 5) +
    ggplot2::labs(title = title, x = NULL, y = NULL)
  if (is.null(params)) {
    p <- p + bioa_theme(15)
  } else {
    p <- p + bioa_theme_from_params(params)
  }
  p + ggplot2::theme(axis.line = ggplot2::element_blank(),
                     axis.ticks = ggplot2::element_blank(),
                     axis.text = ggplot2::element_blank())
}

# Post-processing hook called by the runner glue after the skill entrypoint.
# Enriches every JSON summary in output_dir with the resolved style + figure
# metadata used by the agent for multi-turn refinement (never changes analysis
# result fields).
bioa_finalize_outputs <- function(output_dir, params, result = NULL) {
  tryCatch({
    style <- bioa_style_summary(params)
    files <- list.files(output_dir, recursive = FALSE, full.names = TRUE)
    figures <- files[tolower(tools::file_ext(files)) %in%
                       c("png", "pdf", "svg", "tiff", "jpg", "jpeg")]
    # Only figure-producing skills get visualization metadata; non-plotting
    # skills' JSON summaries stay byte-for-byte unchanged.
    if (!length(figures)) return(invisible(style))
    fig_meta <- lapply(figures, function(f) {
      list(
        file = basename(f),
        format = tolower(tools::file_ext(f)),
        bytes = as.numeric(file.info(f)$size)
      )
    })
    highlights <- as.list(bioa_parse_highlight_genes(params))
    meta_path <- file.path(output_dir, "metadata.json")
    meta_obj <- list(
      format = "bioa.visual_metadata/v1",
      style = style,
      figures = fig_meta,
      highlight_genes = as.list(highlights),
      analysis_summary = if (is.list(result)) result else NULL
    )
    js_meta <- jsonlite::toJSON(meta_obj, auto_unbox = TRUE, null = "null",
                                na = "null", digits = NA, pretty = TRUE)
    writeLines(as.character(js_meta), meta_path, useBytes = TRUE)
    json_files <- setdiff(
      files[tolower(tools::file_ext(files)) == "json"], meta_path
    )
    for (jf in json_files) {
      obj <- tryCatch(
        jsonlite::fromJSON(jf, simplifyVector = FALSE),
        error = function(e) NULL
      )
      if (!is.list(obj) || is.null(names(obj))) next
      obj$style <- style
      if (length(fig_meta)) obj$figures <- fig_meta
      if (length(highlights)) obj$highlight_genes <- highlights
      js <- jsonlite::toJSON(obj, auto_unbox = TRUE, null = "null",
                             na = "null", digits = NA, pretty = TRUE)
      writeLines(as.character(js), jf, useBytes = TRUE)
    }
    invisible(style)
  }, error = function(e) {
    warning(sprintf("bioa_finalize_outputs failed: %s", conditionMessage(e)))
    invisible(NULL)
  })
}
