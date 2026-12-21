# BioA shared publication-style plotting helpers.
#
# Sourced by the execution runner before each skill entrypoint. All figure
# outputs follow one convention:
#   - ggplot2 theme_classic with base_size = 15
#   - SCI-grade discrete palettes selectable via params$palette (default npg)
#   - PNG output, 6 x 6 inches, 300 dpi, white background

BIOA_PALETTE_CHOICES <- c("npg", "lancet", "nejm", "jama", "aaas", "jco",
                          "okabe_ito")
BIOA_PALETTE_DEFAULT <- "npg"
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
                "#0072B2", "#D55E00", "#CC79A7", "#000000")
)

bioa_theme <- function(base_size = 15) {
  ggplot2::theme_classic(base_size = base_size) +
    ggplot2::theme(
      text = ggplot2::element_text(colour = "black"),
      plot.title = ggplot2::element_text(hjust = 0.5, face = "bold"),
      plot.subtitle = ggplot2::element_text(hjust = 0.5),
      legend.position = "right"
    )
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

bioa_palette_from_params <- function(params, n = NULL) {
  name <- if (is.list(params) && !is.null(params$palette)) {
    params$palette
  } else {
    BIOA_PALETTE_DEFAULT
  }
  bioa_palette(name, n)
}

# Fixed semantic colors shared across skills (up/down, positive/negative).
bioa_semantic_colors <- function() {
  c(up = "#E64B35", down = "#4DBBD5",
    positive = "#E64B35", negative = "#4DBBD5",
    ns = "#BDBDBD")
}

bioa_semantic <- function(key) {
  bioa_semantic_colors()[[key]]
}

bioa_save <- function(plot, path, width = BIOA_FIG_WIDTH,
                      height = BIOA_FIG_HEIGHT, dpi = BIOA_FIG_DPI,
                      format = NULL, ...) {
  if (is.null(format)) {
    ext <- tolower(tools::file_ext(as.character(path)[1]))
    format <- if (nzchar(ext)) ext else "png"
  }
  ggplot2::ggsave(filename = path, plot = plot, width = width, height = height,
                  units = "in", dpi = dpi, device = format, bg = "white", ...)
  invisible(path)
}

# Open a graphics device with the shared figure defaults for base-R or
# pheatmap plots that cannot be expressed as a ggplot object.
bioa_open_device <- function(path, width = BIOA_FIG_WIDTH,
                             height = BIOA_FIG_HEIGHT, res = BIOA_FIG_DPI, ...) {
  ext <- tolower(tools::file_ext(as.character(path)[1]))
  if (identical(ext, "pdf")) {
    grDevices::pdf(path, width = width, height = height, ...)
  } else if (identical(ext, "svg")) {
    grDevices::svg(path, width = width, height = height, ...)
  } else if (identical(ext, "tiff")) {
    grDevices::tiff(path, width = width, height = height, units = "in",
                    res = res, bg = "white", ...)
  } else {
    grDevices::png(path, width = width, height = height, units = "in",
                   res = res, bg = "white", ...)
  }
  invisible(path)
}

bioa_empty_plot <- function(title = "", message = "No data to plot") {
  ggplot2::ggplot() +
    ggplot2::annotate("text", x = 0, y = 0, label = message, size = 5) +
    ggplot2::labs(title = title, x = NULL, y = NULL) +
    bioa_theme(15) +
    ggplot2::theme(axis.line = ggplot2::element_blank(),
                   axis.ticks = ggplot2::element_blank(),
                   axis.text = ggplot2::element_blank())
}
