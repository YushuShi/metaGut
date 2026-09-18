# Recreate the esophagus dietary forest plot with larger text and clearer marks.
# Run from the project root: Rscript Plot/enlargeEsoph.R
# This script reads the existing workbook and writes only the _enlarge PDF.
# Plot content follows scripts/build_summary_plots.py; no analysis is rerun.

local({
  script_arg <- grep("^--file=", commandArgs(FALSE), value = TRUE)
  source_file <- tryCatch(sys.frame(1)$ofile, error = function(e) NULL)
  if (!is.null(source_file)) {
    plot_dir <- dirname(normalizePath(source_file))
  } else if (length(script_arg) == 1L) {
    plot_dir <- dirname(normalizePath(sub("^--file=", "", script_arg)))
  } else if (file.exists("Plot/exposures_meta_analysis_esophagus_cancer_dietary.xlsx")) {
    plot_dir <- normalizePath("Plot")
  } else {
    plot_dir <- normalizePath(".")
  }

  if (!requireNamespace("readxl", quietly = TRUE)) {
    stop("The readxl package is required. Install it with install.packages('readxl').")
  }

  input <- file.path(plot_dir, "exposures_meta_analysis_esophagus_cancer_dietary.xlsx")
  output <- file.path(plot_dir, "forest_protective_esophagus_cancer_dietary_enlarge.pdf")
  raw <- as.data.frame(readxl::read_excel(input))
  exposures <- c("folic_acid", "green_tea", "garlic", "mediterranean_diet", "dairy")
  eligible <- raw$Exposure[raw[["number studies"]] > 1 & raw[["Pooled RR"]] < 1]
  if (anyDuplicated(eligible) || !setequal(eligible, exposures)) {
    stop("The source workbook's protective exposures differ from the original five-row plot.")
  }
  dat <- raw[match(exposures, raw$Exposure), , drop = FALSE]
  labels <- c("Folic Acid", "Green Tea", "Garlic", "Mediterranean Diet", "Dairy")
  groups <- c("B Vitamins", "Polyphenols & Flavonoids", "Fruits & Vegetables", "Diet", "Other")
  colors <- c("#0057B8", "#6A0DAD", "#2E7D32", "#A437A0", "#37474F")
  significant <- dat[["upper CI RR"]] < 1 | dat[["lower CI RR"]] > 1

  # Keep the original page width and enlarge the text itself, with additional
  # vertical room for the larger legend and the complete explanatory caption.
  # Original: table 8-8.4 pt, legend 7.3 pt, caption 6.8 pt.
  page_width <- 958.739 / 72
  page_height <- 7.75
  sizes <- list(title = 20, subtitle = 18, header = 14.5, group = 15,
                label = 15.5, number = 15, axis = 13, legend = 12,
                legend_title = 12.5, caption = 11.5)
  # Quartz provides embedded Unicode fonts on macOS without requiring XQuartz.
  # Use Cairo on other platforms for the same text and transparency support.
  if (Sys.info()[["sysname"]] == "Darwin" && capabilities("aqua")) {
    grDevices::quartz(type = "pdf", file = output, width = page_width,
                     height = page_height, family = "Helvetica", bg = "white")
  } else {
    grDevices::cairo_pdf(output, width = page_width, height = page_height,
                        family = "sans", onefile = TRUE, bg = "white")
  }
  if (grDevices::dev.cur() == 1L) stop("Unable to open a PDF graphics device.")
  on.exit(grDevices::dev.off(), add = TRUE)
  grid::grid.newpage()

  # All layout positions are in inches, so font enlargement is independent
  # of the PDF's page size and the logarithmic effect-size mapping.
  u <- function(x) grid::unit(x, "inches")
  txt <- function(label, x, y, size, color = "#1A1A2E", face = "plain",
                  just = "centre", family = "sans") {
    grid::grid.text(label, x = u(x), y = u(y), just = just,
                    gp = grid::gpar(fontsize = size, col = color, fontface = face,
                                    fontfamily = family))
  }
  rect <- function(left, right, bottom, top, fill, border = NA) {
    grid::grid.rect(x = u(left), y = u(bottom), width = u(right - left),
                    height = u(top - bottom), just = c("left", "bottom"),
                    gp = grid::gpar(fill = fill, col = border, lwd = 0.6))
  }
  line <- function(x, y, color, width = 1, type = "solid") {
    grid::grid.lines(x = u(x), y = u(y),
                    gp = grid::gpar(col = color, lwd = width * 96 / 72,
                                    lty = type, lineend = "round"))
  }
  alpha <- function(color, value) grDevices::adjustcolor(color, alpha.f = value)
  diamond <- function(x, y, area, fill, border = NA, width = 0) {
    # Matplotlib's D marker has half-diagonal sqrt(area / 2), in points.
    radius <- sqrt(area / 2) / 72
    grid::grid.polygon(x = u(x + c(0, radius, 0, -radius)),
                       y = u(y + c(radius, 0, -radius, 0)),
                       gp = grid::gpar(fill = fill, col = border,
                                       lwd = width * 96 / 72))
  }
  arrowhead <- function(x, y, direction, color) {
    radius <- 1.8 * sqrt(12) / 2 / 72
    grid::grid.polygon(x = u(x + direction * c(radius, -radius, -radius)),
                       y = u(y + c(0, radius, -radius)),
                       gp = grid::gpar(fill = color, col = NA))
  }

  table_left <- 0.20
  table_right <- 8.80
  forest_left <- 8.98
  forest_right <- page_width - 0.21
  forest_x <- function(rr) forest_left + (log10(rr) + 1) / 2 * (forest_right - forest_left)
  axis_y <- 2.04
  header_y <- 6.70
  group_y <- 6.06 - (seq_len(nrow(dat)) - 1) * 0.86
  data_y <- group_y - 0.43
  band_height <- 0.42
  x_studies <- 4.08
  x_n <- 5.15
  x_cases <- 6.17
  x_rr <- 8.65

  txt("Exposures negatively associated with esophagus cancer risk",
      page_width / 2, 7.44, sizes$title, face = "bold")
  txt("Meta-analysis of dietary-intake studies",
      page_width / 2, 7.09, sizes$subtitle, face = "bold")

  # Original band colors, group ordering, and alternating row backgrounds.
  for (i in seq_len(nrow(dat))) {
    for (bounds in list(c(table_left, table_right), c(forest_left, forest_right))) {
      rect(bounds[1], bounds[2], group_y[i] - band_height / 2,
           group_y[i] + band_height / 2, alpha(colors[i], 0.16), alpha(colors[i], 0.22))
      rect(bounds[1], bounds[2], data_y[i] - band_height / 2,
           data_y[i] + band_height / 2, "#F5F7FA")
    }
  }
  for (bounds in list(c(table_left, table_right), c(forest_left, forest_right))) {
    rect(bounds[1], bounds[2], header_y - 0.24, header_y + 0.24, "#1A1A2E")
  }

  # Preserve the original log axis, reference line, and all tick labels.
  ticks <- c(0.1, 0.2, 0.5, 1, 2, 5, 10)
  for (rr in ticks) {
    line(rep(forest_x(rr), 2), c(axis_y, header_y + 0.24), "#D7DEE5", 0.6, "dotted")
  }
  line(rep(forest_x(1), 2), c(axis_y, header_y + 0.24), "#1A1A2E", 1.6, "dashed")
  line(c(forest_left, forest_right), rep(axis_y, 2), "black", 0.8)
  minor_ticks <- setdiff(c((1:9) / 10, 1:10), ticks)
  for (rr in minor_ticks) {
    line(rep(forest_x(rr), 2), c(axis_y, axis_y - 0.035), "black", 0.5)
  }
  for (rr in ticks) {
    line(rep(forest_x(rr), 2), c(axis_y, axis_y - 0.06), "black", 0.8)
    txt(format(rr, trim = TRUE), forest_x(rr), axis_y - 0.20, sizes$axis, "black")
  }
  txt("Pooled RR", (forest_left + forest_right) / 2, axis_y - 0.48,
      sizes$header, "black", "bold")

  txt("Exposure", table_left + 0.09, header_y, sizes$header, "white", "bold", "left")
  txt("Studies", x_studies, header_y, sizes$header, "white", "bold")
  txt("N", x_n, header_y, sizes$header, "white", "bold")
  txt("Cases", x_cases, header_y, sizes$header, "white", "bold")
  txt("Pooled RR (95% CI)", x_rr, header_y, sizes$header, "white", "bold", "right")
  txt("Effect size", (forest_left + forest_right) / 2, header_y,
      sizes$header, "white", "bold")

  bounded_interval <- function(low, high, y, color, width, type = "solid") {
    if (is.na(low) || is.na(high)) return(invisible(NULL))
    left_arrow <- !is.finite(low) || low <= 0 || low < 0.1
    right_arrow <- !is.finite(high) || high > 10
    visible_low <- if (left_arrow) 0.1 else low
    visible_high <- if (right_arrow) 10 else high
    if (visible_low <= visible_high) {
      line(forest_x(c(visible_low, visible_high)), rep(y, 2), color, width, type)
    }
    if (left_arrow) arrowhead(forest_left, y, -1, color)
    if (right_arrow) arrowhead(forest_right, y, 1, color)
  }
  comma <- function(x) format(x, big.mark = ",", scientific = FALSE, trim = TRUE)
  for (i in seq_len(nrow(dat))) {
    row <- dat[i, ]
    color <- colors[i]
    y <- data_y[i]
    txt(toupper(groups[i]), table_left + 0.09, group_y[i], sizes$group,
        color, "bold.italic", "left")
    txt(labels[i], table_left + 0.18, y, sizes$label, color, "bold", "left")
    txt(comma(row[["number studies"]]), x_studies, y, sizes$number, color)
    txt(comma(row[["total N"]]), x_n, y, sizes$number, color)
    txt(comma(row[["total Cases"]]), x_cases, y, sizes$number, color)
    txt(sprintf("%.2f (%.2f-%.2f)", row[["Pooled RR"]], row[["lower CI RR"]],
                row[["upper CI RR"]]), x_rr, y, sizes$number, color, "italic", "right")
    bounded_interval(row[["lower PI RR"]], row[["upper PI RR"]], y,
                     alpha(color, 0.75), 1.8, "dashed")
    bounded_interval(row[["lower CI RR"]], row[["upper CI RR"]], y, color, 3)
    # Double marker width/height while preserving relative study-count sizes.
    area <- 4 * (24 + row[["number studies"]] * 4)
    x <- forest_x(row[["Pooled RR"]])
    if (significant[i]) diamond(x, y, area * 1.7, alpha("white", 0.65))
    diamond(x, y, area, alpha(color, if (significant[i]) 1 else 0.38),
            if (significant[i]) "#CC0000" else NA, if (significant[i]) 1.8 else 0)
  }

  txt("Exposure group", page_width / 2, 1.28, sizes$legend_title, "black")
  # Measure legend labels at the actual font size to keep all five on one line.
  legend_widths <- vapply(groups, function(label) {
    grob <- grid::textGrob(label, gp = grid::gpar(fontsize = sizes$legend))
    grid::convertWidth(grid::grobWidth(grob), "inches", valueOnly = TRUE)
  }, numeric(1))
  legend_square <- 0.16
  legend_gap <- 0.08
  item_gap <- 0.25
  total_width <- sum(legend_widths + legend_square + legend_gap) + 4 * item_gap
  cursor <- (page_width - total_width) / 2
  for (i in seq_along(groups)) {
    rect(cursor, cursor + legend_square, 1.00 - legend_square / 2,
         1.00 + legend_square / 2, colors[i])
    txt(groups[i], cursor + legend_square + legend_gap, 1.00,
        sizes$legend, "black", just = "left")
    cursor <- cursor + legend_square + legend_gap + legend_widths[i] + item_gap
  }

  caption <- paste(
    "RR < 1 = negatively associated with esophagus cancer risk.",
    "| \u25c6 pooled RR (size reflects number of studies)",
    "| \u25c7 red outline = statistically significant (95% CI excludes 1.0)",
    "| \u25c6 faded = not statistically significant",
    "| dashed line = 95% prediction interval",
    "| arrowhead = interval continues beyond the axis"
  )
  # Wrap by rendered width, preserving every word and symbol in the original.
  # Helvetica lacks the caption's diamond glyphs on Quartz.
  caption_family <- if (Sys.info()[["sysname"]] == "Darwin") "Arial Unicode MS" else "sans"
  caption_width <- function(label) {
    grob <- grid::textGrob(label, gp = grid::gpar(fontsize = sizes$caption,
                                               fontface = "italic",
                                               fontfamily = caption_family))
    grid::convertWidth(grid::grobWidth(grob), "inches", valueOnly = TRUE)
  }
  caption_lines <- character()
  current <- ""
  for (word in strsplit(caption, " ", fixed = TRUE)[[1]]) {
    candidate <- if (nzchar(current)) paste(current, word) else word
    if (caption_width(candidate) > page_width - 0.40 && nzchar(current)) {
      caption_lines <- c(caption_lines, current)
      current <- word
    } else {
      current <- candidate
    }
  }
  caption_lines <- c(caption_lines, current)
  caption_y <- 0.64 - (seq_along(caption_lines) - 1) * 0.22
  if (min(caption_y) < 0.14) stop("Caption exceeds the reserved footer height.")
  for (i in seq_along(caption_lines)) {
    txt(caption_lines[i], table_left, caption_y[i], sizes$caption,
        "#607D8B", "italic", "left", family = caption_family)
  }
  grDevices::dev.off()
  on.exit(NULL)
  stopifnot(file.exists(output), file.info(output)$size > 0)
  message("Created: ", normalizePath(output))
})
